/**
 * Customize tab state machine. Port of app.js:11122-11131.
 *
 * Eleven visible tabs. `agents` is a hidden alias of `specialists` (same renderer
 * in the original dispatch table). `openCust()` with no argument lands on general.
 */

export const CUST_TABS = [
  "general",
  "skills",
  "specialists",
  "connectors",
  "compute",
  "permissions",
  "network",
  "memory",
  "models",
  "review",
  "diagnostics",
] as const;

export type CustTab = (typeof CUST_TABS)[number];

export const SIMPLE_CUST_TABS: readonly CustTab[] = [
  "general",
  "models",
  "compute",
  "permissions",
];

export const EXPERT_ONLY_TABS: readonly CustTab[] = [
  "connectors",
  "review",
  "specialists",
  "memory",
  "network",
  "diagnostics",
];

/** Tabs hidden per v1.0 G11 until their backend loader is wired into create_app(). */
export const HIDDEN_CUST_TABS: ReadonlySet<CustTab> = new Set(["skills"]);

export function isExpertOnlyTab(tab: CustTab): boolean {
  return (EXPERT_ONLY_TABS as readonly string[]).includes(tab);
}

export const CUST_TAB_ALIASES: Record<string, CustTab> = {
  agents: "specialists",
};

export const CUST_TAB_I18N: Record<CustTab, string> = {
  general: "cust.general.title",
  skills: "palette.group.skills",
  specialists: "cust.tab.specialists",
  connectors: "cust.tab.connectors",
  compute: "cust.compute.title",
  permissions: "cust.perm.title",
  network: "cust.network.title",
  memory: "cust.memory.title",
  models: "cust.tab.models",
  review: "cust.tab.review",
  diagnostics: "cust.diagnostics.title",
};

const TAB_SET: ReadonlySet<string> = new Set(CUST_TABS);

export function isCustTab(value: string): value is CustTab {
  return TAB_SET.has(value);
}

/** `tab || "general"`, then the agents alias, else general. Hidden tabs redirect to general. */
export function normalizeTab(tab: unknown): CustTab {
  const raw = typeof tab === "string" && tab ? tab : "general";
  if (isCustTab(raw)) return HIDDEN_CUST_TABS.has(raw) ? "general" : raw;
  const aliased = CUST_TAB_ALIASES[raw];
  return aliased && !HIDDEN_CUST_TABS.has(aliased) ? aliased : "general";
}
