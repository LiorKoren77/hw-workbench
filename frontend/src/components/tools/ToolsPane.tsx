import { useEffect, useRef, useState } from "react";
import type { ExternalRunTrigger } from "../../App";
import { useTools } from "../../hooks/useTools";
import { useToolRun } from "../../hooks/useToolRun";
import type { ToolInfo } from "../../types/workbench";
import { LogConsole } from "./LogConsole";
import { RunBar } from "./RunBar";
import { ToolParamsBar } from "./ToolParamsBar";

function buildTypedParams(
  tool: ToolInfo | undefined,
  raw: Record<string, string>
): Record<string, unknown> {
  const props = tool?.params_schema?.properties ?? {};
  const result: Record<string, unknown> = {};

  for (const [key, val] of Object.entries(raw)) {
    const trimmed = val.trim();
    if (!trimmed) continue;
    if (props[key]?.type === "array") {
      result[key] = trimmed.split(",").map((s) => s.trim()).filter(Boolean);
    } else {
      result[key] = trimmed;
    }
  }
  return result;
}

export interface ToolsPaneProps {
  externalRun?: ExternalRunTrigger | null;
  /** A run is over: it may have written files. */
  onRunEnded?: () => void;
}

export function ToolsPane({ externalRun, onRunEnded }: ToolsPaneProps = {}) {
  const { tools, error } = useTools();
  const [selectedToolId, setSelectedToolId] = useState<string>("");
  const [showParams, setShowParams] = useState<boolean>(false);
  const [rawParamsByTool, setRawParamsByTool] = useState<
    Record<string, Record<string, string>>
  >({});
  const { getSession, runTool, attachRun, showRun, stopRun } = useToolRun(onRunEnded);
  const paneRef = useRef<HTMLElement>(null);

  // The agent has started a run, or the user clicked the #runId badge of one: follow it, and show
  // its tool. But a run of the agent does not take the tool away from a user who is at work in
  // this pane: the rest of what they type would go to the other tool. Its tab has a mark (●).
  // (tabIndex on the pane: Safari does not give the focus to a button or a list that is clicked,
  // but to the element around it that can have it.)
  useEffect(() => {
    if (!externalRun) return;
    const { toolId, runId, asked } = externalRun;
    attachRun(toolId, runId, asked);
    if (asked || !paneRef.current?.contains(document.activeElement)) setSelectedToolId(toolId);
  }, [externalRun, attachRun]);

  const activeToolId = selectedToolId || tools[0]?.tool_id || "";

  const activeTool = tools.find((t) => t.tool_id === activeToolId);
  const activeSession = getSession(activeToolId);
  const isRunning = activeSession.user?.state === "running";
  const activeRawParams = rawParamsByTool[activeToolId] ?? {};

  const handleParamChange = (key: string, value: string) => {
    setRawParamsByTool((prev) => ({
      ...prev,
      [activeToolId]: { ...(prev[activeToolId] ?? {}), [key]: value },
    }));
  };

  const handleRun = () => {
    const typed = buildTypedParams(activeTool, activeRawParams);
    // The server refuses it and says what is missing: show where to give it.
    if (activeTool?.params_schema?.required?.some((key) => !(key in typed))) setShowParams(true);
    void runTool(activeToolId, typed);
  };

  return (
    <section className="pane-section" ref={paneRef} tabIndex={-1}>
      <div className="tab-bar">
        <div className="tabs">
          {tools.map((t) => {
            const session = getSession(t.tool_id);
            return (
              <button
                key={t.tool_id}
                className={t.tool_id === activeToolId ? "tab active" : "tab"}
                aria-pressed={t.tool_id === activeToolId}
                onClick={() => setSelectedToolId(t.tool_id)}
              >
                {t.display_name}
                {[session.user, session.agent].some((run) => run?.state === "running") && <span> ●</span>}
              </button>
            );
          })}
        </div>
        <div className="tabs">
          <button
            className={showParams ? "tab active" : "tab"}
            aria-pressed={showParams}
            onClick={() => setShowParams((p) => !p)}
          >
            ⚙ Params
          </button>
          <button
            className="run-btn"
            disabled={!activeTool || isRunning}
            onClick={handleRun}
          >
            {isRunning ? "Running..." : "▶ Run"}
          </button>
        </div>
      </div>

      {showParams && (
        <ToolParamsBar
          key={activeToolId}
          schema={activeTool?.params_schema}
          values={activeRawParams}
          onChange={handleParamChange}
        />
      )}

      {error && <div className="error-text" role="alert">{`${error}. Trying again...`}</div>}
      <RunBar
        session={activeSession}
        onShow={(owner) => showRun(activeToolId, owner)}
        onStop={(owner, runId) => void stopRun(activeToolId, owner, runId)}
      />
      <LogConsole key={`${activeToolId} ${activeSession.shown}`} run={activeSession[activeSession.shown]} />
    </section>
  );
}
