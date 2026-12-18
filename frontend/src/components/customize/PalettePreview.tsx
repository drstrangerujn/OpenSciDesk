import { LANG } from "../../i18n";
import { PALETTES, type PaletteId } from "../../features/theme/palette";
import "../../styles/palettes.css";

/**
 * Color-palette picker for Settings -> General, next to the light/dark
 * picker. Native radio group (visually hidden inputs) for keyboard support.
 * Copy is feature-local: `i18n/en.ts` / `zh.ts` are byte-checked extracts.
 */
export const PALETTE_COPY = {
  en: { name: "Color theme", desc: "Accent and surface colors. Works with both light and dark mode." },
  zh: { name: "配色主题", desc: "界面底色与强调色，浅色、深色模式都适用。" },
} as const;

export function paletteCopy() {
  return LANG === "zh" ? PALETTE_COPY.zh : PALETTE_COPY.en;
}

export function PalettePreview({
  value,
  onPick,
}: {
  value: PaletteId;
  onPick: (id: PaletteId) => void;
}) {
  const zh = LANG === "zh";
  return (
    <div class="palette-choices" role="radiogroup" aria-label={paletteCopy().name}>
      {PALETTES.map((p) => {
        const label = zh ? p.zh : p.en;
        const [canvas, side, accent] = p.swatch;
        return (
          <label
            key={p.id}
            class={"palette-choice" + (value === p.id ? " active" : "")}
            data-palette-choice={p.id}
          >
            <input
              type="radio"
              name="osd-palette-choice"
              value={p.id}
              checked={value === p.id}
              aria-label={label}
              onChange={() => onPick(p.id)}
            />
            <span class="palette-swatch" aria-hidden="true">
              <span class="palette-swatch-side" style={{ background: side }}>
                <i class="palette-swatch-bar" />
                <i class="palette-swatch-bar is-short" />
              </span>
              <span class="palette-swatch-main" style={{ background: canvas }}>
                <span class="palette-swatch-chrome">
                  <i /><i /><i />
                </span>
                <span class="palette-swatch-card">
                  <i class="palette-swatch-line" />
                  <i class="palette-swatch-dot" style={{ background: accent }} />
                </span>
              </span>
              {value === p.id ? <span class="palette-swatch-check">✓</span> : null}
            </span>
            <span class="palette-choice-name">{label}</span>
          </label>
        );
      })}
    </div>
  );
}
