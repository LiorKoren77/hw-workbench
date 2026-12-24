import { useCallback, useLayoutEffect, useRef } from "react";

/** Keeps a scrolled element at its end while its content grows, unless the user has scrolled up to
 * read; at the end again, it goes on following. Give `ref` and `onScroll` to the element. */
export function useFollowEnd<T extends HTMLElement>() {
  const ref = useRef<T>(null);
  const following = useRef(true);
  const lastTop = useRef(0);

  // After each render, and before the browser paints: a scroll event never sees new content
  // without the scroll that belongs to it.
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    if (el.scrollHeight <= el.clientHeight) following.current = true; // emptied, for a new run
    if (following.current) el.scrollTop = el.scrollHeight;
    lastTop.current = el.scrollTop;
  });

  const onScroll = useCallback(() => {
    const el = ref.current;
    if (!el) return;
    if (el.scrollHeight - el.scrollTop - el.clientHeight < 2) following.current = true;
    else if (el.scrollTop < lastTop.current) following.current = false;
    lastTop.current = el.scrollTop;
  }, []);

  /** Go to the end with the next render, wherever the user is. */
  const follow = useCallback(() => {
    following.current = true;
  }, []);

  return { ref, onScroll, follow };
}
