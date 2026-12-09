import { describe, expect, it, vi } from 'vitest';
import { externalUrlOf, installExternalLinkGuard } from './externalLinks';

const TAURI = 'http://tauri.localhost/';
const DEV = 'http://localhost:1420/';

describe('which links leave the app', () => {
  it('opens a link to another site outside the app', () => {
    expect(externalUrlOf('https://example.com/a', TAURI)).toBe('https://example.com/a');
    expect(externalUrlOf('http://localhost:5173/', DEV)).toBe('http://localhost:5173/');
    expect(externalUrlOf('mailto:someone@example.com', TAURI)).toBe('mailto:someone@example.com');
  });

  it('keeps a message reference, a route of the app and the app origin in the app', () => {
    expect(externalUrlOf('#msg-12', TAURI)).toBeNull();
    expect(externalUrlOf('/settings', TAURI)).toBeNull();
    expect(externalUrlOf('http://localhost:1420/x', DEV)).toBeNull();
  });

  it('opens nothing for a protocol the browser should not get', () => {
    expect(externalUrlOf('javascript:alert(1)', TAURI)).toBeNull();
    expect(externalUrlOf('file:///D:/notes/secret.txt', TAURI)).toBeNull();
    expect(externalUrlOf('', TAURI)).toBeNull();
    expect(externalUrlOf(null, TAURI)).toBeNull();
  });
});

function host() {
  const listeners: Record<string, (e: any) => void> = {};
  return {
    listeners,
    addEventListener: (type: string, fn: (e: any) => void) => { listeners[type] = fn; },
    removeEventListener: (type: string) => { delete listeners[type]; },
  };
}

function click(href: string | null, button = 0) {
  const anchor = href === null ? null : { getAttribute: () => href };
  return {
    target: { closest: () => anchor },
    button,
    defaultPrevented: false,
    preventDefault: vi.fn(),
  };
}

describe('the guard on the document', () => {
  it('stops the webview from following an outside link and opens it in the browser', () => {
    const h = host();
    const open = vi.fn();
    installExternalLinkGuard(h, () => TAURI, open);
    const event = click('https://example.com/game');
    h.listeners.click(event);
    expect(event.preventDefault).toHaveBeenCalled();
    expect(open).toHaveBeenCalledWith('https://example.com/game');
  });

  it('a middle-click on an outside link goes to the browser too', () => {
    const h = host();
    const open = vi.fn();
    installExternalLinkGuard(h, () => TAURI, open);
    const event = click('https://example.com/', 1);
    h.listeners.auxclick(event);
    expect(open).toHaveBeenCalledWith('https://example.com/');
  });

  it('leaves a message reference and a click outside any link alone', () => {
    const h = host();
    const open = vi.fn();
    installExternalLinkGuard(h, () => TAURI, open);
    const ref = click('#msg-3');
    h.listeners.click(ref);
    const nothing = click(null);
    h.listeners.click(nothing);
    expect(open).not.toHaveBeenCalled();
    expect(ref.preventDefault).not.toHaveBeenCalled();
  });

  it('an opener that fails still keeps the app where it is', async () => {
    const h = host();
    const open = vi.fn().mockRejectedValue(new Error('denied'));
    const errors = vi.spyOn(console, 'error').mockImplementation(() => {});
    installExternalLinkGuard(h, () => TAURI, open);
    const event = click('https://example.com/');
    h.listeners.click(event);
    await Promise.resolve();
    expect(event.preventDefault).toHaveBeenCalled();
    errors.mockRestore();
  });

  it('the remover takes both listeners away', () => {
    const h = host();
    const remove = installExternalLinkGuard(h, () => TAURI, vi.fn());
    remove();
    expect(Object.keys(h.listeners)).toEqual([]);
  });
});
