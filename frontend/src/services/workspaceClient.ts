import type { FileNode, SoCSpec } from "../types/workspace";

const API_BASE = "http://localhost:8000";

export async function fetchWorkspaceTree(): Promise<FileNode> {
  const res = await fetch(`${API_BASE}/api/workspace/tree`);
  if (!res.ok) throw new Error(`Failed to load workspace tree: ${res.status}`);
  return res.json();
}

export async function fetchWorkspaceFile(path: string): Promise<string> {
  const res = await fetch(
    `${API_BASE}/api/workspace/file?path=${encodeURIComponent(path)}`
  );
  if (!res.ok) throw new Error(`Failed to read file: ${res.status}`);
  const data = await res.json();
  return data.content;
}

export async function fetchSocSchema(): Promise<SoCSpec> {
  const res = await fetch(`${API_BASE}/api/workspace/schema`);
  if (!res.ok) throw new Error(`Failed to load schema: ${res.status}`);
  return res.json();
}
