import { Component, type ReactNode } from "react";

interface Props {
  /** As in "The chat stopped working". */
  name: string;
  children: ReactNode;
}

/** Keeps an error in one pane from taking the whole page, and the chat with it. */
export class PaneBoundary extends Component<Props, { error: Error | null }> {
  state = { error: null as Error | null };

  static getDerivedStateFromError(error: Error) {
    return { error };
  }

  render() {
    const { error } = this.state;
    if (!error) return this.props.children;
    return (
      <div className="pane-error" role="alert">
        <p>{`${this.props.name} stopped working: ${error.message}`}</p>
        <button className="run-btn" onClick={() => this.setState({ error: null })}>
          Open it again
        </button>
      </div>
    );
  }
}
