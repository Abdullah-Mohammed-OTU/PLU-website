"""Functional tests using Flask's test client. Exercises the HTTP layer end-to-end."""
from __future__ import annotations

import base64
from io import BytesIO

from PIL import Image

import app as app_module
from vision import RateLimiter


class TestIndex:
    def test_healthz_returns_ok(self, client):
        res = client.get("/healthz")
        assert res.status_code == 200
        assert res.get_json() == {"status": "ok"}

    def test_index_returns_html(self, client):
        res = client.get("/")
        assert res.status_code == 200
        assert b"Produce PLU Voice Lookup" in res.data
        assert b"mic-btn" in res.data

    def test_index_includes_item_count(self, client):
        res = client.get("/")
        assert res.status_code == 200
        assert b"items in database" in res.data


class TestLookupAPI:
    def test_lookup_banana(self, client):
        res = client.get("/api/lookup?q=banana")
        assert res.status_code == 200
        body = res.get_json()
        assert body["match"]["plu"] == "4011"
        assert body["match"]["unit"] == "KG"
        assert isinstance(body["alternatives"], list)

    def test_lookup_drumstick_handwritten(self, client):
        res = client.get("/api/lookup?q=drumstick")
        body = res.get_json()
        assert body["match"]["plu"] == "7947"

    def test_lookup_echoes_query(self, client):
        res = client.get("/api/lookup?q=gala+apples")
        body = res.get_json()
        assert body["query"] == "gala apples"

    def test_lookup_empty_query(self, client):
        res = client.get("/api/lookup?q=")
        body = res.get_json()
        assert body["match"] is None
        assert body["alternatives"] == []

    def test_lookup_missing_query_param(self, client):
        res = client.get("/api/lookup")
        assert res.status_code == 200
        body = res.get_json()
        assert body["match"] is None

    def test_lookup_gibberish(self, client):
        res = client.get("/api/lookup?q=zzqqxxvv99")
        body = res.get_json()
        if body["match"]:
            assert body["match"]["score"] < 0.7

    def test_lookup_returns_alternatives_when_ambiguous(self, client):
        res = client.get("/api/lookup?q=apple")
        body = res.get_json()
        assert body["match"] is not None
        assert len(body["alternatives"]) >= 1


class TestBarcodeAPI:
    def test_valid_plu_returns_png(self, client):
        res = client.get("/api/barcode/4011.png")
        assert res.status_code == 200
        assert res.mimetype == "image/png"
        img = Image.open(BytesIO(res.data))
        assert img.format == "PNG"
        assert img.width > 100 and img.height > 50

    def test_five_digit_plu_works(self, client):
        res = client.get("/api/barcode/94011.png")
        assert res.status_code == 200
        assert res.mimetype == "image/png"

    def test_leading_zero_plu_works(self, client):
        res = client.get("/api/barcode/0434.png")
        assert res.status_code == 200
        assert res.mimetype == "image/png"

    def test_non_numeric_plu_rejected(self, client):
        res = client.get("/api/barcode/abcd.png")
        assert res.status_code == 400

    def test_too_short_plu_rejected(self, client):
        res = client.get("/api/barcode/12.png")
        assert res.status_code == 400

    def test_too_long_plu_rejected(self, client):
        res = client.get("/api/barcode/1234567.png")
        assert res.status_code == 400


class TestAllAPI:
    def test_returns_full_list(self, client):
        res = client.get("/api/all")
        assert res.status_code == 200
        body = res.get_json()
        assert isinstance(body, list)
        assert any(e["plu"] == "4011" for e in body)
        assert any(e["plu"] == "7947" for e in body)


def _sample_jpeg_bytes() -> bytes:
    img = Image.new("RGB", (64, 64), (245, 215, 66))
    buf = BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


