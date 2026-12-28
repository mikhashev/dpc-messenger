import { describe, expect, it } from 'vitest';
import { integrityFromStatus } from './integrityStatus';

const warnings = [{ severity: 'error', file: 'a.md', message: 'changed' }];

describe('integrityFromStatus', () => {
  it('takes what the status carries', () => {
    expect(integrityFromStatus(null, { integrity_warnings: warnings })).toEqual({ count: 1, warnings, dismissed: false });
  });

  it('keeps a dismissed banner dismissed while the warnings are the same', () => {
    const held = { count: 1, warnings, dismissed: true };
    expect(integrityFromStatus(held, { integrity_warnings: structuredClone(warnings) })).toBe(held);
    expect(integrityFromStatus(held, { integrity_warnings: [...warnings, { message: 'x' }] })?.dismissed).toBe(false);
  });

  it('keeps what is held when the status does not say, and clears it when nothing is wrong', () => {
    const held = { count: 1, warnings, dismissed: false };
    expect(integrityFromStatus(held, { node_id: 'x' })).toBe(held);
    expect(integrityFromStatus(held, undefined)).toBe(held);
    expect(integrityFromStatus(held, { integrity_warnings: [] })).toBeNull();
  });
});
