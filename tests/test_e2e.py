"""Browser E2E tests using Playwright. Covers the typed-input flow;
the Web Speech API is not exercised because it's non-deterministic in
headless browsers and requires OS-level audio."""
from __future__ import annotations

import io
import json
import re

import pytest
from PIL import Image
from playwright.sync_api import Page, Route, expect


@pytest.fixture(autouse=True)
def _goto_app(page: Page, live_server: str):
    page.goto(live_server)


class TestPageStructure:
    def test_title(self, page: Page):
        expect(page).to_have_title("Walmart Canada — Produce PLU Voice Lookup")

    def test_mic_button_present(self, page: Page):
        expect(page.locator("#mic-btn")).to_be_visible()

    def test_text_input_present(self, page: Page):
        expect(page.locator("#text-input")).to_be_visible()

    def test_result_card_hidden_initially(self, page: Page):
        expect(page.locator("#result-card")).to_be_hidden()

    def test_clear_input_button_hidden_initially(self, page: Page):
        expect(page.locator("#clear-input")).to_be_hidden()


class TestTypedLookup:
    def test_banana_lookup_shows_plu(self, page: Page):
        page.locator("#text-input").fill("banana")
        page.locator("#text-form button[type=submit]").click()

        expect(page.locator("#result-card")).to_be_visible()
        expect(page.locator("#plu-code")).to_have_text("4011")
        expect(page.locator("#produce-name")).to_have_text("Bananas")
        expect(page.locator("#unit-badge")).to_contain_text("KG")

    def test_drumstick_handwritten_entry(self, page: Page):
        page.locator("#text-input").fill("drumstick")
        page.locator("#text-form button[type=submit]").click()
        expect(page.locator("#plu-code")).to_have_text("7947")

    def test_barcode_image_loads(self, page: Page):
        page.locator("#text-input").fill("banana")
        page.locator("#text-form button[type=submit]").click()

        img = page.locator("#barcode-img")
        expect(img).to_be_visible()
        expect(img).to_have_attribute("src", re.compile(r"/api/barcode/4011\.png"))

        natural_width = img.evaluate("el => el.naturalWidth")
        assert natural_width > 100, f"barcode image did not load (naturalWidth={natural_width})"

    def test_alternatives_rendered_for_ambiguous(self, page: Page):
        page.locator("#text-input").fill("apple")
        page.locator("#text-form button[type=submit]").click()
        expect(page.locator("#alternatives-wrap")).to_be_visible()
        assert page.locator("#alternatives .alt-chip").count() >= 1

    def test_clicking_alternative_reissues_lookup(self, page: Page):
        page.locator("#text-input").fill("apple")
        page.locator("#text-form button[type=submit]").click()
        expect(page.locator("#alternatives-wrap")).to_be_visible()
        first = page.locator("#alternatives .alt-chip").first
        chip_text = first.inner_text()
        first.click()
        expect(page.locator("#result-card")).to_be_visible()
        assert "(" in chip_text  # chip displays "Name (plu)"

    def test_clear_input_button_clears_text_and_result(self, page: Page):
        text_input = page.locator("#text-input")
        clear_input = page.locator("#clear-input")

        text_input.fill("banana")
        expect(clear_input).to_be_visible()
        page.locator("#text-form button[type=submit]").click()
        expect(page.locator("#result-card")).to_be_visible()

        clear_input.click()
        expect(text_input).to_have_value("")
        expect(clear_input).to_be_hidden()
        expect(page.locator("#result-card")).to_be_hidden()


class TestCameraScannerUI:
    def test_camera_button_visible_and_overlay_hidden(self, page: Page):
        expect(page.locator("#camera-btn")).to_be_visible()
        expect(page.locator("#scanner-overlay")).to_be_hidden()

    def test_camera_scan_locks_renders_svg_barcode_and_switches_variety(self, page: Page):
        scan_requests = 0

        def _handle_scan(route: Route):
            nonlocal scan_requests
            scan_requests += 1
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "match": {"plu": "4173", "unit": "KG", "name": "Apples Gala"},
                        "alternatives": [
                            {"plu": "3283", "unit": "KG", "name": "Apples Honeycrisp"},
                            {"plu": "4131", "unit": "KG", "name": "Apples Fuji"},
                        ],
                        "confidence": "medium",
                        "source": "visual",
                        "latency_ms": 420,
                    }
                ),
            )

        page.route("**/api/scan", _handle_scan)
        page.route(
            "**/api/scan/status",
            lambda r: r.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"enabled": True, "requires_pin": False, "model": "gemini-3.5-flash-lite"}),
            ),
        )

        # Open scanner overlay (gracefully handles headless browser without real webcam)
        page.locator("#camera-btn").click()
        expect(page.locator("#scanner-overlay")).to_be_visible()

        # Upload a synthetic produce JPEG through the photo input
        img = Image.new("RGB", (80, 80), (220, 40, 40))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        page.locator("#scanner-upload").set_input_files(
            {"name": "apple.jpg", "mimeType": "image/jpeg", "buffer": buf.getvalue()}
        )

        # Auto-locks immediately on best guess + renders client-side SVG Code 128 barcode
        expect(page.locator("#scanner-result")).to_be_visible()
        expect(page.locator("#scanner-plu")).to_have_text("4173")
        expect(page.locator("#scanner-name")).to_have_text("Apples Gala")
        svg = page.locator("#scanner-barcode-slot svg")
        expect(svg).to_be_visible()
        assert svg.locator("rect").count() > 10

        # Subtle "Wrong variety?" switcher swaps instantly with zero additional API calls
        expect(page.locator("#scanner-alts-wrap")).to_be_visible()
        page.locator("#scanner-alts .scanner-alt-chip", has_text="Apples Honeycrisp").click()
        expect(page.locator("#scanner-plu")).to_have_text("3283")
        expect(page.locator("#scanner-name")).to_have_text("Apples Honeycrisp")
        assert scan_requests == 1

        # Closing scanner syncs the locked item onto the main result card
        page.locator("#scanner-close").click()
        expect(page.locator("#scanner-overlay")).to_be_hidden()
        expect(page.locator("#result-card")).to_be_visible()
        expect(page.locator("#plu-code")).to_have_text("3283")
