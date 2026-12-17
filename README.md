# Walmart Canada Produce PLU Voice Lookup

Hands-free produce PLU lookup for Walmart Canada. Say or type a produce item, get the matching PLU, and display a scannable Code 128 barcode.

[Link to website.](https://plu-website.onrender.com)

## Screenshots

| Home | Voice lookup | Barcode result |
| --- | --- | --- |
| <img src="images/landing_page.jpeg" alt="Home screen" width="260"> | <img src="images/mic.jpeg" alt="Voice lookup screen" width="260"> | <img src="images/barcode.jpeg" alt="Barcode result screen" width="260"> |

## Features

- **Hybrid live camera scanner:** instant on-device barcode & GS1 DataBar scanning plus zero-tap auto-capture Gemini Vision (`gemini-3.5-flash-lite`) across all 218 produce PLUs, with <1ms client-side SVG Code 128 rendering and a 1-tap variety switcher
- Voice-first lookup using the Web Speech API (`en-CA`)
- Fuzzy search across produce names and aliases
- Code 128 barcode generation for fast register scanning
- Hands-free flow with spoken PLU readback
- Type-to-search fallback for browsers without speech recognition

## Tech Stack

- **Backend:** Flask, `google-genai`, `python-barcode`, Pillow
- **Frontend:** Jinja2, Tailwind CSS, TypeScript (ES modules, client-side Code 128 SVG + ZXing WASM barcode scanner)
- **Testing:** pytest, Playwright
- **Deploy:** Gunicorn-ready Flask app with Docker and Caddy config

## Data

`data/plu_data.json` is transcribed from the Dept. 94 Produce PLU Chart - 2026 Q3 (National). Each entry includes:

- `plu`: numeric PLU or item code
- `unit`: `KG` or `EA`
- `name`: display name
- `aliases`: searchable alternate names

## Local Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
npm install
npm run build
export GEMINI_API_KEY="your-gemini-api-key"   # required for visual produce recognition
python app.py
```

Open `http://127.0.0.1:5000`. See `.env.example` for optional environment variables (`GEMINI_MODEL`, `SCAN_ACCESS_PIN`, `SCAN_RATE_LIMIT_PER_MIN`).

## Testing

```bash
python3 -m pytest
```

## API

- `GET /api/lookup?q=<item>` returns the best match plus alternatives.
- `GET /api/barcode/<plu>.png` returns a Code 128 barcode image.
- `GET /api/all` returns the full PLU dataset.
- `GET /api/scan/status` returns whether Gemini visual scanning is configured and whether a PIN is required.
- `POST /api/scan` accepts a JPEG camera frame (`multipart/form-data` `frame` or JSON `image`) and returns the matched PLU entry plus look-alike alternatives.
