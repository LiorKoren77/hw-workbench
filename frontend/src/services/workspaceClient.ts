import type { FileNode, SoCSpec } from "../types/workspace";
import { API_BASE } from "./config";
import { reasonOf } from "./reason";
import { timeLimit } from "./timeLimit";

/** A non-2xx answer, with its status. */
export class HttpError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = "HttpError";
    this.status = status;
  }
}

// The API's own answers that a file or the spec cannot be shown: 400 unreadable, 403
// refused, 404 / 410 gone, 422 invalid spec.
const DEFINITIVE_STATUSES = new Set([400, 403, 404, 410, 422]);

/** The error for an answer that is not ok, with the server's reason if it gave one. */
async function failure(res: Response, what: string): Promise<HttpError> {
  return new HttpError(res.status, (await reasonOf(res)) ?? `Failed to load ${what}: ${res.status}`);
}

/** The server's answer that the thing cannot be shown, as opposed to a network error, a
 * 5xx, or a transient 4xx from a proxy (401, 408, 429), after which the last good copy is
 * kept. */
export function isDefinitive(err: unknown): boolean {
  return err instanceof HttpError && DEFINITIVE_STATUSES.has(err.status);
}

export async function fetchWorkspaceTree(): Promise<FileNode> {
  const res = await fetch(`${API_BASE}/api/workspace/tree`, { signal: timeLimit() });
  if (!res.ok) throw await failure(res, "the workspace tree");
  return res.json();
}

export async function fetchWorkspaceFile(path: string): Promise<string> {
  const res = await fetch(
    `${API_BASE}/api/workspace/file?path=${encodeURIComponent(path)}`
  );
  if (!res.ok) throw await failure(res, path);
  const data = await res.json();
  return data.content;
}

export async function fetchSocSchema(): Promise<SoCSpec> {
  const res = await fetch(`${API_BASE}/api/workspace/schema`, { signal: timeLimit() });
  if (!res.ok) throw await failure(res, "spec/soc_spec.json");
  return res.json();
}
