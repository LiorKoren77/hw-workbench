import { useCallback, useLayoutEffect, useRef } from "react";

const topOf = (el: Element) => el.getBoundingClientRect().top;

/** Keeps a scrolled element at its end while its content grows, unless the user has scrolled up to
 * read; at the end again, it goes on following. What the user reads stays where it is, also when
 * something above it is taken away. Give `ref` and `onScroll` to the element. */
export function useFollowEnd<T extends HTMLElement>() {
  const ref = useRef<T>(null);
  const following = useRef(true);
  const lastTop = useRef(0);
  /** What is at the top of the element, and how far below its edge. */
  const reading = useRef<{ what: Element; at: number } | null>(null);

  const noteReading = (el: T) => {
    const { left, top } = el.getBoundingClientRect();
    const what = document.elementFromPoint(left + 12, top + 12);
    reading.current = what && what !== el && el.contains(what) ? { what, at: topOf(what) - top } : null;
  };

  // After each render, and before the browser paints: a scroll event never sees new content
  // without the scroll that belongs to it.
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    if (el.scrollHeight <= el.clientHeight) following.current = true; // emptied, for a new run
    if (following.current) el.scrollTop = el.scrollHeight;
    else if (reading.current?.what.isConnected) el.scrollTop += topOf(reading.current.what) - topOf(el) - reading.current.at;
    else noteReading(el);
    lastTop.current = el.scrollTop;
  });

  const onScroll = useCallback(() => {
    const el = ref.current;
    if (!el) return;
    if (el.scrollHeight - el.scrollTop - el.clientHeight < 2) following.current = true;
    else if (el.scrollTop < lastTop.current) following.current = false;
    lastTop.current = el.scrollTop;
    noteReading(el);
  }, []);

  /** Go to the end with the next render, wherever the user is. */
  const follow = useCallback(() => {
    following.current = true;
  }, []);

  return { ref, onScroll, follow };
}
