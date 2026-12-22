// src/components/layout/TopBar.tsx

// The public write-up (architecture, AI agent, security, deployment), published with GitHub Pages.
export const INFO_URL = "https://liorkoren77.github.io/hw-workbench/index.html";

export function TopBar() {
  return (
    <header className="top-bar">
      <span className="top-bar-title">HW Workbench</span>
      <a
        className="top-bar-link"
        href={INFO_URL}
        target="_blank"
        rel="noopener noreferrer"
        title="Architecture, AI agent, security and deployment (opens in a new tab)"
      >
        ⓘ Info
      </a>
    </header>
  );
}
