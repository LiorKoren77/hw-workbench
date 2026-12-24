import { useEffect, useState } from "react";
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
}

export function ToolsPane({ externalRun }: ToolsPaneProps = {}) {
  const { tools, error } = useTools();
  const [selectedToolId, setSelectedToolId] = useState<string>("");
  const [showParams, setShowParams] = useState<boolean>(false);
  const [rawParamsByTool, setRawParamsByTool] = useState<
    Record<string, Record<string, string>>
  >({});
  const { getSession, runTool, attachRun, showRun, stopRun } = useToolRun();

  // Whenever the agent starts a run (or user clicks a #runId badge in chat),
  // focus that tool's tab. Done during render when the prop changes, so React
  // doesn't need an extra effect-driven render.
  const [focusedExternalRun, setFocusedExternalRun] =
    useState<ExternalRunTrigger | null>(null);
  if (externalRun && externalRun !== focusedExternalRun) {
    setFocusedExternalRun(externalRun);
    setSelectedToolId(externalRun.toolId);
  }

  // Following the run is a real side effect, so it stays here.
  useEffect(() => {
    if (!externalRun) return;
    attachRun(externalRun.toolId, externalRun.runId, externalRun.asked);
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
    void runTool(activeToolId, typed);
  };

  return (
    <section className="pane-section">
      <div className="tab-bar">
        <div className="tabs">
          {tools.map((t) => {
            const session = getSession(t.tool_id);
            return (
              <button
                key={t.tool_id}
                className={t.tool_id === activeToolId ? "tab active" : "tab"}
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
            onClick={() => setShowParams((p) => !p)}
          >
            ⚙ Params
          </button>
          <button
            className="run-btn"
            disabled={!activeToolId || isRunning}
            onClick={handleRun}
          >
            {isRunning ? "Running..." : "▶ Run"}
          </button>
        </div>
      </div>

      {showParams && (
        <ToolParamsBar
          schema={activeTool?.params_schema}
          values={activeRawParams}
          onChange={handleParamChange}
        />
      )}

      {error ? (
        <div className="error-text">{error}</div>
      ) : (
        <>
          <RunBar
            session={activeSession}
            onShow={(owner) => showRun(activeToolId, owner)}
            onStop={(owner, runId) => void stopRun(activeToolId, owner, runId)}
          />
          <LogConsole key={`${activeToolId} ${activeSession.shown}`} run={activeSession[activeSession.shown]} />
        </>
      )}
    </section>
  );
}
