import { describe, expect, it } from 'vitest';
import editor from './FirewallEditor.svelte?raw';
import {
  MUSIC_PEER_WAIT_S_DEFAULT,
  MUSIC_STEP_CHOICES,
  adapterChoices,
  defaultMusicRules,
  linesToList,
  musicRulesForForm,
  parsePeerWait,
  peerWaitProblem,
  toggleListed,
} from './musicSharing';

describe('musicRulesForForm', () => {
  it('shows an absent section as off with the defaults', () => {
    expect(musicRulesForForm(undefined)).toEqual({
      enabled: false, allow_nodes: [], allow_groups: [], steps: [], adapters: [], peer_wait_s: 1800,
    });
    expect(musicRulesForForm(null)).toEqual(defaultMusicRules());
  });

  it('treats a non-object section like an absent one', () => {
    expect(musicRulesForForm([])).toEqual(defaultMusicRules());
    expect(musicRulesForForm('on')).toEqual(defaultMusicRules());
  });

  it('round-trips an existing section unchanged, unknown keys included', () => {
    const section = {
      _comment: 'kept', enabled: true, allow_nodes: ['dpc-node-a'], allow_groups: ['friends'],
      steps: ['yue2.synth'], adapters: ['inst'], peer_wait_s: 600, extra: { a: 1 },
    };
    expect(JSON.parse(JSON.stringify(musicRulesForForm(section)))).toEqual(section);
  });

  it('round-trips a section with only some keys by filling the rest with defaults', () => {
    expect(musicRulesForForm({ enabled: true })).toEqual({ ...defaultMusicRules(), enabled: true });
  });

  it('keeps an unknown step name so Save reports it instead of dropping it', () => {
    expect(musicRulesForForm({ steps: ['yue2.synth', 'nope'] }).steps).toEqual(['yue2.synth', 'nope']);
  });

  it('keeps a bad peer_wait_s as typed and a missing one at the default', () => {
    expect(musicRulesForForm({ peer_wait_s: 'x' }).peer_wait_s).toBe('x');
    expect(musicRulesForForm({}).peer_wait_s).toBe(MUSIC_PEER_WAIT_S_DEFAULT);
  });

  it('reads enabled only when it is exactly true', () => {
    expect(musicRulesForForm({ enabled: 'true' }).enabled).toBe(false);
    expect(musicRulesForForm({ enabled: 1 }).enabled).toBe(false);
  });
});

describe('toggleListed', () => {
  it('adds a name once and removes it', () => {
    expect(toggleListed(['a'], 'b', true)).toEqual(['a', 'b']);
    expect(toggleListed(['a', 'b'], 'b', true)).toEqual(['a', 'b']);
    expect(toggleListed(['a', 'b'], 'a', false)).toEqual(['b']);
    expect(toggleListed([], 'a', false)).toEqual([]);
  });
});

describe('linesToList', () => {
  it('trims, drops empty lines and repeats', () => {
    expect(linesToList('  a \n\nb\na\n')).toEqual(['a', 'b']);
    expect(linesToList('   ')).toEqual([]);
  });
});

describe('parsePeerWait', () => {
  it('accepts whole seconds above 0', () => {
    expect(parsePeerWait(1800)).toBe(1800);
    expect(parsePeerWait(1)).toBe(1);
    expect(parsePeerWait('600')).toBe(600);
  });
  it('refuses zero, negative, fractional, empty and non-numbers', () => {
    for (const bad of [0, -5, 1.5, null, undefined, '', ' ', 'abc', true, NaN, Infinity]) {
      expect(parsePeerWait(bad)).toBeNull();
      expect(peerWaitProblem(bad)).not.toBe('');
    }
    expect(peerWaitProblem(30)).toBe('');
  });
});

describe('adapterChoices', () => {
  const caps: any = { engines: { yue2: { adapters: [
    { name: 'voice-b', kind: 'voice' }, { name: 'inst', kind: 'instrumental' }, { name: 'voice-a', kind: 'voice' },
  ] } } };

  it('keeps the instrumental adapter apart and voices unticked unless listed', () => {
    const c = adapterChoices(caps, ['inst']);
    expect(c.reported).toBe(true);
    expect(c.instrumental).toEqual([{ name: 'inst', listed: true }]);
    expect(c.voice).toEqual([{ name: 'voice-a', listed: false }, { name: 'voice-b', listed: false }]);
  });

  it('ticks a voice adapter already listed, and shows a listed name the report lacks', () => {
    const c = adapterChoices(caps, ['voice-b', 'gone']);
    expect(c.voice.map(v => [v.name, v.listed])).toEqual([['gone', true], ['voice-a', false], ['voice-b', true]]);
  });

  it('falls back (reported false) when the report names no adapter', () => {
    expect(adapterChoices(null, ['x']).reported).toBe(false);
    expect(adapterChoices({ engines: { yue2: { adapters: [] } } } as any, []).reported).toBe(false);
    expect(adapterChoices(undefined, ['x']).voice).toEqual([{ name: 'x', listed: true }]);
  });
});

describe('MUSIC_STEP_CHOICES', () => {
  it('lists the eight steps and marks only yue2.synth as remote', () => {
    expect(MUSIC_STEP_CHOICES).toHaveLength(8);
    expect(MUSIC_STEP_CHOICES.filter(s => s.remote).map(s => s.name)).toEqual(['yue2.synth']);
  });
});

describe('the Firewall editor block', () => {
  it('writes block 8 with every control, and builds the section from the helper when editing starts', () => {
    expect(editor).toContain('8. Music Sharing (remote music engines)');
    for (const id of ['music-enabled', 'music-allow-nodes', 'music-allow-groups', 'music-adapters', 'music-peer-wait-s']) {
      expect(editor).toContain(`id="${id}"`);
    }
    expect(editor).toContain('MUSIC_STEP_CHOICES');
    expect(editor).toContain('editedRules.music = musicRulesForForm(editedRules.music);');
    expect(editor).toContain('Voice adapters (for local listening only)');
  });
});
