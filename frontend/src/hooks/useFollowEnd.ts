import { useCallback, useLayoutEffect, useRef } from "react";

const topOf = (el: Element) => el.getBoundingClientRect().top;

/** Keeps a scrolled element at its end while its content grows, unless the user has scrolled up to
 * read; at the end again, it goes on following. Give `ref` and `onScroll` to the element.
 * losesStart: children are taken away before the ones that the user reads, which stay where they
 * are. (The element needs `overflow-anchor: none`: some browsers do it too, Safari does not.) */
export function useFollowEnd<T extends HTMLElement>(losesStart = false) {
  const ref = useRef<T>(null);
  const following = useRef(true);
  const lastTop = useRef(0);
  /** The child at the top of what the user sees, and how far below the element's edge it is. */
  const reading = useRef<{ what: Element; at: number } | null>(null);

  const noteReading = (el: T) => {
    const top = topOf(el);
    let [from, to] = [0, el.children.length];
    while (from < to) {
      const middle = (from + to) >> 1;
      if (el.children[middle].getBoundingClientRect().bottom > top) to = middle;
      else from = middle + 1;
    }
    const what = el.children[from];
    reading.current = what ? { what, at: topOf(what) - top } : null;
  };

  // After each render, and before the browser paints: a scroll event never sees new content
  // without the scroll that belongs to it.
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    if (el.scrollHeight <= el.clientHeight) following.current = true; // emptied, for a new run
    if (following.current) el.scrollTop = el.scrollHeight;
    else if (losesStart && reading.current?.what.isConnected) {
      const scrolled = el.scrollTop - lastTop.current; // by the user; the event is still to come
      const moved = topOf(reading.current.what) - topOf(el) - reading.current.at + scrolled;
      // Only if it did: on a phone, setting it can end the scrolling that a flick has started.
      if (Math.abs(moved) >= 1) el.scrollTop += moved;
      if (scrolled) noteReading(el);
    } else if (losesStart) noteReading(el);
    lastTop.current = el.scrollTop;
  });

  const onScroll = useCallback(() => {
    const el = ref.current;
    if (!el) return;
    if (el.scrollHeight - el.scrollTop - el.clientHeight < 2) following.current = true;
    else if (el.scrollTop < lastTop.current) following.current = false;
    lastTop.current = el.scrollTop;
    if (losesStart) noteReading(el);
  }, [losesStart]);

  /** Go to the end with the next render, wherever the user is. */
  const follow = useCallback(() => {
    following.current = true;
  }, []);

  return { ref, onScroll, follow };
}
