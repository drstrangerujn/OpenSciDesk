import { useEffect, useRef, useState } from "preact/hooks";
import { ApiError, apiErrorText } from "../artifacts/api";
import { historyContent } from "../../stores/session";
import { osd, type Anchor, type Finding, type GateReceipt, type ReviewReceipt, type Scope } from "./api";
import { plainCopy } from "./plain-copy";
import { Feedback, Section, useAction } from "./ui";
import { ViolationList } from "./ReviewStyleTab";

function severityLabel(severity: string): string {
  const label = plainCopy(`osd.severity.${severity}`);
  return label === `osd.severity.${severity}` ? severity : label;
}

function locatorLabel(kind: Anchor["kind"]): string {
  return plainCopy(`osd.locator.${kind}`);
}

function FindingCard({ finding, jump }: { finding: Finding; jump: (anchor: Anchor) => void }) {
  const anchors = finding.anchors?.length ? finding.anchors : finding.anchor ? [finding.anchor] : [];
  const anchor = anchors[0];
  const claim = finding.claim_quote ?? finding.claim_ref;
  const evidence = finding.evidence ?? finding.message;
  return <article class={`osd-finding${anchor ? " osd-finding-linked" : ""}`}
    onClick={anchor ? () => jump(anchor) : undefined}>
    <div class="osd-actions">
      <span class="osd-badge" data-tone={finding.severity === "high" || finding.severity === "medium" ? "candidate" : undefined}>
        {severityLabel(finding.severity)}
      </span>
      <strong>{finding.category}</strong>
    </div>
    {claim && <blockquote>{claim}</blockquote>}
    {evidence && evidence !== claim && <p>{evidence}</p>}
    {finding.suggested_fix && <p><strong>{plainCopy("osd.finding.suggested")}</strong>{finding.suggested_fix}</p>}
    {anchors.map((location, index) => <button key={index} type="button" class="osd-anchor-link"
      onClick={(event) => { event.stopPropagation(); jump(location); }}>
      {location.target} · {locatorLabel(location.kind)} {location.index}
    </button>)}
  </article>;
}

function GateChecks({ gate, jump }: { gate?: GateReceipt | null; jump: (anchor: Anchor) => void }) {
  return <Section title={plainCopy("osd.gate.section")}>
    {gate && <p class="osd-badge" data-tone={gate.passed ? "verified" : "candidate"}>
      {gate.passed ? plainCopy("osd.gate.passed") : plainCopy("osd.gate.needsCheck")} · {gate.tokens_used} Token
    </p>}
    <details open>
      <summary>{plainCopy("osd.gate.citations")}</summary>
      {gate?.citation_checks?.length ? <ul class="osd-list">{gate.citation_checks.map((row, index) => <li key={index}>
        {String(row.doi ?? row.pmid ?? row.identifier ?? row.id ?? "")} · {
          row.is_retracted || row.retracted ? plainCopy("osd.citation.retracted")
            : row.exists === true ? plainCopy("osd.citation.found")
              : row.exists === false ? plainCopy("osd.citation.missing") : plainCopy("osd.citation.unverified")
        }
      </li>)}</ul> : <p class="osd-muted">{gate ? plainCopy("osd.gate.noCitations") : plainCopy("osd.gate.waiting")}</p>}
    </details>
    <details open>
      <summary>{plainCopy("osd.gate.tables")}</summary>
      {gate?.table_summaries?.length ? <ul class="osd-list">{gate.table_summaries.map((row, index) => <li key={index}>
        {String(row.path ?? "")} · {plainCopy("osd.table.rows", String(row.row_count ?? plainCopy("osd.table.unknown")))}
        {Array.isArray(row.all_nan_columns) && <p>{plainCopy("osd.table.allNan", row.all_nan_columns.map(String).join("、") || plainCopy("osd.table.none"))}</p>}
        {typeof row.inf_count === "number" && <p>{plainCopy("osd.table.inf", row.inf_count)}</p>}
      </li>)}</ul> : <p class="osd-muted">{gate ? plainCopy("osd.gate.noTables") : plainCopy("osd.gate.waiting")}</p>}
    </details>
    <details open>
      <summary>{plainCopy("osd.gate.wordFields")}</summary>
      {gate?.docx_checks?.length ? <ul class="osd-list">{gate.docx_checks.map((row, index) => <li key={index}>
        {String(row.path ?? "")} · {row.passed === true ? plainCopy("osd.word.intact") : String(row.error ?? plainCopy("osd.citation.unverified"))}
      </li>)}</ul> : <p class="osd-muted">{gate ? plainCopy("osd.gate.noWordChecks") : plainCopy("osd.gate.waiting")}</p>}
    </details>
    <details open>
      <summary>{plainCopy("osd.gate.style")}</summary>
      {gate ? <ViolationList violations={gate.style_violations ?? []} /> : <p class="osd-muted">{plainCopy("osd.gate.waiting")}</p>}
    </details>
    {gate?.findings?.map((finding, index) => <FindingCard key={index} finding={finding} jump={jump} />)}
  </Section>;
}

