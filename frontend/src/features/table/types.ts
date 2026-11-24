export type { ArtifactRow } from "../artifacts/types";

/** B-07 `GET .../table/profile` column histogram. Bins are ≤ 50. */
export type NumericHistogramBin = {
  start: number;
  end: number;
  count: number;
};

export type CategoryHistogramBin = {
  value: string;
  count: number;
};

export type HistogramBin = NumericHistogramBin | CategoryHistogramBin;

export type TableProfileColumn = {
  name: string;
  type: string;
  missing: number;
  nan_count?: number;
  inf_count?: number;
  unique: number;
  min: number | null;
  max: number | null;
  mean: number | null;
  histogram: HistogramBin[];
};

/** B-07 profile JSON. `approximate` is pass-through — never coerced to exact. */
export type TableProfile = {
  artifact_id?: string;
  version_id?: string;
  checksum?: string;
  filtered_rows?: number;
  approximate?: boolean | string;
  schema_version?: number;
  columns?: TableProfileColumn[];
  sample_scope?: "sampled" | "full";
  sample_rows?: number;
  sheet_id?: string;
  filters?: Record<string, string>;
};

export type PlateQuickLook = {
  plate_size?: number | null;
  wells?: Record<string, number | null>;
  replicates?: { group: string; concentration?: number | null; n: number; mean: number; cv_percent?: number | null }[];
  standard_curve?: { points: { concentration: number; mean: number; n: number }[]; source?: string };
};

export type TableMetadata = {
  sheet_id?: string;
  sheets?: { sheet_id: string; name: string }[];
  row_count?: number;
  sample_scope?: "full" | "sampled";
  sample_rows?: number;
  exact_count?: boolean;
};

export type TablePagePayload = TableMetadata & {
  artifact_id?: string;
  version_id?: string;
  filename?: string;
  plate?: PlateQuickLook | null;
  columns?: string[];
  column_types?: string[];
  rows?: unknown[][];
  total_rows?: number;
  offset?: number;
  limit?: number;
  sorted_by?: string;
  descending?: boolean;
  filters?: Record<string, string>;
};

export type TableWorkbenchState = {
  sheetId?: string;
  sort: string;
  dir: string;
  filters: Record<string, string>;
  offset: number;
  limit: number;
};

export type TableRendererOptions = {
  workbenchOn?: boolean;
  previewOnly?: boolean;
  enhanced?: boolean;
  url?: string;
  capabilities?: readonly string[] | null;
};

export type TableCatalogPosture = {
  workbenchOn: boolean;
  view: boolean;
  sort: boolean;
  filter: boolean;
  profile: boolean;
  export: boolean;
  parquet: boolean;
  advertised: string[];
};

export type TableViewerPlan = {
  mode: "legacy-sheet" | "workbench";
  schema: boolean;
  distribution: boolean;
  export: boolean;
  parquet: boolean;
};
