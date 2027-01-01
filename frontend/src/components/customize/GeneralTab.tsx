import { useEffect, useState } from "preact/hooks";
import { t, LANG, langPreference, setLang, type LangPreference } from "../../i18n";
import { getTheme, setTheme, type ThemeMode } from "../../features/theme/theme";
import { isPlanConnected, osd } from "../../features/osd/api";
import { custTab } from "../../features/customize/actions";
import { getLayout, setLayout, type LayoutName } from "../../features/customize/layout";
import { useAlive } from "./use-timer-lease";
import { markCustomizeLoaded } from "../../features/customize/load";
import { ProductUpdate } from "./ProductUpdate";
import { ThemePreview } from "./ThemePreview";
import { PalettePreview, paletteCopy } from "./PalettePreview";
import { getPalette, setPalette, type PaletteId } from "../../features/theme/palette";
import { CustRow, Hdr, Seg } from "./ui";

const COPY = {
  en: { langSystem: "System" },
  zh: { langSystem: "跟随系统" },
} as const;

export function GeneralTab({ expert = true }: { expert?: boolean } = {}) {
  const alive = useAlive();
  const [keyLine, setKeyLine] = useState(t("cust.general.apiKeyMissing"));
  // Shown from local state: a pick used to remount the whole tab (custTab),
  // refetching the key line and diagnostics, just to
  // move the highlighted segment.
  const [theme, setThemeChoice] = useState<ThemeMode>(getTheme);
  const [palette, setPaletteChoice] = useState<PaletteId>(getPalette);
  const [layout, setLayoutChoice] = useState<LayoutName>(getLayout);
  // Read on every render, not cached at mount: the Shell repaints on each
  // language change, including one made in another tab. The tick only
  // repaints this tab at once after a pick here.
  const [, setLangTick] = useState(0);

  useEffect(() => {
    void (async () => {
      try {
        const prov = await osd.providers.list();
        if (!alive()) return;
        markCustomizeLoaded();
        const defProv = (prov.providers ?? []).find((p) => p.name === prov.default_provider);
        const planReady = isPlanConnected(prov.chatgpt_plan as never);
        if (defProv?.kind === "chatgpt_plan" || (!defProv && planReady)) {
          setKeyLine(t(planReady ? "cust.general.planConfigured" : "cust.general.planUnavailable"));
        } else if (defProv?.has_credential || defProv?.is_local || (prov.providers ?? []).some((p) => p.has_credential || p.is_local)) {
          setKeyLine(
            t("cust.general.apiKeyConfigured") +
              (prov.default_model ? "（" + String(prov.default_model) + "）" : ""),
          );
        } else {
          setKeyLine(t("cust.general.apiKeyMissing"));
        }
      } catch {
        if (!alive()) return;
        markCustomizeLoaded();
        setKeyLine(t("cust.general.apiKeyMissing"));
      }
    })();
  }, [alive]);

  return (
    <div>
      <Hdr title={t("cust.general.title")} sub={t("cust.general.desc")} />
      <CustRow name={t("cust.general.themeName")} desc={t("cust.general.themeDesc")}>
        <ThemePreview
          value={theme}
          onPick={(val) => {
            setTheme(val);
            setThemeChoice(getTheme());
          }}
        />
      </CustRow>
      {expert ? (
        <CustRow name={paletteCopy().name} desc={paletteCopy().desc}>
          <PalettePreview
            value={palette}
            onPick={(val) => {
              setPalette(val);
              setPaletteChoice(getPalette());
            }}
          />
        </CustRow>
      ) : null}
      <CustRow name={t("cust.general.layoutName")} desc={t("cust.general.layoutDesc")}>
        <Seg
          value={layout}
          options={[
            ["comfortable", t("cust.general.layout.comfortable")],
            ["compact", t("cust.general.layout.compact")],
            ["wide", t("cust.general.layout.wide")],
          ]}
          onPick={(val) => {
            setLayout(val as LayoutName);
            setLayoutChoice(val as LayoutName);
          }}
        />
      </CustRow>
      <CustRow name={t("cust.general.language")} desc={t("cust.general.languageDesc")}>
        <Seg
          value={langPreference()}
          options={[
            ["zh", "中文"],
            ["en", "English"],
            ["system", (LANG === "zh" ? COPY.zh : COPY.en).langSystem],
          ]}
          onPick={(val) => {
            void setLang(val as LangPreference);
            setLangTick((tick) => tick + 1);
          }}
        />
      </CustRow>
      <CustRow name={t("cust.general.modelKeyName")} desc={keyLine}>
        <button
          type="button"
          class="outline-btn small"
          onClick={() => custTab("models")}
        >
          {t("cust.general.configureBtn")}
        </button>
      </CustRow>
      <ProductUpdate />
    </div>
  );
}
