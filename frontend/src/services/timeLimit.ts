const LIMIT_MS = 20_000;

/** The signal for a request with a small answer: it ends the request when the whole answer is not
 * there after 20 s, or together with `signal`. (AbortSignal.any does this too, but a Safari before
 * 17.4 does not have it.) */
export function timeLimit(signal?: AbortSignal): AbortSignal {
  const both = new AbortController();
  const late = new Error("The server did not answer within 20 s");
  setTimeout(() => both.abort(late), LIMIT_MS); // also after the answer: then it changes nothing
  if (signal?.aborted) both.abort(signal.reason);
  signal?.addEventListener("abort", () => both.abort(signal.reason), { signal: both.signal });
  return both.signal;
}
