// The Spectrogram (S) view's pixels: the grid from the core (music/spectrogram.py) becomes an
// image with the lowest frequency at the bottom, a colour ramp from silence to full scale, and
// frequency labels. The FFT itself is tested in the core.
import { describe, expect, it } from 'vitest';
import { clippingNote, decodeBase64, freqTicks, paletteLut, spectrogramCols, spectrogramRgba } from './musicSpectrogram';

describe('the grid as pixels', () => {
    it('base64 from the core decodes to its bytes', () => {
        expect(Array.from(decodeBase64('AAH/gA=='))).toEqual([0, 1, 255, 128]);
        expect(decodeBase64('').length).toBe(0);
    });
    it('the palette runs from near black (silence) to bright (full scale), getting brighter', () => {
        const lut = paletteLut();
        expect(lut.length).toBe(256 * 3);
        const lum = (v: number) => lut[v * 3] * 0.3 + lut[v * 3 + 1] * 0.59 + lut[v * 3 + 2] * 0.11;
        expect(lum(0)).toBeLessThan(5);
        expect(lum(255)).toBeGreaterThan(200);
        for (let v = 16; v < 256; v += 16) expect(lum(v)).toBeGreaterThan(lum(v - 16));
    });
    it('the lowest row is drawn at the bottom and columns keep their order', () => {
        const lut = paletteLut();
        // 2 columns x 3 rows, column after column, the lowest row first
        const grid = new Uint8Array([255, 0, 0, 0, 0, 255]);
        const px = spectrogramRgba(grid, 2, 3, lut);
        const at = (x: number, y: number) => px[(y * 2 + x) * 4];
        expect(at(0, 2)).toBe(lut[255 * 3]); // column 0, lowest row, bottom
        expect(at(0, 0)).toBe(lut[0]);
        expect(at(1, 0)).toBe(lut[255 * 3]); // column 1, highest row, top
        expect(px[3]).toBe(255);
    });
    it('a grid shorter than its size draws nothing rather than garbage', () => {
        const px = spectrogramRgba(new Uint8Array(3), 2, 3, paletteLut());
        expect(px.length).toBe(24);
        expect(px.every(v => v === 0)).toBe(true);
    });
});

describe('labels and requests', () => {
    it('frequency labels fit the height: 5 kHz steps on 96 px up to 22 kHz', () => {
        const t = freqTicks(22050, 96);
        expect(t.map(x => x.label)).toEqual(['5k', '10k', '15k', '20k']);
        expect(t[0].y).toBeCloseTo(96 - (5000 / 22050) * 96, 9);
        expect(freqTicks(22050, 400).map(x => x.hz)[0]).toBe(1000);
        expect(freqTicks(0, 96)).toEqual([]);
    });
    it('one column a pixel, within the core limits', () => {
        expect(spectrogramCols(0, 240, 1300 / 240)).toBe(1300);
        expect(spectrogramCols(90, 120, 200)).toBe(4000);
        expect(spectrogramCols(0, 1, 5)).toBe(50);
        expect(spectrogramCols(5, 5, 100)).toBe(50);
    });
    it('the clipping note names the count, and the seconds when there are many', () => {
        expect(clippingNote(0)).toBe('');
        expect(clippingNote(312)).toBe('312 clipped samples');
        expect(clippingNote(88200)).toBe('88200 clipped samples (2.0 s)');
    });
});
