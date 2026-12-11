import type { RunStreamEvent, ToolInfo } from "../types/workbench";

const API_BASE = "http://localhost:8000";
const WS_BASE = "ws://localhost:8000";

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
  if (!res.ok) throw new Error(`Failed to start run: ${res.status}`);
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
