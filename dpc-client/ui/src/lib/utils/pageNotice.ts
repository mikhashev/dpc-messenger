import { invoke } from '@tauri-apps/api/core';

/** What a `notice_toast` carries: the page shows it without blocking. */
export type PageNotice = { title: string; message: string; kind: 'warning'; duration: number };

/** Long enough to read two sentences and to look at the message box. */
export const PAGE_NOTICE_MS = 20_000;

/**
 * The shell's words about a page it loaded again (src-tauri/src/page_process.rs), or null. A shell
 * without the command (an older build under a newer page) has nothing to say.
 */
export async function takePageNotice(): Promise<PageNotice | null> {
  try {
    const message = await invoke<string | null>('take_page_notice');
    return message ? { title: 'Page loaded again', message, kind: 'warning', duration: PAGE_NOTICE_MS } : null;
  } catch (e) {
    console.warn('The notice about a reloaded page was not read:', e);
    return null;
  }
}
