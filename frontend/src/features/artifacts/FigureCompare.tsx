import { useEffect, useRef, useState } from "preact/hooks";
import { apiErrorText, artifactMediaType, readArtifactBytes } from "./api";
import { artUrl } from "./cache";
import { ChartPreview } from "./ChartPreview";
import { GridRevealImage } from "./image-reveal";
import { useInspectorRead } from "./renderers";
import type { ArtifactPreviewProps, ArtifactVersionRow } from "./types";

type Mode = "side" | "wipe" | "diff";

function readFigure(url: string, type: string, signal: AbortSignal): Promise<string> {
  return readArtifactBytes(url, { signal }).then((bytes) => URL.createObjectURL(new Blob([bytes], { type })));
}

function figureType(row: ArtifactVersionRow, props: ArtifactPreviewProps): string {
  return artifactMediaType(row.filename || props.artifact.filename, row.content_type || props.artifact.content_type, row.content_type || props.artifact.content_type || "");
}

function figureImage(src: string): Promise<HTMLImageElement> {
  return new Promise((resolve, reject) => {
    const image = new Image();
    image.onload = () => resolve(image);
    image.onerror = () => reject(new Error("图像解码失败"));
    image.src = src;
  });
}

function paintDifference(canvas: HTMLCanvasElement, left: HTMLImageElement, right: HTMLImageElement): void {
  const w = Math.max(left.naturalWidth || 1, right.naturalWidth || 1);
  const h = Math.max(left.naturalHeight || 1, right.naturalHeight || 1);
  const scale = Math.min(1, 1600 / Math.max(w, h));
  canvas.width = Math.max(1, Math.round(w * scale));
  canvas.height = Math.max(1, Math.round(h * scale));
  const ctx = canvas.getContext("2d", { willReadFrequently: true });
  if (!ctx) throw new Error("Canvas 不可用");
  function pixels(img: HTMLImageElement) {
    ctx!.fillStyle = "#fff";
    ctx!.fillRect(0, 0, canvas.width, canvas.height);
    // Fit each version into the shared canvas box (contain, centered) so
    // differing pixel dimensions are compared in the same coordinate space.
    const sw = img.naturalWidth || w;
    const sh = img.naturalHeight || h;
    const fit = Math.min(canvas.width / sw, canvas.height / sh);
    const dw = sw * fit;
    const dh = sh * fit;
    ctx!.drawImage(img, (canvas.width - dw) / 2, (canvas.height - dh) / 2, dw, dh);
    return ctx!.getImageData(0, 0, canvas.width, canvas.height);
  }
  const older = pixels(left).data;
  const output = pixels(right);
  for (let p = 0; p < output.data.length; p += 4) {
    const current = output.data;
    const delta = Math.abs(0.2126 * (current[p]! - older[p]!) +
      0.7152 * (current[p + 1]! - older[p + 1]!) + 0.0722 * (current[p + 2]! - older[p + 2]!));
    if (delta >= 8) {
      current[p] = 255;
      current[p + 1] = Math.max(20, 170 - delta);
      current[p + 2] = 0;
    } else {
      const neutral = 165 + (current[p]! + current[p + 1]! + current[p + 2]!) / 9;
      current[p] = current[p + 1] = current[p + 2] = neutral;
    }
  }
  ctx.putImageData(output, 0, 0);
}

