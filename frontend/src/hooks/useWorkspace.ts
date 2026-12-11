import { useCallback, useEffect, useRef, useState } from "react";
import {
  fetchSocSchema,
  fetchWorkspaceFile,
  fetchWorkspaceTree,
} from "../services/workspaceClient";
import type { FileNode, SoCSpec } from "../types/workspace";

export function useWorkspace() {
  const [tree, setTree] = useState<FileNode | null>(null);
  const [schema, setSchema] = useState<SoCSpec | null>(null);
  const [selectedFile, setSelectedFile] = useState<{
    path: string;
    content: string;
  } | null>(null);
  const [error, setError] = useState<string | null>(null);

  // Mirrors selectedFile.path so refresh() can tell whether the user opened
  // another file while its fetch was in flight. Synced after render, not during.
  const selectedPathRef = useRef<string | null>(null);
  useEffect(() => {
    selectedPathRef.current = selectedFile?.path ?? null;
  }, [selectedFile]);

  const refresh = useCallback(async () => {
    setError(null);
    const activePath = selectedPathRef.current;

    try {
      const [t, s, refreshedFile] = await Promise.all([
        fetchWorkspaceTree(),
        fetchSocSchema().catch(() => null),
        activePath
          ? fetchWorkspaceFile(activePath)
              .then((content) => ({ path: activePath, content }))
              .catch(() => null)
          : Promise.resolve(null),
      ]);
      setTree(t);
      setSchema(s);

      // Only overwrite selectedFile if the user hasn't clicked a different file mid-fetch
      if (activePath && selectedPathRef.current === activePath) {
        setSelectedFile(refreshedFile);
      }
    } catch (err) {
      setError((err as Error).message);
    }
  }, []);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const [t, s] = await Promise.all([
          fetchWorkspaceTree(),
          fetchSocSchema().catch(() => null),
        ]);
        if (cancelled) return;
        setTree(t);
        setSchema(s);
        setError(null);
      } catch (err) {
        if (!cancelled) setError((err as Error).message);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  const openFile = useCallback(async (path: string) => {
    setError(null);
    try {
      const content = await fetchWorkspaceFile(path);
      setSelectedFile({ path, content });
    } catch (err) {
      setError((err as Error).message);
    }
  }, []);

  return { tree, schema, selectedFile, error, refresh, openFile };
}
