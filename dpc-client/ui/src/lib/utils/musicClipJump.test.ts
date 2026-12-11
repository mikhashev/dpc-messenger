import { describe, it, expect } from 'vitest';
import {
    clipJumpFrom,
    clipPlaceList,
    clipPlaces,
    columnSeconds,
    columnStartS,
    coversWholeTrack,
    nextClipPlace,
    type ClipColumns,
} from './musicSpectrogram';

// The "N clipped samples" note is a button (Mike, DPC Project #48, 2026-12-11): each press goes to
// the next clipped place after the playhead, from the clipped columns the UI already has.

function win(from: number, to: number, clipped: number[], cols?: number): ClipColumns {
    const n = cols ?? Math.round((to - from) * 50);
    const clip = new Uint8Array(n);
    for (const i of clipped) clip[i] = 3;
    return { clip, cols: n, from, to };
}

describe('where a column starts', () => {
    it('unpooled columns are 20 ms from the window start', () => {
        const w = win(10, 12, []);
        expect(columnStartS(w, 0)).toBe(10);
        expect(columnStartS(w, 7)).toBeCloseTo(10.14, 9);
        expect(columnSeconds(w)).toBeCloseTo(0.02, 9);
    });
    it('pooled columns start where the core pooled them: floor(i * n / cols) source columns', () => {
        // 200 s = 10000 source columns pooled into 3000: column i starts at floor(i * 10000 / 3000) / 50
        const w = win(0, 200, [], 3000);
        expect(columnStartS(w, 1)).toBeCloseTo(3 / 50, 9);
        expect(columnStartS(w, 2)).toBeCloseTo(6 / 50, 9);
        expect(columnStartS(w, 3)).toBeCloseTo(10 / 50, 9);
        expect(columnSeconds(w)).toBeCloseTo(200 / 3000, 9);
    });
});

describe('clipPlaces', () => {
    it('one place for each run of clipped columns', () => {
        const w = win(0, 2, [5, 6, 7, 20, 40]);
        expect(clipPlaces(w).map(t => +t.toFixed(3))).toEqual([0.1, 0.4, 0.8]);
    });
    it('none for no clip or no window', () => {
        expect(clipPlaces(win(0, 2, []))).toEqual([]);
        expect(clipPlaces(null)).toEqual([]);
    });
});

describe('nextClipPlace', () => {
    const places = [1, 5, 9];
    it('the first place after the playhead', () => {
        expect(nextClipPlace(places, 0)).toBe(1);
        expect(nextClipPlace(places, 3)).toBe(5);
    });
    it('at exactly a place it goes on to the next one, and a hair before it lands on it', () => {
        expect(nextClipPlace(places, 5)).toBe(9);
        expect(nextClipPlace(places, 4.99)).toBe(5);
    });
    it('after the last place it wraps to the first', () => {
        expect(nextClipPlace(places, 9)).toBe(1);
        expect(nextClipPlace(places, 100)).toBe(1);
    });
    it('none when there is no place', () => {
        expect(nextClipPlace([], 3)).toBeNull();
    });
    it('a single place is found again from after it (wrap)', () => {
        expect(nextClipPlace([4], 4)).toBe(4);
    });
});

describe('clipJumpFrom', () => {
    it('a seek that landed a few ms early does not find the same place again', () => {
        const from = clipJumpFrom(4.995, 5);
        expect(nextClipPlace([5, 9], from)).toBe(9);
    });
    it('once the playhead has moved away it searches from the playhead', () => {
        expect(clipJumpFrom(20, 5)).toBe(20);
        expect(clipJumpFrom(5.1, null)).toBe(5.1);
        expect(clipJumpFrom(5.1, 5)).toBe(5.1); // played on past it
    });
});

describe('clipPlaceList: the zoomed window and the whole-track grid together', () => {
    it('the window’s places inside its seconds, the coarse ones outside, in time order', () => {
        const whole = win(0, 100, [10, 50, 90], 100); // 1 s columns: places at 10, 50, 90 s
        const fine = win(49, 52, [55]); // 20 ms columns: the clip at 50.1 s
        expect(clipPlaceList(fine, whole).map(t => +t.toFixed(3))).toEqual([10, 50.1, 90]);
    });
    it('a coarse column holding a fine place is dropped even when it pokes out of the window', () => {
        const whole = win(0, 100, [50], 100); // [50, 51)
        const fine = win(50.5, 53, [10]); // 50.7 s, inside that coarse column
        expect(clipPlaceList(fine, whole).map(t => +t.toFixed(3))).toEqual([50.7]);
    });
    it('a coarse place the window does not cover stays', () => {
        const whole = win(0, 100, [50], 100); // [50, 51), the clip may be at 50.2
        const fine = win(50.5, 53, []); // the window starts after it and has no clip
        expect(clipPlaceList(fine, whole)).toEqual([50]);
    });
    it('either alone', () => {
        expect(clipPlaceList(null, win(0, 100, [3], 100))).toEqual([3]);
        expect(clipPlaceList(win(0, 2, [5]), null).map(t => +t.toFixed(3))).toEqual([0.1]);
        expect(clipPlaceList(null, null)).toEqual([]);
    });
});

describe('coversWholeTrack', () => {
    it('a window from 0 to the end is the whole-track grid; a zoomed one is not', () => {
        expect(coversWholeTrack(win(0, 180, [], 800), 180)).toBe(true);
        expect(coversWholeTrack(win(0, 179.98, [], 800), 180)).toBe(true); // whole columns
        expect(coversWholeTrack(win(30, 40, []), 180)).toBe(false);
        expect(coversWholeTrack(win(0, 40, []), 180)).toBe(false);
    });
});
