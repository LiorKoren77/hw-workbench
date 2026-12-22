// src/components/layout/TopBar.tsx

// The public write-up (architecture, AI agent, security, deployment), published with GitHub Pages.
export const INFO_URL = "https://liorkoren77.github.io/hw-workbench/index.html";

export function TopBar({ onHelp }: { onHelp: () => void }) {
  return (
    <header className="top-bar">
      <span className="top-bar-title">HW Workbench</span>
      <nav className="top-bar-actions">
        <button
          className="top-bar-link"
          onClick={onHelp}
          title="What the agent can do, with example prompts"
        >
          ? Help
        </button>
        <a
          className="top-bar-link"
          href={INFO_URL}
          target="_blank"
          rel="noopener noreferrer"
          title="Architecture, AI agent, security and deployment (opens in a new tab)"
        >
          ⓘ Info
        </a>
      </nav>
    </header>
  );
}
