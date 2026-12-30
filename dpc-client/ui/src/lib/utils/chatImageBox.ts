/**
 * The box of a picture in a chat, and whether the picture itself is in it.
 *
 * A picture is drawn from its original file, and a decoded screenshot takes 8 to 14 MB. So only the
 * pictures near the reader hold one: the others keep an empty box of the same size, which leaves
 * the scroll position where it was. A picture whose size nobody knows yet is loaded to learn it.
 */

/** The longest side of a picture in a chat, in CSS pixels (`.image-thumbnail`). */
export const CHAT_IMAGE_MAX_PX = 300;
/** How far from the visible part of the chat a picture is still held, in CSS pixels. */
export const CHAT_IMAGE_KEEP_PX = 1200;

export interface ImageSize {
    width: number;
    height: number;
}

/** The size the picture is drawn at: whole, inside the box, never enlarged. Null for no size. */
export function chatImageSize(size: ImageSize | null | undefined): ImageSize | null {
    if (!size || !(size.width > 0) || !(size.height > 0)) return null;
    if (!Number.isFinite(size.width) || !Number.isFinite(size.height)) return null;
    const scale = Math.min(1, CHAT_IMAGE_MAX_PX / size.width, CHAT_IMAGE_MAX_PX / size.height);
    return {
        width: Math.max(1, Math.round(size.width * scale)),
        height: Math.max(1, Math.round(size.height * scale)),
    };
}

/** Whether the picture is in its box: near the reader, or its size is still to be learnt. */
export function holdsImage(near: boolean, size: ImageSize | null): boolean {
    return near || size === null;
}

/**
 * Tells whether `node` is near the visible part of its chat. Without an observer it always is.
 * The chat window is the root by name: a margin around the default root does not reach past the
 * edge of a scrolled box inside the page.
 */
export function watchNearness(node: Element, tell: (near: boolean) => void): () => void {
    if (typeof IntersectionObserver === 'undefined') {
        tell(true);
        return () => {};
    }
    const watcher = new IntersectionObserver(
        (entries) => tell(entries[entries.length - 1].isIntersecting),
        { root: node.closest('.chat-window'), rootMargin: `${CHAT_IMAGE_KEEP_PX}px 0px` },
    );
    watcher.observe(node);
    return () => watcher.disconnect();
}