class TestScanAPI:
    def test_index_includes_camera_scanner_elements(self, client):
        res = client.get("/")
        assert res.status_code == 200
        assert b"camera-btn" in res.data
        assert b"scanner-overlay" in res.data

    def test_scan_status_reflects_env(self, client, monkeypatch):
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.delenv("SCAN_ACCESS_PIN", raising=False)
        res = client.get("/api/scan/status")
        assert res.status_code == 200
        body = res.get_json()
        assert body["enabled"] is False
        assert body["requires_pin"] is False

        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
        monkeypatch.setenv("SCAN_ACCESS_PIN", "1234")
        res2 = client.get("/api/scan/status")
        body2 = res2.get_json()
        assert body2["enabled"] is True
        assert body2["requires_pin"] is True

    def test_scan_missing_image_returns_400(self, client, monkeypatch):
        monkeypatch.delenv("SCAN_ACCESS_PIN", raising=False)
        res = client.post("/api/scan")
        assert res.status_code == 400
        assert res.get_json()["code"] == "bad_image"

    def test_scan_unconfigured_returns_503(self, client, monkeypatch):
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.delenv("SCAN_ACCESS_PIN", raising=False)
        res = client.post(
            "/api/scan",
            data={"frame": (BytesIO(_sample_jpeg_bytes()), "frame.jpg")},
            content_type="multipart/form-data",
        )
        assert res.status_code == 503
        assert res.get_json()["code"] == "vision_unconfigured"

    def test_scan_multipart_success(self, client, monkeypatch):
        monkeypatch.delenv("SCAN_ACCESS_PIN", raising=False)
        monkeypatch.setattr(
            app_module.SCANNER,
            "scan_jpeg",
            lambda _b: {
                "match": {"plu": "4011", "unit": "KG", "name": "Bananas"},
                "alternatives": [{"plu": "94011", "unit": "KG", "name": "Bananas Organic"}],
                "confidence": "high",
                "source": "visual",
                "latency_ms": 380,
                "model": "gemini-3.5-flash-lite",
            },
        )
        res = client.post(
            "/api/scan",
            data={"frame": (BytesIO(_sample_jpeg_bytes()), "frame.jpg")},
            content_type="multipart/form-data",
        )
        assert res.status_code == 200
        body = res.get_json()
        assert body["match"]["plu"] == "4011"
        assert body["alternatives"][0]["plu"] == "94011"

    def test_scan_json_base64_and_pin_enforcement(self, client, monkeypatch):
        monkeypatch.setenv("SCAN_ACCESS_PIN", "4011")
        monkeypatch.setattr(
            app_module.SCANNER,
            "scan_jpeg",
            lambda _b: {
                "match": {"plu": "4173", "unit": "KG", "name": "Apples Gala"},
                "alternatives": [{"plu": "3283", "unit": "KG", "name": "Apples Honeycrisp"}],
                "confidence": "medium",
                "source": "visual",
                "latency_ms": 410,
                "model": "gemini-3.5-flash-lite",
            },
        )
        b64 = base64.b64encode(_sample_jpeg_bytes()).decode("ascii")
        payload = {"image": f"data:image/jpeg;base64,{b64}"}

        res_unauth = client.post("/api/scan", json=payload)
        assert res_unauth.status_code == 401
        assert res_unauth.get_json()["requires_pin"] is True

        res_ok = client.post("/api/scan", json=payload, headers={"X-Scan-Pin": "4011"})
        assert res_ok.status_code == 200
        assert res_ok.get_json()["match"]["plu"] == "4173"

    def test_scan_rate_limit_returns_429(self, client, monkeypatch):
        monkeypatch.delenv("SCAN_ACCESS_PIN", raising=False)
        monkeypatch.setattr(
            app_module,
            "SCAN_RATE_LIMITER",
            RateLimiter(max_requests=1, window_seconds=60.0),
        )
        monkeypatch.setattr(
            app_module.SCANNER,
            "scan_jpeg",
            lambda _b: {"match": None, "alternatives": [], "confidence": "low", "source": "none"},
        )
        b64 = base64.b64encode(_sample_jpeg_bytes()).decode("ascii")
        assert client.post("/api/scan", json={"image": b64}).status_code == 200
        res2 = client.post("/api/scan", json={"image": b64})
        assert res2.status_code == 429
        assert "Retry-After" in res2.headers
