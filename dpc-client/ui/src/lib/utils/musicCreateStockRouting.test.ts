// Where a stock song runs, as the Create panel says it, agrees with the core's routing (`runner.yue2_on_audiocpp`,
// `capabilities.choose_engine`): a voice, or the instrumental adapter an Instrumental song is given, sends it to
// yue2.cpp; a missing audio.cpp server is named as such. And the engine settings' precision choice and columns.
import { describe, it, expect } from 'vitest';
import { liveEngineKeyOf, precisionShown, runsOnText, stockOnAudioCpp, type AudioCppPackage, type MusicCapabilities } from './musicCreate';

const caps = (opts: { audiocpp?: boolean; rule?: 'adapter' | 'acestep' | 'none'; binary?: boolean } = {}) => ({
    engines: { yue2: { backbones: { stock: { present: true, ...(opts.audiocpp === undefined ? {} : { audiocpp: { present: opts.audiocpp } }) } } } },
    ...(opts.binary === undefined ? {} : { audiocpp: { install: { binary_present: opts.binary } } }),
    engine_choice_rules: { instrumental: opts.rule === 'adapter' ? { rule: 'instrumental', engine: 'yue2', adapters: ['instr'], fallback: 'acestep', reason: '' }
        : opts.rule === 'acestep' ? { rule: 'instrumental', engine: 'acestep', adapters: [], fallback: null, reason: '' } : null },
}) as unknown as MusicCapabilities;

describe('an Instrumental stock song', () => {
    it('runs on audio.cpp when the 3B package is here (1 AR + 1 NAR adapter limit)', () => {
        const c = caps({ audiocpp: true, rule: 'adapter' });
        expect(stockOnAudioCpp(c, 'stock', '', true)).toBe(true);
        expect(runsOnText(c, 'stock', '', null, null, true)).toBe('Runs on audio.cpp.');
        expect(liveEngineKeyOf('yue2', 'stock', c, '', true)).toBe('audiocpp');
    });

    it('runs on audio.cpp when instrumental is off, or when no adapter rule applies', () => {
        expect(stockOnAudioCpp(caps({ audiocpp: true, rule: 'adapter' }), 'stock', '', false)).toBe(true);
        expect(runsOnText(caps({ audiocpp: true, rule: 'adapter' }), 'stock', '', null, null, false)).toBe('Runs on audio.cpp.');
        expect(stockOnAudioCpp(caps({ audiocpp: true, rule: 'none' }), 'stock', '', true)).toBe(true);
        expect(liveEngineKeyOf('yue2', 'stock', caps({ audiocpp: true, rule: 'none' }), '', true)).toBe('audiocpp');
    });
});

describe('a stock song while the audio.cpp server is missing', () => {
    it('names the server, not the package', () => {
        expect(runsOnText(caps({ audiocpp: false, binary: false }), 'stock', '', null, null))
            .toBe('The audio.cpp server is not installed.');
        expect(runsOnText(caps({ audiocpp: false, binary: true }), 'stock', '', null, null))
            .toBe("audio.cpp's YuE2 3B package is not downloaded.");
        expect(runsOnText(caps({ audiocpp: undefined }), 'stock', '', null, null)).toBe('');
    });
});

describe('the engine settings\' precision columns', () => {
    const pkg = {
        family: 'yue2', backbone: 'stock', name: 'YuE2 3B', precision: 'q8_0',
        precisions: [{ precision: 'q8_0', label: 'Q8_0', size_bytes: 4_530_000_000, vram_mib: 5000 },
                     { precision: 'bf16', label: 'BF16', size_bytes: 7_500_000_000, vram_mib: null }],
    } as unknown as AudioCppPackage;

    it('follow the precision chosen in the form, not the saved one', () => {
        expect(precisionShown(pkg, 'bf16')?.size_bytes).toBe(7_500_000_000);
        expect(precisionShown(pkg, 'q8_0')?.size_bytes).toBe(4_530_000_000);
    });

    it('fall back to the saved one with nothing chosen, and to nothing where the package is not offered at it', () => {
        expect(precisionShown(pkg, '')?.precision).toBe('q8_0');
        expect(precisionShown(pkg, undefined)?.precision).toBe('q8_0');
        expect(precisionShown(pkg, 'q4_0')).toBeUndefined();
    });
});
