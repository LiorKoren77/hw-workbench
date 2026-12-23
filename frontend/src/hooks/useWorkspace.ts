import { useCallback, useEffect, useRef, useState } from "react";
import {
  fetchSocSchema,
  fetchWorkspaceFile,
  fetchWorkspaceTree,
  isDefinitive,
} from "../services/workspaceClient";
import type { FileNode, SoCSpec } from "../types/workspace";

type OpenFile = { path: string; content: string };

export function useWorkspace() {
  const [tree, setTree] = useState<FileNode | null>(null);
  const [schema, setSchema] = useState<SoCSpec | null>(null);
  const [selectedFile, setSelectedFile] = useState<OpenFile | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Responses can arrive out of order (refreshes overlap: one per file-changing tool and
  // one when a reply ends), so every load takes a number and applies its answer only if
  // no newer load of the same kind started since.
  const treeSeqRef = useRef(0);
  const fileSeqRef = useRef(0);
  // The file in the viewer, and the one the user last asked for (they differ while it
  // loads). Refs, set when the request is made, not after a render, so a late answer can
  // tell the user has moved on.
  const shownPathRef = useRef<string | null>(null);
  const wantedPathRef = useRef<string | null>(null);

  const show = useCallback((file: OpenFile | null) => {
    shownPathRef.current = file?.path ?? null;
    wantedPathRef.current = file?.path ?? null;
    // Same path and content: keep the object, so the viewer does not re-render for nothing.
    setSelectedFile((prev) =>
      prev && file && prev.path === file.path && prev.content === file.content ? prev : file
    );
  }, []);

  const loadTree = useCallback(async () => {
    const seq = ++treeSeqRef.current;
    try {
      const [t, s] = await Promise.all([
        fetchWorkspaceTree(),
        // undefined: keep the schema shown (a network error or a 5xx); null: no valid spec.
        fetchSocSchema().catch((err: unknown) => (isDefinitive(err) ? null : undefined)),
      ]);
      if (seq !== treeSeqRef.current) return;
      setTree(t);
      if (s !== undefined) setSchema(s);
      setError(null);
    } catch (err) {
      if (seq === treeSeqRef.current) setError((err as Error).message);
    }
  }, []);

  const reloadFile = useCallback(async () => {
    const path = wantedPathRef.current;
    if (!path) return;
    const seq = ++fileSeqRef.current;
    try {
      const content = await fetchWorkspaceFile(path);
      if (seq === fileSeqRef.current) show({ path, content });
    } catch (err) {
      if (seq !== fileSeqRef.current) return;
      if (path !== shownPathRef.current) {
        // This took over a file the user was opening, and it failed: keep showing the
        // previous file and say why, as openFile would have.
        wantedPathRef.current = shownPathRef.current;
        setError((err as Error).message);
      } else if (isDefinitive(err)) {
        // The shown file was deleted or is no longer readable: close it. A network error
        // or a 5xx keeps the last good copy rather than close the user's file.
        show(null);
      }
    }
  }, [show]);

  const refresh = useCallback(async () => {
    await Promise.all([loadTree(), reloadFile()]);
  }, [loadTree, reloadFile]);

  // The first load. Its answers are applied after an await, never during the effect.
  useEffect(() => {
    (async () => {
      await loadTree();
    })();
  }, [loadTree]);

  const openFile = useCallback(async (path: string) => {
    wantedPathRef.current = path;
    const seq = ++fileSeqRef.current;
    setError(null);
    try {
      const content = await fetchWorkspaceFile(path);
      if (seq === fileSeqRef.current) show({ path, content });
    } catch (err) {
      if (seq !== fileSeqRef.current) return;
      wantedPathRef.current = shownPathRef.current; // still showing the previous file
      setError((err as Error).message);
    }
  }, [show]);

  return { tree, schema, selectedFile, error, refresh, openFile };
}
