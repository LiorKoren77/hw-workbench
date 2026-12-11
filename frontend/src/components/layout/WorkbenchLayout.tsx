// src/components/layout/WorkbenchLayout.tsx
import { useRef, useState } from "react";
import type { KeyboardEvent, PointerEvent, ReactNode } from "react";

interface Props {
  topLeft: ReactNode;
  bottomLeft: ReactNode;
  right: ReactNode;
}

const MIN_SHARE = 0.1;
const MAX_SHARE = 0.9;
const clamp = (v: number) => Math.min(MAX_SHARE, Math.max(MIN_SHARE, v));

export function WorkbenchLayout({ topLeft, bottomLeft, right }: Props) {
  // Share of the left column's height taken by the top pane (0..1).
  const [topShare, setTopShare] = useState(0.5);
  const [dragging, setDragging] = useState(false);
  const columnRef = useRef<HTMLDivElement>(null);

  const onPointerDown = (e: PointerEvent<HTMLDivElement>) => {
    e.currentTarget.setPointerCapture(e.pointerId);
    setDragging(true);
  };

  const onPointerMove = (e: PointerEvent<HTMLDivElement>) => {
    if (!dragging || !columnRef.current) return;
    const rect = columnRef.current.getBoundingClientRect();
    setTopShare(clamp((e.clientY - rect.top) / rect.height));
  };

  const onPointerUp = () => setDragging(false);

  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key === "ArrowUp") setTopShare((s) => clamp(s - 0.05));
    else if (e.key === "ArrowDown") setTopShare((s) => clamp(s + 0.05));
    else return;
    e.preventDefault();
  };

  return (
    <div className="workbench-grid">
      <div
        className="left-column"
        ref={columnRef}
        style={{
          gridTemplateRows: `minmax(0, ${topShare}fr) 6px minmax(0, ${1 - topShare}fr)`,
        }}
      >
        <div className="left-top">{topLeft}</div>
        <div
          className={dragging ? "splitter dragging" : "splitter"}
          role="separator"
          aria-orientation="horizontal"
          aria-label="Resize panes"
          aria-valuenow={Math.round(topShare * 100)}
          tabIndex={0}
          onPointerDown={onPointerDown}
          onPointerMove={onPointerMove}
          onPointerUp={onPointerUp}
          onPointerCancel={onPointerUp}
          onKeyDown={onKeyDown}
        />
        <div className="left-bottom">{bottomLeft}</div>
      </div>
      <div className="right-column">{right}</div>
    </div>
  );
}
