import { useCallback, useEffect, useRef, useState } from "react";
import { startToolRun, stopToolRun } from "../services/apiClient";
import { followRun, type RunView } from "./followRun";

export type RunOwner = "user" | "agent";

/** The last run of a tool that the user started, and the last one of the agent. They are kept
 * apart, so that one is never taken for the other. */
export interface ToolSession {
  user?: RunView;
  agent?: RunView;
  shown: RunOwner;
}

const EMPTY_SESSION: ToolSession = { shown: "user" };
const NEW_RUN: RunView = { runId: null, logs: [], dropped: 0, result: null, state: "running", note: null };

/** onRunEnded: a run is over, and may have written files. Also one of the agent: when the user stops
 * the reply, the run ends a little later, and the chat no longer hears of it. */
export function useToolRun(onRunEnded?: () => void) {
  const [sessions, setSessions] = useState<Record<string, ToolSession>>({});
  // What fills each place. Aborted when another run takes the place: its late answers are ignored.
  const feedsRef = useRef<Record<string, { runId: string | null; controller: AbortController }>>({});

  useEffect(() => {
    const feeds = feedsRef.current;
    return () => Object.values(feeds).forEach((feed) => feed.controller.abort());
  }, []);

  const updateSession = useCallback((toolId: string, change: (prev: ToolSession) => ToolSession) => {
    setSessions((prev) => ({ ...prev, [toolId]: change(prev[toolId] ?? EMPTY_SESSION) }));
  }, []);

  /** Give the place to a new run. The returned update does nothing once the run has lost it. */
  const takePlace = useCallback(
    (toolId: string, owner: RunOwner, runId: string | null) => {
      const place = `${owner} ${toolId}`;
      feedsRef.current[place]?.controller.abort();
      const controller = new AbortController();
      feedsRef.current[place] = { runId, controller };
      const { signal } = controller;
      const update = (change: (prev: RunView) => RunView) => {
        if (signal.aborted) return;
        updateSession(toolId, (s) => ({ ...s, [owner]: change(s[owner] ?? NEW_RUN) }));
      };
      update(() => ({ ...NEW_RUN, runId }));
      return { signal, update };
    },
    [updateSession],
  );

  const showRun = useCallback(
    (toolId: string, owner: RunOwner) => updateSession(toolId, (s) => ({ ...s, shown: owner })),
    [updateSession],
  );

  /** Follow a run of the agent. Unless the user asked for it, it is not shown in place of a run
   * of the user that has not ended. */
  const attachRun = useCallback(
    (toolId: string, runId: string, asked: boolean) => {
      const feed = feedsRef.current[`agent ${toolId}`];
      if (feed?.runId !== runId || feed.controller.signal.aborted) {
        const { signal, update } = takePlace(toolId, "agent", runId);
        void followRun(runId, update, signal).then(() => {
          if (!signal.aborted) onRunEnded?.();
        });
      }
      updateSession(toolId, (s) => (asked || !s.user || s.user.state === "ended" ? { ...s, shown: "agent" } : s));
    },
    [takePlace, updateSession, onRunEnded],
  );

  const runTool = useCallback(
    async (toolId: string, params: Record<string, unknown> = {}) => {
      const { signal, update } = takePlace(toolId, "user", null);
      showRun(toolId, "user");
      try {
        const { run_id } = await startToolRun(toolId, params);
        update((run) => ({ ...run, runId: run_id }));
        if (!signal.aborted) await followRun(run_id, update, signal);
        if (!signal.aborted) onRunEnded?.();
      } catch (err) {
        update((run) => ({ ...run, logs: [`[error] ${(err as Error).message}`], state: "ended" }));
      }
    },
    [takePlace, showRun, onRunEnded],
  );

  /** Ask the server to stop the run shown. The run says itself when it has ended. */
  const stopRun = useCallback(
    async (toolId: string, owner: RunOwner, runId: string) => {
      const note = (stop: RunView["stop"]) =>
        updateSession(toolId, (s) => {
          const run = s[owner];
          return run?.runId === runId ? { ...s, [owner]: { ...run, stop } } : s;
        });
      note({ asked: true });
      try {
        await stopToolRun(runId);
      } catch (err) {
        note({ asked: false, problem: `Could not stop it: ${(err as Error).message}` });
      }
    },
    [updateSession],
  );

  const getSession = (toolId: string): ToolSession => sessions[toolId] ?? EMPTY_SESSION;

  return { getSession, runTool, attachRun, showRun, stopRun };
}
