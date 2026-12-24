import { useState } from "react";
import type { RunView } from "../../hooks/followRun";
import type { RunOwner, ToolSession } from "../../hooks/useToolRun";
import { stopToolRun } from "../../services/apiClient";

interface Props {
  session: ToolSession;
  onShow: (owner: RunOwner) => void;
}

function stateOf(run: RunView): string {
  if (run.result) return run.result.status;
  if (run.state === "running") return "running";
  if (run.state === "lost") return "connection lost";
  return run.runId ? "no result" : "not started";
}

function StopButton({ runId }: { runId: string }) {
  const [state, setState] = useState<"idle" | "asked">("idle");
  const [problem, setProblem] = useState("");

  const stop = async () => {
    setState("asked");
    setProblem("");
    try {
      await stopToolRun(runId); // the run says when it has ended, and this button goes with it
    } catch (err) {
      setState("idle");
      setProblem(`Could not stop it: ${(err as Error).message}`);
    }
  };

  return (
    <>
      <button className="tab stop-run" disabled={state === "asked"} onClick={() => void stop()}>
        {state === "asked" ? "Stopping..." : "■ Stop"}
      </button>
      {problem && <span className="stop-problem" role="alert">{problem}</span>}
    </>
  );
}

/** Says whose run the log below is of, switches between the user's run and the agent's, and stops
 * the one that is shown. */
export function RunBar({ session, onShow }: Props) {
  if (!session.user && !session.agent) return null;
  const shown = session[session.shown];
  return (
    <div className="run-bar">
      {(["user", "agent"] as const).map((owner) => {
        const run = session[owner];
        if (!run) return null;
        const id = run.runId ? ` #${run.runId}` : "";
        return (
          <button
            key={owner}
            className={session.shown === owner ? "tab active" : "tab"}
            aria-pressed={session.shown === owner}
            onClick={() => onShow(owner)}
          >
            {`${owner === "user" ? "Your run" : "Agent's run"}${id}: ${stateOf(run)}`}
          </button>
        );
      })}
      {shown?.runId && shown.state !== "ended" && <StopButton key={shown.runId} runId={shown.runId} />}
    </div>
  );
}
