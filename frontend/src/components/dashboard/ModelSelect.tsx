import { signal } from "@preact/signals";
import { t } from "../../i18n";
import { syncSlidingGroup } from "../../features/motion/sliding";
import {
  EFFORT_LEVELS,
  chooseComposerModel,
  composerEffortCapability,
  composerEffortValue,
  composerSelection,
  composerSpeedCapability,
  composerSpeedValue,
  formatEffortLabel,
  modelT,
  setComposerEffort,
  setComposerSpeed,
  type ComposerModel,
} from "../../features/customize/models";
import { openCustomize } from "../../features/customize";
import { defaultModel, models } from "../../stores/customize";

/**
 * Composer model control: one compact trigger that opens a searchable,
 * keyboard- and touch-usable list. It replaces the old `<select>` rather than
 * sitting beside it, because two controls writing the same session pin would
 * disagree about what the conversation runs.
 *
 * It shows the model the open session is pinned to, not the server default: a
 * session runs on its own pin. A pin no entry can stand for (a deleted profile,
 * an earlier revision of a listed one) is a disabled row saying so. Choosing
 * an entry re-pins that session and makes the choice the default for new ones
 * through the existing `chooseComposerModel` semantics.
 *
 * The picker owns the *author* scope only. The independent reviewer is a
 * different binding with its own settings surface, linked below and never
 * written here.
 */

const pickerOpen = signal(false);
const pickerQuery = signal("");
const pickerActive = signal(0);
const optionsOpen = signal(false);
let focusedSearchEl: HTMLInputElement | null = null;
let outsidePointerHandler: ((event: PointerEvent) => void) | null = null;
let outsideOptionsHandler: ((event: PointerEvent) => void) | null = null;

function unbindOutsideDismiss(): void {
  if (outsidePointerHandler && typeof document !== "undefined") {
    document.removeEventListener("pointerdown", outsidePointerHandler, true);
  }
  outsidePointerHandler = null;
}

function bindOutsideDismiss(): void {
  unbindOutsideDismiss();
  if (typeof document === "undefined" || typeof document.addEventListener !== "function") return;
  outsidePointerHandler = (event: PointerEvent) => {
    const target = event.target as HTMLElement | null;
    if (target?.closest?.(".model-picker")) return;
    closePicker();
  };
  document.addEventListener("pointerdown", outsidePointerHandler, true);
}

function unbindOptionsOutsideDismiss(): void {
  if (outsideOptionsHandler && typeof document !== "undefined") {
    document.removeEventListener("pointerdown", outsideOptionsHandler, true);
  }
  outsideOptionsHandler = null;
}

function closeOptions(): void {
  optionsOpen.value = false;
  unbindOptionsOutsideDismiss();
}

function bindOptionsOutsideDismiss(): void {
  unbindOptionsOutsideDismiss();
  if (typeof document === "undefined" || typeof document.addEventListener !== "function") return;
  outsideOptionsHandler = (event: PointerEvent) => {
    const target = event.target as HTMLElement | null;
    if (target?.closest?.(".model-options")) return;
    closeOptions();
  };
  document.addEventListener("pointerdown", outsideOptionsHandler, true);
}

function focusPickerSearchOnce(el: HTMLInputElement | null): void {
  if (!el) {
    focusedSearchEl = null;
    return;
  }
  if (focusedSearchEl === el) return;
  focusedSearchEl = el;
  queueMicrotask(() => {
    if (el.isConnected && document.activeElement !== el) {
      el.focus({ preventScroll: true });
    }
  });
}

/** Tests: close the popover and forget its search text. */
export function resetModelPickerState(): void {
  pickerOpen.value = false;
  pickerQuery.value = "";
  pickerActive.value = 0;
  focusedSearchEl = null;
  unbindOutsideDismiss();
  closeOptions();
}

/** Tests: close the unified model-options popover. */
export function resetModelOptionsState(): void {
  closeOptions();
}

function hostOf(url: string): string {
  try {
    return new URL(url).host;
  } catch {
    return url;
  }
}

function matches(entry: ComposerModel, query: string): boolean {
  if (!query) return true;
  const haystack = [
    entry.name,
    entry.model,
    entry.provider,
    entry.baseUrl,
    entry.description,
  ]
    .join(" ")
    .toLowerCase();
  return query
    .toLowerCase()
    .split(/\s+/)
    .filter(Boolean)
    .every((part) => haystack.includes(part));
}

