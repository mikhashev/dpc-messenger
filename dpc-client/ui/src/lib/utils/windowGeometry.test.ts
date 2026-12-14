import { describe, it, expect } from 'vitest';
import {
    AGENT_MAP_WINDOW,
    DEFAULT_HEIGHT,
    DEFAULT_WIDTH,
    FIREWALL_WINDOW,
    GROUP_SETTINGS_WINDOW,
    HEADER_HEIGHT,
    MIN_HEIGHT,
    MIN_WIDTH,
    VIEWPORT_MARGIN,
    WINDOW_STORAGE_KEY,
    centredRect,
    clampRect,
    defaultRect,
    isClick,
    loadWindowState,
    moveRect,
    parseWindowState,
    resizeRect,
    saveWindowState,
} from './windowGeometry';

const VP = { width: 1600, height: 900 };

describe('the default box', () => {
    it('is the default size, centred', () => {
        expect(defaultRect(VP)).toEqual({
            x: (1600 - DEFAULT_WIDTH) / 2, y: (900 - DEFAULT_HEIGHT) / 2, width: DEFAULT_WIDTH, height: DEFAULT_HEIGHT,
        });
    });

    it('leaves a margin on a small viewport and stays centred', () => {
        const r = defaultRect({ width: 1000, height: 600 });
        expect(r.width).toBe(1000 - 2 * VIEWPORT_MARGIN);
        expect(r.height).toBe(600 - 2 * VIEWPORT_MARGIN);
        expect(r.x).toBe(VIEWPORT_MARGIN);
        expect(r.y).toBe(VIEWPORT_MARGIN);
    });

    it('is no smaller than the minimum when the viewport allows it', () => {
        const r = defaultRect({ width: 500, height: 340 });
        expect(r.width).toBe(MIN_WIDTH);
        expect(r.height).toBe(MIN_HEIGHT);
        expect(r.x).toBeGreaterThanOrEqual(0);
        expect(r.y).toBeGreaterThanOrEqual(0);
    });

    it('takes the whole viewport when the viewport is under the minimum', () => {
        expect(defaultRect({ width: 400, height: 300 })).toEqual({ x: 0, y: 0, width: 400, height: 300 });
    });
});

describe('clamping', () => {
    it('leaves a box that fits alone', () => {
        const r = { x: 100, y: 50, width: 800, height: 600 };
        expect(clampRect(r, VP)).toEqual(r);
    });

    it('pulls a box that sticks out back inside', () => {
        expect(clampRect({ x: -40, y: -10, width: 800, height: 600 }, VP)).toMatchObject({ x: 0, y: 0 });
        expect(clampRect({ x: 1500, y: 800, width: 800, height: 600 }, VP)).toMatchObject({ x: 800, y: 300 });
    });

    it('trims a box bigger than the viewport and raises a smaller one to the minimum', () => {
        expect(clampRect({ x: 0, y: 0, width: 5000, height: 5000 }, VP)).toMatchObject({ width: 1600, height: 900 });
        expect(clampRect({ x: 0, y: 0, width: 10, height: 10 }, VP)).toMatchObject({ width: MIN_WIDTH, height: MIN_HEIGHT });
    });

    it('keeps only the header bar in view for a minimised window', () => {
        const r = clampRect({ x: 100, y: 5000, width: 800, height: 600 }, VP, true);
        expect(r.y).toBe(900 - HEADER_HEIGHT);
        expect(r.height).toBe(600);
    });
});

describe('moving and resizing', () => {
    const start = { x: 200, y: 100, width: 800, height: 500 };

    it('moves by the pointer travel and stops at the viewport edges', () => {
        expect(moveRect(start, 50, -30, VP)).toEqual({ ...start, x: 250, y: 70 });
        expect(moveRect(start, -9999, -9999, VP)).toMatchObject({ x: 0, y: 0 });
        expect(moveRect(start, 9999, 9999, VP)).toMatchObject({ x: 800, y: 400 });
    });

    it('lets a minimised window go down to its bar', () => {
        expect(moveRect(start, 0, 9999, VP, true).y).toBe(900 - HEADER_HEIGHT);
    });

    it('resizes from the bottom-right handle, the top-left corner staying', () => {
        expect(resizeRect(start, 100, 50, VP)).toEqual({ x: 200, y: 100, width: 900, height: 550 });
    });

    it('does not shrink under the minimum or grow past the viewport edge', () => {
        expect(resizeRect(start, -9999, -9999, VP)).toEqual({ x: 200, y: 100, width: MIN_WIDTH, height: MIN_HEIGHT });
        expect(resizeRect(start, 9999, 9999, VP)).toEqual({ x: 200, y: 100, width: 1400, height: 800 });
    });
});

