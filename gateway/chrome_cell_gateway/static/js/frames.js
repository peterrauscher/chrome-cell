// Paints screencast frames (base64 JPEG) onto one canvas. Exactly one decode runs at a time and
// only the newest waiting frame is kept, so a slow client skips frames instead of queueing them,
// and every decoded bitmap is closed right after drawing: memory stays flat however long it runs.

export class FrameRenderer {
  /**
   * @param canvas target canvas; its pixel size follows the decoded frame
   * @param fit "native" keeps full resolution; "width" decodes at the canvas's displayed width,
   *            which keeps thumbnails cheap
   * @param onFrame called as onFrame(metadata) after each painted frame
   */
  constructor(canvas, { fit = "native", onFrame = () => {} } = {}) {
    this.canvas = canvas;
    this.context = canvas.getContext("2d");
    this.fit = fit;
    this.onFrame = onFrame;
    this.pending = null;
    this.busy = false;
    this.closed = false;
    this.metadata = null;
    this.onVisibility = () => this.drain();
    document.addEventListener("visibilitychange", this.onVisibility);
  }

  /** Viewport size of the remote page in CSS pixels, the coordinate space of CDP input. */
  get device() {
    const m = this.metadata;
    return m && m.deviceWidth > 0 && m.deviceHeight > 0
      ? { width: m.deviceWidth, height: m.deviceHeight }
      : null;
  }

  push(data, metadata) {
    this.pending = { data, metadata };
    this.drain();
  }

  close() {
    this.closed = true;
    this.pending = null;
    document.removeEventListener("visibilitychange", this.onVisibility);
  }

  async drain() {
    // A hidden tab keeps only the newest frame and paints it once it is visible again.
    if (this.busy || this.closed || document.hidden) return;
    this.busy = true;
    while (this.pending && !this.closed && !document.hidden) {
      const { data, metadata } = this.pending;
      this.pending = null;
      let bitmap;
      try {
        bitmap = await decode(data, this.targetWidth());
      } catch {
        continue; // a corrupt frame is skipped; the next one replaces it
      }
      if (!this.closed) this.paint(bitmap, metadata);
      bitmap.close();
    }
    this.busy = false;
  }

  targetWidth() {
    if (this.fit !== "width") return 0;
    return Math.round(this.canvas.clientWidth * devicePixelRatio);
  }

  paint(bitmap, metadata) {
    const { canvas } = this;
    // Resizing a canvas reallocates it, so only do it when the frame size changes.
    if (canvas.width !== bitmap.width || canvas.height !== bitmap.height) {
      canvas.width = bitmap.width;
      canvas.height = bitmap.height;
    }
    this.context.drawImage(bitmap, 0, 0);
    this.metadata = metadata ?? this.metadata;
    this.onFrame(this.metadata);
  }
}

function decode(base64, width) {
  const binary = atob(base64);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  const blob = new Blob([bytes], { type: "image/jpeg" });
  return width > 0
    ? createImageBitmap(blob, { resizeWidth: width, resizeQuality: "medium" })
    : createImageBitmap(blob);
}
