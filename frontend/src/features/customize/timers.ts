/** A tab owns its job polls and clipboard timers until it unmounts. */

export type TimerLease = {
  readonly id: number;
  readonly timeouts: Set<ReturnType<typeof setTimeout>>;
};

let nextLeaseId = 1;
const live = new Map<number, TimerLease>();

export function createTimerLease(): TimerLease {
  const lease: TimerLease = {
    id: nextLeaseId++,
    timeouts: new Set(),
  };
  live.set(lease.id, lease);
  return lease;
}

export function isLeaseLive(lease: TimerLease): boolean {
  return live.get(lease.id) === lease;
}

export function scheduleTimeout(
  lease: TimerLease,
  fn: () => void,
  ms: number,
): ReturnType<typeof setTimeout> | 0 {
  if (!isLeaseLive(lease)) return 0;
  const handle = setTimeout(() => {
    lease.timeouts.delete(handle);
    if (!isLeaseLive(lease)) return;
    fn();
  }, ms);
  lease.timeouts.add(handle);
  return handle;
}

export function clearLeaseTimeout(
  lease: TimerLease,
  handle: ReturnType<typeof setTimeout> | 0,
): void {
  if (!handle) return;
  clearTimeout(handle);
  lease.timeouts.delete(handle);
}

export function disposeTimerLease(lease: TimerLease): void {
  for (const handle of lease.timeouts) clearTimeout(handle);
  lease.timeouts.clear();
  live.delete(lease.id);
}

export function liveLeaseCount(): number {
  return live.size;
}

export function pendingTimerCount(): number {
  let n = 0;
  for (const lease of live.values()) n += lease.timeouts.size;
  return n;
}

/** A tab owns its job polls and clipboard timers until it unmounts. */
export function resetTimerLeases(): void {
  for (const lease of [...live.values()]) disposeTimerLease(lease);
}
