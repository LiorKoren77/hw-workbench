import { useState } from "react";
import type { FileNode } from "../../types/workspace";
import { visibleText } from "./visibleText";

interface Props {
  tree: FileNode | null;
  selectedFile: { path: string; content: string } | null;
  onSelectFile: (path: string) => void;
}

function TreeNode({
  node,
  selectedPath,
  onSelectFile,
  defaultOpen = true,
}: {
  node: FileNode;
  selectedPath?: string;
  onSelectFile: (path: string) => void;
  defaultOpen?: boolean;
}) {
  const [isOpen, setIsOpen] = useState(defaultOpen);
  const name = visibleText(node.name);

  if (node.kind === "file") {
    const isSelected = node.path === selectedPath;
    return (
      <button
        type="button"
        className={isSelected ? "tree-file selected" : "tree-file"}
        aria-current={isSelected}
        onClick={() => onSelectFile(node.path)}
      >
        <span aria-hidden="true">📄</span> {name}
      </button>
    );
  }

  return (
    <div className="tree-dir">
      <button
        type="button"
        className="tree-dir-name"
        aria-expanded={isOpen}
        onClick={() => setIsOpen((prev) => !prev)}
      >
        <span aria-hidden="true">
          <span className="tree-chevron">{isOpen ? "▾" : "▸"}</span> 📁
        </span>{" "}
        {name}
      </button>
      {isOpen && (
        <div className="tree-children">
          {node.children.map((child) => (
            <TreeNode
              key={child.path}
              node={child}
              selectedPath={selectedPath}
              onSelectFile={onSelectFile}
              defaultOpen={false}
            />
          ))}
        </div>
      )}
    </div>
  );
}

function CodeView({ path, content }: { path: string; content: string }) {
  // Drop the trailing newline so a file ending in "\n" doesn't show an extra numbered line.
  const text = content.replace(/\n$/, "");
  const shown = visibleText(text);
  return (
    <>
      {shown !== text && (
        <div className="code-warning" role="note">
          This file has hidden characters that change the order in which the text around them is
          shown. Each one is shown here as a mark, such as ⟨U+202E⟩.
        </div>
      )}
      <div className="code-view">
        <div className="code-header">{visibleText(path)}</div>
        <div className="code-body">
          <div className="line-numbers" aria-hidden="true">
            {text.split("\n").map((_, i) => (
              <div key={i}>{i + 1}</div>
            ))}
          </div>
          <pre className="code-text">{shown}</pre>
        </div>
      </div>
    </>
  );
}

export function ExplorerView({ tree, selectedFile, onSelectFile }: Props) {
  if (!tree) return <div className="muted">Loading workspace...</div>;

  return (
    <div className="explorer-split">
      <div className="explorer-tree">
        <TreeNode
          node={tree}
          selectedPath={selectedFile?.path}
          onSelectFile={onSelectFile}
          defaultOpen={true}
        />
      </div>
      <div className="file-preview">
        {selectedFile ? (
          <CodeView path={selectedFile.path} content={selectedFile.content} />
        ) : (
          <div className="muted">Select a file to inspect (read-only).</div>
        )}
      </div>
    </div>
  );
}