function closePicker(): void {
  pickerOpen.value = false;
  pickerQuery.value = "";
  pickerActive.value = 0;
  focusedSearchEl = null;
  unbindOutsideDismiss();
}

function choose(id: string): void {
  closePicker();
  void chooseComposerModel(id);
}

function reviewerSettings(): void {
  void openCustomize("models").catch(() => undefined);
}

/** Visible badge: only "default" -- the check mark already marks the current row. */
function revisionBadge(_entry: ComposerModel, current: boolean, isDefault: boolean): string {
  return isDefault && !current ? modelT("model.picker.default") : "";
}

/** Provider plan, endpoint host and revision stay available on hover, not in the row. */
function technicalTitle(entry: ComposerModel, current: boolean): string {
  return [
    entry.model,
    entry.provider,
    entry.baseUrl ? hostOf(entry.baseUrl) : "",
    entry.revision ? `r${entry.revision}` : "",
    current ? modelT("model.picker.current") : "",
  ]
    .filter(Boolean)
    .join(" · ");
}

export function ModelSelect() {
  const list = models.value as ComposerModel[];
  const { value, placeholder } = composerSelection();
  const current = list.find((entry) => entry.id === value) || null;
  const defaultId = typeof defaultModel.value === "string" ? defaultModel.value : "";
  const isDefault = (item: ComposerModel) => item.id === defaultId;
  const query = pickerQuery.value.trim();
  const shown = list.filter((entry) => matches(entry, query));
  const open = pickerOpen.value && list.length > 0;
  // Row 0 is the disabled placeholder when the pin names no listed entry;
  // it is not selectable, so keyboard selection starts after it.
  const rows: Array<{ kind: "placeholder" } | { kind: "entry"; entry: ComposerModel }> = [
    ...(placeholder ? [{ kind: "placeholder" as const }] : []),
    ...shown.map((entry) => ({ kind: "entry" as const, entry })),
  ];
  const selectable = rows
    .map((row, index) => (row.kind === "entry" && row.entry.available ? index : -1))
    .filter((index) => index >= 0);
  const activeRow = selectable.includes(pickerActive.value)
    ? pickerActive.value
    : selectable[0] ?? -1;

  const move = (delta: number) => {
    if (!selectable.length) return;
    const at = selectable.indexOf(activeRow);
    const next = at < 0 ? 0 : (at + delta + selectable.length) % selectable.length;
    pickerActive.value = selectable[next]!;
  };

  const activate = (index: number) => {
    const row = rows[index];
    if (row?.kind === "entry" && row.entry.available) choose(row.entry.id);
  };

  return (
    <div
      class="model-picker"
      onKeyDown={(event) => {
        if (open && event.key === "Escape") {
          event.preventDefault();
          closePicker();
          if (typeof document !== "undefined") {
            document.getElementById("model-select")?.focus();
          }
        }
      }}
    >
      <button
        id="model-select"
        class="model-picker-trigger"
        type="button"
        title={modelT("model.picker.trigger")}
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls="model-picker-list"
        onClick={() => {
          if (!list.length) return;
          if (open) closePicker();
          else {
            closeOptions();
            pickerQuery.value = "";
            pickerActive.value = selectable[0] ?? -1;
            pickerOpen.value = true;
            bindOutsideDismiss();
          }
        }}
      >
        <span class="model-picker-dot" aria-hidden="true" />
        <span class="model-picker-name">
          {current?.name || placeholder || t("models.none")}
        </span>
        <span class="ic" data-icon="chevron-down" data-icon-size="14" aria-hidden="true" />
      </button>
      {open ? (
        <div class="model-picker-pop" role="dialog" aria-label={modelT("model.picker.trigger")}>
          <input
            class="model-picker-search"
            type="search"
            value={pickerQuery.value}
            placeholder={modelT("model.picker.search")}
            aria-label={modelT("model.picker.search")}
            aria-controls="model-picker-list"
            autoFocus
            ref={focusPickerSearchOnce}
            onInput={(event) => {
              pickerQuery.value = (event.currentTarget as HTMLInputElement).value;
              pickerActive.value = -1;
            }}
            onKeyDown={(event) => {
              if (event.key === "ArrowDown") {
                event.preventDefault();
                move(1);
              } else if (event.key === "ArrowUp") {
                event.preventDefault();
                move(-1);
              } else if (event.key === "Escape") {
                event.preventDefault();
                closePicker();
              } else if (event.key === "Enter") {
                event.preventDefault();
                activate(activeRow);
              }
            }}
          />
          <div
            id="model-picker-list"
            class="model-picker-list"
            role="listbox"
            aria-label={modelT("model.picker.trigger")}
            ref={(el) => {
              if (el) syncSlidingGroup(el, [".model-picker-row.is-active", ".model-picker-row.is-current"]);
            }}
            onKeyDown={(event) => {
              if (event.key === "ArrowDown") {
                event.preventDefault();
                move(1);
              } else if (event.key === "ArrowUp") {
                event.preventDefault();
                move(-1);
              } else if (event.key === "Home") {
                event.preventDefault();
                move(-selectable.length);
              } else if (event.key === "End") {
                event.preventDefault();
                move(selectable.length);
              } else if (event.key === "Escape") {
                event.preventDefault();
                closePicker();
              } else if (event.key === "Enter") {
                event.preventDefault();
                activate(activeRow);
              }
            }}
          >
            {rows.length ? (
              rows.map((row, index) => {
                if (row.kind === "placeholder") {
                  return (
                    <div
                      key="placeholder"
                      class="model-picker-row is-placeholder"
                      role="option"
                      aria-disabled="true"
                      aria-selected="false"
                    >
                      <span class="model-picker-row-name">{placeholder}</span>
                    </div>
                  );
                }
                const entry = row.entry;
                const label = entry.name || entry.id;
                const meta = entry.model && entry.model !== label ? entry.model : "";
                const badge = revisionBadge(entry, entry.id === value, isDefault(entry));
                return (
                  <button
                    key={entry.id}
                    type="button"
                    data-model-id={entry.id}
                    data-revision={entry.revision || undefined}
                    title={technicalTitle(entry, entry.id === value)}
                    class={
                      "model-picker-row" +
                      (entry.id === value ? " is-current" : "") +
                      (index === activeRow ? " is-active" : "")
                    }
                    role="option"
                    aria-selected={entry.id === value}
                    disabled={!entry.available}
                    onMouseEnter={() => {
                      pickerActive.value = index;
                    }}
                    onClick={() => choose(entry.id)}
                  >
                    <span class="model-picker-row-main">
                      <span class="model-picker-row-name">{label}</span>
                      {meta ? <span class="model-picker-row-meta">{meta}</span> : null}
                    </span>
                    <span class="model-picker-row-trail">
                      {badge ? <span class="model-picker-badge">{badge}</span> : null}
                      {entry.id === value ? (
                        <span class="model-picker-check" aria-hidden="true">✓</span>
                      ) : null}
                    </span>
                  </button>
                );
              })
            ) : (
              <div class="model-picker-empty" role="status">
                {modelT("model.picker.empty")}
              </div>
            )}
          </div>
          <div class="model-picker-scope">
            <span class="model-picker-scope-label">{modelT("model.picker.author")}</span>
            <span class="model-picker-scope-value">
              {current?.name || placeholder || t("models.none")}
            </span>
          </div>
          <div class="model-picker-scope is-reviewer">
            <span class="model-picker-scope-label">{modelT("model.picker.reviewer")}</span>
            <button
              type="button"
              class="model-picker-link"
              title={modelT("model.picker.reviewerHint")}
              onClick={reviewerSettings}
            >
              {modelT("model.picker.reviewerLink")}
            </button>
          </div>
        </div>
      ) : null}
    </div>
  );
}

