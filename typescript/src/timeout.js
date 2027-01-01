/** A signal that aborts after MS milliseconds with a TimeoutError, also in a runtime without `AbortSignal.timeout`. */
export function timeoutSignal(ms) {
  if (typeof AbortSignal.timeout === "function") return AbortSignal.timeout(ms);
  const controller = new AbortController();
  setTimeout(() => controller.abort(new DOMException("timed out", "TimeoutError")), ms).unref?.();
  return controller.signal;
}
