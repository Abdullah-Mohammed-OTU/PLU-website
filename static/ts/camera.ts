/**
 * Live auto-capture produce camera scanner for iPhone (Safari) and Android (Chrome).
 *
 * Hybrid pipeline:
 *  1. Instant on-device barcode / GS1 DataBar scan (<30ms, zero network)
 *  2. Zero-tap auto-capture via 64x64 motion/sharpness/scene-change gating ->
 *     512px compressed JPEG -> POST /api/scan (Gemini 3.5 Flash-Lite)
 *  3. Client-side SVG Code 128 barcode rendering (<1ms) + subtle "Wrong variety?"
 *     1-tap switcher
 */

import { renderCode128Svg } from "./code128.js";
import { CatalogEntry, OnDeviceBarcodeScanner } from "./barcode_scanner.js";

export interface ScanApiResponse {
  match: CatalogEntry | null;
  alternatives: CatalogEntry[];
  confidence?: "high" | "medium" | "low";
  source?: "barcode" | "sticker" | "label" | "visual" | "none";
  latency_ms?: number;
  model?: string;
  error?: string;
  code?: string;
  requires_pin?: boolean;
}

interface ScanStatusResponse {
  enabled: boolean;
  requires_pin: boolean;
  model: string;
}

export interface CameraScannerCallbacks {
  onSpeakMatch?: (entry: CatalogEntry) => void;
  onResultAccepted?: (entry: CatalogEntry, alternatives: CatalogEntry[]) => void;
  onWakeLockChange?: (active: boolean) => void;
}

const ANALYSIS_SIZE = 64;
const CAPTURE_MAX_SIDE = 512;
const JPEG_QUALITY = 0.72;

// Tuning thresholds for zero-tap stability & scene-change gating
const ANALYSIS_INTERVAL_MS = 90;
const BARCODE_INTERVAL_MS = 140;
const STEADY_HOLD_MS = 220;
const MIN_SCAN_INTERVAL_MS = 850;
const MOTION_STEADY_MAX = 11.5;
const MIN_SHARPNESS = 16;
const SCENE_CHANGE_UNLOCK_DELTA = 26;
const EMPTY_RETRY_DELTA = 19;

const PIN_STORAGE_KEY = "walmart_plu_scan_pin";

type ScannerState = "closed" | "starting" | "scanning" | "analyzing" | "locked" | "error";

const qs = <T extends HTMLElement>(sel: string): T => {
  const el = document.querySelector(sel) as T | null;
  if (!el) throw new Error(`Missing scanner element: ${sel}`);
  return el;
};

/** Compute mean absolute difference between two equal-length grayscale buffers. */
export function meanAbsDiff(a: Uint8Array, b: Uint8Array): number {
  let sum = 0;
  for (let i = 0; i < a.length; i++) {
    sum += Math.abs(a[i] - b[i]);
  }
  return a.length ? sum / a.length : 0;
}

/** Fast edge-energy / Laplacian variance proxy on a small grayscale buffer. */
export function computeSharpness(gray: Uint8Array, size: number): number {
  let sum = 0;
  let count = 0;
  for (let y = 1; y < size - 1; y++) {
    const row = y * size;
    for (let x = 1; x < size - 1; x++) {
      const idx = row + x;
      const lap =
        4 * gray[idx] -
        gray[idx - 1] -
        gray[idx + 1] -
        gray[idx - size] -
        gray[idx + size];
      sum += Math.abs(lap);
      count++;
    }
  }
  return count ? sum / count : 0;
}

export class CameraScannerController {
  private readonly overlay = qs<HTMLElement>("#scanner-overlay");
  private readonly video = qs<HTMLVideoElement>("#scanner-video");
  private readonly viewfinder = qs<HTMLElement>("#scanner-viewfinder");
  private readonly reticle = qs<HTMLElement>("#scanner-reticle");
  private readonly pill = qs<HTMLElement>("#scanner-pill");
  private readonly closeBtn = qs<HTMLButtonElement>("#scanner-close");
  private readonly torchBtn = qs<HTMLButtonElement>("#scanner-torch");
  private readonly speakBtn = qs<HTMLButtonElement>("#scanner-speak");
  private readonly rescanBtn = qs<HTMLButtonElement>("#scanner-rescan");
  private readonly uploadInput = qs<HTMLInputElement>("#scanner-upload");
  private readonly uploadBtn = qs<HTMLButtonElement>("#scanner-upload-btn");