function mergeReviewFindings(result?: ReviewReceipt): Finding[] {
  if (!result) return [];
  const merged: Finding[] = [];
  const seen = new Set<string>();
  const sources = [
    ...(result.findings ?? []),
    ...(result.audit?.findings ?? []),
    ...(result.reviewer?.findings ?? []),
    ...(result.gate_receipt?.findings ?? []),
  ];
  for (const item of sources) {
    if (!item || typeof item !== "object") continue;
    const anchor = item.anchor ?? item.anchors?.[0];
    const key = [
      item.severity ?? "",
      item.category ?? "",
      item.claim_ref ?? "",
      item.evidence ?? item.message ?? "",
      anchor?.target ?? "",
      String(anchor?.index ?? ""),
    ].join("|");
    if (seen.has(key)) continue;
    seen.add(key);
    merged.push(item);
  }
  return merged;
}

function Status({ result }: { result?: ReviewReceipt }) {
  const status = result?.status;
  if (status === "not_reviewed") return <span class="osd-badge">{plainCopy("osd.review.status.not_reviewed")}</span>;
  if (status === "skipped") return <span class="osd-badge">{plainCopy("osd.review.status.skipped")}</span>;
  if (status === "l1_only_no_fast_slot") return <span class="osd-badge">{plainCopy("osd.review.status.l1_only_no_fast_slot")}</span>;
  if (status === "unavailable") return <span class="osd-badge">{plainCopy("osd.review.status.unavailable")}</span>;
  if (status === "verified") return <span class="osd-badge" data-tone="verified">{plainCopy("osd.review.status.verified")}</span>;
  if (status === "completed_with_issues") return <span class="osd-badge" data-tone="candidate">{plainCopy("osd.review.status.completed_with_issues")}</span>;
  return <span class="osd-badge" data-tone="candidate">{plainCopy("osd.review.status.awaiting")}</span>;
}