describe('a click is not a drag', () => {
    it('is a press that moved under the slop', () => {
        expect(isClick(0, 0)).toBe(true);
        expect(isClick(2, 2)).toBe(true);
        expect(isClick(4, 0)).toBe(false);
        expect(isClick(-3, 3)).toBe(false);
    });
});

describe('what is remembered', () => {
    const memory = () => {
        const data = new Map<string, string>();
        return { data, getItem: (k: string) => data.get(k) ?? null, setItem: (k: string, v: string) => void data.set(k, v) };
    };

    it('round-trips a box and the minimised flag', () => {
        const s = memory();
        saveWindowState(s, { rect: { x: 10, y: 20, width: 700, height: 500 }, minimised: true });
        expect(loadWindowState(s, VP)).toEqual({ rect: { x: 10, y: 20, width: 700, height: 500 }, minimised: true });
    });

    it('fits a remembered box to a smaller viewport', () => {
        const s = memory();
        saveWindowState(s, { rect: { x: 1200, y: 600, width: 1000, height: 800 }, minimised: false });
        const w = loadWindowState(s, { width: 1100, height: 700 });
        expect(w.rect).toEqual({ x: 100, y: 0, width: 1000, height: 700 });
    });

    it('gives the default box when nothing usable is stored', () => {
        const fresh = { rect: defaultRect(VP), minimised: false };
        expect(loadWindowState(memory(), VP)).toEqual(fresh);
        expect(loadWindowState(null, VP)).toEqual(fresh);
        const s = memory();
        s.data.set(WINDOW_STORAGE_KEY, '{broken');
        expect(loadWindowState(s, VP)).toEqual(fresh);
        s.data.set(WINDOW_STORAGE_KEY, JSON.stringify({ rect: { x: 'a', y: 0, width: 1, height: 1 } }));
        expect(loadWindowState(s, VP)).toEqual(fresh);
        s.data.set(WINDOW_STORAGE_KEY, JSON.stringify({ rect: { x: 0, y: 0, width: 0, height: 100 } }));
        expect(parseWindowState(s.data.get(WINDOW_STORAGE_KEY))).toBeNull();
    });

    it('keeps a mini width when one is stored, drops a bad one, and adds none otherwise', () => {
        const s = memory();
        saveWindowState(s, { rect: { x: 10, y: 20, width: 700, height: 500 }, minimised: false });
        expect(s.data.get(WINDOW_STORAGE_KEY)).not.toContain('miniWidth');
        expect('miniWidth' in loadWindowState(s, VP)).toBe(false);
        saveWindowState(s, { rect: { x: 10, y: 20, width: 700, height: 500 }, minimised: true, miniWidth: 330 });
        expect(loadWindowState(s, VP).miniWidth).toBe(330);
        const box = { x: 10, y: 20, width: 700, height: 500 };
        for (const bad of ['wide', -5, 0, null]) {
            const parsed = parseWindowState(JSON.stringify({ rect: box, minimised: true, miniWidth: bad }));
            expect(parsed).toEqual({ rect: box, minimised: true });
            expect('miniWidth' in parsed!).toBe(false);
        }
    });

    it('keeps the bar corner only whole, and adds none otherwise', () => {
        const s = memory();
        const box = { x: 10, y: 20, width: 700, height: 500 };
        saveWindowState(s, { rect: box, minimised: false });
        expect(s.data.get(WINDOW_STORAGE_KEY)).toBe(JSON.stringify({ rect: box, minimised: false }));
        expect('miniX' in loadWindowState(s, VP)).toBe(false);
        saveWindowState(s, { rect: box, minimised: true, miniWidth: 330, miniX: 1200, miniY: 840 });
        expect(loadWindowState(s, VP)).toEqual({ rect: box, minimised: true, miniWidth: 330, miniX: 1200, miniY: 840 });
        for (const [miniX, miniY] of [[5, 'y'], [null, 5], [5, undefined], [Number.NaN, 1]]) {
            const parsed = parseWindowState(JSON.stringify({ rect: box, minimised: true, miniX, miniY }));
            expect(parsed).toEqual({ rect: box, minimised: true });
        }
    });

    it('works with a storage that throws', () => {
        const hostile = {
            getItem: () => { throw new Error('blocked'); },
            setItem: () => { throw new Error('full'); },
        };
        expect(() => saveWindowState(hostile, { rect: defaultRect(VP), minimised: false })).not.toThrow();
        expect(loadWindowState(hostile, VP)).toEqual({ rect: defaultRect(VP), minimised: false });
    });
});

