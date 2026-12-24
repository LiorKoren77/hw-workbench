import type { RunStreamEvent, ToolInfo, ToolRunResult } from "../types/workbench";
import { API_BASE, WS_BASE } from "./config";

export async function fetchTools(): Promise<ToolInfo[]> {
  const res = await fetch(`${API_BASE}/api/tools`);
  if (!res.ok) throw new Error(`Failed to fetch tools: ${res.status}`);
  const data = await res.json();
  return data.tools;
}

export async function startToolRun(
  toolId: string,
  params: Record<string, unknown> = {}
): Promise<{ run_id: string; tool_id: string }> {
  const res = await fetch(`${API_BASE}/api/runs`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ tool_id: toolId, params }),
  });
  if (!res.ok) {
    const detail = await res.json().then((body) => body?.detail, () => null);
    throw new Error(typeof detail === "string" ? detail : `Failed to start run: ${res.status}`);
  }
  return res.json();
}

/** The log and result of a run so far; null if the server does not have the run. */
export async function fetchRun(runId: string): Promise<{ logs: string[]; result: ToolRunResult | null } | null> {
  const res = await fetch(`${API_BASE}/api/runs/${encodeURIComponent(runId)}`, {
    signal: AbortSignal.timeout(20_000),
  });
  if (res.status === 404) return null;
  if (!res.ok) throw new Error(`Failed to load the run: ${res.status}`);
  return res.json();
}

export function subscribeToRun(
  runId: string,
  onEvent: (event: RunStreamEvent) => void,
  onClose?: () => void
): WebSocket {
  const ws = new WebSocket(`${WS_BASE}/ws/runs/${runId}`);
  ws.onmessage = (msg) => onEvent(JSON.parse(msg.data) as RunStreamEvent);
  ws.onclose = () => onClose?.();
  return ws;
}
