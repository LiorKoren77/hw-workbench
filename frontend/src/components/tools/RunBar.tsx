import type { RunView } from "../../hooks/followRun";
import type { RunOwner, ToolSession } from "../../hooks/useToolRun";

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

/** Says whose run the log below is of, and switches between the user's run and the agent's. */
export function RunBar({ session, onShow }: Props) {
  if (!session.user && !session.agent) return null;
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
    </div>
  );
}
