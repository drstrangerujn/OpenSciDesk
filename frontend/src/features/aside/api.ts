export type AsideAnchor = {
  session_id?: string;
  project_id?: string;
  anchor_key: string;
  title: string;
  excerpt: string;
  target?: string;
  kind?: "docx_paragraph" | "pdf_page" | "cell";
  index?: number;
  artifact_id?: string;
  version_id?: string;
};

export type AsideMessage = { id?: number | string; message_id?: number | string; role: "user" | "assistant"; content: string };
export type AsideThread = AsideAnchor & { aside_id?: string; id?: string; messages?: AsideMessage[] };
export type AsideHistory = { thread: AsideThread; messages?: AsideMessage[] };
type Request = <T>(path: string, options?: {
  method?: "POST";
  query?: Record<string, string | undefined>;
  body?: object;
  signal?: AbortSignal;
}) => Promise<T>;

export function createAsideApi(request: Request) {
  const path = (id: string) => "/aside/threads/" + encodeURIComponent(id);
  return {
    threads: (sessionId: string, anchorKey: string, signal?: AbortSignal) =>
      request<{ threads?: AsideThread[]; thread?: AsideThread | null }>("/aside/threads", {
        signal, query: { session_id: sessionId, anchor_key: anchorKey },
      }),
    createThread: (anchor: AsideAnchor & { session_id: string }, signal?: AbortSignal) =>
      request<AsideHistory>("/aside/threads", { method: "POST", body: anchor, signal }),
    thread: (id: string, signal?: AbortSignal) => request<AsideHistory>(path(id), { signal }),
    sendMessage: (id: string, content: string, requestId: string, signal?: AbortSignal) =>
      request<AsideHistory>(path(id) + "/messages", {
        method: "POST", body: { content, request_id: requestId }, signal,
      }),
  };
}
