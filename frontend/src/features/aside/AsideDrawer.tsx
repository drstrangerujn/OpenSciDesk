import { useEffect, useRef, useState } from "preact/hooks";
import { dockOpen } from "../artifacts/ui";
import { apiErrorText } from "../artifacts/api";
import { renderMd } from "../md/render";
import { osd, type Scope } from "../osd/api";
import { Feedback, useRead } from "../osd/ui";
import { insertAsideContextBlock } from "../send/composer-context";
import type { AsideAnchor, AsideHistory } from "./api";
import { OPEN_ASIDE_EVENT } from "./state";

type SessionAnchor = AsideAnchor & { session_id: string };

export function AsideDrawer({ scope, visible }: { scope: Scope; visible: boolean }) {
  const [anchor, setAnchor] = useState<SessionAnchor>();
  const sessionId = scope.session_id;
  useEffect(() => {
    const open = (event: Event) => {
      const detail = (event as CustomEvent<AsideAnchor>).detail;
      const targetSession = detail?.session_id || sessionId;
      if (!targetSession || typeof detail?.anchor_key !== "string" || !detail.anchor_key.trim()) return;
      setAnchor({
        ...detail, session_id: targetSession,
        project_id: targetSession === sessionId ? scope.project_id : detail.project_id,
        title: typeof detail.title === "string" ? detail.title.trim().slice(0, 512) || "会话上下文" : "会话上下文",
        excerpt: typeof detail.excerpt === "string" ? detail.excerpt.slice(0, 8192) : "",
      });
      dockOpen();
    };
    window.addEventListener(OPEN_ASIDE_EVENT, open);
    return () => window.removeEventListener(OPEN_ASIDE_EVENT, open);
  }, [sessionId, scope.project_id]);
  if (!anchor) return null;
  return <AsideThreadView key={JSON.stringify([anchor.session_id, anchor.anchor_key])} anchor={anchor} visible={visible} close={() => setAnchor(undefined)} />;
}

function AsideThreadView({ anchor, visible, close }: {
  anchor: SessionAnchor; visible: boolean; close: () => void;
}) {
  const [draft, setDraft] = useState("");
  const [history, setHistory] = useState<AsideHistory>();
  const [sending, setSending] = useState(false);
  const [error, setError] = useState("");
  const [broughtBack, setBroughtBack] = useState(false);
  const send = useRef<AbortController>();
  const retry = useRef<{ text: string; id: string }>();
  const field = useRef<HTMLTextAreaElement>(null);
  const read = useRead(async (signal) => {
    const result = await osd.aside.threads(anchor.session_id, anchor.anchor_key, signal);
    const thread = result.thread ?? result.threads?.find((row) => row.anchor_key === anchor.anchor_key);
    const id = thread?.aside_id ?? thread?.id;
    return id ? osd.aside.thread(id, signal) : null;
  }, anchor.anchor_key);
  useEffect(() => () => send.current?.abort(), []);
  useEffect(() => { if (visible) field.current?.focus(); }, [visible]);
  const current = history ?? read.data;
  const messages = current?.messages ?? current?.thread.messages ?? [];
  const latest = [...messages].reverse().find((message) => message.role === "assistant" && message.content.trim());
  const excerpt = current?.thread.excerpt ?? anchor.excerpt;
  const title = current?.thread.title || anchor.title;
  const version = current?.thread.version_id ?? anchor.version_id;
  const referenceTitle = version && !title.endsWith(" · " + version) ? title + " · " + version : title;

  async function ask() {
    const content = draft.trim();
    if (!content || send.current || read.busy) return;
    const controller = new AbortController();
    const signal = controller.signal;
    send.current = controller;
    setSending(true);
    setError("");
    setBroughtBack(false);
    const requestId =
      retry.current?.text === content
        ? retry.current.id
        : typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
          ? crypto.randomUUID()
          : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`;
    retry.current = { text: content, id: requestId };
    try {
      const thread = current ?? await osd.aside.createThread(anchor, signal);
      const id = thread.thread?.aside_id ?? thread.thread?.id;
      if (!id) throw new Error("未能创建追问对话。");
      if (!signal.aborted) setHistory(thread);
      const next = await osd.aside.sendMessage(id, content, requestId, signal);
      if (signal.aborted) return;
      setHistory(next);
      setDraft("");
      retry.current = undefined;
    } catch (cause) {
      if (!signal.aborted) setError(apiErrorText(cause));
    } finally {
      if (!signal.aborted) setSending(false);
      send.current = undefined;
    }
  }

  return <aside class="osd osd-aside" role="complementary" aria-label="侧栏追问" hidden={!visible}
    onKeyDown={(event) => { if (event.key === "Escape") { event.stopPropagation(); close(); } }}>
    <header class="osd-aside-head">
      <div><span class="osd-badge">侧栏追问 · 不影响主对话</span><h3>{referenceTitle}</h3></div>
      <button type="button" aria-label="关闭侧栏追问" onClick={close}>关闭</button>
    </header>
    <div class="osd-aside-body">
      {excerpt && <blockquote class="osd-aside-excerpt">{excerpt}</blockquote>}
      <Feedback busy={read.busy} error={!history ? read.error : undefined} retry={read.error ? read.reload : undefined} />
      <ol class="osd-aside-messages" aria-live="polite">
        {messages.map((message, index) => <li key={message.message_id ?? message.id ?? index} data-role={message.role}>
          <strong>{message.role === "user" ? "你" : "追问回复"}</strong>
          {message.role === "user" ? <p class="osd-preline">{message.content}</p> :
            <div class="md" dangerouslySetInnerHTML={{ __html: renderMd(message.content, { resources: "none" }) }} />}
        </li>)}
      </ol>
      <Feedback busy={sending} error={error} />
    </div>
    <form class="osd-aside-compose" onSubmit={(event) => { event.preventDefault(); void ask(); }}>
      <label>追问<textarea ref={field} rows={3} value={draft} maxLength={8000} disabled={sending}
        onInput={(event) => setDraft(event.currentTarget.value)} /></label>
      <div class="osd-actions">
        <button type="submit" class="osd-primary" disabled={!draft.trim() || sending || read.busy}>发送</button>
        <button type="button" disabled={!latest} onClick={() => {
          if (latest) setBroughtBack(insertAsideContextBlock(referenceTitle, latest.content, anchor.anchor_key));
        }}>带回主对话</button>
        {broughtBack && <span role="status" class="osd-muted">已插入主对话草稿。</span>}
      </div>
    </form>
  </aside>;
}
