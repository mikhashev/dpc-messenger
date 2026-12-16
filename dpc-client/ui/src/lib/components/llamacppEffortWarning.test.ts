import { describe, it, expect } from 'vitest';
import src from './ProvidersEditor.svelte?raw';

function script(name: string, params: string[], scope: string[]) {
  const m = src.match(new RegExp(String.raw`function ${name}\([^)]*\)[^{]*\{([\s\S]*?)\n  \}`));
  expect(m, `${name} is in the script`).not.toBeNull();
  return new Function(...scope, ...params, m![1].replace(/ as any/g, ''));
}

function llamaEffortSection(): string {
  const start = src.indexOf('id="reasoning-effort-{i}"');
  expect(start, 'reasoning-effort-{i} is in the markup').toBeGreaterThan(-1);
  const end = src.indexOf('id="reasoning-budget-{i}"', start);
  expect(end, 'reasoning-budget-{i} follows reasoning-effort-{i}').toBeGreaterThan(start);
  return src.slice(start, end);
}

describe('llama.cpp alias reasoning effort warning and options', () => {
  it('shows the yellow warning when the GGUF chat template could not be read or had no words', () => {
    const section = llamaEffortSection();
    expect(section).toContain('effortOptions(effortWords, editedConfig.providers[i].alias, editedConfig.providers[i].reasoning_effort)');
    expect(section).toContain('{#if effortWords[editedConfig.providers[i].alias]?.words}');
    expect(section).toContain('<p class="help-text warn">');
    expect(section).toContain("The effort words were not read from this model's chat template");
    // Mike, DPC Project team chat 324: an alias not read yet (a new one, unsaved) is not an error.
    expect(section).toContain('{:else if effortWords[editedConfig.providers[i].alias]?.error}');
    expect(section).not.toContain('nothing was reported for this alias yet');
    const neutral = section.slice(section.lastIndexOf('{:else}'));
    expect(neutral).toContain('<p class="help-text">');
    expect(neutral).not.toContain('help-text warn');
    expect(neutral).toContain('once the');
  });

  it('offers model words when read and falls back cleanly on unread error entries', () => {
    const run = script('effortOptions', ['allWords', 'alias', 'current'], ['FLEET_EFFORTS']);
    const fleet = ['low', 'medium', 'high', 'max'];
    const words = {
      q38: { words: ['xhigh', 'medium', 'low'], default: 'xhigh' },
      unread: { words: null, default: null, error: 'the chat template could not be read: missing file' },
    };
    const opts = (alias: string, cur?: string) =>
      run(fleet, words, alias, cur) as { value: string; label: string }[];

    expect(opts('q38').map((o) => o.value)).toEqual(['xhigh', 'medium', 'low']);
    expect(opts('q38')[0].label).toContain('default for this model');
    expect(opts('q38', 'high').map((o) => o.value)).toEqual(['xhigh', 'medium', 'low', 'high']);
    expect(opts('q38', 'high').at(-1)!.label).toContain('not in this model');

    const unreadOpts = opts('unread');
    expect(unreadOpts.map((o) => o.value)).toEqual(fleet);
    expect(unreadOpts.every((o) => !o.label.includes('not in this model'))).toBe(true);
    expect(unreadOpts.every((o) => !o.label.includes('default for this model'))).toBe(true);

    expect(opts('unread', 'xhigh').map((o) => o.value)).toEqual([...fleet, 'xhigh']);
    expect(opts('missing').map((o) => o.value)).toEqual(fleet);
  });
});
