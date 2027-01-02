import { useEffect, useRef, useState } from "react";
import { API_BASE } from "../../services/config";
import { useFollowEnd } from "../../hooks/useFollowEnd";
import { chatRequest, historyNote, replyForAgent, type Ending, type ToolStep } from "./history";

// Tools that change files in the explorer: the tree is re-fetched as soon as one succeeds.
// bsc_compile writes rtl_gen/<module>.v. The tree is also re-fetched once when a reply
// ends, if a tool started after the last re-fetch: files other tools leave
// (verilator_sim's dump.fst, ...), failed runs, and runs stopped before their end.
const FILE_MUTATING_TOOLS = new Set(["edit_file", "write_file", "write_test", "soc_generator", "bsc_compile"]);

const STEP_ICONS = { running: "⏳", passed: "✅", failed: "❌", unfinished: "⏹" };

const MAX_INPUT_ROWS = 8;

// Stop takes the place of Send: a click this soon after is the second one of a double click on Send.
const DOUBLE_CLICK_MS = 500;

type ChatItem = {
  role: "user" | "agent";
  text: string;
  isGreeting?: boolean;
  steps?: ToolStep[];
  note?: string;
  error?: string;
  ending?: Ending;
};

export interface AgentChatPaneProps {
  /** Optional hook: attach your existing /ws/runs/{runId} viewer when the agent starts an EDA run */
  onRunStarted?: (runId: string, toolId: string) => void;
  /** Optional hook: the user clicked the badge of a run, to see its output */
  onShowRun?: (runId: string, toolId: string) => void;
  /** Optional hook: re-fetch workspace file tree & open editor file after inline .sv/.py edits */
  onWorkspaceChanged?: () => void;
  /** Text to place in the input box (e.g. an example picked in the Help splash). */
  draft?: { text: string; nonce: number } | null;
}

