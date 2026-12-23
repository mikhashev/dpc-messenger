// The `music` section of privacy_rules.json as the Firewall editor shows it (ADR-054).
// The shape mirrors firewall.py `_parse_music_settings` and the music checks in `validate_config`.

import type { MusicCapabilities } from '$lib/utils/musicCreate';

export const MUSIC_PEER_WAIT_S_DEFAULT = 1800;

export interface MusicRules {
  _comment?: string;
  enabled: boolean;
  allow_nodes: string[];
  allow_groups: string[];
  steps: string[];
  adapters: string[];
  // A number while valid; whatever the owner typed otherwise, so Save names the problem.
  peer_wait_s: number | null;
  [key: string]: unknown;
}

/** The steps `music.steps` may name (firewall.py MUSIC_STEPS). Only `yue2.synth` runs on another node now. */
export const MUSIC_STEP_CHOICES: readonly { name: string; remote: boolean; meaning: string }[] = [
  { name: 'acestep.generate', remote: false, meaning: 'make a track with acestep.cpp (retired)' },
  { name: 'acestep.cover', remote: false, meaning: 'cover a track with acestep.cpp (retired)' },
  { name: 'acestep.repaint', remote: false, meaning: 'repaint a part of a track with acestep.cpp (retired)' },
  { name: 'yue2.synth', remote: true, meaning: 'make a track with YuE2' },
  { name: 'yue2.transcribe', remote: false, meaning: 'transcribe lyrics with YuE2' },
  { name: 'yue2.tokenize', remote: false, meaning: 'tokenize audio with YuE2' },
  { name: 'describe', remote: false, meaning: 'describe a track' },
  { name: 'judge', remote: false, meaning: 'judge a take' },
];

export function defaultMusicRules(): MusicRules {
  return {
    enabled: false,
    allow_nodes: [],
    allow_groups: [],
    steps: [],
    adapters: [],
    peer_wait_s: MUSIC_PEER_WAIT_S_DEFAULT,
  };
}

function stringList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((v): v is string => typeof v === 'string') : [];
}

/** The section for the form: an absent (or non-object) one is the defaults, so it shows as off;
 *  a present one keeps every key it has, unknown ones and unknown step names included, so
 *  saving without a change writes it back as it was. */
export function musicRulesForForm(section: unknown): MusicRules {
  if (!section || typeof section !== 'object' || Array.isArray(section)) return defaultMusicRules();
  const src = section as Record<string, unknown>;
  const wait = 'peer_wait_s' in src ? src.peer_wait_s : MUSIC_PEER_WAIT_S_DEFAULT;
  return {
    ...src,
    enabled: src.enabled === true,
    allow_nodes: stringList(src.allow_nodes),
    allow_groups: stringList(src.allow_groups),
    steps: stringList(src.steps),
    adapters: stringList(src.adapters),
    peer_wait_s: wait as number | null,
  };
}

/** Tick or untick one name, keeping the order and never listing it twice. */
export function toggleListed(list: readonly string[], name: string, on: boolean): string[] {
  const rest = list.filter(n => n !== name);
  return on ? [...rest, name] : rest;
}

/** The lines of a textarea as a list: trimmed, no empty line, no repeat. */
export function linesToList(text: string): string[] {
  return [...new Set(text.split('\n').map(s => s.trim()).filter(s => s.length > 0))];
}

/** A whole number of seconds above 0 (what validate_config accepts), else null. */
export function parsePeerWait(raw: unknown): number | null {
  const n = typeof raw === 'string' && raw.trim() !== '' ? Number(raw) : raw;
  return typeof n === 'number' && Number.isInteger(n) && n > 0 ? n : null;
}

/** The sentence under the number box when its value would be refused; '' when fine. */
export function peerWaitProblem(raw: unknown): string {
  return parsePeerWait(raw) === null ? 'Enter a whole number of seconds above 0.' : '';
}

export interface AdapterChoices {
  instrumental: { name: string; listed: boolean }[];
  voice: { name: string; listed: boolean }[];
  /** Whether the capability report named any adapter; false means the form falls back to a textarea. */
  reported: boolean;
}

/** The adapters to offer as checkboxes: the report's (this node's YuE2), the instrumental one apart
 *  from the voice ones. A name listed in the rules but missing from the report stays visible as a
 *  voice choice, so it can be unticked. */
export function adapterChoices(caps: MusicCapabilities | null | undefined, listed: readonly string[]): AdapterChoices {
  const reported = caps?.engines?.yue2?.adapters ?? [];
  const seen = new Set<string>();
  const instrumental: AdapterChoices['instrumental'] = [];
  const voice: AdapterChoices['voice'] = [];
  for (const a of reported) {
    if (!a || typeof a.name !== 'string' || seen.has(a.name)) continue;
    seen.add(a.name);
    (a.kind === 'instrumental' ? instrumental : voice).push({ name: a.name, listed: listed.includes(a.name) });
  }
  const isReported = seen.size > 0;
  for (const name of listed) {
    if (!seen.has(name)) { seen.add(name); voice.push({ name, listed: true }); }
  }
  const byName = (x: { name: string }, y: { name: string }) => x.name.localeCompare(y.name);
  return { instrumental: instrumental.sort(byName), voice: voice.sort(byName), reported: isReported };
}
