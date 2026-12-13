/** A path as compared: trimmed, `\` read as `/`, no trailing separator (a bare root stays
 *  `/`), and case-folded when it is a Windows path. The stored text is never changed. */
function folderKey(s: string): string | null {
  const text = s.trim();
  if (!text) return null;
  const windows = /^[A-Za-z]:/.test(text) || text.includes('\\');
  let key = text.replace(/\\/g, '/').replace(/\/+$/, '');
  if (!key) key = '/';
  return windows ? key.toLowerCase() : key;
}

function sameFolder(a: string, b: string): boolean {
  const ka = folderKey(a);
  return ka !== null && ka === folderKey(b);
}

/** Append a picked folder unless it is empty, null or already listed. */
export function appendPickedPath(
  list: string[] | undefined,
  picked: unknown,
): { list: string[]; added: boolean } {
  const current = list ?? [];
  if (typeof picked !== 'string' || !picked.trim()) return { list: current, added: false };
  if (current.some((p) => p && sameFolder(p, picked))) return { list: current, added: false };
  return { list: [...current, picked], added: true };
}