export function AgentChatPane({ onRunStarted, onShowRun, onWorkspaceChanged, draft }: AgentChatPaneProps = {}) {
  const [input, setInput] = useState("");
  const [loading, setLoading] = useState(false);
  const [messages, setMessages] = useState<ChatItem[]>([
    {
      role: "agent",
      text: "HW Agent ready. Ask me to inspect the SoC or run a tool.",
      isGreeting: true,
    },
  ]);

  const abortRef = useRef<AbortController | null>(null);
  const sentAtRef = useRef(0);
  const inputRef = useRef<HTMLTextAreaElement | null>(null);
  const exampleRef = useRef<string | null>(null);
  const { ref: messagesRef, onScroll, follow } = useFollowEnd<HTMLDivElement>();

  // An example takes the place of the one picked before it, but goes below the user's own words.
  useEffect(() => {
    if (!draft) return;
    const example = exampleRef.current;
    exampleRef.current = draft.text;
    setInput((prev) => (!prev.trim() || prev === example ? draft.text : `${prev.trimEnd()}\n\n${draft.text}`));
    inputRef.current?.focus();
  }, [draft]);

  // Leaving the page mid-reply closes the stream.
  useEffect(() => () => abortRef.current?.abort(), []);

  const updateLastAgentMessage = (updater: (msg: ChatItem) => ChatItem) => {
    setMessages((prev) => {
      const next = [...prev];
      const lastIdx = next.length - 1;
      if (lastIdx >= 0 && next[lastIdx].role === "agent") {
        next[lastIdx] = updater(next[lastIdx]);
      }
      return next;
    });
  };

  const send = async () => {
    // Not trim(): the first line of pasted code keeps its indentation.
    const prompt = input.replace(/^\s*\n/, "").trimEnd();
    // abortRef is set synchronously, so a second Enter before React re-renders with
    // loading=true cannot start a second stream.
    if (!prompt || loading || abortRef.current) return;

    const userMsg: ChatItem = { role: "user", text: prompt };
    const historyForApi = [...messages, userMsg]
      .filter((m) => !m.isGreeting)
      .map((m) =>
        m.role === "agent"
          ? { role: "assistant" as const, content: replyForAgent(m) }
          : { role: "user" as const, content: m.text },
      )
      .filter((m) => m.content.trim().length > 0);

    // Append user turn + an in-progress agent placeholder for live tool steps
    setMessages((prev) => [...prev, userMsg, { role: "agent", text: "", steps: [] }]);
    setInput("");
    setLoading(true);
    follow();
    sentAtRef.current = performance.now();
    // Ready for the next message, except on a phone, where the keyboard would cover the reply.
    if (matchMedia("(pointer: coarse)").matches) inputRef.current?.blur();
    else inputRef.current?.focus();

    const controller = new AbortController();
    abortRef.current = controller;
    let refreshDue = false;
    let ending: Ending | undefined;
    let error: string | undefined;

    try {
      const res = await fetch(`${API_BASE}/api/agent/chat`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(chatRequest(historyForApi)),
        signal: controller.signal,
      });

      if (res.status === 413) {
        throw new Error("Your message is too long. Put long text in a workspace file and ask the agent to read it.");
      }
      if (!res.ok || !res.body) {
        throw new Error(`HTTP ${res.status}: ${await res.text()}`);
      }

      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;

        buffer += decoder.decode(value, { stream: true });
        const frames = buffer.split("\n\n");
        buffer = frames.pop() ?? "";

        for (const frame of frames) {
          const dataLine = frame
            .split("\n")
            .find((line) => line.startsWith("data: "));
          if (!dataLine) continue;

          const event = JSON.parse(dataLine.slice(6));

          if (event.type === "history") {
            const note = historyNote(event.left_out, event.shortened);
            updateLastAgentMessage((msg) => ({ ...msg, note }));
          } else if (event.type === "tool_start") {
            refreshDue = true;
            const stepId = `${event.step}-${event.tool}-${Date.now()}`;
            updateLastAgentMessage((msg) => ({
              ...msg,
              steps: [
                ...(msg.steps ?? []),
                {
                  id: stepId,
                  tool: event.tool,
                  args: event.args ?? {},
                  status: "running",
                },
              ],
            }));
          } else if (event.type === "run_started") {
            onRunStarted?.(event.run_id, event.tool);
            updateLastAgentMessage((msg) => {
              const steps = [...(msg.steps ?? [])];
              for (let i = steps.length - 1; i >= 0; i--) {
                if (steps[i].tool === event.tool && steps[i].status === "running") {
                  steps[i] = { ...steps[i], runId: event.run_id };
                  break;
                }
              }
              return { ...msg, steps };
            });
          } else if (event.type === "tool_end") {
            refreshDue = true;
            const ok = Boolean(event.result?.ok);
            const summary =
              event.result?.summary ||
              event.result?.error ||
              (event.result?.path ? `${event.result.path}` : "");

            updateLastAgentMessage((msg) => {
              const steps = [...(msg.steps ?? [])];
              for (let i = steps.length - 1; i >= 0; i--) {
                if (steps[i].tool === event.tool && steps[i].status === "running") {
                  steps[i] = {
                    ...steps[i],
                    status: ok ? "passed" : "failed",
                    summary,
                  };
                  break;
                }
              }
              return { ...msg, steps };
            });

            if (ok && FILE_MUTATING_TOOLS.has(event.tool)) {
              onWorkspaceChanged?.();
              refreshDue = false;
            }
          } else if (event.type === "thinking") {
            updateLastAgentMessage((msg) => ({
              ...msg,
              text: msg.text ? `${msg.text}\n\n${event.text}` : event.text,
            }));
          } else if (event.type === "message") {
            ending = "finished";
            updateLastAgentMessage((msg) => ({
              ...msg,
              text: msg.text ? `${msg.text}\n\n${event.text}` : event.text,
            }));
          } else if (event.type === "error") {
            ending = "failed";
            error = event.error;
          }
        }
      }
      if (!ending) {
        ending = "failed";
        error = "The connection ended before the reply was complete.";
      }
    } catch (err) {
      if ((err as Error).name === "AbortError") {
        ending ??= "stopped";
      } else if (!ending) {
        ending = "failed";
        error = (err as Error).message || "Agent request failed";
      }
    } finally {
      updateLastAgentMessage((msg) => ({
        ...msg,
        ending,
        error,
        steps: msg.steps?.map((s) => (s.status === "running" ? { ...s, status: "unfinished", summary: "not finished" } : s)),
      }));
      // Closes the stream if we stopped reading early (a malformed frame); a no-op once
      // it has ended.
      controller.abort();
      if (abortRef.current === controller) abortRef.current = null;
      setLoading(false);
      if (refreshDue) {
        onWorkspaceChanged?.();
      }
    }
  };

  const stop = () => {
    if (performance.now() - sentAtRef.current < DOUBLE_CLICK_MS) return;
    abortRef.current?.abort();
  };

  return (
    <aside className="chat-pane">
      <div className="pane-header">AI Hardware Agent</div>

      <div className="chat-messages" ref={messagesRef} onScroll={onScroll}>
        {messages.map((m, i) => (
          <div key={i} className={`msg msg-${m.role}`}>
            <strong>{m.role === "agent" ? "Agent" : "You"}:</strong>{" "}

            {m.note && <div style={{ opacity: 0.65, fontSize: "0.85em" }}>{m.note}</div>}
            {m.steps && m.steps.length > 0 && (
              <div className="agent-steps" style={{ margin: "6px 0", fontSize: "0.85em" }}>
                {m.steps.map((s) => (
                  <div key={s.id} className={`step-badge step-${s.status}`}>
                    <span>
                      {STEP_ICONS[s.status]}{" "}
                      <code>{s.tool}</code>
                    </span>
                    {s.runId && (
                      <button
                        type="button"
                        className="run-badge"
                        onClick={() => s.runId && onShowRun?.(s.runId, s.tool)}
                        title="View run output"
                      >
                        (#{s.runId})
                      </button>
                    )}
                    {s.summary && <span style={{ marginLeft: 6, opacity: 0.85 }}>— {s.summary}</span>}
                  </div>
                ))}
              </div>
            )}

            {m.text && <div style={{ whiteSpace: "pre-wrap" }}>{m.text}</div>}
            {m.error && (
              <div className="msg-error" style={{ color: "#e5534b", marginTop: 4 }}>
                Error: {m.error}
              </div>
            )}
            {m.ending === "stopped" && <div className="msg-stopped">Stopped before its end.</div>}
            {m.role === "agent" && !m.text && !m.ending && loading && i === messages.length - 1 && (
              <span style={{ opacity: 0.65 }}>Working...</span>
            )}
          </div>
        ))}
      </div>

      <div className="chat-input-row">
        <textarea
          ref={inputRef}
          rows={Math.min(MAX_INPUT_ROWS, input.split("\n").length)}
          value={input}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => {
            // Not the Enter that ends the composition of a word (an IME for Japanese, Chinese, ...).
            // Safari sends that one after the composition has ended, with the key code 229.
            if (e.key !== "Enter" || e.shiftKey || e.nativeEvent.isComposing || e.keyCode === 229) return;
            e.preventDefault();
            void send();
          }}
          enterKeyHint="send"
          title="Enter sends the message, Shift+Enter starts a new line"
          placeholder={loading ? "Agent is running..." : "Ask the agent..."}
        />
        {loading ? (
          <button onClick={stop}>Stop</button>
        ) : (
          <button onClick={send}>Send</button>
        )}
      </div>
    </aside>
  );
}
