import { describe, it, expect } from 'vitest';
import {
    emptyMusicSettings,
    musicSettingsPayload,
    normaliseMusicSettings,
    normaliseDescribeAlias,
    isLegacyDescribeAlias,
    describeLegacyWarning,
    DESCRIBE_MODES,
    numberOr,
    YUE2_BACKBONES,
    ENGINE_DEVICES,
    MEL_BAND_ROFORMER_PRECISIONS,
    ACE_MUSIC_PRECISIONS,
    ACE_STEP_PRECISIONS,
    LYRICS_TRANSCRIBERS,
} from './musicSettings';

describe('the option lists', () => {
    it('are the backend readers own sets — the backbones and the documented devices', () => {
        expect(YUE2_BACKBONES).toEqual(['stock']);
        // '' is the engine's own pick; the four spellings are what --device documents.
        expect(ENGINE_DEVICES).toEqual(['', 'CUDA0', 'Vulkan0', 'MTL0', 'CPU']);
    });
});

describe('numberOr', () => {
    it('takes a finite number of at least the minimum', () => {
        expect(numberOr(8500, 1, 9994)).toBe(8500);
        expect(numberOr('120', 0, 300)).toBe(120);
        expect(numberOr(0, 0, 300)).toBe(0);
    });
    it('answers the fallback for anything a number input must not hold', () => {
        expect(numberOr(0, 1, 9994)).toBe(9994);
        expect(numberOr(-5, 0, 300)).toBe(300);
        expect(numberOr('soon', 0, 300)).toBe(300);
        expect(numberOr(NaN, 0, 300)).toBe(300);
        expect(numberOr(undefined, 1, 2)).toBe(2);
    });
});