/**
 * Unified reasoning-effort + service-tier options menu. Rendered only when
 * the active model's backend catalogue declares `effort.supported` or
 * `speed.supported` — otherwise omitted completely. Uses module signals only
 * (no Preact hooks) so tests can invoke it directly without mounting.
 */
export function EffortSelect() {
  const effortCap = composerEffortCapability();
  const speedCap = composerSpeedCapability();
  if (!effortCap.supported && !speedCap.supported) return null;

  const currentEffort = composerEffortValue() || effortCap.default;
  const levels = effortCap.levels.length ? effortCap.levels : [...EFFORT_LEVELS];
  const currentSpeed = composerSpeedValue();
  const fastOn = speedCap.supported && currentSpeed === "fast";
  const open = optionsOpen.value;
  const fastLabel = speedCap.tierName || modelT("model.speed.fast");
  const fastTip = speedCap.tierDescription || modelT("model.speed.fastTip");

  return (
    <div
      class="model-options"
      onKeyDown={(event) => {
        if (open && event.key === "Escape") {
          event.preventDefault();
          closeOptions();
          if (typeof document !== "undefined") {
            document.getElementById("model-options-btn")?.focus();
          }
        }
      }}
    >
      <button
        id="model-options-btn"
        type="button"
        class={"model-options-trigger" + (fastOn ? " is-fast" : "")}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label={modelT("model.options.label")}
        title={modelT("model.options.label")}
        onClick={() => {
          if (open) closeOptions();
          else {
            closePicker();
            optionsOpen.value = true;
            bindOptionsOutsideDismiss();
          }
        }}
      >
        {effortCap.supported ? (
          <span class="model-options-effort">{formatEffortLabel(currentEffort)}</span>
        ) : null}
        {fastOn || !effortCap.supported ? (
          <>
            {effortCap.supported ? (
              <span class="model-options-dot" aria-hidden="true">·</span>
            ) : null}
            <span class={"model-options-fast-tag" + (fastOn ? " is-on" : "")}>
              <svg
                width="11"
                height="11"
                viewBox="0 0 12 12"
                fill="none"
                aria-hidden="true"
                focusable="false"
              >
                <path
                  d="M7.2 1 3.2 6.8h2.4L4.6 11l4.2-5.8H6.4L7.2 1Z"
                  fill="currentColor"
                />
              </svg>
              <span>{fastLabel}</span>
            </span>
          </>
        ) : null}
        <svg
          class="model-options-chevron"
          width="11"
          height="11"
          viewBox="0 0 12 12"
          fill="none"
          aria-hidden="true"
          focusable="false"
        >
          <path
            d="M3 4.5 6 7.5 9 4.5"
            stroke="currentColor"
            strokeWidth="1.5"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      </button>
      {open ? (
        <div
          class="model-options-pop"
          role="menu"
          aria-label={modelT("model.options.label")}
        >
          {effortCap.supported ? (
            <>
              <div class="model-options-head">{modelT("model.effort.label")}</div>
              {levels.map((level) => {
                const checked = currentEffort === level;
                const isDefault = effortCap.default === level;
                const desc = effortCap.descriptions?.[level] || "";
                return (
                  <button
                    key={level}
                    type="button"
                    data-effort={level}
                    class={"model-options-row" + (checked ? " is-current" : "")}
                    role="menuitemradio"
                    aria-checked={checked}
                    onClick={() => {
                      closeOptions();
                      void setComposerEffort(level);
                    }}
                  >
                    <span class="model-options-row-main">
                      <span class="model-options-row-title">{formatEffortLabel(level)}</span>
                      {desc ? <span class="model-options-row-meta">{desc}</span> : null}
                    </span>
                    <span class="model-options-row-trail">
                      {isDefault ? (
                        <span class="model-options-badge">{modelT("model.effort.default")}</span>
                      ) : null}
                      {checked ? (
                        <span class="model-options-check" aria-hidden="true">✓</span>
                      ) : null}
                    </span>
                  </button>
                );
              })}
            </>
          ) : null}
          {effortCap.supported && speedCap.supported ? (
            <div class="model-options-sep" role="separator" />
          ) : null}
          {speedCap.supported ? (
            <button
              type="button"
              data-speed-toggle="true"
              class={"model-options-speed" + (fastOn ? " is-on" : "")}
              role="switch"
              aria-checked={fastOn}
              aria-label={modelT("model.speed.label")}
              title={fastTip}
              onClick={() => void setComposerSpeed(fastOn ? "standard" : "fast")}
            >
              <span class="model-options-row-main">
                <span class="model-options-row-title">
                  <svg
                    width="12"
                    height="12"
                    viewBox="0 0 12 12"
                    fill="none"
                    aria-hidden="true"
                    focusable="false"
                  >
                    <path
                      d="M7.2 1 3.2 6.8h2.4L4.6 11l4.2-5.8H6.4L7.2 1Z"
                      fill="currentColor"
                    />
                  </svg>
                  <span>{fastLabel}</span>
                </span>
                {fastTip ? <span class="model-options-row-meta">{fastTip}</span> : null}
              </span>
              <span class="model-options-switch" aria-hidden="true">
                <span class="model-options-switch-thumb" />
              </span>
            </button>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
