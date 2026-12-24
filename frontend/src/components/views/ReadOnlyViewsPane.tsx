import { useEffect, useState } from "react";
import { useWorkspace } from "../../hooks/useWorkspace";
import { ExplorerView } from "./ExplorerView";
import { SchemaView } from "./SchemaView";
import { visibleText } from "./visibleText";

type ViewTab = "explorer" | "schema";

export interface ReadOnlyViewsPaneProps {
  refreshToken?: number;
}

export function ReadOnlyViewsPane({ refreshToken = 0 }: ReadOnlyViewsPaneProps) {
  const [tab, setTab] = useState<ViewTab>("explorer");
  const { tree, treeError, schema, selectedFile, fileError, refresh, openFile } = useWorkspace();
  // Shown above the view, which stays as it was.
  const errors =
    tab === "explorer"
      ? [treeError, fileError]
      : [schema.error && schema.spec ? `${schema.error}. Below is the spec that was loaded before.` : schema.error];

  useEffect(() => {
    if (refreshToken === 0) return;
    void refresh();
  }, [refreshToken, refresh]);

  return (
    <section className="pane-section">
      <div className="tab-bar">
        <div className="tabs">
          <button
            className={tab === "explorer" ? "tab active" : "tab"}
            aria-pressed={tab === "explorer"}
            onClick={() => setTab("explorer")}
          >
            Explorer
          </button>
          <button
            className={tab === "schema" ? "tab active" : "tab"}
            aria-pressed={tab === "schema"}
            onClick={() => setTab("schema")}
          >
            Schema
          </button>
        </div>
        <button className="tab" onClick={() => void refresh(true)}>
          ↻ Refresh
        </button>
      </div>
      {errors.map((error, i) => error && <div key={i} className="error-text" role="alert">{visibleText(error)}</div>)}
      <div className="view-body">
        {tab === "explorer" ? (
          (tree || !treeError) && (
            <ExplorerView
              tree={tree}
              selectedFile={selectedFile}
              onSelectFile={(p) => void openFile(p)}
            />
          )
        ) : schema.spec ? (
          <SchemaView schema={schema.spec} />
        ) : (
          !schema.error && <div className="muted">Loading the spec...</div>
        )}
      </div>
    </section>
  );
}
