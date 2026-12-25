import { useCallback, useEffect, useLayoutEffect, useRef } from "react";

const topOf = (el: Element) => el.getBoundingClientRect().top;
const isAtEnd = (el: Element) => el.scrollHeight - el.scrollTop - el.clientHeight < 2;

/** Keeps a scrolled element at its end while its content grows, unless the user has scrolled up to
 * read; at the end again, it goes on following. Give `ref` and `onScroll` to the element.
 * losesStart: children are taken away before the ones that the user reads, which stay where they
 * are. (The element needs `overflow-anchor: none`: some browsers do it too, Safari does not.) */
export function useFollowEnd<T extends HTMLElement>(losesStart = false) {
  const ref = useRef<T>(null);
  const following = useRef(true);
  const lastTop = useRef(0);
  const lastWidth = useRef(0);
  /** The child at the top of what the user sees, and how far below the element's edge it is. */
  const reading = useRef<{ what: Element; at: number } | null>(null);

  const noteTop = (el: T) => {
    // Not past the end, where Safari's elastic scrolling goes: coming back is not scrolling up.
    lastTop.current = Math.min(el.scrollTop, el.scrollHeight - el.clientHeight);
    lastWidth.current = el.clientWidth;
  };

  /** Since the last look. Higher up, but at the end: the content got shorter. With another width:
   * the lines wrap in other places, and some browsers scroll to keep the same text in view. */
  const userScrolledUp = (el: T) =>
    el.scrollTop < lastTop.current && !isAtEnd(el) && el.clientWidth === lastWidth.current;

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
    else if (userScrolledUp(el)) following.current = false; // just now, the event is still to come
    if (following.current) el.scrollTop = el.scrollHeight;
    else if (losesStart && reading.current?.what.isConnected) {
      const scrolled = el.scrollTop - lastTop.current; // by the user; the event is still to come
      const moved = topOf(reading.current.what) - topOf(el) - reading.current.at + scrolled;
      // Only if it did: on a phone, setting it can end the scrolling that a flick has started.
      if (Math.abs(moved) >= 1) el.scrollTop += moved;
      if (scrolled) noteReading(el);
    } else if (losesStart) noteReading(el);
    noteTop(el);
  });

  // A phone is turned, a pane gets wider: at the end before, at the end after.
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const resized = new ResizeObserver(() => {
      if (userScrolledUp(el)) following.current = false;
      if (!following.current) return;
      el.scrollTop = el.scrollHeight;
      noteTop(el);
    });
    resized.observe(el);
    return () => resized.disconnect();
  }, []);

  const onScroll = useCallback(() => {
    const el = ref.current;
    if (!el) return;
    if (isAtEnd(el)) following.current = true;
    else if (userScrolledUp(el)) following.current = false;
    noteTop(el);
    if (losesStart) noteReading(el);
  }, [losesStart]);

  /** Go to the end with the next render, wherever the user is. */
  const follow = useCallback(() => {
    following.current = true;
    lastTop.current = -Infinity; // a scroll up before this no longer counts
  }, []);

  return { ref, onScroll, follow };
}
