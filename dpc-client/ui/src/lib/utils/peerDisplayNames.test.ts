import { describe, it, expect } from 'vitest';
import { cachedNamesKey, isOffline, offlineMembersOf, peerDisplayNameMap } from './peerDisplayNames';

const SELF = 'dpc-node-aaaa';
const BOB = 'dpc-node-bbbb';
const NEVER_MET = 'dpc-node-cccc';

describe('peerDisplayNameMap', () => {
  it('a peer that went offline keeps its name', () => {
    const cached = [{ node_id: BOB, display_name: 'Bob' }];
    const online = peerDisplayNameMap({ connected: [{ node_id: BOB, name: 'Bob' }], cached });
    const offline = peerDisplayNameMap({ connected: [], cached });
    expect(online.get(BOB)).toBe(`Bob | ${BOB}`);
    expect(offline.get(BOB)).toBe(`Bob | ${BOB}`);
  });

  it('the name of the connection wins over the cached one', () => {
    const names = peerDisplayNameMap({
      connected: [{ node_id: BOB, name: 'Robert' }], cached: [{ node_id: BOB, display_name: 'Bob' }] });
    expect(names.get(BOB)).toBe(`Robert | ${BOB}`);
  });

  it('a connected peer that has not said its name yet is shown under the cached one, else its id', () => {
    const connected = [{ node_id: BOB, name: null }];
    expect(peerDisplayNameMap({ connected, cached: [{ node_id: BOB, display_name: 'Bob' }] }).get(BOB))
      .toBe(`Bob | ${BOB}`);
    expect(peerDisplayNameMap({ connected, cached: [] }).get(BOB)).toBe(BOB);
  });

  it('a cached peer with no name, or a blank one, and a node never met are absent', () => {
    for (const display_name of [null, undefined, '', '  ']) {
      expect(peerDisplayNameMap({ cached: [{ node_id: BOB, display_name }] }).has(BOB)).toBe(false);
    }
    expect(peerDisplayNameMap({ cached: [{ node_id: BOB, display_name: 'Bob' }] }).has(NEVER_MET)).toBe(false);
  });

  it('this node goes by its own profile, not by what a cache says of it', () => {
    const cached = [{ node_id: SELF, display_name: 'old me' }];
    expect(peerDisplayNameMap({ selfId: SELF, selfName: 'Me', cached }).get(SELF)).toBe(`Me | ${SELF}`);
  });
});

describe('cachedNamesKey', () => {
  const status = { cached_peers_count: 2, peer_info: [{ node_id: BOB, name: 'Bob' }, { node_id: SELF, name: 'A' }] };

  it('changes when a peer leaves, is renamed, or the cache changes its size', () => {
    const key = cachedNamesKey(status);
    expect(cachedNamesKey({ ...status, peer_info: [status.peer_info[1]] })).not.toBe(key);
    expect(cachedNamesKey({ ...status, peer_info: [{ node_id: BOB, name: 'Rob' }, status.peer_info[1]] })).not.toBe(key);
    expect(cachedNamesKey({ ...status, cached_peers_count: 1 })).not.toBe(key);
  });

  it('stays when the same peers come in another order, and is empty without a status', () => {
    expect(cachedNamesKey({ ...status, peer_info: [...status.peer_info].reverse() })).toBe(cachedNamesKey(status));
    expect(cachedNamesKey(null)).toBe('');
    expect(cachedNamesKey({})).not.toBe('');
  });
});

describe('isOffline', () => {
  const status = { node_id: SELF, peer_info: [{ node_id: BOB }] };

  it('is said of another node with no connection, never of this one or a connected one', () => {
    expect(isOffline(NEVER_MET, status)).toBe(true);
    expect(isOffline(BOB, status)).toBe(false);
    expect(isOffline(SELF, status)).toBe(false);
  });

  it('is not said before a status arrived', () => {
    expect(isOffline(BOB, null)).toBe(false);
    expect(offlineMembersOf([SELF, BOB, NEVER_MET], null)).toEqual([]);
  });

  it('names the members of a group that are away', () => {
    expect(offlineMembersOf([SELF, BOB, NEVER_MET], status)).toEqual([NEVER_MET]);
    expect(offlineMembersOf(undefined, status)).toEqual([]);
  });
});
