export const API_BASE: string =
  import.meta.env.VITE_API_BASE ?? (import.meta.env.DEV ? "http://localhost:8000" : "");

export const WS_BASE: string =
  import.meta.env.VITE_WS_BASE ??
  (import.meta.env.DEV
    ? "ws://localhost:8000"
    : `${location.protocol === "https:" ? "wss" : "ws"}://${location.host}`);
