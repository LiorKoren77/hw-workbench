// src/App.tsx
import { useCallback, useState } from "react";
import { TopBar } from "./components/layout/TopBar";
import { HelpSplash } from "./components/layout/HelpSplash";
import { helpAlreadySeen, markHelpSeen } from "./components/layout/helpSeen";
import { PaneBoundary } from "./components/layout/PaneBoundary";
import { WorkbenchLayout, type NarrowView } from "./components/layout/WorkbenchLayout";
import { ReadOnlyViewsPane } from "./components/views/ReadOnlyViewsPane";
import { ToolsPane } from "./components/tools/ToolsPane";
import { AgentChatPane } from "./components/chat/AgentChatPane";

export interface ExternalRunTrigger {
  runId: string;
  toolId: string;
  /** The user clicked its badge; otherwise the agent has just started it. */
  asked: boolean;
}

export default function App() {
  const [workspaceVersion, setWorkspaceVersion] = useState(0);
  const [externalRun, setExternalRun] = useState<ExternalRunTrigger | null>(
    null,
  );

  // What a narrow screen shows; a wide one shows everything.
  const [narrowView, setNarrowView] = useState<NarrowView>("chat");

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
      setNarrowView("chat");
      closeHelp();
    },
    [closeHelp],
  );

  const handleWorkspaceChanged = useCallback(() => {
    setWorkspaceVersion((v) => v + 1);
  }, []);

  const handleRunStarted = useCallback((runId: string, toolId: string) => {
    setExternalRun({ runId, toolId, asked: false });
  }, []);

  const handleShowRun = useCallback((runId: string, toolId: string) => {
    setExternalRun({ runId, toolId, asked: true });
    setNarrowView("tools");
  }, []);

  return (
    <>
      {/* inert: while the Help dialog is open, the keyboard stays in it. */}
      <div className="app-shell" inert={helpOpen}>
        <TopBar onHelp={() => setHelpOpen(true)} />
        <WorkbenchLayout
          narrowView={narrowView}
          onNarrowView={setNarrowView}
          topLeft={
            <PaneBoundary name="The explorer">
              <ReadOnlyViewsPane refreshToken={workspaceVersion} />
            </PaneBoundary>
          }
          bottomLeft={
            <PaneBoundary name="The tools pane">
              <ToolsPane externalRun={externalRun} onRunEnded={handleWorkspaceChanged} />
            </PaneBoundary>
          }
          right={
            <PaneBoundary name="The chat">
              <AgentChatPane
                onRunStarted={handleRunStarted}
                onShowRun={handleShowRun}
                onWorkspaceChanged={handleWorkspaceChanged}
                draft={draft}
              />
            </PaneBoundary>
          }
        />
      </div>
      {helpOpen && <HelpSplash onClose={closeHelp} onPickPrompt={pickPrompt} />}
    </>
  );
}
