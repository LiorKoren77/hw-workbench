import { useState } from "react";
import type { FileNode } from "../../types/workspace";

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

  if (node.kind === "file") {
    const isSelected = node.path === selectedPath;
    return (
      <div
        className={isSelected ? "tree-file selected" : "tree-file"}
        onClick={() => onSelectFile(node.path)}
      >
        📄 {node.name}
      </div>
    );
  }

  return (
    <div className="tree-dir">
      <div
        className="tree-dir-name"
        onClick={() => setIsOpen((prev) => !prev)}
      >
        <span className="tree-chevron">{isOpen ? "▾" : "▸"}</span> 📁 {node.name}
      </div>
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
  const lines = content.replace(/\n$/, "").split("\n");
  return (
    <div className="code-view">
      <div className="code-header">{path}</div>
      <div className="code-body">
        <div className="line-numbers" aria-hidden="true">
          {lines.map((_, i) => (
            <div key={i}>{i + 1}</div>
          ))}
        </div>
        <pre className="code-text">{content.replace(/\n$/, "")}</pre>
      </div>
    </div>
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
