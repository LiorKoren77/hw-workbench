import type { RunView } from "../../hooks/followRun";
import { useFollowEnd } from "../../hooks/useFollowEnd";

// A line of the source that a message is about, or the marks below it, as Verilator prints them:
//     7 |   assign q = d;
//       |          ^
// Both keep to one line, however long: wrapped, the marks would stand below something else.
const QUOTE = /^ *\d* \|/;

export function LogConsole({ run }: { run?: RunView }) {
  const { ref, onScroll } = useFollowEnd<HTMLDivElement>(true);
  const result = run?.result;

  return (
    <div className="log-console">
      <div className="log-output" ref={ref} onScroll={onScroll}>
        {!run && <span className="muted">No output yet. Click Run to start.</span>}
        {run && run.dropped > 0 && (
          <div className="muted">{`[... ${run.dropped} earlier lines are not shown ...]`}</div>
        )}
        {/* The key is the line's number in the whole log, so a line stays the same one when
            others are dropped before it. */}
        {run?.logs.map((line, i) => (
          <div key={run.dropped + i} className={QUOTE.test(line) ? "log-quote" : undefined}>{line}</div>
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
