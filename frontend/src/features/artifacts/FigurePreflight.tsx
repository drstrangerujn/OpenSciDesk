import { useEffect, useState } from "preact/hooks";
import { previewEndpoint, useInspectorRead } from "./renderers";
import type { ArtifactPreviewProps } from "./types";

type Crop = { x?: number; y?: number; left?: number; top?: number; right?: number; bottom?: number; width?: number; height?: number };
type Preflight = {
  width?: number; height?: number; width_px?: number; height_px?: number;
  pixel_width?: number; pixel_height?: number;
  units?: string; resolution_scope?: string;
  crop_bbox?: number[]; margin_ratios?: Record<string, number>;
  fonts?: { status?: string; unembedded?: string[] };
  crop?: Crop | number[]; crop_box?: Crop | number[]; whitespace_ratio?: number;
  embedded_dpi?: number | number[];
};

const MATRICES = {
  Normal: "",
  Deuteranopia: "0.367 0.861 -0.228 0 0 0.280 0.673 0.047 0 0 -0.012 0.043 0.969 0 0 0 0 0 1 0",
  Protanopia: "0.152 1.053 -0.205 0 0 0.115 0.786 0.099 0 0 -0.004 -0.048 1.052 0 0 0 0 0 1 0",
  Grayscale: "0.213 0.715 0.072 0 0 0.213 0.715 0.072 0 0 0.213 0.715 0.072 0 0 0 0 0 1 0",
};
let filterIds = 0;

export function printDpi(width: number, millimeters: number): number {
  return width * 25.4 / millimeters;
}

export function FigurePreflight({ artifact, signal, image }: ArtifactPreviewProps & { image?: HTMLImageElement }) {
  const { data, error } = useInspectorRead<Preflight>(previewEndpoint("figure-preflight", artifact), signal);
  const [filter, setFilter] = useState<keyof typeof MATRICES>("Normal");
  const [showCrop, setShowCrop] = useState(false);
  const [filterId] = useState(() => "figure-color-" + ++filterIds);
  useEffect(() => {
    if (!image) return;
    const previous = image.style.filter;
    image.style.filter = MATRICES[filter] ? `url(#${filterId})` : "";
    return () => { image.style.filter = previous; };
  }, [image, filter, filterId]);

  const width = data?.width_px ?? data?.pixel_width ?? data?.width;
  const height = data?.height_px ?? data?.pixel_height ?? data?.height;
  const bounds = data?.crop_bbox;
  const box = bounds && bounds.length === 4
    ? { x: bounds[0], y: bounds[1], width: bounds[2], height: bounds[3] }
    : data?.crop_box ?? data?.crop;
  const valid = Number(width) > 0 && Number(height) > 0;
  const raster = valid && (!data?.units || data.units === "px");
  const left = Array.isArray(box) ? box[0] : box?.left ?? box?.x;
  const top = Array.isArray(box) ? box[1] : box?.top ?? box?.y;
  const right = Array.isArray(box) ? box[2] : box?.right ?? Number(left) + Number(box?.width);
  const bottom = Array.isArray(box) ? box[3] : box?.bottom ?? Number(top) + Number(box?.height);
  const cropped = valid && Number(left) >= 0 && Number(top) >= 0 && Number(right) <= Number(width) &&
    Number(bottom) <= Number(height) && Number(right) > Number(left) && Number(bottom) > Number(top);
  const cropRatio = cropped ? 1 - (Number(right) - Number(left)) * (Number(bottom) - Number(top)) / (Number(width) * Number(height))
    : data?.whitespace_ratio;
  useEffect(() => {
    if (!image || !cropped || !showCrop) return;
    const outline = document.createElement("div");
    const parent = image.parentElement;
    if (!parent) return;
    let observer: ResizeObserver | undefined;
    const move = () => {
      const rect = image.getBoundingClientRect();
      const host = parent.getBoundingClientRect();
      Object.assign(outline.style, {
        position: "absolute", pointerEvents: "none", zIndex: "3", border: "2px dashed #009e73", boxSizing: "border-box",
        left: (rect.left - host.left + rect.width * Number(left) / Number(width)) + "px",
        top: (rect.top - host.top + rect.height * Number(top) / Number(height)) + "px",
        width: rect.width * (Number(right) - Number(left)) / Number(width) + "px",
        height: rect.height * (Number(bottom) - Number(top)) / Number(height) + "px",
      });
    };
    const position = parent.style.position;
    if (getComputedStyle(parent).position === "static") parent.style.position = "relative";
    parent.appendChild(outline);
    move();
    if (typeof ResizeObserver !== "undefined") {
      observer = new ResizeObserver(move);
      observer.observe(image);
    }
    return () => {
      observer?.disconnect();
      outline.remove();
      parent.style.position = position;
    };
  }, [image, showCrop, cropped, width, height, left, top, right, bottom]);

  return <section>
    <svg width={0} height={0} aria-hidden="true"><defs><filter id={filterId} colorInterpolationFilters="linearRGB">
      <feColorMatrix type="matrix" values={MATRICES[filter] || undefined} />
    </filter></defs></svg>
    <label>色觉模拟 <select value={filter} onChange={(event) => setFilter(event.currentTarget.value as keyof typeof MATRICES)}>
      {Object.keys(MATRICES).map((mode) => <option key={mode}>{mode}</option>)}
    </select></label>
    {error ? <p role="alert">{error}</p> : !data ? <p role="status">正在读取印刷预检…</p> : <>
      {raster ? <>
        <p>{width} × {height} px{data.embedded_dpi ? ` · 嵌入 DPI ${data.embedded_dpi}` : ""}</p>
        <ul>{[85, 175].map((mm) => {
          const dpi = printDpi(Number(width), mm);
          return <li key={mm}>{mm === 85 ? "单栏" : "双栏"} {mm} mm · {Math.round(dpi)} DPI
            {dpi < 300 && <strong> · 低于 300 DPI</strong>}</li>;
        })}</ul>
      </> : <p>{valid ? `${width} × ${height} ${data.units || ""} · ` : ""}{data.resolution_scope || "没有可用的栅格像素尺寸。"}</p>}
      {!!data.fonts?.unembedded?.length && <p>未嵌入字体 · {data.fonts.unembedded.join("、")}</p>}
      {data.margin_ratios && <p>留白比例 · {(["left", "right", "top", "bottom"] as const).map((key, i) => {
        const value = data.margin_ratios?.[key];
        return value == null ? "" : `${["左", "右", "上", "下"][i]} ${(100 * value).toFixed(1)}%`;
      }).filter(Boolean).join(" · ")}</p>}
      {cropRatio != null && <p>外缘留白 · {(cropRatio * 100).toFixed(1)}% 面积</p>}
      {cropped && <label><input type="checkbox" checked={showCrop} onChange={(e) => setShowCrop(e.currentTarget.checked)} /> 显示裁切边界</label>}
    </>}
  </section>;
}
