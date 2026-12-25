import { describe, it, expect } from 'vitest';
import { fitChatPanelHeight, parseChatPanelHeight } from './chatPanelHeight';
import page from '../../routes/+page.svelte?raw';
import panel from '../panels/ChatPanel.svelte?raw';

describe('the chat divider stays inside the window', () => {
    it('stops a drag at the bottom of the window', () => {
        expect(fitChatPanelHeight(5000, 900)).toBe(852);
        expect(fitChatPanelHeight(853, 900)).toBe(852);
    });

    it('leaves a height that fits as it is', () => {
        expect(fitChatPanelHeight(600, 900)).toBe(600);
        expect(fitChatPanelHeight(852, 900)).toBe(852);
    });

    it('keeps the minimum, in a window too small for it as well', () => {
        expect(fitChatPanelHeight(10, 900)).toBe(300);
        expect(fitChatPanelHeight(-200, 900)).toBe(300);
        expect(fitChatPanelHeight(600, 200)).toBe(300);
    });

    it('draws a remembered height smaller in a small window and gives it back in a large one', () => {
        const saved = parseChatPanelHeight('1400');
        expect(fitChatPanelHeight(saved, 800)).toBe(752);
        expect(fitChatPanelHeight(saved, 1600)).toBe(1400);
    });

    it('reads nothing, or something that is no number, as the default', () => {
        expect(parseChatPanelHeight(null)).toBe(600);
        expect(parseChatPanelHeight('')).toBe(600);
        expect(parseChatPanelHeight('NaN')).toBe(600);
    });

    // Neither component has a mount harness, so the wiring is read from the source.
    it('is what the page draws and what the drag starts from and sets', () => {
        expect(page).toContain('bind:innerHeight={windowHeight}');
        expect(page).toContain('style="height: {fitChatPanelHeight(chatPanelHeight, windowHeight)}px;"');
        expect(panel).toContain('resizeStartHeight = fitChatPanelHeight(chatPanelHeight, window.innerHeight);');
        expect(panel).toContain(
            'chatPanelHeight = fitChatPanelHeight(resizeStartHeight + (e.clientY - resizeStartY), window.innerHeight);',
        );
    });
});
