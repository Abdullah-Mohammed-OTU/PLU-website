"""Unit tests for pure logic in app.py and for data integrity."""
from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path

import barcode
import pytest
from PIL import Image

from app import PLU_DB, _normalize, find_matches
from vision import (
    RateLimiter,
    build_system_instruction,
    prepare_frame_jpeg,
    resolve_scan_result,
    thinking_level_for_model,
)


# ----- _normalize --------------------------------------------------------

class TestNormalize:
    def test_lowercases(self):
        assert _normalize("BANANA") == "banana"

    def test_strips_punctuation(self):
        assert _normalize("apples, gala!") == "apples gala"

    def test_collapses_whitespace(self):
        assert _normalize("  red   onion\t ") == "red onion"

    def test_empty_input(self):
        assert _normalize("") == ""
        assert _normalize("   ") == ""

    def test_keeps_digits(self):
        assert _normalize("Banana 4011") == "banana 4011"


# ----- find_matches ------------------------------------------------------

class TestFindMatches:
    def test_exact_name_match(self):
        results = find_matches("Bananas")
        assert results[0]["plu"] == "4011"
        assert results[0]["name"] == "Bananas"

    def test_alias_resolves(self):
        results = find_matches("banana")
        assert results[0]["plu"] == "4011"

    def test_handwritten_drumstick_entry(self):
        """The 2026 Q2 chart lists Drumstick -> 7947."""
        results = find_matches("drumstick")
        assert results[0]["plu"] == "7947"
        assert results[0]["unit"] == "EA"

    @pytest.mark.parametrize(
        "query,expected_plu",
        [
            ("honeycrisp apples", "3283"),
            ("fuji", "4131"),
            ("gala", "4173"),
            ("red delicious", "4015"),
            ("granny smith", "4139"),
            ("thai banana", "3361"),
            ("banana flower", "4893"),
            ("sunpunch apple", "3564"),
            ("red onion", "4082"),
            ("yellow onions", "4093"),
            ("cilantro", "4889"),
            ("gai lan", "3160"),
            ("iceberg lettuce", "4061"),
            ("cucumber", "4062"),
            ("russet potatoes", "4072"),
            ("pumpkin cut", "0434"),
            ("avocado", "4225"),
            ("roma tomatoes", "4087"),
            ("methi", "8608"),
            ("winter melon", "3456"),
            ("ube", "3474"),
            ("white yam", "3276"),
            ("cassava", "4819"),
            ("yellow turmeric", "0222"),
            ("stem mandarin", "3386"),
            ("gray zucchini", "4785"),
            ("organic ginger", "94613"),
        ],
    )
    def test_common_lookups(self, query, expected_plu):
        results = find_matches(query)
        assert results, f"no match for {query!r}"
        assert results[0]["plu"] == expected_plu

    def test_empty_query_returns_empty(self):
        assert find_matches("") == []
        assert find_matches("   ") == []

    def test_gibberish_returns_weak_or_empty(self):
        results = find_matches("zzzqqqxxxvvv")
        if results:
            assert results[0]["score"] < 0.7

    def test_respects_limit(self):
        assert len(find_matches("apples", limit=3)) <= 3

    def test_results_sorted_descending_by_score(self):
        results = find_matches("apple")
        scores = [r["score"] for r in results]
        assert scores == sorted(scores, reverse=True)

    def test_match_shape(self):
        r = find_matches("banana")[0]
        assert {"plu", "name", "unit", "score"}.issubset(r.keys())
        assert r["unit"] in ("KG", "EA")


# ----- data integrity ----------------------------------------------------

DATA_PATH = Path(__file__).resolve().parent.parent / "data" / "plu_data.json"


class TestDataFile:
    def test_file_parses(self):
        with open(DATA_PATH) as f:
            data = json.load(f)
        assert isinstance(data, list)
        assert len(data) > 50

    def test_every_entry_has_required_fields(self):
        for entry in PLU_DB:
            assert {"plu", "name", "unit"}.issubset(entry.keys()), entry

    def test_every_plu_is_numeric_string(self):
        for entry in PLU_DB:
            assert entry["plu"].isdigit(), entry

    def test_every_plu_is_valid_length(self):
        for entry in PLU_DB:
            assert 3 <= len(entry["plu"]) <= 6, entry

    def test_units_are_kg_or_ea(self):
        for entry in PLU_DB:
            assert entry["unit"] in ("KG", "EA"), entry

    def test_names_are_non_empty(self):
        for entry in PLU_DB:
            assert entry["name"].strip(), entry

    def test_aliases_are_list_of_strings(self):
        for entry in PLU_DB:
            aliases = entry.get("aliases", [])
            assert isinstance(aliases, list)
            for a in aliases:
                assert isinstance(a, str) and a.strip()


# ----- vision helpers ----------------------------------------------------