function ImagePair({ left, right, props }: { left: ArtifactVersionRow; right: ArtifactVersionRow; props: ArtifactPreviewProps }) {
  const [mode, setMode] = useState<Mode>("side");
  const [wipe, setWipe] = useState(50);
  const [zoom, setZoom] = useState(100);
  const [images, setImages] = useState<[string, string]>();
  const [error, setError] = useState("");
  const [diffError, setDiffError] = useState("");
  const diff = useRef<HTMLCanvasElement>(null);
  const panels = useRef<Array<HTMLDivElement | null>>([]);
  useEffect(() => {
    const controller = new AbortController();
    const created: string[] = [];
    const cancel = () => {
      controller.abort();
      created.forEach((href) => URL.revokeObjectURL(href));
    };
    props.signal?.addEventListener("abort", cancel, { once: true });
    setImages(undefined);
    setError("");
    const reads = [left, right].map(async (row) => {
      const url = artUrl({ ...props.artifact, ...row, _exactVersion: true });
      const href = await readFigure(url, figureType(row, props), controller.signal);
      if (controller.signal.aborted) URL.revokeObjectURL(href);
      else created.push(href);
      return href;
    });
    void Promise.all(reads).then(([a, b]) => {
      if (!controller.signal.aborted && a && b) setImages([a, b]);
    }).catch((err: unknown) => {
      if (!controller.signal.aborted) setError(apiErrorText(err));
    });
    return () => {
      props.signal?.removeEventListener("abort", cancel);
      cancel();
    };
  }, [left, right, props.signal]);
  useEffect(() => {
    if (mode !== "diff" || !images) return;
    let active = true;
    setDiffError("");
    void Promise.all(images.map(figureImage)).then(([a, b]) => {
      if (active && diff.current && a && b) paintDifference(diff.current, a, b);
    }).catch((err: unknown) => { if (active) setDiffError(apiErrorText(err)); });
    return () => { active = false; };
  }, [images, mode]);
  const choices: [Mode, string][] = [["side", "同步并排"], ["wipe", "拖动分隔线"], ["diff", "差异高亮"]];
  return <section>
    <div class="renderer-controls">{choices.map(([id, label]) =>
      <button key={id} class="outline-btn small" aria-pressed={mode === id} onClick={() => setMode(id)}>{label}</button>)}</div>
    {error ? <p role="alert">{error}</p> : !images ? <p role="status">正在读取两个版本…</p> : <>
      {mode !== "diff" && <label>缩放 {zoom}% <input type="range" min={100} max={400} value={zoom}
        onInput={(e) => setZoom(Number(e.currentTarget.value))} /></label>}
      {mode === "side" && <div style={{ display: "grid", gridTemplateColumns: "repeat(2,minmax(0,1fr))", gap: 8 }}>
        {images.map((href, index) => <div key={href} ref={(node) => { panels.current[index] = node; }}
          tabIndex={0} style={{ overflow: "auto", maxHeight: "60vh" }} onScroll={(e) => {
            const peer = panels.current[1 - index];
            if (!peer) return;
            const source = e.currentTarget;
            // Snap scroll offsets to the common range so unequal images do not echo scroll events.
            const x = Math.min(source.scrollLeft, peer.scrollWidth - peer.clientWidth);
            const y = Math.min(source.scrollTop, peer.scrollHeight - peer.clientHeight);
            if (peer.scrollLeft !== x) peer.scrollLeft = x;
            if (peer.scrollTop !== y) peer.scrollTop = y;
          }}>
          <GridRevealImage
            src={href}
            alt={index ? "右侧版本" : "左侧版本"}
            aspectRatio="4 / 3"
            imgStyle={{ width: zoom + "%", maxWidth: "none" }}
            onError={() => setError("图像解码失败")}
          />
        </div>)}
      </div>}
      {mode === "wipe" && <>
        <label>分隔线 {wipe}% <input type="range" min={0} max={100} value={wipe} onInput={(e) => setWipe(Number(e.currentTarget.value))} /></label>
        <div style={{ overflow: "auto", maxHeight: "60vh" }}>
          <div
            class="osd-split-stage"
            role="slider"
            tabIndex={0}
            aria-label="版本对比分隔线"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={wipe}
            style={{ position: "relative", width: zoom + "%", aspectRatio: "4 / 3" }}
            onPointerDown={(e) => {
              e.currentTarget.setPointerCapture(e.pointerId);
              const rect = e.currentTarget.getBoundingClientRect();
              setWipe(Math.max(0, Math.min(100, Math.round(100 * (e.clientX - rect.left) / rect.width))));
            }}
            onPointerMove={(e) => {
              if (!e.currentTarget.hasPointerCapture(e.pointerId)) return;
              const rect = e.currentTarget.getBoundingClientRect();
              setWipe(Math.max(0, Math.min(100, Math.round(100 * (e.clientX - rect.left) / rect.width))));
            }}
            onKeyDown={(e) => {
              const step = e.shiftKey ? 1 : 4;
              if (e.key === "ArrowLeft") { e.preventDefault(); setWipe((v) => Math.max(0, v - step)); }
              else if (e.key === "ArrowRight") { e.preventDefault(); setWipe((v) => Math.min(100, v + step)); }
              else if (e.key === "Home") { e.preventDefault(); setWipe(0); }
              else if (e.key === "End") { e.preventDefault(); setWipe(100); }
            }}
          >
            {images.map((href, index) => <img key={href} src={href} alt={index ? "右侧版本" : "左侧版本"} draggable={false}
              style={{ position: "absolute", inset: 0, width: "100%", height: "100%", objectFit: "contain",
                clipPath: index ? `inset(0 0 0 ${wipe}%)` : `inset(0 ${100 - wipe}% 0 0)` }} />)}
            <span class="osd-split-badge is-left" aria-hidden="true">v{left.ordinal ?? left.version_id}</span>
            <span class="osd-split-badge is-right" aria-hidden="true">v{right.ordinal ?? right.version_id}</span>
            <span class="osd-split-line" aria-hidden="true" style={{ left: wipe + "%" }}>
              <span class="osd-split-handle">⇄</span>
            </span>
          </div>
        </div>
      </>}
      {mode === "diff" && <>
        <p class="renderer-note">将两版图像缩放对齐到同一画布后比较像素。标出亮度差 ≥ 8/255 的区域。</p>
        {diffError && <p role="alert">{diffError}</p>}
        <canvas ref={diff} aria-label="像素亮度差异" style={{ maxWidth: "100%", height: "auto" }} />
      </>}
    </>}
  </section>;
}

