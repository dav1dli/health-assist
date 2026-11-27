// Render-error containment: a chart or card that throws while rendering shows an inline error
// instead of unmounting the whole app. `resetKey` clears the error when the input changes
// (another period, source or route).

import { AlertTriangle } from 'lucide-react';
import { Component, type ErrorInfo, type ReactNode } from 'react';

type Props = { children: ReactNode; label?: string; resetKey?: unknown };
type State = { error: Error | null; key: unknown };

export class ErrorBoundary extends Component<Props, State> {
  state: State = { error: null, key: this.props.resetKey };

  static getDerivedStateFromError(error: unknown): Partial<State> {
    return { error: error instanceof Error ? error : new Error(String(error)) };
  }

  static getDerivedStateFromProps(props: Props, state: State): Partial<State> | null {
    return Object.is(props.resetKey, state.key) ? null : { key: props.resetKey, error: null };
  }

  componentDidCatch(error: unknown, info: ErrorInfo) {
    // Kept in the browser console for diagnosis; no data values are logged.
    console.error(`${this.props.label ?? 'View'} failed to render`, error, info.componentStack);
  }

  render() {
    if (!this.state.error) return this.props.children;
    return <div className="banner banner-error chart-error" role="alert">
      <AlertTriangle size={16} aria-hidden/>
      <div><strong>{this.props.label ? `${this.props.label} could not be drawn.` : 'This part of the page could not be shown.'}</strong>{' '}
        <span>{this.state.error.message}</span></div>
      <button type="button" className="button small" onClick={() => this.setState({ error: null })}>Try again</button>
    </div>;
  }
}
