// A `save…Config(config)` helper of coreService puts its argument under `config`
// itself. A caller that wraps it again sends {config: {config: {…}}}, and the
// backend refuses every save with "Unknown … key(s): config".
import { describe, expect, it } from 'vitest';

const sources = import.meta.glob('/src/**/*.{svelte,ts}', {
  query: '?raw', import: 'default', eager: true,
}) as Record<string, string>;

const helpers = [...sources['/src/lib/coreService.ts']
  .matchAll(/export async function (save\w+)\(config: any\)[^{]*\{\s*return sendCommand\('\w+', \{ config \}\)/g)]
  .map((m) => m[1]);

const calls = Object.entries(sources)
  .filter(([file]) => !file.endsWith('.test.ts') && file !== '/src/lib/coreService.ts')
  .flatMap(([file, text]) => helpers.flatMap((name) =>
    [...text.matchAll(new RegExp(`\\b${name}\\(([^;]*);`, 'g'))].map((m) => ({ file, name, arg: m[1] }))));

describe('the save…Config helpers', () => {
  it('are found, with the three calls that were wrapped twice', () => {
    expect(calls.map((c) => c.name)).toEqual(expect.arrayContaining(
      ['saveVisionConfig', 'saveKnowledgeExtractionConfig', 'saveHistorySyncConfig']));
  });

  it('are called with the keys, not with { config }', () => {
    expect(calls.filter((c) => /^\s*\{\s*config\b/.test(c.arg)).map((c) => `${c.file}: ${c.name}`)).toEqual([]);
  });
});