class TestVisionHelpers:
    def test_thinking_level_selection(self):
        assert thinking_level_for_model("gemini-3.5-flash-lite") == "minimal"
        assert thinking_level_for_model("gemini-3.1-flash-lite") == "minimal"
        assert thinking_level_for_model("gemini-3.6-flash") == "minimal"
        assert thinking_level_for_model("gemini-4-hydrogen") == "low"
        assert thinking_level_for_model("gemini-3.8-flash") == "low"

    def test_system_instruction_contains_catalog(self):
        prompt = build_system_instruction(PLU_DB)
        assert "4011|KG|Bananas" in prompt
        assert "94011|KG|Bananas Organic" in prompt
        assert "7947|EA|Drumstick" in prompt

    def test_prepare_frame_jpeg_resizes_and_converts_rgba(self):
        img = Image.new("RGBA", (1200, 900), (255, 220, 40, 255))
        buf = io.BytesIO()
        img.save(buf, format="PNG")

        out = prepare_frame_jpeg(buf.getvalue(), max_side=512)
        with Image.open(io.BytesIO(out)) as decoded:
            assert decoded.format == "JPEG"
            assert decoded.mode == "RGB"
            assert max(decoded.size) == 512

    def test_prepare_frame_jpeg_rejects_bad_payloads(self):
        with pytest.raises(ValueError):
            prepare_frame_jpeg(b"")
        with pytest.raises(ValueError):
            prepare_frame_jpeg(b"not an image")

        tiny = Image.new("RGB", (8, 8), (0, 0, 0))
        buf = io.BytesIO()
        tiny.save(buf, format="JPEG")
        with pytest.raises(ValueError):
            prepare_frame_jpeg(buf.getvalue())

    def test_resolve_scan_enriches_lookalike_twins(self):
        raw = {
            "found": True,
            "plu": "4011",
            "name": "Bananas",
            "confidence": "high",
            "source": "visual",
            "alternatives": [],
        }
        resolved = resolve_scan_result(raw, PLU_DB, find_matches_fn=find_matches)
        assert resolved["match"] == {"plu": "4011", "unit": "KG", "name": "Bananas"}
        alt_plus = [a["plu"] for a in resolved["alternatives"]]
        assert "94011" in alt_plus
        assert "4011" not in alt_plus

    def test_resolve_scan_sticker_skips_extra_lookalike_clutter(self):
        raw = {
            "found": True,
            "plu": "94011",
            "name": "Bananas Organic",
            "confidence": "high",
            "source": "sticker",
            "alternatives": [],
        }
        resolved = resolve_scan_result(raw, PLU_DB, find_matches_fn=find_matches)
        assert resolved["match"]["plu"] == "94011"
        assert resolved["source"] == "sticker"
        assert resolved["alternatives"] == []

    def test_resolve_scan_disambiguates_shared_plu(self):
        raw = {
            "found": True,
            "plu": "3252",
            "name": "Cabbage Flat",
            "confidence": "medium",
            "source": "visual",
            "alternatives": [],
        }
        resolved = resolve_scan_result(raw, PLU_DB, find_matches_fn=find_matches)
        assert resolved["match"]["name"] == "Cabbage Flat"

    def test_resolve_scan_recovers_leading_zero_plu(self):
        raw = {
            "found": True,
            "plu": "434",
            "name": "Pumpkin Cut",
            "confidence": "high",
            "source": "sticker",
            "alternatives": [],
        }
        resolved = resolve_scan_result(raw, PLU_DB, find_matches_fn=find_matches)
        assert resolved["match"]["plu"] == "0434"
        assert resolved["match"]["name"] == "Pumpkin Cut"

    def test_resolve_scan_not_found(self):
        raw = {
            "found": False,
            "plu": "",
            "name": "",
            "confidence": "low",
            "source": "none",
            "alternatives": [],
        }
        resolved = resolve_scan_result(raw, PLU_DB, find_matches_fn=find_matches)
        assert resolved["match"] is None
        assert resolved["alternatives"] == []

    def test_rate_limiter_enforces_limit(self):
        rl = RateLimiter(max_requests=2, window_seconds=60.0)
        assert rl.allow("1.2.3.4")[0] is True
        assert rl.allow("1.2.3.4")[0] is True
        allowed, retry = rl.allow("1.2.3.4")
        assert allowed is False
        assert retry >= 1
        # Independent key is unaffected
        assert rl.allow("5.6.7.8")[0] is True


# ----- client-side Code 128 bit-exact parity with python-barcode ---------

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class TestClientCode128Parity:
    @pytest.mark.parametrize("plu", ["4011", "94011", "0434", "0222", "3283", "123", "123456"])
    def test_ts_code128_matches_python_barcode_bit_for_bit(self, plu: str):
        code128_cls = barcode.get_barcode_class("code128")
        expected_bits = code128_cls(plu).build()[0]

        js_path = (PROJECT_ROOT / "static" / "js" / "code128.js").as_posix()
        proc = subprocess.run(
            [
                "node",
                "--input-type=module",
                "-e",
                f"import {{ encodeCode128Bits }} from '{js_path}'; console.log(encodeCode128Bits('{plu}'));",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        assert proc.stdout.strip() == expected_bits

    @pytest.mark.parametrize(
        "raw,expected_plu",
        [
            ("4011", "4011"),
            ("94011", "94011"),
            ("0434", "0434"),
            ("(01)00000000040112", "4011"),
            ("]e00100000000040112", "4011"),
            ("00000000040112", "4011"),
            ("0100000000940115", "94011"),
            ("010000000004011210LOT99", "4011"),
            ("00000000004343", "0434"),
            ("006563313456", None),
            ("00000000040119", None),
        ],
    )
    def test_gs1_and_barcode_plu_extraction(self, raw: str, expected_plu: str | None):
        js_path = (PROJECT_ROOT / "static" / "js" / "barcode_scanner.js").as_posix()
        data_path = DATA_PATH.as_posix()
        script = (
            f"import fs from 'fs';"
            f"import {{ extractPluFromBarcode }} from '{js_path}';"
            f"const db = JSON.parse(fs.readFileSync('{data_path}', 'utf8'));"
            f"const idx = new Map();"
            f"for (const e of db) {{ const a = idx.get(e.plu) ?? []; a.push(e); idx.set(e.plu, a); }}"
            f"const hit = extractPluFromBarcode({json.dumps(raw)}, idx);"
            f"console.log(hit ? hit.plu : 'NONE');"
        )
        proc = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            check=True,
            capture_output=True,
            text=True,
        )
        got = proc.stdout.strip()
        assert (None if got == "NONE" else got) == expected_plu