  private readonly pinWrap = qs<HTMLElement>("#scanner-pin-wrap");
  private readonly pinForm = qs<HTMLFormElement>("#scanner-pin-form");
  private readonly pinInput = qs<HTMLInputElement>("#scanner-pin-input");

  private readonly emptySheet = qs<HTMLElement>("#scanner-empty");
  private readonly emptyTitle = qs<HTMLElement>("#scanner-empty-title");
  private readonly emptySub = qs<HTMLElement>("#scanner-empty-sub");

  private readonly resultSheet = qs<HTMLElement>("#scanner-result");
  private readonly resultName = qs<HTMLElement>("#scanner-name");
  private readonly resultUnit = qs<HTMLElement>("#scanner-unit");
  private readonly resultPlu = qs<HTMLElement>("#scanner-plu");
  private readonly resultMeta = qs<HTMLElement>("#scanner-meta");
  private readonly barcodeSlot = qs<HTMLElement>("#scanner-barcode-slot");
  private readonly altsWrap = qs<HTMLElement>("#scanner-alts-wrap");
  private readonly altsList = qs<HTMLElement>("#scanner-alts");

  private readonly barcodeScanner = new OnDeviceBarcodeScanner();
  private readonly callbacks: CameraScannerCallbacks;

  private readonly analysisCanvas = document.createElement("canvas");
  private readonly analysisCtx: CanvasRenderingContext2D;
  private readonly captureCanvas = document.createElement("canvas");
  private readonly captureCtx: CanvasRenderingContext2D;

  private state: ScannerState = "closed";
  private stream: MediaStream | null = null;
  private videoTrack: MediaStreamTrack | null = null;
  private torchOn = false;
  private speakEnabled = false;
  private visionEnabled = true;

  private catalogLoaded = false;
  private pluIndex = new Map<string, CatalogEntry[]>();

  private rafId: number | null = null;
  private lastAnalysisAt = 0;
  private lastBarcodeAt = 0;
  private lastScanSentAt = 0;
  private steadySince: number | null = null;
  private sceneChangeFrames = 0;
  private barcodeBusy = false;
  private scanInFlight = false;
  private forceNextScan = false;
  private activeAbort: AbortController | null = null;

  private prevGray: Uint8Array | null = null;
  private lockedFingerprint: Uint8Array | null = null;
  private emptyFingerprint: Uint8Array | null = null;

  private lockedMatch: CatalogEntry | null = null;
  private lockedAlternatives: CatalogEntry[] = [];

  constructor(callbacks: CameraScannerCallbacks = {}) {
    this.callbacks = callbacks;

    this.analysisCanvas.width = ANALYSIS_SIZE;
    this.analysisCanvas.height = ANALYSIS_SIZE;
    const aCtx = this.analysisCanvas.getContext("2d", { willReadFrequently: true });
    const cCtx = this.captureCanvas.getContext("2d");
    if (!aCtx || !cCtx) {
      throw new Error("Canvas 2D context unavailable");
    }
    this.analysisCtx = aCtx;
    this.captureCtx = cCtx;

    this.bindEvents();
  }

