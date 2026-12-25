// Characters that change the order in which the text around them is shown ("Trojan Source"): with
// them, a comment can look like code, or a file name hide its end. The agent may not write them
// (_REORDERING in backend/app/agent/policy.py, the same list), but a file can come another way.
const REORDERING = /[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]/g;

/** The text in the order it has, with a mark such as ⟨U+202E⟩ in the place of each of them. */
export function visibleText(text: string): string {
  return text.replace(REORDERING, (c) => `⟨U+${c.charCodeAt(0).toString(16).toUpperCase().padStart(4, "0")}⟩`);
}