export function FigureCompare(props: ArtifactPreviewProps) {
  const id = encodeURIComponent(props.artifact.id);
  const versions = useInspectorRead<{ versions?: ArtifactVersionRow[] }>(`/artifacts/${id}/versions`, props.signal);
  const ordered = (versions.data?.versions || []).filter((row) => typeof row.version_id === "string")
    .slice().sort((a, b) => Number(a.ordinal ?? 0) - Number(b.ordinal ?? 0));
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const current = ordered.find((row) => row.version_id === (to || props.artifact.version_id)) || ordered.at(-1);
  const index = current ? ordered.indexOf(current) : -1;
  const older = ordered.find((row) => row.version_id === from) || (index > 0 ? ordered[index - 1] : ordered[1]);
  const options = ordered.map((row) => <option key={row.version_id} value={row.version_id}>v{row.ordinal ?? row.version_id}</option>);
  const target = (row: ArtifactVersionRow) => ({ ...props.artifact, ...row, filename: row.filename || props.artifact.filename, _exactVersion: true });
  if (versions.error) return <p role="alert">{versions.error}</p>;
  if (!versions.data) return <p role="status">正在读取版本…</p>;
  if (!older || !current) return <p role="status">需要至少两个版本。</p>;
  const pair = older.version_id !== current.version_id;
  const imagePair = [older, current].every((row) => figureType(row, props).startsWith("image/"));
  const chartPair = [older, current].every((row) => /\.(plotly|vl|vg|vega)\.json$/i.test(row.filename || props.artifact.filename || ""));
  return <section class="renderer-content">
    <div class="renderer-controls">
      <label>左侧版本 <select value={older.version_id} onChange={(e) => setFrom(e.currentTarget.value)}>{options}</select></label>
      <label>右侧版本 <select value={current.version_id} onChange={(e) => setTo(e.currentTarget.value)}>{options}</select></label>
    </div>
    {!pair ? <p>请选择两个不同版本。</p> : imagePair
      ? <ImagePair key={older.version_id + ":" + current.version_id} left={older} right={current} props={props} />
      : chartPair ? <div style={{ display: "grid", gridTemplateColumns: "repeat(2,minmax(0,1fr))", gap: 8 }}>
        {[older, current].map((row, i) => <ChartPreview key={i + row.version_id} artifact={target(row)} signal={props.signal} url={artUrl(target(row))} />)}
      </div> : <TextComparison artifactId={props.artifact.id} older={target(older)} current={target(current)} signal={props.signal} />}
  </section>;
}

/** URLs for the text-version comparison: raw id for artUrl, encoded once for raw paths. */
export function textComparisonLinks(
  artifactId: string,
  older: ArtifactVersionRow,
  current: ArtifactVersionRow,
): { downloads: string[]; diffPath: string } {
  const encoded = encodeURIComponent(artifactId);
  return {
    downloads: [older, current].map((row) =>
      artUrl({ id: artifactId, ...row, _exactVersion: true })),
    diffPath: `/artifacts/${encoded}/diff?${new URLSearchParams({ from: older.version_id, to: current.version_id })}`,
  };
}

function TextComparison({ artifactId, older, current, signal }: {
  artifactId: string; older: ArtifactVersionRow; current: ArtifactVersionRow; signal?: AbortSignal;
}) {
  const links = textComparisonLinks(artifactId, older, current);
  return <div>
    <div class="renderer-controls">{[older, current].map((row, index) => <a class="outline-btn small" key={row.version_id}
      href={links.downloads[index]} download={row.filename || "artifact"}>
      下载 v{row.ordinal ?? row.version_id}</a>)}</div>
    <TextDiff path={links.diffPath} signal={signal} />
  </div>;
}

function TextDiff({ path, signal }: { path: string; signal?: AbortSignal }) {
  const read = useInspectorRead<{ diff?: string }>(path, signal);
  return read.error ? <p role="status">文本差异不可用 · {read.error}</p>
    : read.data ? <pre class="renderer-source">{read.data.diff?.slice(0, 200000) || "没有文本差异。"}</pre>
      : <p role="status">正在读取文本差异…</p>;
}
