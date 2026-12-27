// Which code a node runs, as text for the sidebar. A peer's value is what that peer
// says (`stated_code`, DPTP 1.26); the own node's comes from its backend's get_status.

declare const __WINDOW_COMMIT__: string;

export interface RunningCode {
  version?: string;
  commit?: string;
  /** Uncommitted changes in the backend's own files. */
  modified?: boolean;
}

/** The commit this window was started or built from; '' when unknown. */
export const windowCommit: string =
  typeof __WINDOW_COMMIT__ === 'undefined' ? '' : __WINDOW_COMMIT__;

/** `0.32.0 · 31f552a4 · modified`, or '' when nothing is known. */
export function codeLabel(code: RunningCode | null | undefined): string {
  if (!code) return '';
  // The backend's word when it has no VERSION file.
  const version = code.version === 'unknown' ? undefined : code.version;
  const parts = [version, code.commit?.slice(0, 8), code.modified ? 'modified' : undefined];
  return parts.filter(Boolean).join(' · ');
}

/** The tooltip of a connected peer's row: its id and what it says it runs. */
export function peerCodeTitle(peerId: string, code: RunningCode | null | undefined): string {
  const label = codeLabel(code);
  return label
    ? `${peerId}\nThis node says it runs ${label}. Its own word, not checked.`
    : `${peerId}\nThis node did not say which version it runs.`;
}

/** A line when the window and its backend come from two commits, else ''. */
export function windowMismatch(window: string, backend: RunningCode | null | undefined): string {
  if (!window || !backend?.commit || window === backend.commit) return '';
  return `This window was started from ${window.slice(0, 8)}, the backend from ${backend.commit.slice(0, 8)}. Restart the older one.`;
}
