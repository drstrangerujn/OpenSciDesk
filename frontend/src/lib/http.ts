export const DEFAULT_API_TIMEOUT_MS = 25_000;

type FetchLike = (input: string, init?: RequestInit) => Promise<Response>;

/**
 * Wrap `fetch` with a bounded timeout while preserving caller cancellation.
 */
export async function fetchWithTimeout(
  input: string,
  init: RequestInit = {},
  timeoutMs: number = DEFAULT_API_TIMEOUT_MS,
  fetchImpl?: FetchLike,
): Promise<Response> {
  const impl = fetchImpl ?? (globalThis as { fetch?: FetchLike }).fetch;
  if (!impl) {
    throw new Error("fetch is not available");
  }
  if (!Number.isFinite(timeoutMs) || timeoutMs <= 0) {
    return impl(input, init);
  }
  const callerSignal = init.signal ?? undefined;
  const controller = new AbortController();
  let timedOut = false;
  const onCallerAbort = () => {
    controller.abort(callerSignal?.reason);
  };
  let listenerAttached = false;
  if (callerSignal) {
    if (callerSignal.aborted) {
      controller.abort(callerSignal.reason);
    } else {
      callerSignal.addEventListener("abort", onCallerAbort, { once: true });
      listenerAttached = true;
    }
  }
  const timer = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, timeoutMs);
  try {
    return await impl(input, { ...init, signal: controller.signal });
  } catch (err) {
    if (timedOut && !callerSignal?.aborted) {
      throw new Error(`请求超时（${Math.round(timeoutMs / 1000)}s），请检查本地服务连接`);
    }
    throw err;
  } finally {
    clearTimeout(timer);
    if (listenerAttached && callerSignal) {
      callerSignal.removeEventListener("abort", onCallerAbort);
    }
  }
}
