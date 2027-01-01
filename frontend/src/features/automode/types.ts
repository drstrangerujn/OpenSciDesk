import type {
  AutoPauseBody,
  AutoRunRow,
  AutoSet,
  AutoStart,
  Caps,
  CapsPatch,
  EffortLevel,
  SpeedTier,
} from "../../api/v2Types";

export type {
  AutoPauseBody,
  AutoRunRow,
  AutoSet,
  AutoStart,
  Caps,
  CapsPatch,
  EffortLevel,
  SpeedTier,
};

export type AutoRunState = AutoRunRow["state"];

export const AUTO_RUN_STATES: readonly AutoRunState[] = [
  "running",
  "waiting",
  "paused",
  "done",
  "cancelled",
] as const;

export const ACTIVE_AUTO_STATES: ReadonlySet<AutoRunState> = new Set([
  "running",
  "waiting",
  "paused",
]);

export const TERMINAL_AUTO_STATES: ReadonlySet<AutoRunState> = new Set([
  "done",
  "cancelled",
]);

export const EFFORT_LEVELS: readonly EffortLevel[] = [
  "none",
  "minimal",
  "low",
  "medium",
  "high",
  "xhigh",
  "max",
] as const;

export const SPEED_TIERS: readonly SpeedTier[] = [
  "standard",
  "fast",
  "priority",
  "flex",
] as const;

export const DEFAULT_AUTO_CAPS: Required<
  Pick<Caps, "max_steps" | "max_tokens" | "max_active_min" | "max_unverified">
> & { max_spend_usd: number | null } = {
  max_steps: 20,
  max_tokens: 1_500_000,
  max_active_min: 120,
  max_spend_usd: 5.0,
  max_unverified: 3,
};

export const CANONICAL_AUTO_EVENTS: ReadonlySet<string> = new Set([
  "auto_run_started",
  "candidate_ready",
  "auto_audit_started",
  "auto_audit_completed",
  "repair_started",
  "repair_completed",
  "auto_run_terminal",
]);

export type AutoErrorKind =
  | "budget_exhausted"
  | "auto_cancelled"
  | "turn_active"
  | "not_found"
  | "read_only_chat"
  | "unknown";

export interface AutoErrorState {
  status: number;
  code: string;
  kind: AutoErrorKind;
  message: string;
}

export interface AutoStartFormValues {
  goal: string;
  done_when: string;
  caps?: Caps;
  model?: string | null;
  effort?: EffortLevel | null;
  thinking?: boolean | null;
  speed?: SpeedTier | null;
  accept_no_sandbox?: boolean;
}

export interface AutoModelOption {
  value: string;
  label: string;
}
