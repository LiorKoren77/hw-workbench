// src/App.tsx
import { useCallback, useState } from "react";
import { TopBar } from "./components/layout/TopBar";
import { WorkbenchLayout } from "./components/layout/WorkbenchLayout";
import { ReadOnlyViewsPane } from "./components/views/ReadOnlyViewsPane";
import { ToolsPane } from "./components/tools/ToolsPane";
import { AgentChatPane } from "./components/chat/AgentChatPane";

export interface ExternalRunTrigger {
  runId: string;
  toolId: string;
}

export default function App() {
  const [workspaceVersion, setWorkspaceVersion] = useState(0);
  const [externalRun, setExternalRun] = useState<ExternalRunTrigger | null>(null);

  const handleWorkspaceChanged = useCallback(() => {
    setWorkspaceVersion((v) => v + 1);
  }, []);

  const handleRunStarted = useCallback((runId: string, toolId: string) => {
    setExternalRun({ runId, toolId });
  }, []);

  return (
    <div className="app-shell">
      <TopBar />
      <WorkbenchLayout
        topLeft={<ReadOnlyViewsPane refreshToken={workspaceVersion} />}
        bottomLeft={<ToolsPane externalRun={externalRun} />}
        right={
          <AgentChatPane
            onRunStarted={handleRunStarted}
            onWorkspaceChanged={handleWorkspaceChanged}
          />
        }
      />
    </div>
  );
}
