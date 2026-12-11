import { useEffect, useState } from "react";
import { useWorkspace } from "../../hooks/useWorkspace";
import { ExplorerView } from "./ExplorerView";
import { SchemaView } from "./SchemaView";

type ViewTab = "explorer" | "schema";

export interface ReadOnlyViewsPaneProps {
  refreshToken?: number;
}

export function ReadOnlyViewsPane({ refreshToken = 0 }: ReadOnlyViewsPaneProps) {
  const [tab, setTab] = useState<ViewTab>("explorer");
  const { tree, schema, selectedFile, error, refresh, openFile } = useWorkspace();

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
            onClick={() => setTab("explorer")}
          >
            Explorer
          </button>
          <button
            className={tab === "schema" ? "tab active" : "tab"}
            onClick={() => setTab("schema")}
          >
            Schema
          </button>
        </div>
        <button className="tab" onClick={() => void refresh()}>
          ↻ Refresh
        </button>
      </div>
      <div className="view-body">
        {error ? (
          <div className="error-text">{error}</div>
        ) : tab === "explorer" ? (
          <ExplorerView
            tree={tree}
            selectedFile={selectedFile}
            onSelectFile={(p) => void openFile(p)}
          />
        ) : (
          <SchemaView schema={schema} />
        )}
      </div>
    </section>
  );
}
