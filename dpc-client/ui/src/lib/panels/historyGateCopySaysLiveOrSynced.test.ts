/**
 * The history gate's copy says what the gate now covers (Mike's call): the
 * setting `[history] reject_unsigned` refuses a record this machine cannot
 * check — arriving live as a GROUP_TEXT or in a synced history — and keeps it
 * as a red row; off (the default) stores it labelled "legacy". The checkbox
 * and the note are pinned word for word, because the old copy said "synced"
 * alone and the live path has answered the same gate since.
 *
 * Vitest runs in `environment: 'node'` here and the repo carries no DOM
 * harness, so this reads the source, as the neighbouring guards do.
 */

import { describe, it, expect } from 'vitest';
import panel from './HistorySyncSettings.svelte?raw';

const CHECKBOX = 'Reject records this machine cannot check';
const NOTE =
  'A record with no signature, or one signed in a form this machine cannot recompute, is ' +
  'refused when this is on — arriving live or in a synced history — and kept as a red row. ' +
  'When this is off it is stored labelled "legacy". Off is the default: history written ' +
  'before signatures existed carries none, and with this on a member on an older build ' +
  'would go quiet in the chat. On is the safer direction once that history has aged out. ' +
  'It never touches this node\'s own records.';

/** The note paragraph's text, its source wrapping collapsed to spaces. */
function noteText(): string {
  const m = panel.match(/<p class="history-note">([\s\S]*?)<\/p>/);
  expect(m, 'the note paragraph exists').not.toBeNull();
  return (m?.[1] ?? '').replace(/\s+/g, ' ').trim();
}

describe('the history gate copy in HistorySyncSettings', () => {
  it('labels the checkbox with what the gate refuses, not where it arrives', () => {
    const m = panel.match(/<input type="checkbox"[^>]*>\s*<span>([^<]*)<\/span>/);
    expect(m, 'the checkbox and its label exist').not.toBeNull();
    expect((m?.[1] ?? '').trim()).toBe(CHECKBOX);
  });

  it('says live or synced, the red row, the legacy label and why off is the default, word for word', () => {
    expect(noteText()).toBe(NOTE);
  });

  it('no longer calls the setting a synced-only gate, in the copy or the comment', () => {
    expect(panel).not.toContain('synced history records');
    expect(panel).not.toMatch(/synced-history gate/);
    expect(panel).not.toMatch(/synced-record gate/);
    expect(panel).toMatch(/live or in a synced history/);
  });
});
