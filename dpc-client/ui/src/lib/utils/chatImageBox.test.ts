import { afterEach, describe, expect, it, vi } from 'vitest';
import imageMessage from '../components/ImageMessage.svelte?raw';
import fileTransfer from '../components/FileTransferUI.svelte?raw';
import { CHAT_IMAGE_KEEP_PX, chatImageSize, holdsImage, watchNearness } from './chatImageBox';

describe('the box of a picture in a chat', () => {
    it('keeps the shape and never enlarges', () => {
        expect(chatImageSize({ width: 2560, height: 1440 })).toEqual({ width: 300, height: 169 });
        expect(chatImageSize({ width: 1080, height: 2400 })).toEqual({ width: 135, height: 300 });
        expect(chatImageSize({ width: 300, height: 300 })).toEqual({ width: 300, height: 300 });
        expect(chatImageSize({ width: 40, height: 20 })).toEqual({ width: 40, height: 20 });
        expect(chatImageSize({ width: 9000, height: 3 })).toEqual({ width: 300, height: 1 });
    });

    it('is not made up from a size that is none', () => {
        for (const size of [null, undefined, { width: 0, height: 10 }, { width: NaN, height: 10 },
            { width: 10, height: Infinity }, { width: -1, height: 5 }]) expect(chatImageSize(size)).toBeNull();
    });

    it('holds the picture near the reader, and one whose size is not known', () => {
        const size = { width: 300, height: 169 };
        expect(holdsImage(true, size)).toBe(true);
        expect(holdsImage(false, size)).toBe(false);
        expect(holdsImage(false, null)).toBe(true);
    });
});

describe('watchNearness', () => {
    afterEach(() => vi.unstubAllGlobals());
    const chat = {} as Element;
    const node = { closest: (s: string) => (s === '.chat-window' ? chat : null) } as unknown as Element;

    it('watches from the chat window, tells the last word and stops', () => {
        let act: (e: { isIntersecting: boolean }[]) => void = () => {};
        const disconnect = vi.fn();
        const observe = vi.fn();
        const made = vi.fn();
        vi.stubGlobal('IntersectionObserver', class {
            constructor(cb: typeof act, options: unknown) { act = cb; made(options); }
            observe = observe;
            disconnect = disconnect;
        });
        const tell = vi.fn();
        const stop = watchNearness(node, tell);
        expect(made).toHaveBeenCalledWith({ root: chat, rootMargin: `${CHAT_IMAGE_KEEP_PX}px 0px` });
        expect(observe).toHaveBeenCalledWith(node);
        act([{ isIntersecting: true }]);
        act([{ isIntersecting: true }, { isIntersecting: false }]); // a quick scroll past it
        expect(tell.mock.calls).toEqual([[true], [false]]);
        stop();
        expect(disconnect).toHaveBeenCalled();
    });

    it('shows every picture where there is no observer', () => {
        vi.stubGlobal('IntersectionObserver', undefined);
        const tell = vi.fn();
        watchNearness(node, tell)();
        expect(tell).toHaveBeenCalledWith(true);
    });
});

describe('the components', () => {
    it('ImageMessage draws the picture only when it is held', () => {
        expect(imageMessage).toContain('{#if holdsImage(near, size)}');
        expect(imageMessage).toContain('{:else if size}');
    });

    it('a recording has one address, let go with it', () => {
        expect(fileTransfer.match(/createObjectURL\(/g)).toHaveLength(1);
        expect(fileTransfer.slice(fileTransfer.indexOf('</script>'))).not.toContain('createObjectURL');
        expect(fileTransfer).toContain('URL.revokeObjectURL(url);');
    });
});