export function ReviewPane({ scope, result, onResult, onJump, files, visible, resolveAnchor }: {
  scope: Scope; result?: ReviewReceipt; onResult: (result: ReviewReceipt) => void;
  onJump: (anchor: Anchor, source?: string) => void; files: string[]; visible: boolean;
  resolveAnchor?: (anchor: Anchor) => Anchor;
}) {
  const [candidate, setCandidate] = useState("");
  const [paths, setPaths] = useState("");
  const [prompt, setPrompt] = useState("");
  const [tokens, setTokens] = useState("");
  const check = useAction<ReviewReceipt>();
  const [latestError, setLatestError] = useState("");
  const latestRead = useRef<AbortController>();
  const justReviewed = useRef<string>();
  const sessionId = scope.session_id;
  useEffect(() => {
    if (!visible || !sessionId) return;
    setLatestError("");
    if (justReviewed.current === sessionId) {
      justReviewed.current = undefined;
      return;
    }
    const controller = new AbortController();
    latestRead.current = controller;
    void osd.review.sessionLatest(sessionId, controller.signal).then((receipt) => {
      if (!controller.signal.aborted) onResult(receipt);
    }, (cause: unknown) => {
      if (!controller.signal.aborted && !(cause instanceof ApiError && cause.status === 404)) {
        setLatestError(apiErrorText(cause));
      }
    });
    return () => controller.abort();
  }, [sessionId, visible]);
  const history = historyContent.value;
  const messages = history?.fid === scope.session_id ? history?.messages ?? [] : [];
  const latestAssistant = [...messages].reverse().find((row) => row.role === "assistant" && typeof row.content === "string")?.content;
  const source = result?.candidate_text ?? (candidate || (typeof latestAssistant === "string" ? latestAssistant : undefined));
  const findings = mergeReviewFindings(result);
  const jump = (anchor: Anchor) => {
    if (anchor.kind === "csv_cell") {
      window.dispatchEvent(new CustomEvent("osd:reveal-locator", { detail: resolveAnchor?.(anchor) ?? anchor }));
    }
    onJump(anchor, anchor.target === "candidate" ? source : undefined);
  };

  return <div class="osd" aria-live={visible ? "polite" : undefined}>
    <div class="osd-actions"><h2>{plainCopy("osd.review.record")}</h2><Status result={result} /></div>
    {result?.reviewer_same_identity && (result.audit?.reviewer_calls ?? 0) > 0 && <p class="osd-muted">{plainCopy("osd.review.sameIdentity")}</p>}
    <Feedback error={latestError} />
    <Section title={plainCopy("osd.review.manualSection")}>
      <form onSubmit={async (event) => {
        event.preventDefault();
        const declared = paths.split("\n").map((path) => path.trim()).filter(Boolean);
        const scoped = scope.project_id && scope.session_id;
        const receipt = await check.run(() => osd.review.check({
          ...(scoped ? scope : {}), candidate_text: candidate, declared_artifacts: declared,
          user_prompt: prompt, author_tokens: Number(tokens) || 0,
        }));
        if (receipt) {
          latestRead.current?.abort();
          justReviewed.current = sessionId;
          onResult(receipt);
        }
      }}>
        <label>{plainCopy("osd.review.candidateLabel")}<textarea rows={5} required value={candidate} onInput={(event) => setCandidate(event.currentTarget.value)} /></label>
        <div class="osd-actions">
          {typeof latestAssistant === "string" && <button type="button" onClick={() => setCandidate(latestAssistant)}>{plainCopy("osd.review.loadLatest")}</button>}
          {!!files.length && <button type="button" onClick={() => setPaths(files.join("\n"))}>{plainCopy("osd.review.addArtifacts")}</button>}
        </div>
        <label>{plainCopy("osd.review.pathsLabel")}
          <textarea rows={2} value={paths} onInput={(event) => setPaths(event.currentTarget.value)} />
        </label>
        <details>
          <summary>{plainCopy("osd.review.contextTitle")}</summary>
          <label>{plainCopy("osd.review.promptLabel")}<textarea rows={2} value={prompt} onInput={(event) => setPrompt(event.currentTarget.value)} /></label>
          <label>{plainCopy("osd.review.tokensLabel")}<input type="number" min={0} step={1} value={tokens} onInput={(event) => setTokens(event.currentTarget.value)} /></label>
        </details>
        <button class="osd-primary" disabled={check.busy || !candidate.trim() || (!!paths.trim() && !(scope.project_id && scope.session_id))}>{plainCopy("osd.review.start")}</button>
        {!!paths.trim() && !(scope.project_id && scope.session_id) && <p class="osd-muted">{plainCopy("osd.review.needsProject")}</p>}
      </form>
      <Feedback busy={check.busy} error={check.error} />
      {result?.stop_reason && <p class="osd-muted">{plainCopy("osd.review.stopReason")} <code>{result.stop_reason}</code>
        {result.repair_rounds != null && plainCopy("osd.review.repairRounds", result.repair_rounds)}</p>}
      {result?.candidate_text && result.repair_rounds ? <details>
        <summary>{plainCopy("osd.review.revisedTitle")}</summary><p class="osd-preline">{result.candidate_text}</p>
      </details> : null}
    </Section>
    <GateChecks gate={result?.gate_receipt} jump={jump} />
    <Section title={plainCopy("osd.review.independentSection")}>
      {result?.audit?.verdict && <p class="osd-muted">{plainCopy("osd.review.verdict", result.audit.verdict)}</p>}
      {typeof result?.budget?.max_tokens === "number" && <p class="osd-muted">
        {plainCopy("osd.review.usage", Number(result.budget.tokens_used ?? 0), result.budget.max_tokens)}
      </p>}
      {result?.reviewed_candidate_sha256 && <code class="osd-hash">{result.reviewed_candidate_sha256}</code>}
      {findings.length ? findings.map((finding, index) => <FindingCard key={index} finding={finding} jump={jump} />)
        : <p class="osd-muted">{result?.audit?.verdict === "pass" ? plainCopy("osd.review.noneFound") : plainCopy("osd.review.noFindings")}</p>}
    </Section>
  </div>;
}
