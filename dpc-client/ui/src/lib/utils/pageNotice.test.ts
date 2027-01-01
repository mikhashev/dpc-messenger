import { beforeEach, describe, expect, it, vi } from 'vitest';

const invoke = vi.fn();
vi.mock('@tauri-apps/api/core', () => ({ invoke: (...args: unknown[]) => invoke(...args) }));

import { PAGE_NOTICE_MS, takePageNotice } from './pageNotice';

describe('the notice about a page that was loaded again', () => {
  beforeEach(() => { invoke.mockReset(); });

  it('is a warning that stays long enough to be read', async () => {
    invoke.mockResolvedValue('The page was loaded again.');
    expect(await takePageNotice()).toEqual({
      title: 'Page loaded again', message: 'The page was loaded again.', kind: 'warning', duration: PAGE_NOTICE_MS,
    });
    expect(invoke).toHaveBeenCalledWith('take_page_notice');
  });

  it.each([null, undefined, ''])('is absent on an ordinary start (%s)', async (answer) => {
    invoke.mockResolvedValue(answer);
    expect(await takePageNotice()).toBeNull();
  });

  it('is absent when the shell does not know the command', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    invoke.mockRejectedValue(new Error('command take_page_notice not found'));
    expect(await takePageNotice()).toBeNull();
    warn.mockRestore();
  });
});
