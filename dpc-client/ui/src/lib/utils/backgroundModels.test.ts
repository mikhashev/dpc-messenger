import { describe, it, expect } from 'vitest';
import {
    allowedValue,
    EMBEDDING_DEVICES,
    formatIdleSeconds,
    GLINER_DEVICES,
    KG_BACKENDS,
    parseIdleSeconds,
} from './backgroundModels';

describe('the option lists', () => {
    it('are the backend readers own sets — the embedding model knows mps, GLiNER does not', () => {
        expect(EMBEDDING_DEVICES).toEqual(['auto', 'cpu', 'cuda', 'mps']);
        expect(GLINER_DEVICES).toEqual(['auto', 'cpu', 'cuda']);
        expect(KG_BACKENDS).toEqual(['sqlite', 'grafeo']);
    });
});

describe('allowedValue', () => {
    it('takes a value its list knows, lowercased and trimmed', () => {
        expect(allowedValue('cuda', GLINER_DEVICES, 'auto')).toBe('cuda');
        expect(allowedValue(' CUDA ', EMBEDDING_DEVICES, 'auto')).toBe('cuda');
        expect(allowedValue('Sqlite', KG_BACKENDS, 'sqlite')).toBe('sqlite');
        expect(allowedValue('mps', EMBEDDING_DEVICES, 'auto')).toBe('mps');
    });
    it('answers the fallback for anything a select must not hold', () => {
        // mps is legal for the embedding model and not for GLiNER — the guard reads
        // the list it is given, not the key it came from.
        expect(allowedValue('mps', GLINER_DEVICES, 'auto')).toBe('auto');
        expect(allowedValue('postgres', KG_BACKENDS, 'sqlite')).toBe('sqlite');
        expect(allowedValue('', EMBEDDING_DEVICES, 'auto')).toBe('auto');
        expect(allowedValue('  ', GLINER_DEVICES, 'auto')).toBe('auto');
        expect(allowedValue(5, EMBEDDING_DEVICES, 'auto')).toBe('auto');
        expect(allowedValue(null, KG_BACKENDS, 'sqlite')).toBe('sqlite');
        expect(allowedValue(undefined, EMBEDDING_DEVICES, 'auto')).toBe('auto');
    });
});

describe('the idle seconds helpers', () => {
    it('formats valid finite numbers and falls back cleanly', () => {
        expect(formatIdleSeconds(30)).toBe('30');
        expect(formatIdleSeconds(0)).toBe('0');
        expect(formatIdleSeconds(12.5)).toBe('12.5');
        expect(formatIdleSeconds(' 45 ')).toBe('45');
        expect(formatIdleSeconds('')).toBe('30');
        expect(formatIdleSeconds(-5)).toBe('30');
        expect(formatIdleSeconds('bad')).toBe('30');
        expect(formatIdleSeconds(null)).toBe('30');
    });

    it('accepts non-negative numbers and refuses empty, non-numeric, or negative values', () => {
        expect(parseIdleSeconds('30', 'gliner_idle_s')).toEqual({ ok: true, value: 30 });
        expect(parseIdleSeconds('0', 'gliner_idle_s')).toEqual({ ok: true, value: 0 });
        expect(parseIdleSeconds(' 12.5 ', 'gliner_idle_s')).toEqual({ ok: true, value: 12.5 });
        expect(parseIdleSeconds(45, 'gliner_idle_s')).toEqual({ ok: true, value: 45 });

        expect(parseIdleSeconds('', 'gliner_idle_s')).toEqual({
            ok: false,
            error: 'gliner_idle_s cannot be empty (enter 0 or a positive number of seconds).',
        });
        expect(parseIdleSeconds('   ', 'gliner_idle_s').ok).toBe(false);
        expect(parseIdleSeconds('abc', 'gliner_idle_s').ok).toBe(false);
        expect(parseIdleSeconds('-1', 'gliner_idle_s').ok).toBe(false);
        expect(parseIdleSeconds(Number.NaN, 'gliner_idle_s').ok).toBe(false);
        expect(parseIdleSeconds(Number.POSITIVE_INFINITY, 'gliner_idle_s').ok).toBe(false);
    });
});

describe('parseIdleSeconds names the key it checks (gliner_idle_s beside embedding_idle_s)', () => {
    it('accepts the same values for gliner_idle_s and names that key when it refuses', () => {
        expect(parseIdleSeconds(' 30 ', 'gliner_idle_s')).toEqual({ ok: true, value: 30 });
        expect(parseIdleSeconds(0, 'gliner_idle_s')).toEqual({ ok: true, value: 0 });
        expect(parseIdleSeconds('', 'gliner_idle_s')).toEqual({
            ok: false,
            error: 'gliner_idle_s cannot be empty (enter 0 or a positive number of seconds).',
        });
        expect(parseIdleSeconds('-1', 'gliner_idle_s')).toEqual({
            ok: false,
            error: 'gliner_idle_s must be a non-negative number (0 = never).',
        });
        expect(parseIdleSeconds('-1', 'embedding_idle_s')).toEqual({
            ok: false,
            error: 'embedding_idle_s must be a non-negative number (0 = never).',
        });
    });

    it('names embedding_idle_s when it refuses, and accepts the same values', () => {
        expect(parseIdleSeconds('45', 'embedding_idle_s')).toEqual({ ok: true, value: 45 });
        expect(parseIdleSeconds('0', 'embedding_idle_s')).toEqual({ ok: true, value: 0 });
        expect(parseIdleSeconds('  ', 'embedding_idle_s')).toEqual({
            ok: false,
            error: 'embedding_idle_s cannot be empty (enter 0 or a positive number of seconds).',
        });
        expect(parseIdleSeconds('soon', 'embedding_idle_s')).toEqual({
            ok: false,
            error: 'embedding_idle_s must be a non-negative number (0 = never).',
        });
        expect(parseIdleSeconds(Number.NaN, 'embedding_idle_s').ok).toBe(false);
    });
});
