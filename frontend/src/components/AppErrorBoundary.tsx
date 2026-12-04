import { Component, ErrorInfo, ReactNode } from "react";

type Props = { children: ReactNode };
type State = { error: Error | null };

/**
 * Last-resort UI boundary: a rendering error must never leave the operator or
 * the projector with a blank screen. The live broadcast itself is unaffected -
 * this only recovers the view.
 */
export class AppErrorBoundary extends Component<Props, State> {
  state: State = { error: null };

  static getDerivedStateFromError(error: Error): State {
    return { error };
  }

  componentDidCatch(error: Error, info: ErrorInfo): void {
    // eslint-disable-next-line no-console
    console.error("BAYAAN UI error", error, info.componentStack);
  }

  render(): ReactNode {
    if (this.state.error) {
      return (
        <div className="center">
          <h1>BAYAAN</h1>
          <p className="muted">
            Something went wrong displaying this screen. The broadcast itself is
            not affected.
          </p>
          <pre className="small muted">{this.state.error.message}</pre>
          <button
            className="btn btn-primary"
            onClick={() => location.reload()}
          >
            Reload
          </button>
        </div>
      );
    }
    return this.props.children;
  }
}
