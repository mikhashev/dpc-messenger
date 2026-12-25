// The height of the chat panel: what the divider under it may ask for and what is drawn.
//
// The panel never grows taller than the window, so its divider can always be reached.
// The height a person chose is kept as chosen; a small window only draws it smaller.

export const MIN_CHAT_PANEL_HEIGHT = 300;
export const DEFAULT_CHAT_PANEL_HEIGHT = 600;
/** The page's padding above and below the panel (.container, 1.5rem each). */
export const CHAT_PANEL_PAGE_PADDING = 48;

/** `height` within what the window has room for; a window too small for the minimum gets the minimum. */
export function fitChatPanelHeight(height: number, windowHeight: number): number {
    const room = Math.max(MIN_CHAT_PANEL_HEIGHT, windowHeight - CHAT_PANEL_PAGE_PADDING);
    return Math.min(Math.max(height, MIN_CHAT_PANEL_HEIGHT), room);
}

/** The remembered height, or the default when nothing readable is remembered. */
export function parseChatPanelHeight(saved: string | null): number {
    const height = parseInt(saved ?? '', 10);
    return Number.isFinite(height) ? height : DEFAULT_CHAT_PANEL_HEIGHT;
}
