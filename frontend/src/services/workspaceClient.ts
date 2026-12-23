import type { FileNode, SoCSpec } from "../types/workspace";
import { API_BASE } from "./config";

/** A non-2xx answer, with its status. */
export class HttpError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = "HttpError";
    this.status = status;
  }
}

/** The server's own answer that the thing cannot be shown (4xx: gone, invalid, refused),
 * as opposed to a network error or a 5xx, after which the last good copy is kept. */
export function isDefinitive(err: unknown): boolean {
  return err instanceof HttpError && err.status >= 400 && err.status < 500;
}

export async function fetchWorkspaceTree(): Promise<FileNode> {
  const res = await fetch(`${API_BASE}/api/workspace/tree`);
  if (!res.ok) throw new HttpError(res.status, `Failed to load workspace tree: ${res.status}`);
  return res.json();
}

export async function fetchWorkspaceFile(path: string): Promise<string> {
  const res = await fetch(
    `${API_BASE}/api/workspace/file?path=${encodeURIComponent(path)}`
  );
  if (!res.ok) throw new HttpError(res.status, `Failed to read file: ${res.status}`);
  const data = await res.json();
  return data.content;
}

export async function fetchSocSchema(): Promise<SoCSpec> {
  const res = await fetch(`${API_BASE}/api/workspace/schema`);
  if (!res.ok) throw new HttpError(res.status, `Failed to load schema: ${res.status}`);
  return res.json();
}
