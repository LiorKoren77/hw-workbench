import { useEffect, useRef } from "react";
import type { ToolRunResult } from "../../types/workbench";

interface Props {
  logs: string[];
  result: ToolRunResult | null;
  isRunning: boolean;
}

export function LogConsole({ logs, result, isRunning }: Props) {
  const outputRef = useRef<HTMLDivElement>(null);

  // Keep the newest line visible while the run streams output.
  useEffect(() => {
    const el = outputRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [logs]);

  return (
    <div className="log-console">
      <div className="log-output" ref={outputRef}>
        {logs.length === 0 && !isRunning && (
          <span className="muted">No output yet. Click Run to start.</span>
        )}
        {logs.map((line, idx) => (
          <div key={idx}>{line}</div>
        ))}
      </div>
      {result && (
        <div className={`run-summary status-${result.status}`}>
          <strong>{result.status.toUpperCase()}:</strong> {result.summary}
        </div>
      )}
    </div>
  );
}
