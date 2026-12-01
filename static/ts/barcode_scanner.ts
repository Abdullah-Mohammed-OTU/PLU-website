/**
 * Instant on-device barcode & GS1 DataBar scanner for iPhone (Safari) and
 * Android (Chrome), plus strict Walmart Canada PLU extraction.
 */

export interface CatalogEntry {
  plu: string;
  name: string;
  unit: "KG" | "EA";
  aliases?: string[];
}

interface DetectedBarcodeLike {
  rawValue?: string;
  format?: string;
}

interface BarcodeDetectorLike {
  detect(image: CanvasImageSource): Promise<DetectedBarcodeLike[]>;
}

interface BarcodeDetectorCtorLike {
  new (options?: { formats?: string[] }): BarcodeDetectorLike;
  getSupportedFormats?: () => Promise<string[]>;
}

const PREFERRED_FORMATS = [
  "data_bar",
  "data_bar_expanded",
  "data_bar_limited",
  "code_128",
  "ean_13",
  "ean_8",
  "upc_a",
  "upc_e",
  "code_39",
  "itf",
];

// Official W3C BarcodeDetector ponyfill backed by ZXing-C++ WASM (supports
// GS1 DataBar produce stickers and works on iOS Safari as well as Android).
const PONYFILL_CDN_URL =
  "https://cdn.jsdelivr.net/npm/barcode-detector@3/dist/es/ponyfill.min.js";

/** Verify a GS1 / GTIN-8, GTIN-12 (UPC-A), GTIN-13 (EAN-13), or GTIN-14 check digit. */
export function isValidGtinCheckDigit(digits: string): boolean {
  if (!/^\d{8,14}$/.test(digits)) return false;
  const check = parseInt(digits[digits.length - 1], 10);
  let sum = 0;
  // Traverse payload from rightmost digit to leftmost, alternating weight 3, 1.
  for (let i = digits.length - 2, pos = 0; i >= 0; i--, pos++) {
    const d = parseInt(digits[i], 10);
    sum += pos % 2 === 0 ? d * 3 : d;
  }
  return (10 - (sum % 10)) % 10 === check;
}

/**
 * Extract a Walmart Canada catalog entry from a decoded barcode string.
 * Supports:
 *  - Direct 3-6 digit Code 128 PLU barcodes (e.g. "4011", "94011", "0434")
 *  - GS1 DataBar produce stickers with AI (01) + GTIN-14 (e.g. "(01)00000000040118",
 *    "0100000000040118", "]e00100000000040118")
 *  - Bare GTIN-14 / EAN-13 / UPC-A carrying a zero-padded PLU (e.g. "00000000040118")
 *
 * Strictly validates against `pluIndex` so non-produce store UPCs never trigger false hits.
 */
export function extractPluFromBarcode(
  rawValue: string,
  pluIndex: Map<string, CatalogEntry[]>
): CatalogEntry | null {
  if (!rawValue) return null;

  // Strip optional ISO/IEC 15424 symbology identifier (e.g. "]e0", "]C1")
  const cleaned = rawValue.trim().replace(/^\][A-Za-z][0-9A-Za-z]/, "");
  const digits = cleaned.replace(/\D+/g, "");
  if (!digits) return null;

  const lookup = (candidate: string): CatalogEntry | null => {
    const exact = pluIndex.get(candidate);
    if (exact && exact.length > 0) return exact[0];
    if (candidate.length === 3) {
      const padded = candidate.padStart(4, "0");
      const padMatch = pluIndex.get(padded);
      if (padMatch && padMatch.length > 0) return padMatch[0];
    }
    return null;
  };

  // 1. Direct PLU code (Code 128 / Code 39 / ITF)
  if (digits.length >= 3 && digits.length <= 6) {
    const direct = lookup(digits);
    if (direct) return direct;
  }

  // 2. GS1 DataBar with AI (01) prefix -> 16+ digits starting with "01"
  let gtin: string | null = null;
  if (digits.length >= 16 && digits.startsWith("01")) {
    gtin = digits.slice(2, 16);
  } else if (digits.length === 14 || digits.length === 13 || digits.length === 12) {
    gtin = digits;
  }

  if (gtin && isValidGtinCheckDigit(gtin)) {
    const payload = gtin.slice(0, -1); // drop check digit
    // Standard produce GTINs zero-pad the 4- or 5-digit PLU on the left.
    const trimmed = payload.replace(/^0+/, "");
    if (trimmed.length >= 3 && trimmed.length <= 5) {
      const match = lookup(trimmed);
      if (match) return match;
    }
    // Also check leading-zero 4-digit PLUs like "0434" or "0222" inside a zero-padded GTIN.
    if (payload.length >= 4 && /^0+$/.test(payload.slice(0, -4))) {
      const lastFour = payload.slice(-4);
      const match = lookup(lastFour);
      if (match) return match;
    }
  }

  return null;
}

