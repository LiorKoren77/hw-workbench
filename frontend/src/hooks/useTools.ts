import { useEffect, useState } from "react";
import { fetchTools } from "../services/apiClient";
import type { ToolInfo } from "../types/workbench";

const FIRST_WAIT_MS = 2000;
const MAX_WAIT_MS = 30_000;

/** The list of tools, asked for until the server gives it. */
export function useTools() {
  const [tools, setTools] = useState<ToolInfo[]>([]);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let gone = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const load = async (wait: number) => {
      try {
        const list = await fetchTools();
        if (gone) return;
        setTools(list);
        setError(null);
      } catch (err) {
        if (gone) return;
        setError((err as Error).message);
        timer = setTimeout(() => void load(Math.min(wait * 1.5, MAX_WAIT_MS)), wait);
      }
    };
    void load(FIRST_WAIT_MS);
    return () => {
      gone = true;
      clearTimeout(timer);
    };
  }, []);

  return { tools, error };
}
