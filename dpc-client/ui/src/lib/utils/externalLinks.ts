/**
 * A link to another site opens in the system browser, never inside the app's window.
 *
 * Chat messages render links as plain `<a href>` (MarkdownMessage), and a click on one
 * navigated the app's own webview to that address: the DPC window turned into the page,
 * with the chat gone until a reload (seen 2026-12-09 with a game served on localhost).
 * One capture-phase listener on the document catches every such click, wherever the link
 * was drawn, and hands the address to the opener plugin; links inside the app (`#msg-N`,
 * a route of the app's own origin) are left alone.
 */

/** Protocols the opener's default permission set may open (http, https, mailto, tel). */
const OPENED_PROTOCOLS = new Set(['http:', 'https:', 'mailto:', 'tel:']);

/**
 * The address to open outside the app for a link's `href`, or null when the link stays in
 * the app (same origin, a hash, a relative route) or is not one the browser should get
 * (`javascript:`, `file:`, anything unparsable).
 */
export function externalUrlOf(href: string | null | undefined, appHref: string): string | null {
  if (!href || href.startsWith('#')) return null;
  let url: URL;
  let app: URL;
  try {
    app = new URL(appHref);
    url = new URL(href, app);
  } catch {
    return null;
  }
  if (!OPENED_PROTOCOLS.has(url.protocol)) return null;
  if ((url.protocol === 'http:' || url.protocol === 'https:') && url.origin === app.origin) {
    return null;
  }
  return url.href;
}

interface LinkLike {
  getAttribute(name: string): string | null;
}

interface ClickLike {
  target: unknown;
  button?: number;
  defaultPrevented?: boolean;
  preventDefault(): void;
}

interface ListenerHost {
  addEventListener(type: string, listener: (event: ClickLike) => void, capture: boolean): void;
  removeEventListener(type: string, listener: (event: ClickLike) => void, capture: boolean): void;
}

function anchorOf(target: unknown): LinkLike | null {
  const closest = (target as { closest?: (selector: string) => unknown } | null)?.closest;
  if (typeof closest !== 'function') return null;
  const found = closest.call(target, 'a[href]') as LinkLike | null;
  return found && typeof found.getAttribute === 'function' ? found : null;
}

/**
 * Listen on `host` (the document) for clicks and middle-clicks on links to other sites and
 * open them with `open` instead of letting the webview follow them. Returns the remover.
 */
export function installExternalLinkGuard(
  host: ListenerHost,
  appHref: () => string,
  open: (url: string) => unknown,
): () => void {
  const onClick = (event: ClickLike) => {
    if (event.defaultPrevented) return;
    if (event.button !== undefined && event.button !== 0 && event.button !== 1) return;
    const anchor = anchorOf(event.target);
    if (!anchor) return;
    const url = externalUrlOf(anchor.getAttribute('href'), appHref());
    if (!url) return;
    event.preventDefault();
    try {
      const pending = open(url) as Promise<unknown> | undefined;
      pending?.catch?.((err: unknown) => console.error('Could not open link outside the app:', url, err));
    } catch (err) {
      console.error('Could not open link outside the app:', url, err);
    }
  };
  host.addEventListener('click', onClick, true);
  host.addEventListener('auxclick', onClick, true);
  return () => {
    host.removeEventListener('click', onClick, true);
    host.removeEventListener('auxclick', onClick, true);
  };
}