export class OnDeviceBarcodeScanner {
  private detector: BarcodeDetectorLike | null = null;
  private initStarted = false;
  private ponyfillLoaded = false;

  /**
   * Initialize native BarcodeDetector immediately if available, then upgrade
   * asynchronously to ZXing-C++ WASM ponyfill for GS1 DataBar + iOS Safari support.
   */
  async init(): Promise<void> {
    if (this.initStarted) return;
    this.initStarted = true;

    const nativeCtor = (window as unknown as { BarcodeDetector?: BarcodeDetectorCtorLike })
      .BarcodeDetector;

    if (nativeCtor) {
      try {
        const supported = nativeCtor.getSupportedFormats
          ? await nativeCtor.getSupportedFormats()
          : PREFERRED_FORMATS;
        const formats = PREFERRED_FORMATS.filter((f) => supported.includes(f));
        this.detector = new nativeCtor(formats.length ? { formats } : undefined);
      } catch {
        this.detector = null;
      }
    }

    // Load WASM ponyfill in the background so iOS Safari gets full barcode support
    // and Android Chrome also gains GS1 DataBar produce sticker decoding.
    void this.loadPonyfill();
  }

  private async loadPonyfill(): Promise<void> {
    if (this.ponyfillLoaded) return;
    try {
      // Dynamic URL import keeps tsc happy while loading lazily at runtime.
      const mod = (await (new Function("u", "return import(u)")(
        PONYFILL_CDN_URL
      ) as Promise<{ BarcodeDetector?: BarcodeDetectorCtorLike }>));
      const PonyfillCtor = mod?.BarcodeDetector;
      if (!PonyfillCtor) return;

      const supported = PonyfillCtor.getSupportedFormats
        ? await PonyfillCtor.getSupportedFormats()
        : PREFERRED_FORMATS;
      const formats = PREFERRED_FORMATS.filter((f) => supported.includes(f));
      this.detector = new PonyfillCtor(formats.length ? { formats } : undefined);
      this.ponyfillLoaded = true;
    } catch {
      // Offline or CDN blocked — keep native detector (if any) and rely on Gemini Vision.
    }
  }

  get ready(): boolean {
    return this.detector !== null;
  }

  /** Detect and resolve a catalog PLU from a live video/canvas frame in ~10-30ms. */
  async detectCatalogMatch(
    source: CanvasImageSource,
    pluIndex: Map<string, CatalogEntry[]>
  ): Promise<{ entry: CatalogEntry; rawValue: string; format: string } | null> {
    if (!this.detector) return null;
    try {
      const codes = await this.detector.detect(source);
      for (const code of codes) {
        if (!code.rawValue) continue;
        const entry = extractPluFromBarcode(code.rawValue, pluIndex);
        if (entry) {
          return {
            entry,
            rawValue: code.rawValue,
            format: code.format || "barcode",
          };
        }
      }
    } catch {
      // Ignore transient frame decode errors.
    }
    return null;
  }
}
