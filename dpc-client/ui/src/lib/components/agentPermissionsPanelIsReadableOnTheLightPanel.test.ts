import { describe, expect, it } from 'vitest';
import panelRaw from './AgentPermissionsPanel.svelte?raw';

// --bg-secondary, --bg-tertiary and --border-color are defined nowhere in the app, so their
// fallbacks are what shows. The panel is light with dark text: a dark fallback here drew the
// Access & Paths block and the excluded-folders box dark on dark, unreadable.
const panel = panelRaw.replace(/\r\n/g, '\n');

describe('the agent permissions panel has no dark fallback behind its dark text', () => {
  it.each(['--bg-secondary', '--bg-tertiary'])('%s falls back to a light colour', (name) => {
    const fallbacks = [...panel.matchAll(new RegExp(`var\\(${name},\\s*(#[0-9a-fA-F]{3,6})\\)`, 'g'))].map(
      (m) => m[1],
    );
    expect(fallbacks.length).toBeGreaterThan(0);
    for (const hex of fallbacks) {
      const full = hex.length === 4 ? '#' + [...hex.slice(1)].map((c) => c + c).join('') : hex;
      const lightness = parseInt(full.slice(1, 3), 16) + parseInt(full.slice(3, 5), 16) + parseInt(full.slice(5, 7), 16);
      expect(lightness, `${name} fallback ${hex}`).toBeGreaterThan(3 * 0xc0);
    }
  });
});