  private bindEvents(): void {
    this.closeBtn.addEventListener("click", () => this.close());
    this.torchBtn.addEventListener("click", () => void this.toggleTorch());
    this.speakBtn.addEventListener("click", () => this.toggleSpeak());
    this.rescanBtn.addEventListener("click", () => this.triggerImmediateRescan());

    // Tap viewfinder anytime to force an immediate scan (handy when swapping
    // two similar items in the exact same spot).
    this.viewfinder.addEventListener("click", () => {
      if (this.state === "scanning" || this.state === "locked") {
        this.triggerImmediateRescan();
      }
    });

    this.uploadBtn.addEventListener("click", () => this.uploadInput.click());
    this.uploadInput.addEventListener("change", () => {
      const file = this.uploadInput.files?.[0];
      this.uploadInput.value = "";
      if (file) void this.scanUploadedFile(file);
    });

    this.pinForm.addEventListener("submit", (e) => {
      e.preventDefault();
      const pin = this.pinInput.value.trim();
      if (!pin) return;
      try {
        localStorage.setItem(PIN_STORAGE_KEY, pin);
      } catch {
        // Ignore private browsing storage limits.
      }
      this.pinWrap.classList.add("hidden");
      this.triggerImmediateRescan();
    });

    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "hidden" && this.state !== "closed") {
        this.close();
      }
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && this.state !== "closed") {
        this.close();
      }
    });
  }

  get isOpen(): boolean {
    return this.state !== "closed";
  }

  private isClosed(): boolean {
    return this.state === "closed";
  }

  async open(): Promise<void> {
    if (this.isOpen) return;

    this.state = "starting";
    this.resetDetectionState();
    this.overlay.classList.remove("hidden");
    document.body.classList.add("overflow-hidden");
    this.showEmptyState("Starting camera…", "Point at any produce item or PLU sticker.");
    this.setPill("Starting camera…", "idle");
    this.callbacks.onWakeLockChange?.(true);

    // Kick off catalog load, server status check, and barcode engine init in parallel
    // with getUserMedia so the scanner is ready the instant video frames arrive.
    const [, status] = await Promise.all([
      this.ensureCatalogLoaded(),
      this.fetchScanStatus(),
      this.barcodeScanner.init(),
    ]);

    this.visionEnabled = status.enabled;
    if (status.requires_pin && !this.getStoredPin()) {
      this.pinWrap.classList.remove("hidden");
    } else {
      this.pinWrap.classList.add("hidden");
    }

    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      this.handleCameraError(
        "Live camera unavailable in this browser.",
        "Use HTTPS on iPhone Safari or Android Chrome, or tap Photo below."
      );
      return;
    }

    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        video: {
          facingMode: { ideal: "environment" },
          width: { ideal: 1280 },
          height: { ideal: 720 },
        },
        audio: false,
      });

      // User may have closed the overlay while waiting for permission.
      if (this.isClosed()) {
        stream.getTracks().forEach((t) => t.stop());
        return;
      }

      this.stream = stream;
      this.videoTrack = stream.getVideoTracks()[0] ?? null;
      this.video.srcObject = stream;
      await this.video.play();

      this.configureCameraTrack();

      this.state = "scanning";
      this.forceNextScan = true;
      if (this.visionEnabled) {
        this.setPill("Point at produce…", "scanning");
        this.showEmptyState(
          "Point at any produce item",
          "Auto-scans when steady — no tap needed."
        );
      } else {
        this.setPill("Barcode mode (no API key)", "scanning");
        this.showEmptyState(
          "Point at a PLU barcode sticker",
          "Set GEMINI_API_KEY on the server to enable visual produce recognition."
        );
      }

      this.startLoop();
    } catch (err) {
      const name = (err as DOMException)?.name || "";
      if (name === "NotAllowedError" || name === "PermissionDeniedError") {
        this.handleCameraError(
          "Camera permission blocked",
          "Allow camera access in your browser settings, or tap Photo below."
        );
      } else {
        this.handleCameraError(
          "Could not start rear camera",
          "Make sure no other app is using the camera, or tap Photo below."
        );
      }
    }
  }

  close(): void {
    if (this.state === "closed") return;
    const accepted = this.lockedMatch;
    const acceptedAlts = this.lockedAlternatives;

    this.state = "closed";
    this.stopLoop();
    this.abortInFlight();

    if (this.stream) {
      this.stream.getTracks().forEach((t) => t.stop());
      this.stream = null;
    }
    this.videoTrack = null;
    this.video.srcObject = null;
    this.torchOn = false;
    this.torchBtn.classList.add("hidden");
    this.torchBtn.classList.remove("active");

    this.overlay.classList.add("hidden");
    document.body.classList.remove("overflow-hidden");
    this.callbacks.onWakeLockChange?.(false);

    if (accepted) {
      this.callbacks.onResultAccepted?.(accepted, acceptedAlts);
    }
  }

  private resetDetectionState(): void {
    this.prevGray = null;
    this.lockedFingerprint = null;
    this.emptyFingerprint = null;
    this.steadySince = null;
    this.sceneChangeFrames = 0;
    this.lastAnalysisAt = 0;
    this.lastBarcodeAt = 0;
    this.lastScanSentAt = 0;
    this.barcodeBusy = false;
    this.scanInFlight = false;
    this.forceNextScan = false;
    this.lockedMatch = null;
    this.lockedAlternatives = [];
    this.resultSheet.classList.add("hidden");
    this.emptySheet.classList.remove("hidden");
    this.reticle.classList.remove("locked", "analyzing");
  }

  private configureCameraTrack(): void {
    if (!this.videoTrack) return;
    const rawCaps =
      typeof this.videoTrack.getCapabilities === "function"
        ? (this.videoTrack.getCapabilities() as unknown as Record<string, unknown>)
        : {};

    // Enable continuous autofocus if supported (especially Android Chrome).
    const focusModes = rawCaps["focusMode"];
    if (Array.isArray(focusModes) && focusModes.includes("continuous")) {
      void this.videoTrack
        .applyConstraints({
          advanced: [{ focusMode: "continuous" } as MediaTrackConstraintSet],
        })
        .catch(() => {});
    }

    // Show flashlight button only when hardware supports torch.
    if (rawCaps["torch"]) {
      this.torchBtn.classList.remove("hidden");
    } else {
      this.torchBtn.classList.add("hidden");
    }
  }

  private async toggleTorch(): Promise<void> {
    if (!this.videoTrack) return;
    this.torchOn = !this.torchOn;
    try {
      await this.videoTrack.applyConstraints({
        advanced: [{ torch: this.torchOn } as MediaTrackConstraintSet],
      });
      this.torchBtn.classList.toggle("active", this.torchOn);
      this.torchBtn.setAttribute("aria-pressed", String(this.torchOn));
    } catch {
      this.torchOn = false;
      this.torchBtn.classList.remove("active");
    }
  }

  private toggleSpeak(): void {
    this.speakEnabled = !this.speakEnabled;
    this.speakBtn.classList.toggle("active", this.speakEnabled);
    this.speakBtn.setAttribute("aria-pressed", String(this.speakEnabled));
    this.speakBtn.title = this.speakEnabled ? "Voice readback ON" : "Voice readback OFF";
  }

  private triggerImmediateRescan(): void {
    this.abortInFlight();
    this.lockedFingerprint = null;
    this.emptyFingerprint = null;
    this.steadySince = null;
    this.sceneChangeFrames = 0;
    this.forceNextScan = true;
    this.reticle.classList.remove("locked");
    if (this.state !== "error" && this.state !== "closed") {
      this.state = "scanning";
      this.setPill("Scanning…", "analyzing");
    }
  }

  private async ensureCatalogLoaded(): Promise<void> {
    if (this.catalogLoaded) return;
    try {
      const res = await fetch("/api/all");
      if (!res.ok) return;
      const entries = (await res.json()) as CatalogEntry[];
      this.pluIndex.clear();
      for (const entry of entries) {
        const list = this.pluIndex.get(entry.plu) ?? [];
        list.push(entry);
        this.pluIndex.set(entry.plu, list);
      }
      this.catalogLoaded = true;
    } catch {
      // Non-fatal: cloud scan still works without local index.
    }
  }

  private async fetchScanStatus(): Promise<ScanStatusResponse> {
    try {
      const res = await fetch("/api/scan/status");
      if (res.ok) {
        return (await res.json()) as ScanStatusResponse;
      }
    } catch {
      // Fallback to enabled so POST error surfaces clearly.
    }
    return { enabled: true, requires_pin: false, model: "" };
  }

  private getStoredPin(): string {
    try {
      return localStorage.getItem(PIN_STORAGE_KEY) || "";
    } catch {
      return "";
    }
  }

  private handleCameraError(title: string, subtitle: string): void {
    this.state = "error";
    this.setPill("Camera unavailable", "error");
    this.showEmptyState(title, subtitle);
  }

  private showEmptyState(title: string, subtitle: string): void {
    this.resultSheet.classList.add("hidden");
    this.emptySheet.classList.remove("hidden");
    this.emptyTitle.textContent = title;
    this.emptySub.textContent = subtitle;
  }

  private setPill(text: string, mode: "idle" | "scanning" | "analyzing" | "locked" | "error"): void {
    this.pill.textContent = text;
    this.pill.dataset.mode = mode;
  }

  private startLoop(): void {
    const tick = (now: number) => {
      if (this.state === "closed" || this.state === "error") return;
      this.rafId = window.requestAnimationFrame(tick);

      if (this.video.readyState < 2 || this.video.videoWidth === 0) return;

      if (now - this.lastBarcodeAt >= BARCODE_INTERVAL_MS && !this.barcodeBusy) {
        this.lastBarcodeAt = now;
        void this.tryBarcodeDetect();
      }

      if (now - this.lastAnalysisAt >= ANALYSIS_INTERVAL_MS) {
        this.lastAnalysisAt = now;
        this.analyzeFrame(now);
      }
    };
    this.rafId = window.requestAnimationFrame(tick);
  }

  private stopLoop(): void {
    if (this.rafId !== null) {
      window.cancelAnimationFrame(this.rafId);
      this.rafId = null;
    }
  }

  private abortInFlight(): void {
    if (this.activeAbort) {
      this.activeAbort.abort();
      this.activeAbort = null;
    }
    this.scanInFlight = false;
  }

  /** Sample the centered crop of the video frame into a 64x64 grayscale Uint8Array. */
  private sampleCenterGray(): Uint8Array {
    const vw = this.video.videoWidth;
    const vh = this.video.videoHeight;
    const cropSide = Math.floor(Math.min(vw, vh) * 0.78);
    const sx = Math.floor((vw - cropSide) / 2);
    const sy = Math.floor((vh - cropSide) / 2);

    this.analysisCtx.drawImage(
      this.video,
      sx,
      sy,
      cropSide,
      cropSide,
      0,
      0,
      ANALYSIS_SIZE,
      ANALYSIS_SIZE
    );
    const rgba = this.analysisCtx.getImageData(0, 0, ANALYSIS_SIZE, ANALYSIS_SIZE).data;
    const gray = new Uint8Array(ANALYSIS_SIZE * ANALYSIS_SIZE);
    for (let i = 0, j = 0; i < gray.length; i++, j += 4) {
      // Fast luma approximation
      gray[i] = (rgba[j] * 77 + rgba[j + 1] * 150 + rgba[j + 2] * 29) >> 8;
    }
    return gray;
  }

  private async tryBarcodeDetect(): Promise<void> {
    if (!this.barcodeScanner.ready || this.pluIndex.size === 0) return;
    this.barcodeBusy = true;
    const started = performance.now();
    try {
      const hit = await this.barcodeScanner.detectCatalogMatch(this.video, this.pluIndex);
      if (!hit || this.state === "closed") return;

      // Ignore repeated reads of the exact same already-locked PLU.
      if (this.state === "locked" && this.lockedMatch?.plu === hit.entry.plu) {
        return;
      }

      const elapsed = Math.max(1, Math.round(performance.now() - started));
      this.abortInFlight();
      const fingerprint = this.sampleCenterGray();
      this.lockMatch(hit.entry, [], "barcode", elapsed, fingerprint);
    } finally {
      this.barcodeBusy = false;
    }
  }

  private analyzeFrame(now: number): void {
    const curr = this.sampleCenterGray();
    const prev = this.prevGray;
    this.prevGray = curr;

    if (!this.visionEnabled || !this.pinWrap.classList.contains("hidden")) {
      return;
    }

    const motion = prev ? meanAbsDiff(curr, prev) : 0;
    const sharpness = computeSharpness(curr, ANALYSIS_SIZE);

    // If locked, watch for a clear scene change so moving to the next item
    // auto-scans with zero button taps.
    if (this.state === "locked" && this.lockedFingerprint) {
      const delta = meanAbsDiff(curr, this.lockedFingerprint);
      if (delta >= SCENE_CHANGE_UNLOCK_DELTA) {
        this.sceneChangeFrames++;
        if (this.sceneChangeFrames >= 2) {
          this.lockedFingerprint = null;
          this.emptyFingerprint = null;
          this.steadySince = null;
          this.sceneChangeFrames = 0;
          this.state = "scanning";
          this.reticle.classList.remove("locked");
          this.setPill("New item detected…", "scanning");
        }
      } else {
        this.sceneChangeFrames = 0;
      }
      return;
    }

    if (this.scanInFlight) return;

    // Avoid repeatedly scanning an unchanged empty background.
    if (this.emptyFingerprint && !this.forceNextScan) {
      const deltaFromEmpty = meanAbsDiff(curr, this.emptyFingerprint);
      if (deltaFromEmpty < EMPTY_RETRY_DELTA) {
        return;
      }
      this.emptyFingerprint = null;
    }

    if (sharpness < MIN_SHARPNESS) {
      this.steadySince = null;
      return;
    }

    if (this.forceNextScan) {
      if (motion <= MOTION_STEADY_MAX * 1.5) {
        this.forceNextScan = false;
        void this.captureAndScan(curr);
      }
      return;
    }

    if (motion <= MOTION_STEADY_MAX) {
      if (this.steadySince === null) {
        this.steadySince = now;
      } else if (
        now - this.steadySince >= STEADY_HOLD_MS &&
        now - this.lastScanSentAt >= MIN_SCAN_INTERVAL_MS
      ) {
        this.steadySince = null;
        void this.captureAndScan(curr);
      }
    } else {
      this.steadySince = null;
      if (this.state === "scanning") {
        this.setPill("Hold steady…", "scanning");
      }
    }
  }

  /** Crop the reticle region to <= 512px JPEG (~20-35 KB) for minimal upload latency. */
  private captureCroppedBlob(): Promise<Blob | null> {
    const vw = this.video.videoWidth;
    const vh = this.video.videoHeight;
    if (!vw || !vh) return Promise.resolve(null);

    const cropSide = Math.floor(Math.min(vw, vh) * 0.78);
    const sx = Math.floor((vw - cropSide) / 2);
    const sy = Math.floor((vh - cropSide) / 2);
    const outSide = Math.min(CAPTURE_MAX_SIDE, cropSide);

    this.captureCanvas.width = outSide;
    this.captureCanvas.height = outSide;
    this.captureCtx.drawImage(this.video, sx, sy, cropSide, cropSide, 0, 0, outSide, outSide);

    return new Promise((resolve) => {
      this.captureCanvas.toBlob((blob) => resolve(blob), "image/jpeg", JPEG_QUALITY);
    });
  }

  private async captureAndScan(fingerprint: Uint8Array): Promise<void> {
    this.scanInFlight = true;
    this.lastScanSentAt = performance.now();
    this.state = "analyzing";
    this.reticle.classList.add("analyzing");
    this.setPill("Identifying…", "analyzing");

    const blob = await this.captureCroppedBlob();
    if (!blob || this.isClosed()) {
      this.scanInFlight = false;
      this.reticle.classList.remove("analyzing");
      return;
    }

    await this.sendFrameBlob(blob, fingerprint);
  }

  private async scanUploadedFile(file: File): Promise<void> {
    this.abortInFlight();
    this.scanInFlight = true;
    this.setPill("Reading photo…", "analyzing");

    try {
      const resized = await this.resizeFileToJpeg(file);
      await this.sendFrameBlob(resized, null);
    } catch {
      this.scanInFlight = false;
      this.setPill("Could not read photo", "error");
    }
  }

  private resizeFileToJpeg(file: File): Promise<Blob> {
    return new Promise((resolve, reject) => {
      const url = URL.createObjectURL(file);
      const img = new Image();
      img.onload = () => {
        URL.revokeObjectURL(url);
        const scale = Math.min(1, CAPTURE_MAX_SIDE / Math.max(img.width, img.height));
        const w = Math.max(16, Math.round(img.width * scale));
        const h = Math.max(16, Math.round(img.height * scale));
        this.captureCanvas.width = w;
        this.captureCanvas.height = h;
        this.captureCtx.drawImage(img, 0, 0, w, h);
        this.captureCanvas.toBlob(
          (blob) => (blob ? resolve(blob) : reject(new Error("Encode failed"))),
          "image/jpeg",
          JPEG_QUALITY
        );
      };
      img.onerror = () => {
        URL.revokeObjectURL(url);
        reject(new Error("Image load failed"));
      };
      img.src = url;
    });
  }

  private async sendFrameBlob(blob: Blob, fingerprint: Uint8Array | null): Promise<void> {
    const controller = new AbortController();
    this.activeAbort = controller;
    const t0 = performance.now();

    const form = new FormData();
    form.append("frame", blob, "frame.jpg");

    const headers: Record<string, string> = {};
    const pin = this.getStoredPin();
    if (pin) headers["X-Scan-Pin"] = pin;

    try {
      const res = await fetch("/api/scan", {
        method: "POST",
        body: form,
        headers,
        signal: controller.signal,
      });

      const data = (await res.json()) as ScanApiResponse;

      if (controller.signal.aborted || this.state === "closed") return;

      if (res.status === 401 && data.requires_pin) {
        this.pinWrap.classList.remove("hidden");
        this.pinInput.focus();
        this.state = "scanning";
        this.setPill("Enter scanner PIN", "error");
        return;
      }

      if (res.status === 503 && data.code === "vision_unconfigured") {
        this.visionEnabled = false;
        this.state = "scanning";
        this.setPill("Barcode mode (no API key)", "scanning");
        this.showEmptyState(
          "Point at a PLU barcode sticker",
          "Set GEMINI_API_KEY on the server to enable visual produce recognition."
        );
        return;
      }

      if (!res.ok) {
        this.state = "scanning";
        this.setPill(data.error || "Scan failed — retrying", "error");
        return;
      }

      const elapsed = Math.round(performance.now() - t0);
      if (data.match) {
        this.lockMatch(
          data.match,
          data.alternatives || [],
          data.source || "visual",
          elapsed,
          fingerprint
        );
      } else {
        this.emptyFingerprint = fingerprint;
        this.state = "scanning";
        this.setPill("Point at produce…", "scanning");
        if (!this.lockedMatch) {
          this.showEmptyState(
            "No produce detected yet",
            "Center the item or PLU sticker inside the frame."
          );
        }
      }
    } catch (err) {
      if ((err as Error)?.name === "AbortError") return;
      if (this.state !== "closed") {
        this.state = "scanning";
        this.setPill("Network hiccup — hold steady", "error");
      }
    } finally {
      if (this.activeAbort === controller) {
        this.activeAbort = null;
      }
      this.scanInFlight = false;
      this.reticle.classList.remove("analyzing");
    }
  }

  private lockMatch(
    entry: CatalogEntry,
    alternatives: CatalogEntry[],
    source: string,
    elapsedMs: number,
    fingerprint: Uint8Array | null
  ): void {
    this.lockedMatch = entry;
    this.lockedAlternatives = alternatives;
    this.lockedFingerprint = fingerprint;
    this.emptyFingerprint = null;
    this.sceneChangeFrames = 0;
    this.state = "locked";

    this.reticle.classList.remove("analyzing");
    this.reticle.classList.add("locked");

    const sourceLabel =
      source === "barcode"
        ? "Barcode · instant"
        : source === "sticker"
          ? `PLU sticker · ${elapsedMs}ms`
          : source === "label"
            ? `Label · ${elapsedMs}ms`
            : `Visual · ${elapsedMs}ms`;

    this.setPill(`Locked · ${entry.plu}`, "locked");
    this.renderLockedCard(entry, alternatives, sourceLabel);

    if ("vibrate" in navigator) {
      try {
        navigator.vibrate(35);
      } catch {
        // Ignore on unsupported browsers.
      }
    }

    if (this.speakEnabled) {
      this.callbacks.onSpeakMatch?.(entry);
    }
  }

  private renderLockedCard(
    entry: CatalogEntry,
    alternatives: CatalogEntry[],
    metaLabel: string
  ): void {
    this.emptySheet.classList.add("hidden");
    this.resultSheet.classList.remove("hidden");

    this.resultName.textContent = entry.name;
    this.resultPlu.textContent = entry.plu;
    this.resultUnit.textContent = entry.unit === "KG" ? "BY KG" : "BY EACH";
    this.resultMeta.textContent = metaLabel;

    // Instant (<1ms) client-side SVG Code 128 barcode!
    this.barcodeSlot.innerHTML = renderCode128Svg(entry.plu, {
      barHeight: 88,
      moduleWidth: 3,
      quietModules: 10,
      showText: true,
    });

    this.altsList.innerHTML = "";
    if (alternatives.length > 0) {
      this.altsWrap.classList.remove("hidden");
      for (const alt of alternatives) {
        const chip = document.createElement("button");
        chip.type = "button";
        chip.className = "scanner-alt-chip";
        chip.textContent = `${alt.name} · ${alt.plu}`;
        chip.addEventListener("click", () => this.swapVariety(alt));
        this.altsList.appendChild(chip);
      }
    } else {
      this.altsWrap.classList.add("hidden");
    }
  }

  /** Instantly switch to an alternative variety in <1ms with zero network calls. */
  private swapVariety(chosen: CatalogEntry): void {
    const prev = this.lockedMatch;
    const nextAlts: CatalogEntry[] = [];
    if (prev && (prev.plu !== chosen.plu || prev.name !== chosen.name)) {
      nextAlts.push(prev);
    }
    for (const alt of this.lockedAlternatives) {
      if (alt.plu !== chosen.plu || alt.name !== chosen.name) {
        nextAlts.push(alt);
      }
    }

    this.lockedMatch = chosen;
    this.lockedAlternatives = nextAlts;
    this.setPill(`Locked · ${chosen.plu}`, "locked");
    this.renderLockedCard(chosen, nextAlts, "Switched variety");

    if (this.speakEnabled) {
      this.callbacks.onSpeakMatch?.(chosen);
    }
  }
}