describe('normaliseMusicSettings', () => {
    it('keeps an audio.cpp package precision audio.cpp offers, lower-cased, and the default otherwise', () => {
        expect(emptyMusicSettings().audiocpp_mel_band_roformer_precision).toBe('f16');
        expect(emptyMusicSettings().audiocpp_ace_music_precision).toBe('q8_0');
        const s = normaliseMusicSettings({ audiocpp_ace_music_precision: 'F16', audiocpp_mel_band_roformer_precision: 'q8_0' });
        expect([s.audiocpp_ace_music_precision, s.audiocpp_mel_band_roformer_precision]).toEqual(['f16', 'q8_0']);
        // q4_0 is offered for ACE Music only; bf16 for neither
        const t = normaliseMusicSettings({ audiocpp_ace_music_precision: 'bf16', audiocpp_mel_band_roformer_precision: 'q4_0' });
        expect([t.audiocpp_ace_music_precision, t.audiocpp_mel_band_roformer_precision]).toEqual(['q8_0', 'f16']);
        expect(MEL_BAND_ROFORMER_PRECISIONS).toEqual(['q8_0', 'f16']);
        expect(ACE_MUSIC_PRECISIONS).toEqual(['q4_0', 'q8_0', 'f16']);
    });
    it('keeps ACE-Step 1.5 Turbo on audio.cpp its own precision: bf16 default, q8_0 offered, q4_0 is ACE Music\'s', () => {
        expect(emptyMusicSettings().audiocpp_ace_step_precision).toBe('bf16');
        expect(ACE_STEP_PRECISIONS).toEqual(['bf16', 'q8_0']);
        const s = normaliseMusicSettings({ audiocpp_ace_step_precision: 'Q8_0', audiocpp_ace_music_precision: 'f16' });
        expect([s.audiocpp_ace_step_precision, s.audiocpp_ace_music_precision]).toEqual(['q8_0', 'f16']);
        const t = normaliseMusicSettings({ audiocpp_ace_step_precision: 'q4_0', audiocpp_ace_music_precision: 'bf16' });
        expect([t.audiocpp_ace_step_precision, t.audiocpp_ace_music_precision]).toEqual(['bf16', 'q8_0']);
    });
    it('keeps the speech-recognition package precisions: Qwen3-ASR defaults q8_0, GigaAM f16, another word falls back', () => {
        expect(emptyMusicSettings().audiocpp_qwen3_asr_precision).toBe('q8_0');
        expect(emptyMusicSettings().audiocpp_gigaam_asr_precision).toBe('f16');
        const s = normaliseMusicSettings({ audiocpp_qwen3_asr_precision: 'F16', audiocpp_gigaam_asr_precision: 'q8_0' });
        expect([s.audiocpp_qwen3_asr_precision, s.audiocpp_gigaam_asr_precision]).toEqual(['f16', 'q8_0']);
        const t = normaliseMusicSettings({ audiocpp_qwen3_asr_precision: 'q4_0', audiocpp_gigaam_asr_precision: 'bf16' });
        expect([t.audiocpp_qwen3_asr_precision, t.audiocpp_gigaam_asr_precision]).toEqual(['q8_0', 'f16']);
    });
    it('keeps an audio.cpp port of 0 (a free port at each start) and a set one', () => {
        expect(normaliseMusicSettings({ audiocpp_port: 0 }).audiocpp_port).toBe(0);
        expect(normaliseMusicSettings({ audiocpp_port: 18180 }).audiocpp_port).toBe(18180);
        expect(normaliseMusicSettings({ audiocpp_port: -1 }).audiocpp_port).toBe(9993);
    });

    it('0 is a valid port for every engine and the stream (a free port at each start); a negative falls back', () => {
        for (const [k, dflt] of [['acestep_port', 9995], ['yue2_port', 9994], ['stream_port', 9996], ['audiocpp_port', 9993]] as const) {
            expect(normaliseMusicSettings({ [k]: 0 })[k]).toBe(0);
            expect(normaliseMusicSettings({ [k]: 1 })[k]).toBe(1);
            expect(normaliseMusicSettings({ [k]: -1 })[k]).toBe(dflt);
        }
    });
    it('takes the command answer as it is', () => {
        const s = normaliseMusicSettings({
            yue2_port: 8500, yue2_backbone: 'stock', yue2_idle_stop_s: 120.5,
            agent_queue_max: 3, describe_alias: 'none', lrclib_enabled: false,
            export_dir: 'D:/exports', stream_ranges_linux: true, poll_interval_s: 30,
            yue2_instrumental_adapter: 'none',
        });
        expect(s.yue2_port).toBe(8500);
        expect(s.yue2_backbone).toBe('stock');
        expect(s.yue2_idle_stop_s).toBe(120.5);
        expect(s.agent_queue_max).toBe(3);
        expect(s.describe_alias).toBe('none');
        expect(s.lrclib_enabled).toBe(false);
        expect(s.export_dir).toBe('D:/exports');
        expect(s.stream_ranges_linux).toBe(true);
        expect(s.poll_interval_s).toBe(30);
        expect(s.yue2_instrumental_adapter).toBe('none');
    });
    it('answers the defaults for whatever the command did not say', () => {
        expect(normaliseMusicSettings(null)).toEqual(emptyMusicSettings());
        expect(normaliseMusicSettings({})).toEqual(emptyMusicSettings());
        expect(normaliseMusicSettings({ status: 'error' })).toEqual(emptyMusicSettings());
    });
    it('keeps only the values a select may hold', () => {
        // A stored device or backbone the reader would silently replace must not sit in
        // a select whose options do not name it.
        const s = normaliseMusicSettings({ yue2_backbone: 'turbo', yue2_device: 'cuda', acestep_device: 'gpu' });
        expect(s.yue2_backbone).toBe('stock');
        expect(s.yue2_device).toBe('');
        expect(s.acestep_device).toBe('');
    });
    it('keeps free text as free text, trimmed, and preserves legacy describe_alias verbatim', () => {
        const s = normaliseMusicSettings({ yue2_binary: '  C:/yue-server.exe  ', describe_alias: ' other ' });
        expect(s.yue2_binary).toBe('C:/yue-server.exe');
        expect(s.describe_alias).toBe('other');
    });
    it('normalises describe_alias for the Auto / Off select while keeping legacy aliases', () => {
        expect(DESCRIBE_MODES.map((m) => m.value)).toEqual(['auto', 'none']);
        expect(normaliseDescribeAlias('auto')).toBe('auto');
        expect(normaliseDescribeAlias(' AudioCpp ')).toBe('auto');
        expect(normaliseDescribeAlias('none')).toBe('none');
        expect(normaliseDescribeAlias('off')).toBe('none');
        expect(normaliseDescribeAlias('false')).toBe('none');
        expect(normaliseDescribeAlias('0')).toBe('none');
        expect(normaliseDescribeAlias('')).toBe('none');
        expect(normaliseDescribeAlias('music_flamingo')).toBe('music_flamingo');
        expect(normaliseDescribeAlias(undefined)).toBe('auto');
        expect(isLegacyDescribeAlias('auto')).toBe(false);
        expect(isLegacyDescribeAlias('none')).toBe(false);
        expect(isLegacyDescribeAlias('music_flamingo')).toBe(true);
        expect(describeLegacyWarning('auto')).toBe('');
        expect(describeLegacyWarning('music_flamingo')).toContain('music_flamingo');
        expect(describeLegacyWarning('music_flamingo')).toContain('retired');
        expect(describeLegacyWarning('music_flamingo', 'custom core reason')).toBe('custom core reason');
    });
});

