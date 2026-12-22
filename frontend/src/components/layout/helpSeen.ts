// src/components/layout/helpSeen.ts

// Shown once per browser on the first visit; the top bar's Help button reopens it.
export const HELP_SEEN_KEY = "hwwb.helpSeen";

export function helpAlreadySeen(): boolean {
  try {
    return localStorage.getItem(HELP_SEEN_KEY) === "1";
  } catch {
    return false; // storage blocked: show it, harmless
  }
}

export function markHelpSeen(): void {
  try {
    localStorage.setItem(HELP_SEEN_KEY, "1");
  } catch {
    /* storage blocked: the splash just shows again next visit */
  }
}
