import { t } from "../../i18n";
import type { ThemeMode } from "../../features/theme/theme";

/**
 * Accessible miniature theme previews for Settings -> General. Each option is
 * a labelled miniature of the workbench in that mode (with Chinese UI copy,
 * the language half of our users actually run); the system option shows the
 * light and dark minis side by side. Bound to the real persisted preference:
 * picking calls `setTheme`, which writes the shared `os-theme` storage key.
 *
 * A native radio group (visually hidden inputs inside the preview labels)
 * gives arrow-key navigation, Space to select and touch tapping without a
 * hand-rolled roving tabindex.
 */

const MODES: ThemeMode[] = ["light", "dark", "system"];

function MiniWindow({ tone }: { tone: "light" | "dark" }) {
  return (
    <span class={"theme-mini theme-mini-" + tone} aria-hidden="true">
      <span class="theme-mini-head">
        <i class="theme-mini-dot" />
        <span class="theme-mini-title">研究工作台</span>
      </span>
      <span class="theme-mini-msg">分析这组数据</span>
      <span class="theme-mini-actions">
        <span class="theme-mini-btn">发送</span>
      </span>
    </span>
  );
}

function MiniHalf({ tone }: { tone: "light" | "dark" }) {
  return (
    <span class={"theme-mini-half theme-mini-" + tone} aria-hidden="true">
      <span class="theme-mini-head">
        <i class="theme-mini-dot" />
      </span>
      <span class="theme-mini-msg" />
      <span class="theme-mini-actions">
        <span class="theme-mini-btn" />
      </span>
    </span>
  );
}

export function ThemePreview({
  value,
  onPick,
}: {
  value: ThemeMode;
  onPick: (mode: ThemeMode) => void;
}) {
  return (
    <div class="theme-choices" role="radiogroup" aria-label={t("cust.general.themeName")}>
      {MODES.map((mode) => (
        <label
          key={mode}
          class={"theme-choice" + (value === mode ? " active" : "")}
        >
          <input
            type="radio"
            name="osd-theme-choice"
            value={mode}
            checked={value === mode}
            aria-label={t("theme." + mode)}
            onChange={() => onPick(mode)}
          />
          {mode === "system" ? (
            <span class="theme-mini theme-mini-split" aria-hidden="true">
              <MiniHalf tone="light" />
              <MiniHalf tone="dark" />
            </span>
          ) : (
            <MiniWindow tone={mode} />
          )}
          <span class="theme-choice-name">{t("theme." + mode)}</span>
        </label>
      ))}
    </div>
  );
}
