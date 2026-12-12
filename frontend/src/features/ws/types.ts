/** Loose WS JSON object. Every field is optional; the server is not uniform. */
export type WsMessage = {
  type?: string;
  root_frame_id?: string;
  frame_id?: string;
  seq?: number;
  epoch?: string;
  gap?: unknown;
  status?: string;
  execution_id?: string;
  request_id?: string;
  artifact?: Record<string, unknown>;
  artifact_id?: string;
  filename?: string;
  task_summary?: string;
  name?: string;
  producing_cell_id?: string;
  /** `text_chunk` / `reasoning_chunk` block kind. */
  block_type?: string;
  /** `text_chunk` / `reasoning_chunk` streamed fragment. */
  chunk?: string;
  /** `reasoning_chunk` turn number. */
  turn?: number;
  /** `review_status` / candidate identity. */
  turn_id?: string;
  message_id?: string;
  v1_message_id?: string;
  updated_message_id?: string;
  updated_text?: string;
  /** `review_status` payload version: the preserved draft ("v1") or revision ("v2"). */
  version?: "v1" | "v2";
  /** `review_status` tier route. */
  tier?: "T0" | "T1" | "T2" | "T3" | string;
  /** `review_status` async lifecycle state. */
  review_state?: string;
  findings?: unknown[];
  actionable?: unknown[];
  needs_user_input?: unknown[];
  revision_round?: number;
  revision_notice?: string;
  [key: string]: unknown;
};

export type WsHandler = (m: WsMessage) => void;
