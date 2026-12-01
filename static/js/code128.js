/**
 * Spec-compliant ISO/IEC 15417 Code 128 encoder and SVG renderer.
 * Produces the exact same bitstream as python-barcode's Code128 so barcodes
 * render in <1ms on the phone with zero network round-trip and scan cleanly
 * on Walmart Canada register scanners.
 */
const CODES = [
    "11011001100", "11001101100", "11001100110", "10010011000", "10010001100",
    "10001001100", "10011001000", "10011000100", "10001100100", "11001001000",
    "11001000100", "11000100100", "10110011100", "10011011100", "10011001110",
    "10111001100", "10011101100", "10011100110", "11001110010", "11001011100",
    "11001001110", "11011100100", "11001110100", "11101101110", "11101001100",
    "11100101100", "11100100110", "11101100100", "11100110100", "11100110010",
    "11011011000", "11011000110", "11000110110", "10100011000", "10001011000",
    "10001000110", "10110001000", "10001101000", "10001100010", "11010001000",
    "11000101000", "11000100010", "10110111000", "10110001110", "10001101110",
    "10111011000", "10111000110", "10001110110", "11101110110", "11010001110",
    "11000101110", "11011101000", "11011100010", "11011101110", "11101011000",
    "11101000110", "11100010110", "11101101000", "11101100010", "11100011010",
    "11101111010", "11001000010", "11110001010", "10100110000", "10100001100",
    "10010110000", "10010000110", "10000101100", "10000100110", "10110010000",
    "10110000100", "10011010000", "10011000010", "10000110100", "10000110010",
    "11000010010", "11001010000", "11110111010", "11000010100", "10001111010",
    "10100111100", "10010111100", "10010011110", "10111100100", "10011110100",
    "10011110010", "11110100100", "11110010100", "11110010010", "11011011110",
    "11011110110", "11110110110", "10101111000", "10100011110", "10001011110",
    "10111101000", "10111100010", "11110101000", "11110100010", "10111011110",
    "10111101110", "11101011110", "11110101110", "11010000100", "11010010000",
    "11010011100",
];
const STOP_PATTERN = "1100011101011";
const START_B = 104;
const START_C = 105;
const CODE_B = 100;
/**
 * Encode a numeric PLU (3-6 digits, or general printable ASCII) into a
 * Code 128 module bitstream ('1' = black bar, '0' = white space).
 */
export function encodeCode128Bits(value) {
    if (!value)
        throw new Error("Barcode value cannot be empty");
    const symbols = [];
    const allDigits = /^\d+$/.test(value);
    if (allDigits && value.length >= 2) {
        symbols.push(START_C);
        let i = 0;
        while (i + 1 < value.length) {
            symbols.push(parseInt(value.slice(i, i + 2), 10));
            i += 2;
        }
        if (i < value.length) {
            symbols.push(CODE_B);
            symbols.push(value.charCodeAt(i) - 32);
        }
    }
    else {
        symbols.push(START_B);
        for (let i = 0; i < value.length; i++) {
            const code = value.charCodeAt(i) - 32;
            if (code < 0 || code > 94) {
                throw new Error(`Unsupported Code 128B character: ${value[i]}`);
            }
            symbols.push(code);
        }
    }
    let checksum = symbols[0];
    for (let i = 1; i < symbols.length; i++) {
        checksum += i * symbols[i];
    }
    symbols.push(checksum % 103);
    let bits = "";
    for (const sym of symbols) {
        bits += CODES[sym];
    }
    bits += STOP_PATTERN;
    return bits;
}
/**
 * Render a crisp, register-scannable Code 128 SVG string with 10-module quiet
 * zones and pure black-on-white contrast.
 */
export function renderCode128Svg(plu, options) {
    const bits = encodeCode128Bits(plu);
    const moduleWidth = options?.moduleWidth ?? 3;
    const quietModules = options?.quietModules ?? 10;
    const barHeight = options?.barHeight ?? 92;
    const showText = options?.showText ?? true;
    const totalModules = bits.length + quietModules * 2;
    const width = totalModules * moduleWidth;
    const topPad = 10;
    const textHeight = showText ? 26 : 10;
    const height = topPad + barHeight + textHeight;
    // Coalesce contiguous '1' runs into single crisp <rect> elements.
    const rects = [];
    let runStart = -1;
    for (let i = 0; i <= bits.length; i++) {
        const isBar = i < bits.length && bits[i] === "1";
        if (isBar && runStart === -1) {
            runStart = i;
        }
        else if (!isBar && runStart !== -1) {
            const x = (quietModules + runStart) * moduleWidth;
            const w = (i - runStart) * moduleWidth;
            rects.push(`<rect x="${x}" y="${topPad}" width="${w}" height="${barHeight}" fill="#000000"/>`);
            runStart = -1;
        }
    }
    const escaped = plu.replace(/&/g, "&amp;").replace(/</g, "&lt;");
    const label = showText
        ? `<text x="${width / 2}" y="${topPad + barHeight + 21}" text-anchor="middle" font-family="ui-monospace, SFMono-Regular, Menlo, monospace" font-size="18" font-weight="700" letter-spacing="3" fill="#000000">${escaped}</text>`
        : "";
    return (`<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${width} ${height}" ` +
        `role="img" aria-label="Code 128 barcode for PLU ${escaped}" ` +
        `shape-rendering="crispEdges" style="width:100%;height:auto;display:block;background:#ffffff">` +
        `<rect width="${width}" height="${height}" fill="#ffffff"/>` +
        rects.join("") +
        label +
        `</svg>`);
}
//# sourceMappingURL=code128.js.map