describe('a window of another kind', () => {
    const { limits } = GROUP_SETTINGS_WINDOW;
    const memory = () => {
        const data = new Map<string, string>();
        return { data, getItem: (k: string) => data.get(k) ?? null, setItem: (k: string, v: string) => void data.set(k, v) };
    };

    it('keeps the Agent map under its own key and sizes when no kind is named', () => {
        expect(AGENT_MAP_WINDOW.key).toBe(WINDOW_STORAGE_KEY);
        expect(GROUP_SETTINGS_WINDOW.key).not.toBe(WINDOW_STORAGE_KEY);
        expect(defaultRect(VP)).toEqual(defaultRect(VP, AGENT_MAP_WINDOW.limits));
    });

    it('opens at its own default size, centred', () => {
        expect(defaultRect(VP, limits)).toEqual({
            x: (1600 - limits.defaultWidth) / 2, y: (900 - limits.defaultHeight) / 2,
            width: limits.defaultWidth, height: limits.defaultHeight,
        });
    });

    it('shrinks to its own minimum, which is below the Agent map minimum', () => {
        const start = { x: 200, y: 100, width: 480, height: 600 };
        expect(limits.minWidth).toBeLessThan(MIN_WIDTH);
        expect(resizeRect(start, -9999, -9999, VP, limits)).toEqual({ x: 200, y: 100, width: limits.minWidth, height: limits.minHeight });
        expect(clampRect({ x: 0, y: 0, width: 10, height: 10 }, VP, false, limits))
            .toMatchObject({ width: limits.minWidth, height: limits.minHeight });
        expect(moveRect(start, -9999, 9999, VP, false, limits)).toMatchObject({ x: 0, y: 300 });
    });

    it('is remembered under its own key, apart from the Agent map', () => {
        const s = memory();
        const state = { rect: { x: 10, y: 20, width: 400, height: 500 }, minimised: false };
        saveWindowState(s, state, GROUP_SETTINGS_WINDOW);
        expect(s.data.has(GROUP_SETTINGS_WINDOW.key)).toBe(true);
        expect(s.data.has(WINDOW_STORAGE_KEY)).toBe(false);
        expect(loadWindowState(s, VP, GROUP_SETTINGS_WINDOW)).toEqual(state);
        expect(loadWindowState(s, VP)).toEqual({ rect: defaultRect(VP), minimised: false });
    });

    it('gives its own default box when nothing is stored', () => {
        expect(loadWindowState(memory(), VP, GROUP_SETTINGS_WINDOW))
            .toEqual({ rect: defaultRect(VP, limits), minimised: false });
    });
});

describe('the Firewall window', () => {
    it('is remembered under its own key, apart from the other windows', () => {
        expect(FIREWALL_WINDOW.key).toBe('dpc.firewall.window');
        expect(FIREWALL_WINDOW.key).not.toBe(AGENT_MAP_WINDOW.key);
        expect(FIREWALL_WINDOW.key).not.toBe(GROUP_SETTINGS_WINDOW.key);
    });

    it('works within the shared minimum sizes', () => {
        expect(FIREWALL_WINDOW.limits.minWidth).toBe(MIN_WIDTH);
        expect(FIREWALL_WINDOW.limits.minHeight).toBe(MIN_HEIGHT);
    });

    it('centres a box smaller than the viewport, its size kept', () => {
        expect(centredRect({ x: 0, y: 0, width: 1100, height: 720 }, VP))
            .toEqual({ x: 250, y: 90, width: 1100, height: 720 });
    });

    it('puts a box as large as the viewport at the corner', () => {
        expect(centredRect({ x: 40, y: 40, width: 1600, height: 900 }, VP))
            .toEqual({ x: 0, y: 0, width: 1600, height: 900 });
    });
});
