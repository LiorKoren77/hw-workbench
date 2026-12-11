import { useEffect, useState } from "react";
import { fetchTools } from "../services/apiClient";
import type { ToolInfo } from "../types/workbench";

export function useTools() {
  const [tools, setTools] = useState<ToolInfo[]>([]);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    fetchTools()
      .then(setTools)
      .catch((err) => setError(err.message));
  }, []);

  return { tools, error };
}
