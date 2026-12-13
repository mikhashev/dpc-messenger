/** Compare paths without a trailing separator; the stored text is never changed. */
function sameFolder(a: string, b: string): boolean {
  const trim = (s: string) => s.trim().replace(/[\\/]+$/, '');
  return trim(a) === trim(b);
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
