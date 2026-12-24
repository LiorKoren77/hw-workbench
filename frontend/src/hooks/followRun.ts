import { fetchRun, subscribeToRun } from "../services/apiClient";
import type { ToolRunResult } from "../types/workbench";

/** What the page knows about one run. */
export interface RunView {
  /** null until the server has started it. */
  runId: string | null;
  logs: string[];
  result: ToolRunResult | null;
  /** "lost": the server does not answer, so the run may still be going on. */
  state: "running" | "lost" | "ended";
  /** Why there is no result, or why the log is not live. */
  note: string | null;
  /** The user's request to stop it, and why the server did not take it. */
  stop?: { asked: boolean; problem?: string };
}

export type UpdateRun = (change: (prev: RunView) => RunView) => void;

const FIRST_WAIT_MS = 500;
const MAX_WAIT_MS = 3000; // while the server answers that the run goes on
const MAX_WAIT_LOST_MS = 10_000; // while it does not answer

const POLLING = "No live connection to this run: its output is loaded every few seconds.";
const LOST = "The connection to the server is lost, so this run may still be going on. Trying again...";
const GONE = "The server no longer has this run: it was restarted since, or has dropped its older runs.";

const sleep = (ms: number, signal: AbortSignal) =>
  new Promise<void>((done) => {
    const wake = () => {
      clearTimeout(timer);
      signal.removeEventListener("abort", wake);
      done();
    };
    const timer = setTimeout(wake, signal.aborted ? 0 : ms);
    signal.addEventListener("abort", wake);
  });

/** The run's live log and result. False if the connection ended, or never opened, without a result. */
function stream(runId: string, update: UpdateRun, signal: AbortSignal): Promise<boolean> {
  return new Promise((done) => {
    let hasResult = false;
    const ws = subscribeToRun(
      runId,
      (event) => {
        if (event.type === "log") {
          update((run) => ({ ...run, logs: [...run.logs, event.line] }));
        } else if (event.type === "result") {
          hasResult = true;
          update((run) => ({ ...run, result: event.data, state: "ended" }));
        }
      },
      () => done(hasResult),
    );
    signal.addEventListener("abort", () => ws.close());
  });
}

/** Follow a run until its result is there. A connection can be lost while the run goes on (a
 * sleeping laptop, another network), and some browsers never open one behind a login; the server
 * still has the log and the result then, so it is asked for them. */
export async function followRun(runId: string, update: UpdateRun, signal: AbortSignal): Promise<void> {
  if (await stream(runId, update, signal).catch(() => false)) return;

  let wait = FIRST_WAIT_MS;
  let since = 0;
  while (!signal.aborted) {
    let maxWait = MAX_WAIT_MS;
    try {
      const run = await fetchRun(runId, since, signal);
      if (!run) {
        update((prev) => ({ ...prev, state: "ended", note: GONE }));
        return;
      }
      const { logs, result } = run;
      const isFirst = since === 0; // it has all lines, also those that came over the live connection
      since = run.seen;
      update((prev) => ({
        ...prev,
        logs: isFirst ? logs : logs.length ? [...prev.logs, ...logs] : prev.logs,
        result,
        state: result ? "ended" : "running",
        note: result ? null : POLLING,
      }));
      if (result) return;
    } catch {
      update((prev) => ({ ...prev, state: "lost", note: LOST }));
      maxWait = MAX_WAIT_LOST_MS;
    }
    wait = Math.min(wait, maxWait);
    await sleep(wait, signal);
    wait *= 1.5;
  }
}
