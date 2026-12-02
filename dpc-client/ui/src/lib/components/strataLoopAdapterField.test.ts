import { describe, it, expect } from 'vitest';
import src from './ProvidersEditor.svelte?raw';
import {
  LOOP_ADAPTER_LABEL, LOOP_ADAPTER_HELP, LOOP_PASSES_LABEL, LOOP_PASSES_HELP,
} from '../utils/strataFields';

// Same approach as strataEngineBackendField.test.ts: no mount harness, so read the
// markup and run the setters the fields call. The group sits after the engine
// backend block, before the Model files subhead.
function group(id: string, help: string): string {
  const at = src.indexOf(`id="${id}-{i}"`);
  expect(at, `${id} is in the markup`).toBeGreaterThan(0);
  const open = src.lastIndexOf('<div class="form-group">', at);
  const end = src.indexOf(`{${help}}`, at);
  expect(end, `${help} is rendered under ${id}`).toBeGreaterThan(0);
  return src.slice(open, end + help.length + 3);
}

const runSetter = (() => {
  const m = src.match(
    /function setStrataPath\(i: number, key: StrataPathKey, raw: string\) \{([\s\S]*?)\n  \}/);
  expect(m, 'setStrataPath is in the script').not.toBeNull();
  return (providers: Record<string, unknown>[], key: string, raw: string) => {
    new Function('editedConfig', 'i', 'key', 'raw', m![1].replace(/ as any/g, ''))(
      { providers }, 0, key, raw);
    return providers[0];
  };
})();

const setNum = (() => {
  const m = src.match(/function setNum\(i: number, key: keyof Provider, raw: string, float = false\) \{([\s\S]*?)\n  \}/);
  expect(m, 'setNum is in the script').not.toBeNull();
  const body = m![1].replace(/ as any/g, '');
  return (providers: Record<string, unknown>[], key: string, raw: string) => {
    new Function('editedConfig', 'i', 'key', 'raw', 'float', body)({ providers }, 0, key, raw, false);
    return providers[0];
  };
})();

describe('Strata looped adapter fields', () => {
  it('sit after the engine backend block and before the Model files subhead', () => {
    const adapter = src.indexOf('id="strata-loop-adapter-{i}"');
    const passes = src.indexOf('id="strata-loop-passes-{i}"');
    expect(adapter).toBeGreaterThan(src.indexOf('id="strata-engine-backend-{i}"'));
    expect(passes).toBeGreaterThan(adapter);
    expect(passes).toBeLessThan(src.indexOf('<h4 class="strata-subhead">Model files'));
  });

  it('the adapter field is a path input with a Browse button, like the Strata folder field', () => {
    const b = group('strata-loop-adapter', 'LOOP_ADAPTER_HELP');
    expect(b).toContain('<label for="strata-loop-adapter-{i}">{LOOP_ADAPTER_LABEL}</label>');
    expect(b).toContain("value={sp.strata_loop_adapter ?? ''}");
    expect(b).toContain("setStrataPath(i, 'strata_loop_adapter', e.currentTarget.value)");
    expect(b).toContain("pickStrataPath(i, 'strata_loop_adapter')");
    expect(src).toContain(
      "strata_loop_adapter: { title: 'Select the looped adapter (.safetensors)', ext: ['safetensors'] },");
  });

  it('the passes field is a number input with the engine range, like max tokens', () => {
    const b = group('strata-loop-passes', 'LOOP_PASSES_HELP');
    expect(b).toContain('<label for="strata-loop-passes-{i}">{LOOP_PASSES_LABEL}</label>');
    expect(b).toContain('type="number"');
    expect(b).toContain('min="2"');
    expect(b).toContain('max="8"');
    expect(b).toContain("value={sp.strata_loop_passes ?? ''}");
    expect(b).toContain("setNum(i, 'strata_loop_passes', e.currentTarget.value)");
    expect(b).toContain('placeholder="default 2"');
  });

  it('is typed on the provider', () => {
    expect(src).toContain('strata_loop_adapter?: string;');
    expect(src).toContain('strata_loop_passes?: number;');
  });

  it('the setters store and delete: an emptied field leaves the key out', () => {
    const providers: Record<string, unknown>[] = [{ alias: 'flash' }];
    expect(runSetter(providers, 'strata_loop_adapter', ' D:/a/loop.safetensors ').strata_loop_adapter)
      .toBe('D:/a/loop.safetensors');
    delete providers[0].strata_loop_adapter;
    expect(setNum(providers, 'strata_loop_passes', '4').strata_loop_passes).toBe(4);
    expect('strata_loop_passes' in setNum(providers, 'strata_loop_passes', '')).toBe(false);
    runSetter(providers, 'strata_loop_adapter', '');
    expect('strata_loop_adapter' in providers[0]).toBe(false);
  });

  it('carries the label and help the owner asked for', () => {
    expect(LOOP_ADAPTER_LABEL).toBe('Looped adapter (--loop-adapter)');
    expect(LOOP_ADAPTER_HELP).toBe(
      'A .safetensors looped-adapter checkpoint the engine applies once per pass, buying depth '
      + 'for VRAM. Needs an engine build that knows the flag — an own Strata folder; the pinned '
      + 'release does not know it.');
    expect(LOOP_PASSES_LABEL).toBe('Loop passes (--loop-passes)');
    expect(LOOP_PASSES_HELP).toBe('How many passes the looped adapter runs: 2 to 8. Empty: the engine default, 2.');
  });
});
