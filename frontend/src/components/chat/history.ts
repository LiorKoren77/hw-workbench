export type ApiMessage = { role: "user" | "assistant"; content: string };

/** How a reply ended; undefined while it goes on. */
export type Ending = "finished" | "stopped" | "failed";

export type ToolStep = {
  id: string;
  tool: string;
  args: Record<string, unknown>;
  runId?: string;
  /** "unfinished": the reply ended before the tool did. */
  status: "running" | "passed" | "failed" | "unfinished";
  summary?: string;
};

/** A reply as the agent gets it back with the next message. One that did not reach its end says so,
 * and which tool calls the page saw: otherwise the model takes what it announced for done, or does
 * it a second time. (When the connection is lost, a tool may have run without the page knowing.) */
export function replyForAgent(reply: { text: string; ending?: Ending; steps?: ToolStep[] }): string {
  const { text, ending, steps = [] } = reply;
  if (ending !== "stopped" && ending !== "failed") return text;
  const calls = steps.map(({ tool, args, status }) => {
    const path = typeof args.path === "string" ? ` ${JSON.stringify(args.path.slice(0, 200))}` : "";
    return `${tool}${path} (${status === "passed" ? "done" : status})`;
  });
  const note = [
    `[Note from the page: ${ending === "stopped" ? "the user stopped this reply" : "this reply failed"} before its end.`,
    calls.length ? `The page saw these tool calls: ${calls.join(", ")}.` : "The page saw no tool call.",
    "Do not take anything else that it announced for done.]",
  ].join(" ");
  return text ? `${text}\n\n${note}` : note;
}

// The server gives the model less than this and tells the model and the user what is missing
// (fit_history in backend/app/agent/agent_controller.py). These limits keep a request far below
// the size the server refuses (2 MB), so a chat never gets stuck, however long it is.
const MAX_MESSAGES = 300;
const MAX_CHARS = 200_000;
// Over the lengths at which the server shortens or replaces an old message, so it still does.
const MAX_OLD_CHARS = 60_000;

function shorten(text: string): string {
  if (text.length <= MAX_OLD_CHARS) return text;
  return `${text.slice(0, MAX_OLD_CHARS / 2)}\n[...]\n${text.slice(-MAX_OLD_CHARS / 2)}`;
}

/** The body of a chat request: the newest messages (the last one always, as it is), and how many
 * older ones are not in it. */
export function chatRequest(chat: ApiMessage[]): { messages: ApiMessage[]; left_out: number } {
  const messages: ApiMessage[] = [];
  let chars = 0;
  for (const { role, content } of chat.slice(-MAX_MESSAGES).reverse()) {
    // Well formed: the server refuses half a surrogate pair, from a paste or from the cut.
    const text = (messages.length ? shorten(content) : content).toWellFormed();
    chars += text.length;
    if (messages.length && chars > MAX_CHARS) break;
    messages.push({ role, content: text });
  }
  messages.reverse();
  return { messages, left_out: chat.length - messages.length };
}

/** What to tell the user when the agent does not get the whole chat. */
export function historyNote(leftOut: number, shortened: number): string {
  const parts = [];
  if (leftOut) parts.push(`no longer gets its first ${leftOut === 1 ? "message" : `${leftOut} messages`}`);
  if (shortened) parts.push(`gets only the start and the end of ${shortened} long ${shortened === 1 ? "message" : "messages"}`);
  return `This chat is long: the agent ${parts.join(", and ")}. Repeat what it still needs to know.`;
}
