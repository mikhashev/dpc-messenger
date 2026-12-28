// The names the window shows nodes under. A connected peer is named by its connection; one that
// is offline keeps the name the peer cache holds, so a lost connection does not turn it into an id.

import type { CachedPeerRow } from './cachedPeers';

export interface NamedPeer {
  node_id: string;
  name?: string | null;
  display_name?: string | null;
}

export interface NodeNames {
  selfId?: string | null;
  selfName?: string | null;
  connected?: NamedPeer[] | null;
  cached?: CachedPeerRow[] | null;
}

/** node id -> `name | node id`, or the id alone for a connected peer nobody has named. A node this
 * one never met is absent, and the caller shows its id. */
export function peerDisplayNameMap({ selfId, selfName, connected, cached }: NodeNames): Map<string, string> {
  const names = new Map<string, string>();
  const put = (id: string, name?: string | null): boolean => {
    const word = (name ?? '').trim();
    if (word) names.set(id, `${word} | ${id}`);
    return !!word;
  };
  for (const row of cached ?? []) put(row.node_id, row.display_name);
  for (const peer of connected ?? []) {
    if (!put(peer.node_id, peer.name || peer.display_name) && !names.has(peer.node_id)) {
      names.set(peer.node_id, peer.node_id);
    }
  }
  if (selfId) put(selfId, selfName);
  return names;
}

/** Changes when the peer cache may hold other names than the window has read: a peer came, left or
 * was renamed, or the cache grew or shrank. '' while there is no status to read it for. */
export function cachedNamesKey(
  status: { peer_info?: NamedPeer[] | null; cached_peers_count?: number } | null | undefined,
): string {
  if (!status) return '';
  const peers = (status.peer_info ?? []).map((p) => [p.node_id, p.name || p.display_name || '']);
  peers.sort((a, b) => (a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0));
  return JSON.stringify([status.cached_peers_count ?? 0, peers]);
}

/** The members of a group with no connection now. */
export function offlineMembersOf(
  members: string[] | null | undefined,
  status: Parameters<typeof isOffline>[1],
): string[] {
  return (members ?? []).filter((id) => isOffline(id, status));
}

/** True for another node with no connection now. Without a status nothing is said to be offline. */
export function isOffline(
  nodeId: string,
  status: { node_id?: string; peer_info?: NamedPeer[] | null } | null | undefined,
): boolean {
  if (!status || nodeId === status.node_id) return false;
  return !(status.peer_info ?? []).some((p) => p.node_id === nodeId);
}
