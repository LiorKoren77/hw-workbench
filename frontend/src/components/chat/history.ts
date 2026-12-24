export type ApiMessage = { role: "user" | "assistant"; content: string };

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
