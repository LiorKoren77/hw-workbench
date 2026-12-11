import { useCallback, useEffect, useRef, useState } from "react";
import { startToolRun, subscribeToRun } from "../services/apiClient";
import type { ToolRunResult } from "../types/workbench";

export interface ToolSession {
  logs: string[];
  result: ToolRunResult | null;
  isRunning: boolean;
}

const EMPTY_SESSION: ToolSession = {
  logs: [],
  result: null,
  isRunning: false,
};

export function useToolRun() {
  const [sessions, setSessions] = useState<Record<string, ToolSession>>({});
  const socketsRef = useRef<Record<string, WebSocket>>({});

  useEffect(() => {
    const sockets = socketsRef.current;
    return () => {
      Object.values(sockets).forEach((ws) => ws.close());
    };
  }, []);

  const updateSession = useCallback(
    (toolId: string, updater: (prev: ToolSession) => ToolSession) => {
      setSessions((prev) => ({
        ...prev,
        [toolId]: updater(prev[toolId] ?? EMPTY_SESSION),
      }));
    },
    []
  );

  const attachRun = useCallback(
    (toolId: string, runId: string) => {
      socketsRef.current[toolId]?.close();

      updateSession(toolId, () => ({
        logs: [],
        result: null,
        isRunning: true,
      }));

      const ws = subscribeToRun(
        runId,
        (event) => {
          if (socketsRef.current[toolId] !== ws) return;

          if (event.type === "log") {
            updateSession(toolId, (s) => ({
              ...s,
              logs: [...s.logs, event.line],
            }));
          } else if (event.type === "result") {
            updateSession(toolId, (s) => ({
              ...s,
              result: event.data,
              isRunning: false,
            }));
          }
        },
        () => {
          // Only mark stopped if this WebSocket is still the active one for toolId
          if (socketsRef.current[toolId] === ws) {
            updateSession(toolId, (s) => ({ ...s, isRunning: false }));
          }
        }
      );

      socketsRef.current[toolId] = ws;
    },
    [updateSession]
  );

  const runTool = useCallback(
    async (toolId: string, params: Record<string, unknown> = {}) => {
      socketsRef.current[toolId]?.close();
      delete socketsRef.current[toolId];

      updateSession(toolId, () => ({
        logs: [],
        result: null,
        isRunning: true,
      }));

      try {
        const { run_id } = await startToolRun(toolId, params);
        attachRun(toolId, run_id);
      } catch (err) {
        updateSession(toolId, () => ({
          logs: [`[error] ${(err as Error).message}`],
          result: null,
          isRunning: false,
        }));
      }
    },
    [attachRun, updateSession]
  );

  const getSession = (toolId: string): ToolSession =>
    sessions[toolId] ?? EMPTY_SESSION;

  return { getSession, runTool, attachRun };
}
