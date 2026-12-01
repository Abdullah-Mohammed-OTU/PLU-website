"""Gemini Vision produce scanner backend for Walmart Canada PLU lookup.

Uses the current Google GenAI Interactions API (`google-genai >= 3.5.0`) with
`gemini-3.5-flash-lite` (minimal thinking, structured JSON output, implicit
prefix caching on the static PLU catalog) for sub-second produce recognition
and PLU sticker/label reading.
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import threading
import time
from typing import Any, Callable

from PIL import Image, ImageOps, UnidentifiedImageError

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"
DEFAULT_MEDIA_RESOLUTION = "medium"
VALID_RESOLUTIONS = {"low", "medium", "high", "ultra_high"}
MAX_IMAGE_SIDE = 640

# Look-alike families where visual distinction without a sticker is inherently
# ambiguous. Used to populate the subtle "Wrong variety?" switcher cleanly.
LOOKALIKE_FAMILIES: list[list[str]] = [
    ["4011", "94011", "4231", "4234", "3287"],  # Bananas & plantains
    ["4759", "94759"],  # Butternut squash conventional / organic
    ["4038", "4401"],  # Peaches yellow / white
    ["4036", "3035"],  # Nectarines yellow / white
    ["4093", "4166", "4663"],  # Yellow / sweet / white onions
    ["4022", "3501"],  # Green seedless / cotton candy & carnival grapes
    [
        "4173",  # Gala
        "3283",  # Honeycrisp
        "4131",  # Fuji
        "3438",  # Ambrosia
        "4130",  # Pink Lady
        "4015",  # Red Delicious
        "3507",  # Cosmic Crisp
        "4152",  # Macintosh
        "3616",  # Envy
        "3294",  # Jazz
        "4104",  # Cortland
        "4124",  # Empire
        "3603",  # Sweet Tango
        "4177",  # Spartan
        "3564",  # Sunpunch
    ],
    ["4139", "4136"],  # Green / yellow apples
    ["4025", "4024", "4412"],  # Anjou / Bartlett / Bosc pears
    ["4407", "4408", "4890"],  # Asian / Brown Asian / Ya pears
    ["4545", "4544", "3163", "7098"],  # Bok choy varieties
    ["4562", "4564", "4565", "4094"],  # Carrots
    ["4799", "4664", "4087"],  # Tomatoes
    ["4889", "4901", "4899"],  # Cilantro / Flat parsley / Curly parsley
    ["4598", "4744"],  # Daikon varieties
    ["4644", "4794", "4795"],  # Arbi / Eddoes / Taro
    ["3111", "3112", "4395"],  # Papaya varieties
    ["4299", "3216"],  # Guava big / small
    ["4032", "3421"],  # Watermelon large / mini
    ["4067", "3060", "4086"],  # Zucchini green / grey / yellow
    ["4065", "4688", "4689", "4682"],  # Bell peppers
    ["4686", "4696", "4720", "4710"],  # Hot chili peppers
    ["4959", "4312", "4315"],  # Mangoes
    ["4539", "4540"],  # Beets bunch / bulk
    ["3082", "4060"],  # Broccoli crowns / stalks
    ["4593", "4062"],  # Cucumbers seedless / field
    ["4072", "4073", "4074", "3334"],  # Potatoes / sweet potatoes
]

SCAN_RESPONSE_FORMAT: dict[str, Any] = {
    "type": "text",
    "mime_type": "application/json",
    "schema": {
        "type": "object",
        "properties": {
            "found": {"type": "boolean"},
            "plu": {"type": "string"},
            "name": {"type": "string"},
            "confidence": {
                "type": "string",
                "enum": ["high", "medium", "low"],
            },
            "source": {
                "type": "string",
                "enum": ["sticker", "label", "visual", "none"],
            },
            "alternatives": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "plu": {"type": "string"},
                        "name": {"type": "string"},
                    },
                    "required": ["plu", "name"],
                },
            },
        },
        "required": [
            "found",
            "plu",
            "name",
            "confidence",
            "source",
            "alternatives",
        ],
    },
}


class VisionConfigError(RuntimeError):
    """Raised when Gemini API credentials or SDK are unavailable."""


class VisionScanError(RuntimeError):
    """Raised when an upstream Gemini scan call fails."""


class RateLimiter:
    """Simple thread-safe sliding-window per-IP rate limiter."""

    def __init__(self, max_requests: int = 60, window_seconds: float = 60.0) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = {}

    def allow(self, key: str) -> tuple[bool, int]:
        """Return (allowed, retry_after_seconds)."""
        if self.max_requests <= 0:
            return True, 0
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            timestamps = [t for t in self._hits.get(key, []) if t > cutoff]
            if len(timestamps) >= self.max_requests:
                retry_after = max(1, int(self.window_seconds - (now - timestamps[0])) + 1)
                self._hits[key] = timestamps
                return False, retry_after
            timestamps.append(now)
            self._hits[key] = timestamps
            # Periodically prune stale keys to keep memory bounded on small instances.
            if len(self._hits) > 512:
                stale = [k for k, v in self._hits.items() if not v or v[-1] <= cutoff]
                for k in stale:
                    del self._hits[k]
            return True, 0


def _norm(text: str) -> str:
    text = text.lower().strip()
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def build_system_instruction(plu_db: list[dict[str, Any]]) -> str:
    """Build a compact, deterministic system prompt so Gemini implicit caching hits."""
    catalog_lines = "\n".join(
        f"{entry['plu']}|{entry['unit']}|{entry['name']}" for entry in plu_db
    )
    return (
        "You are a fast Walmart Canada Dept. 94 produce PLU scanner.\n"
        "Given one camera frame, identify the produce item centered in frame and return "
        "its exact entry from the catalog below.\n\n"
        "Rules:\n"
        "1. STICKER FIRST (source='sticker'): If a 4- or 5-digit PLU sticker number is "
        "readable on the produce, match that exact PLU from the catalog and set confidence='high'.\n"
        "2. LABEL/BAG TEXT (source='label'): If a bag, band, twist-tie, or sign prints the "
        "variety name or 'Organic', combine it with the produce to pick the exact catalog entry.\n"
        "3. VISUAL MATCH (source='visual'): Pick the single best catalog entry by appearance "
        "(shape, color, leaves, stem, size, packaging). Always make your best single pick.\n"
        "4. NO PRODUCE: If no produce item from the catalog is clearly visible (empty belt/table, "
        "hand, floor, ceiling, blurry unusable frame, non-produce item), set found=false, plu='', "
        "name='', confidence='low', source='none', alternatives=[].\n"
        "5. ALTERNATIVES: Include up to 3 visually similar catalog items when look-alikes exist "
        "(e.g. red apple varieties, organic vs conventional twin, yellow vs white peach/nectarine, "
        "yellow vs sweet onion, similar pears/grapes/greens). Never duplicate the primary PLU.\n"
        "6. STRICT CATALOG: Every PLU and name MUST come verbatim from this list (PLU|UNIT|NAME):\n"
        f"{catalog_lines}"
    )


def thinking_level_for_model(model: str) -> str:
    """Choose the lowest-latency supported thinking_level for the given Gemini model."""
    lower = model.lower()
    if lower.startswith("gemini-4") or lower.startswith("gemini-3.8"):
        return "low"
    return "minimal"


def prepare_frame_jpeg(raw_bytes: bytes, max_side: int = MAX_IMAGE_SIDE) -> bytes:
    """Validate and resize an uploaded frame to a compact RGB JPEG."""
    if not raw_bytes:
        raise ValueError("Empty image payload")
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img = ImageOps.exif_transpose(img)
            if img.mode != "RGB":
                img = img.convert("RGB")
            w, h = img.size
            if w < 16 or h < 16:
                raise ValueError("Image dimensions too small")
            if max(w, h) > max_side:
                img.thumbnail((max_side, max_side), Image.Resampling.BILINEAR)
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=75, optimize=True)
            return buf.getvalue()
    except UnidentifiedImageError as exc:
        raise ValueError("Invalid image format") from exc


def _build_catalog_indexes(
    plu_db: list[dict[str, Any]],
) -> tuple[dict[str, list[dict[str, Any]]], dict[tuple[str, str], dict[str, Any]]]:
    by_plu: dict[str, list[dict[str, Any]]] = {}
    by_pair: dict[tuple[str, str], dict[str, Any]] = {}
    for entry in plu_db:
        by_plu.setdefault(entry["plu"], []).append(entry)
        by_pair[(entry["plu"], _norm(entry["name"]))] = entry
    return by_plu, by_pair


def _lookup_catalog_entry(
    raw_plu: str,
    raw_name: str,
    by_plu: dict[str, list[dict[str, Any]]],
    by_pair: dict[tuple[str, str], dict[str, Any]],
    find_matches_fn: Callable[[str, int], list[dict[str, Any]]] | None = None,
) -> dict[str, Any] | None:
    plu = re.sub(r"\D+", "", str(raw_plu or ""))
    norm_name = _norm(str(raw_name or ""))

    candidates = [plu] if plu else []
    if plu and len(plu) == 3:
        candidates.append(plu.zfill(4))

    for cand in candidates:
        if norm_name and (cand, norm_name) in by_pair:
            return by_pair[(cand, norm_name)]
        entries = by_plu.get(cand)
        if entries:
            if len(entries) == 1 or not norm_name:
                return entries[0]
            # Disambiguate shared PLU (e.g. 3252 Callaloo vs Cabbage Flat) by name tokens.
            q_tokens = set(norm_name.split())
            best = max(
                entries,
                key=lambda e: len(q_tokens & set(_norm(e["name"]).split())),
            )
            return best

    if find_matches_fn and norm_name:
        matches = find_matches_fn(raw_name, 1)
        if matches and matches[0].get("score", 0.0) >= 0.85:
            return {
                "plu": matches[0]["plu"],
                "unit": matches[0]["unit"],
                "name": matches[0]["name"],
                "aliases": matches[0].get("aliases", []),
            }
    return None


def _family_fallbacks(plu: str) -> list[str]:
    for family in LOOKALIKE_FAMILIES:
        if plu in family:
            return [code for code in family if code != plu]
    return []


def resolve_scan_result(
    raw: dict[str, Any],
    plu_db: list[dict[str, Any]],
    find_matches_fn: Callable[[str, int], list[dict[str, Any]]] | None = None,
    max_alternatives: int = 4,
) -> dict[str, Any]:
    """Validate model output strictly against PLU_DB and enrich look-alike alternatives."""
    if not raw or not raw.get("found"):
        return {
            "match": None,
            "alternatives": [],
            "confidence": "low",
            "source": "none",
        }

    by_plu, by_pair = _build_catalog_indexes(plu_db)
    primary = _lookup_catalog_entry(
        raw.get("plu", ""),
        raw.get("name", ""),
        by_plu,
        by_pair,
        find_matches_fn=find_matches_fn,
    )
    if primary is None:
        return {
            "match": None,
            "alternatives": [],
            "confidence": "low",
            "source": "none",
        }

    confidence = raw.get("confidence", "medium")
    if confidence not in ("high", "medium", "low"):
        confidence = "medium"

    source = raw.get("source", "visual")
    if source not in ("sticker", "label", "visual", "none"):
        source = "visual"

    alternatives: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = {(primary["plu"], primary["name"])}

    def _add_alt(entry: dict[str, Any] | None) -> None:
        if entry is None or len(alternatives) >= max_alternatives:
            return
        key = (entry["plu"], entry["name"])
        if key in seen_keys:
            return
        seen_keys.add(key)
        alternatives.append(
            {"plu": entry["plu"], "unit": entry["unit"], "name": entry["name"]}
        )

    for alt in raw.get("alternatives") or []:
        if not isinstance(alt, dict):
            continue
        resolved = _lookup_catalog_entry(
            alt.get("plu", ""),
            alt.get("name", ""),
            by_plu,
            by_pair,
            find_matches_fn=find_matches_fn,
        )
        _add_alt(resolved)

    # For visual scans (no explicit PLU sticker read), guarantee key look-alike
    # twins (e.g. Organic Bananas, White Peach, top red apple varieties) appear
    # in the subtle "Wrong variety?" switcher.
    if source != "sticker" and len(alternatives) < max_alternatives:
        for twin_plu in _family_fallbacks(primary["plu"]):
            entries = by_plu.get(twin_plu)
            if entries:
                _add_alt(entries[0])
            if len(alternatives) >= max_alternatives:
                break

    return {
        "match": {
            "plu": primary["plu"],
            "unit": primary["unit"],
            "name": primary["name"],
        },
        "alternatives": alternatives,
        "confidence": confidence,
        "source": source,
    }


class GeminiProduceScanner:
    """Singleton-friendly wrapper around the Google GenAI Interactions API."""

    def __init__(
        self,
        plu_db: list[dict[str, Any]],
        find_matches_fn: Callable[[str, int], list[dict[str, Any]]] | None = None,
    ) -> None:
        self._plu_db = plu_db
        self._find_matches_fn = find_matches_fn
        self._system_instruction = build_system_instruction(plu_db)
        self._client_lock = threading.Lock()
        self._client: Any = None
        self._client_api_key: str | None = None

    @property
    def model(self) -> str:
        return os.environ.get("GEMINI_MODEL", DEFAULT_GEMINI_MODEL).strip() or DEFAULT_GEMINI_MODEL

    @property
    def media_resolution(self) -> str:
        val = os.environ.get("GEMINI_MEDIA_RESOLUTION", DEFAULT_MEDIA_RESOLUTION).strip().lower()
        return val if val in VALID_RESOLUTIONS else DEFAULT_MEDIA_RESOLUTION

    def is_configured(self) -> bool:
        return bool(os.environ.get("GEMINI_API_KEY", "").strip())

    def _get_client(self) -> Any:
        api_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if not api_key:
            raise VisionConfigError("GEMINI_API_KEY is not configured on the server.")
        with self._client_lock:
            if self._client is None or self._client_api_key != api_key:
                try:
                    from google import genai
                except ImportError as exc:
                    raise VisionConfigError(
                        "google-genai SDK is not installed on the server."
                    ) from exc
                self._client = genai.Client(api_key=api_key)
                self._client_api_key = api_key
            return self._client

    def scan_jpeg(self, raw_bytes: bytes) -> dict[str, Any]:
        """Identify a produce item from image bytes and return validated PLU result."""
        t0 = time.perf_counter()
        jpeg_bytes = prepare_frame_jpeg(raw_bytes)
        image_b64 = base64.b64encode(jpeg_bytes).decode("ascii")

        client = self._get_client()
        model = self.model
        resolution = self.media_resolution

        try:
            interaction = client.interactions.create(
                model=model,
                system_instruction=self._system_instruction,
                input=[
                    {
                        "type": "image",
                        "data": image_b64,
                        "mime_type": "image/jpeg",
                        "resolution": resolution,
                    },
                    {
                        "type": "text",
                        "text": "Identify the produce item centered in this frame.",
                    },
                ],
                response_format=SCAN_RESPONSE_FORMAT,
                generation_config={
                    "thinking_level": thinking_level_for_model(model),
                    "max_output_tokens": 256,
                },
                store=False,
            )
        except Exception as exc:
            raise VisionScanError(f"Vision API call failed: {exc}") from exc

        output_text = getattr(interaction, "output_text", None) or ""
        try:
            parsed = json.loads(output_text)
        except json.JSONDecodeError as exc:
            raise VisionScanError("Vision API returned invalid JSON") from exc

        result = resolve_scan_result(
            parsed,
            self._plu_db,
            find_matches_fn=self._find_matches_fn,
        )
        result["latency_ms"] = int((time.perf_counter() - t0) * 1000)
        result["model"] = model
        return result