describe('musicSettingsPayload', () => {
    it('carries only the keys the draft changed — a key left alone keeps its stored value', () => {
        const loaded = emptyMusicSettings();
        const draft = { ...loaded, yue2_port: 8500, lrclib_enabled: false };
        expect(musicSettingsPayload(loaded, draft)).toEqual({ yue2_port: 8500, lrclib_enabled: false });
    });
    it('answers nothing when nothing changed', () => {
        const loaded = emptyMusicSettings();
        expect(musicSettingsPayload(loaded, { ...loaded })).toEqual({});
    });
    it('sees a change back to the loaded value as no change', () => {
        const loaded = { ...emptyMusicSettings(), yue2_port: 8500 };
        expect(musicSettingsPayload(loaded, { ...loaded, yue2_port: 8500 })).toEqual({});
    });
});

describe('lyrics_transcriber', () => {
    it('offers the three speech-recognition models in audio.cpp\'s words, Whisper first', () => {
        expect(LYRICS_TRANSCRIBERS.map((t) => t.value)).toEqual(['whisper', 'qwen3_asr', 'gigaam_asr']);
        expect(LYRICS_TRANSCRIBERS.map((t) => t.label)).toEqual([
            'Whisper (voice provider)', 'Qwen3-ASR (audio.cpp)', 'GigaAM v4 (audio.cpp, Russian and English)']);
    });
    it('defaults to whisper and keeps a word the reader knows, lower-cased and trimmed', () => {
        expect(emptyMusicSettings().lyrics_transcriber).toBe('whisper');
        expect(normaliseMusicSettings({}).lyrics_transcriber).toBe('whisper');
        expect(normaliseMusicSettings({ lyrics_transcriber: 'gigaam_asr' }).lyrics_transcriber).toBe('gigaam_asr');
        expect(normaliseMusicSettings({ lyrics_transcriber: ' Qwen3_ASR ' }).lyrics_transcriber).toBe('qwen3_asr');
    });
    it('falls back to whisper for another word or another type', () => {
        expect(normaliseMusicSettings({ lyrics_transcriber: 'voxtral' }).lyrics_transcriber).toBe('whisper');
        expect(normaliseMusicSettings({ lyrics_transcriber: 3 }).lyrics_transcriber).toBe('whisper');
        expect(normaliseMusicSettings({ lyrics_transcriber: '' }).lyrics_transcriber).toBe('whisper');
    });
    it('is saved alone when it is the one key the draft changed', () => {
        const loaded = emptyMusicSettings();
        expect(musicSettingsPayload(loaded, { ...loaded, lyrics_transcriber: 'qwen3_asr' })).toEqual({ lyrics_transcriber: 'qwen3_asr' });
        expect(musicSettingsPayload(loaded, { ...loaded, auto_align_lyrics: false })).toEqual({ auto_align_lyrics: false });
    });
});
