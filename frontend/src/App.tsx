// src/App.tsx
import { useCallback, useState } from "react";
import { TopBar } from "./components/layout/TopBar";
import { HelpSplash } from "./components/layout/HelpSplash";
import { helpAlreadySeen, markHelpSeen } from "./components/layout/helpSeen";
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
  const [externalRun, setExternalRun] = useState<ExternalRunTrigger | null>(
    null,
  );

  const [helpOpen, setHelpOpen] = useState(() => !helpAlreadySeen());
  // nonce makes picking the same example twice still refill the chat box
  const [draft, setDraft] = useState<{ text: string; nonce: number } | null>(
    null,
  );

  const closeHelp = useCallback(() => {
    markHelpSeen();
    setHelpOpen(false);
  }, []);

  const pickPrompt = useCallback(
    (text: string) => {
      setDraft({ text, nonce: Date.now() });
      closeHelp();
    },
    [closeHelp],
  );

  const handleWorkspaceChanged = useCallback(() => {
    setWorkspaceVersion((v) => v + 1);
  }, []);

  const handleRunStarted = useCallback((runId: string, toolId: string) => {
    setExternalRun({ runId, toolId });
  }, []);

  return (
    <div className="app-shell">
      <TopBar onHelp={() => setHelpOpen(true)} />
      <WorkbenchLayout
        topLeft={<ReadOnlyViewsPane refreshToken={workspaceVersion} />}
        bottomLeft={<ToolsPane externalRun={externalRun} />}
        right={
          <AgentChatPane
            onRunStarted={handleRunStarted}
            onWorkspaceChanged={handleWorkspaceChanged}
            draft={draft}
          />
        }
      />
      {helpOpen && <HelpSplash onClose={closeHelp} onPickPrompt={pickPrompt} />}
    </div>
  );
}
