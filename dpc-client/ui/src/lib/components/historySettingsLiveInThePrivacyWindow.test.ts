/**
 * The history settings block is one node setting ([history] reject_unsigned),
 * not a per-chat one, so it lives in the Privacy and Logging window instead of
 * above the composer of every chat
 * (THE-HISTORY-SETTINGS-BLOCK-SITS-ABOVE-THE-COMPOSER-OF-EVERY-CHAT-THOUGH-IT-IS-ONE-NODE-SETTING).
 * Inside the window it is one section's content: no fold of its own, mounted
 * each time the window opens, and it keeps its own get/save commands rather
 * than going through the window's save_privacy_logging_config.
 *
 * Vitest runs in `environment: 'node'` here and the repo carries no DOM
 * harness, so this reads the sources, as the neighbouring guards do.
 */

import { describe, it, expect } from 'vitest';
import chat from '../panels/ChatPanel.svelte?raw';
import history from '../panels/HistorySyncSettings.svelte?raw';
import editor from './PrivacyLoggingSettingsEditor.svelte?raw';

describe('the history settings block has left the chat composer for the window', () => {
  it('ChatPanel carries neither the import nor the element', () => {
    expect(chat).not.toContain('HistorySyncSettings');
  });

  it('the window mounts it as a section after Log levels', () => {
    expect(editor).toContain('<h3>History settings</h3>');
    expect(editor).toContain('<HistorySyncSettings />');
    // Third section, not first: the window's own two keep their order.
    expect(editor.indexOf('<h3>History settings</h3>')).toBeGreaterThan(
      editor.indexOf('<h3>Log levels</h3>'),
    );
  });
});

describe('inside the window the block is a plain section with its own commands', () => {
  it('has no fold and loads when the window mounts it', () => {
    expect(history).not.toContain('aria-expanded');
    expect(history).not.toContain('toggle(');
    expect(history).toContain('onMount');
  });

  it('still reads and saves through the history-sync config helpers', () => {
    expect(history).toContain('getHistorySyncConfig()');
    expect(history).toContain(
      'saveHistorySyncConfig({ config: { reject_unsigned: rejectUnsigned } })',
    );
  });

  it('adds no third save_privacy_logging_config call to the window', () => {
    const saves = editor.match(/sendCommand\('save_privacy_logging_config', \{/g) ?? [];
    expect(saves.length).toBe(2);
  });
});
