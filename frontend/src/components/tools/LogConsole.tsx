import { useEffect, useRef } from "react";
import type { RunView } from "../../hooks/followRun";

const NO_LOGS: string[] = [];

export function LogConsole({ run }: { run?: RunView }) {
  const logs = run?.logs ?? NO_LOGS;
  const result = run?.result;
  const outputRef = useRef<HTMLDivElement>(null);

  // Keep the newest line visible while the run streams output.
  useEffect(() => {
    const el = outputRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [logs]);

  return (
    <div className="log-console">
      <div className="log-output" ref={outputRef}>
        {!run && <span className="muted">No output yet. Click Run to start.</span>}
        {logs.map((line, idx) => (
          <div key={idx}>{line}</div>
        ))}
      </div>
      {run?.note && <div className="run-note" role="status">{run.note}</div>}
      {result && (
        <div className={`run-summary status-${result.status}`}>
          <strong>{result.status.toUpperCase()}:</strong> {result.summary}
        </div>
      )}
    </div>
  );
}
