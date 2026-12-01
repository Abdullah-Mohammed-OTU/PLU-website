import base64
import hmac
import json
import io
import os
import re
from pathlib import Path
from difflib import SequenceMatcher

from flask import Flask, render_template, request, jsonify, send_file, abort
import barcode
from barcode.writer import ImageWriter

from vision import (
    GeminiProduceScanner,
    RateLimiter,
    VisionConfigError,
    VisionScanError,
)

BASE_DIR = Path(__file__).resolve().parent
DATA_PATH = BASE_DIR / "data" / "plu_data.json"
MAX_SCAN_UPLOAD_BYTES = 2 * 1024 * 1024  # 2 MiB safety cap for t2.micro

app = Flask(__name__)

with open(DATA_PATH, "r", encoding="utf-8") as f:
    PLU_DB = json.load(f)


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


SCAN_RATE_LIMITER = RateLimiter(
    max_requests=_int_env("SCAN_RATE_LIMIT_PER_MIN", 60),
    window_seconds=60.0,
)


def _normalize(text: str) -> str:
    text = text.lower().strip()
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _search_terms(entry: dict) -> list[str]:
    terms = [entry["name"]] + entry.get("aliases", [])
    return [_normalize(t) for t in terms]


def find_matches(query: str, limit: int = 5) -> list[dict]:
    q = _normalize(query)
    if not q:
        return []

    q_tokens = set(q.split())
    scored: list[tuple[float, dict]] = []

    for entry in PLU_DB:
        best = 0.0
        for term in _search_terms(entry):
            if term == q:
                best = max(best, 1.0)
                continue
            t_tokens = set(term.split())
            if q_tokens and q_tokens.issubset(t_tokens):
                best = max(best, 0.95)
            if t_tokens and t_tokens.issubset(q_tokens):
                best = max(best, 0.9)
            if q in term or term in q:
                best = max(best, 0.85)
            ratio = SequenceMatcher(None, q, term).ratio()
            best = max(best, ratio)
        if best >= 0.5:
            scored.append((best, entry))

    scored.sort(key=lambda x: (-x[0], x[1]["name"]))
    results = []
    seen = set()
    for score, entry in scored:
        key = (entry["plu"], entry["name"])
        if key in seen:
            continue
        seen.add(key)
        results.append({**entry, "score": round(score, 3)})
        if len(results) >= limit:
            break
    return results


@app.route("/healthz")
def healthz():
    return jsonify({"status": "ok"})


@app.route("/")
def index():
    return render_template("index.html", total_items=len(PLU_DB))


@app.route("/api/lookup")
def api_lookup():
    query = request.args.get("q", "")
    matches = find_matches(query)
    if not matches:
        return jsonify({"query": query, "match": None, "alternatives": []})
    return jsonify({
        "query": query,
        "match": matches[0],
        "alternatives": matches[1:],
    })


@app.route("/api/barcode/<plu>.png")
def api_barcode(plu: str):
    if not plu.isdigit() or not (3 <= len(plu) <= 6):
        abort(400, description="PLU must be 3-6 digits")

    code128 = barcode.get_barcode_class("code128")
    writer = ImageWriter()
    writer_options = {
        "module_width": 0.4,
        "module_height": 18.0,
        "quiet_zone": 4.0,
        "font_size": 12,
        "text_distance": 4.0,
        "write_text": True,
    }
    bc = code128(plu, writer=writer)

    buf = io.BytesIO()
    bc.write(buf, options=writer_options)
    buf.seek(0)
    return send_file(buf, mimetype="image/png")


SCANNER = GeminiProduceScanner(PLU_DB, find_matches_fn=find_matches)


def _client_ip() -> str:
    forwarded = request.headers.get("X-Forwarded-For", "").strip()
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.remote_addr or "unknown"


def _extract_frame_bytes() -> bytes:
    """Extract raw image bytes from multipart form upload or JSON base64 body."""
    if request.content_length and request.content_length > MAX_SCAN_UPLOAD_BYTES * 2:
        abort(413, description="Image payload too large")

    if "frame" in request.files:
        data = request.files["frame"].read(MAX_SCAN_UPLOAD_BYTES + 1)
        if len(data) > MAX_SCAN_UPLOAD_BYTES:
            abort(413, description="Image exceeds 2 MB limit")
        return data

    payload = request.get_json(silent=True)
    if isinstance(payload, dict) and isinstance(payload.get("image"), str):
        raw_str = payload["image"].strip()
        if raw_str.startswith("data:") and "," in raw_str:
            raw_str = raw_str.split(",", 1)[1]
        try:
            data = base64.b64decode(raw_str, validate=True)
        except Exception:
            return b""
        if len(data) > MAX_SCAN_UPLOAD_BYTES:
            abort(413, description="Image exceeds 2 MB limit")
        return data

    return b""


@app.route("/api/all")
def api_all():
    return jsonify(PLU_DB)


@app.route("/api/scan/status")
def api_scan_status():
    return jsonify({
        "enabled": SCANNER.is_configured(),
        "requires_pin": bool(os.environ.get("SCAN_ACCESS_PIN", "").strip()),
        "model": SCANNER.model,
    })


@app.route("/api/scan", methods=["POST"])
def api_scan():
    expected_pin = os.environ.get("SCAN_ACCESS_PIN", "").strip()
    if expected_pin:
        provided_pin = request.headers.get("X-Scan-Pin", "").strip()
        if not hmac.compare_digest(provided_pin, expected_pin):
            return jsonify({
                "error": "Scanner PIN required.",
                "code": "pin_required",
                "requires_pin": True,
            }), 401

    allowed, retry_after = SCAN_RATE_LIMITER.allow(_client_ip())
    if not allowed:
        resp = jsonify({
            "error": "Too many scans — pause a moment and try again.",
            "code": "rate_limited",
        })
        resp.status_code = 429
        resp.headers["Retry-After"] = str(retry_after)
        return resp

    raw_bytes = _extract_frame_bytes()
    if not raw_bytes:
        return jsonify({"error": "Missing or invalid image frame.", "code": "bad_image"}), 400

    try:
        result = SCANNER.scan_jpeg(raw_bytes)
    except ValueError as exc:
        return jsonify({"error": str(exc), "code": "bad_image"}), 400
    except VisionConfigError as exc:
        return jsonify({"error": str(exc), "code": "vision_unconfigured"}), 503
    except VisionScanError as exc:
        return jsonify({"error": str(exc), "code": "vision_failed"}), 502

    return jsonify(result)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=True)
