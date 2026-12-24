import { useEffect, useRef, useState } from "react";
import { API_BASE } from "../../services/config";
import { chatRequest, historyNote } from "./history";

// Tools that change files in the explorer: the tree is re-fetched as soon as one succeeds.
// bsc_compile writes rtl_gen/<module>.v. The tree is also re-fetched once when a reply
// ends, if a tool started after the last re-fetch: files other tools leave
// (verilator_sim's dump.fst, ...), failed runs, and runs stopped before their end.
const FILE_MUTATING_TOOLS = new Set(["edit_file", "write_file", "soc_generator", "bsc_compile"]);

type ToolStep = {
  id: string;
  tool: string;
  args: Record<string, unknown>;
  runId?: string;
  status: "running" | "passed" | "failed";
  summary?: string;
};

type ChatItem = {
  role: "user" | "agent";
  text: string;
  isGreeting?: boolean;
  steps?: ToolStep[];
  note?: string;
  error?: string;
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
  const bottomRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (!draft) return;
    setInput(draft.text);
    inputRef.current?.focus();
  }, [draft]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages]);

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
    const prompt = input.trim();
    // abortRef is set synchronously, so a second Enter before React re-renders with
    // loading=true cannot start a second stream.
    if (!prompt || loading || abortRef.current) return;

    const userMsg: ChatItem = { role: "user", text: prompt };
    const historyForApi = [...messages, userMsg]
      .filter((m) => !m.isGreeting && m.text.trim().length > 0)
      .map((m) => ({
        role: m.role === "agent" ? ("assistant" as const) : ("user" as const),
        content: m.text,
      }));

    // Append user turn + an in-progress agent placeholder for live tool steps
    setMessages((prev) => [...prev, userMsg, { role: "agent", text: "", steps: [] }]);
    setInput("");
    setLoading(true);

    const controller = new AbortController();
    abortRef.current = controller;
    let refreshDue = false;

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
            updateLastAgentMessage((msg) => ({
              ...msg,
              text: msg.text ? `${msg.text}\n\n${event.text}` : event.text,
            }));
          } else if (event.type === "error") {
            updateLastAgentMessage((msg) => ({
              ...msg,
              error: event.error,
            }));
          }
        }
      }
    } catch (err) {
      if ((err as Error).name !== "AbortError") {
        updateLastAgentMessage((msg) => ({
          ...msg,
          error: (err as Error).message || "Agent request failed",
        }));
      }
    } finally {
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
    abortRef.current?.abort();
  };

  return (
    <aside className="chat-pane">
      <div className="pane-header">AI Hardware Agent</div>

      <div className="chat-messages">
        {messages.map((m, i) => (
          <div key={i} className={`msg msg-${m.role}`}>
            <strong>{m.role === "agent" ? "Agent" : "You"}:</strong>{" "}

            {m.note && <div style={{ opacity: 0.65, fontSize: "0.85em" }}>{m.note}</div>}
            {m.steps && m.steps.length > 0 && (
              <div className="agent-steps" style={{ margin: "6px 0", fontSize: "0.85em" }}>
                {m.steps.map((s) => (
                  <div key={s.id} className={`step-badge step-${s.status}`}>
                    <span>
                      {s.status === "running" ? "⏳" : s.status === "passed" ? "✅" : "❌"}{" "}
                      <code>{s.tool}</code>
                    </span>
                    {s.runId && (
                      <span
                        style={{ marginLeft: 6, opacity: 0.75, cursor: onShowRun ? "pointer" : "default" }}
                        onClick={() => s.runId && onShowRun?.(s.runId, s.tool)}
                        title="Click to view run output"
                      >
                        (#{s.runId})
                      </span>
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
            {m.role === "agent" && !m.text && !m.error && loading && i === messages.length - 1 && (
              <span style={{ opacity: 0.65 }}>Working...</span>
            )}
          </div>
        ))}
        <div ref={bottomRef} />
      </div>

      <div className="chat-input-row">
        <input
          ref={inputRef}
          value={input}
          disabled={loading}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && send()}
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
