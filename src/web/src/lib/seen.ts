// The latest intake revision this browser has shown, per upload (localStorage; only revision
// numbers and upload ids, no document content). Used to mark revisions that arrived since.

const KEY = 'health-assist.intake-seen';
const MAX = 500;

function load(): Record<string, number> {
  try {
    const value: unknown = JSON.parse(window.localStorage.getItem(KEY) ?? '{}');
    return value && typeof value === 'object' ? value as Record<string, number> : {};
  } catch { return {}; }
}

/** The revision last shown for this upload, or null if it was never opened here. */
export function seenRevision(documentId: string): number | null {
  const value = load()[documentId];
  return typeof value === 'number' ? value : null;
}

export function markSeen(documentId: string, revision: number): void {
  try {
    const all = load();
    if (all[documentId] === revision) return;
    delete all[documentId];
    all[documentId] = revision;
    const keys = Object.keys(all);
    for (const key of keys.slice(0, Math.max(0, keys.length - MAX))) delete all[key];
    window.localStorage.setItem(KEY, JSON.stringify(all));
  } catch { /* storage unavailable: nothing is marked */ }
}
