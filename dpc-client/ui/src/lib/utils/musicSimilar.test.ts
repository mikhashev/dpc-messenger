import { describe, expect, it } from 'vitest';
import {
    ACESTEP_SAME_STYLE_WITHDRAWN,
    MISSING_LYRICS,
    applyDescription,
    buildSimilarRequest,
    captionFromKeep,
    coverFormFromJob,
    coverJobSourceId,
    defaultCoverEngine,
    defaultEngine,
    defaultSameStyleEngine,
    describerOf,
    emptySimilarForm,
    keepFromSource,
    keptValues,
    sectionFromRegion,
    offersAcestepCover,
    sameStyleAcestepProblem,
    similarFieldOf,
    songSupport,
    sourceAudioProblem,
    useAcestepCover,
    validateSimilarForm,
    type SongSource,
} from './musicSimilar';

const local: SongSource = { id: 'trk_1', title: 'Night Drive', kind: 'local', durationS: 212.4, hashState: 'done' };

describe('the generate-similar dialog', () => {
    it('starts with the SPEC defaults and the source length as the duration', () => {
        const f = emptySimilarForm(local);
        expect(f.mode).toBe('same_style');
        expect(f.keep).toEqual({ genre: true, bpm: true, key: false, timesig: false, mood: true, structure: false, vocals: true });
        expect(f.durationS).toBe('212');
        expect(f.reference).toBe('description');
    });

    it('builds the caption from the kept values that have one', () => {
        const f = emptySimilarForm(local);
        f.keepValues = { ...f.keepValues, genre: 'synthwave', bpm: '96', key: 'E minor', mood: 'nostalgic', vocals: 'instrumental' };
        expect(keptValues(f)).toEqual({ genre: 'synthwave', bpm: 96, mood: 'nostalgic', vocals: 'instrumental' });
        expect(captionFromKeep(f)).toBe('synthwave, nostalgic, 96 BPM, instrumental');
        f.keep.key = true;
        expect(captionFromKeep(f)).toContain('E minor');
    });

    it('sends a same-style request on yue2 with the kept values and lyrics mode, and refuses acestep for it (withdrawn)', () => {
        const f = emptySimilarForm(local);
        f.keepValues.genre = 'lo-fi';
        f.lyricsMode = 'new';
        f.lyricsTheme = ' rainy mornings ';
        const v = validateSimilarForm(f);
        expect(v.ok).toBe(true);
        if (!v.ok) return;
        expect(v.type).toBe('generate_similar');
        expect(v.trackId).toBe('trk_1');
        expect(v.params).toMatchObject({ caption: 'lo-fi', variants: 2, engine: 'yue2', keep: { genre: 'lo-fi' },
                                         lyrics_mode: 'new', lyrics_theme: 'rainy mornings' });
        // ACE-Step's same style was withdrawn (Mike's call, 2026-12-21): the form says so, whatever else is filled in
        for (const reference of ['description', 'audio'] as const) {
            const ace = validateSimilarForm({ ...f, engine: 'acestep', reference });
            expect(ace.ok).toBe(false);
            expect(!ace.ok && ace.errors.form).toBe(ACESTEP_SAME_STYLE_WITHDRAWN);
        }
    });

    it('sends the person\'s own lyrics as written, marks and line breaks included, and then no theme', () => {
        const f = emptySimilarForm(local);
        f.keepValues.genre = 'lo-fi';
        f.lyricsMode = 'new';
        f.lyricsTheme = 'rain';
        f.lyricsText = '[verse]\nого\u0301нь\n\n[chorus]\nладонь\n';
        const v = validateSimilarForm(f);
        expect(v).toMatchObject({ ok: true, params: { lyrics_mode: 'new', lyrics: f.lyricsText } });
        expect(v.ok && 'lyrics_theme' in v.params).toBe(false);
        // a job of this type refuses a check record: it is not sent
        expect(v.ok && 'lyrics_prep' in v.params).toBe(false);
    });

    it('sends no own lyrics when the box is blank, or under another lyrics mode or a cover', () => {
        const f = emptySimilarForm(local);
        f.keepValues.genre = 'lo-fi';
        f.lyricsTheme = 'rain';
        f.lyricsText = ' \n ';
        const blank = validateSimilarForm({ ...f, lyricsMode: 'new' });
        expect(blank).toMatchObject({ ok: true, params: { lyrics_theme: 'rain' } });
        expect(blank.ok && 'lyrics' in blank.params).toBe(false);
        f.lyricsText = 'my line';
        for (const other of [{ ...f, lyricsMode: 'none' as const }, { ...f, lyricsMode: 'reuse' as const },
                             { ...emptySimilarForm(local, 'cover'), caption: 'jazz', captionEdited: true, lyricsMode: 'new' as const, lyricsText: 'my line' }]) {
            const v = validateSimilarForm(other);
            expect(v.ok).toBe(true);
            expect(v.ok && 'lyrics' in v.params).toBe(false);
        }
    });

    it('sends a cover on yue2 by default with the lead melody and no duration; acestep with the strength', () => {
        const f = emptySimilarForm(local, 'cover');
        expect(f.engine).toBe('yue2');
        expect(validateSimilarForm(f).ok).toBe(false);               // the target style is required
        f.caption = 'bossa nova';
        f.captionEdited = true;
        f.durationS = '5000';                                        // a cover is as long as its source: not sent
        expect(validateSimilarForm(f)).toMatchObject({ ok: true, params: { caption: 'bossa nova', variants: 2,
                                                       engine: 'yue2', lyrics_mode: 'reuse', cot: 'melody' } });
        f.coverScore = 'vocal';
        expect(validateSimilarForm(f)).toMatchObject({ params: { cot: 'melody', vocal_only: true } });
        f.coverScore = 'full';
        const full = validateSimilarForm(f);
        expect(full.ok && full.params.cot).toBe('full');
        expect(full.ok && 'vocal_only' in full.params).toBe(false);
        const a = useAcestepCover({ ...f, coverStrength: 0.6 });
        expect(a.engineChosen).toBe(true);
        expect(validateSimilarForm(a)).toEqual({ ok: true, type: 'cover', trackId: 'trk_1', params: {
            caption: 'bossa nova', variants: 2, engine: 'acestep', lyrics_mode: 'reuse', cover_strength: 0.6 } });
    });

    it('offers an acestep cover when a yue2 cover has no lyrics, by the form or by the core', () => {
        const f = { ...emptySimilarForm(local, 'cover'), caption: 'punk', captionEdited: true, coverLyrics: 'none' as const };
        const y = validateSimilarForm(f);
        expect(!y.ok && y.errors.form).toBe(MISSING_LYRICS);
        expect(offersAcestepCover(f, MISSING_LYRICS)).toBe(true);
        expect(offersAcestepCover({ ...f, coverLyrics: 'reuse' }, 'the track has none stored', 'missing_lyrics')).toBe(true);
        expect(offersAcestepCover(useAcestepCover(f), MISSING_LYRICS)).toBe(false);
        expect(validateSimilarForm(useAcestepCover(f)).ok).toBe(true);
    });

    it('starts the cover on the engine the report says runs: yue2, or acestep when yue2 cannot', () => {
        const ok = { features: { cover: { default_engine: 'yue2', fallback_engine: null,
                                          cover_engines: { yue2: { status: 'supported' }, acestep: { status: 'supported' } } } } };
        expect(defaultCoverEngine(ok)).toBe('yue2');
        const missing = { features: { cover: { default_engine: 'yue2', fallback_engine: 'acestep',
                                               cover_engines: { yue2: { status: 'unsupported' }, acestep: { status: 'supported' } } } } };
        expect(defaultCoverEngine(missing)).toBe('acestep');
        expect(defaultCoverEngine(null)).toBe('yue2');
    });

    it("says a web track's audio waits for the streaming integration, but its description works", () => {
        const f = emptySimilarForm({ ...local, kind: 'web' }, 'cover');
        expect(sourceAudioProblem(f)).toMatch(/Yandex Music \/ SoundCloud integration/);
        const caps = { features: { web_source_audio: { status: 'planned', reason: 'listening comes with the integration' } } };
        expect(sourceAudioProblem(f, caps)).toBe('Listening comes with the integration.');
        expect(songSupport(caps, f)).toEqual({ ok: false, reason: 'Listening comes with the integration.' });
        const s = emptySimilarForm({ ...local, kind: 'web' });
        expect(sourceAudioProblem(s)).toMatch(/integration/);               // yue2 opens on the track's own codes
        s.engine = 'acestep';
        expect(sourceAudioProblem(s)).toBe('');
        s.reference = 'audio';
        expect(sourceAudioProblem(s)).toMatch(/integration/);
        expect(sourceAudioProblem(emptySimilarForm({ ...local, hashState: 'pending' }, 'cover'))).toMatch(/hashed/);
    });

    it('reads support from the capability report per mode and engine', () => {
        const caps = {
            job_types: { generate_similar: { status: 'supported', reason: 'acestep.cpp text2music' } },
            features: {
                audio_reference: { status: 'unsupported', reason: 'ffmpeg is not on PATH' },
                cover: { cover_engines: { acestep: { status: 'supported', reason: 'task cover' },
                                          yue2: { status: 'unsupported', reason: 'yue2.cpp cover: transcriber missing' } } },
            },
        };
        const f = emptySimilarForm(local);
        expect(songSupport(caps, f)).toEqual({ ok: false, reason: 'This core does not report same style on yue2.' });
        // ACE-Step's same style is withdrawn: the core's words when its report has them, ours when it does not
        f.engine = 'acestep';
        expect(songSupport(caps, f)).toEqual({ ok: false, reason: ACESTEP_SAME_STYLE_WITHDRAWN });
        f.reference = 'audio';
        expect(songSupport(caps, f)).toEqual({ ok: false, reason: ACESTEP_SAME_STYLE_WITHDRAWN });
        const told = { ...caps, engines: { acestep: { runs_on_by_job: { generate_similar: { engine: null, reason: 'the core says so' } } } } };
        expect(songSupport(told, f)).toEqual({ ok: false, reason: 'the core says so' });
        expect(sameStyleAcestepProblem(told)).toBe('the core says so');
        expect(sameStyleAcestepProblem(caps)).toBeNull();                         // an older core withdraws nothing in its report
        // the neighbour: a cover on acestep is still supported
        const c = emptySimilarForm(local, 'cover');
        expect(songSupport(caps, c)).toEqual({ ok: false, reason: 'yue2.cpp cover: transcriber missing' });
        c.engine = 'acestep';
        expect(songSupport(caps, c).ok).toBe(true);
        expect(songSupport(null, c).ok).toBe(false);
    });

    it('sends a same-style request on yue2 by default: the opening section, the new part, the boxes left to the describer', () => {
        const f = emptySimilarForm(local);
        expect(f.engine).toBe('yue2');
        expect([f.sectionStart, f.sectionEnd]).toEqual(['0', '30']);
        expect(keepFromSource(f)).toEqual(['genre', 'bpm', 'mood', 'vocals']);   // checked by default, no value typed
        f.keepValues.bpm = '96';
        f.durationS = '60';
        const v = validateSimilarForm(f);
        expect(v).toEqual({ ok: true, type: 'generate_similar', trackId: 'trk_1', params: {
            caption: '96 BPM', variants: 2, engine: 'yue2', source_section: { start_s: 0, end_s: 30 },
            section_words_first: true, duration_s: 60,
            keep: { bpm: 96 }, lyrics_mode: 'none', keep_from_source: ['genre', 'mood', 'vocals'] } });
        const empty = { ...emptySimilarForm(local), keep: { genre: false, bpm: false, key: false, timesig: false, mood: false,
                                                            structure: true, vocals: false } };
        const e = validateSimilarForm(empty);                // an empty style is the describer's on yue2
        expect(e.ok && e.params.caption).toBe('');
        expect(e.ok && 'keep_from_source' in e.params).toBe(false);          // structure is not the describer's
        expect(validateSimilarForm({ ...empty, engine: 'acestep' }).ok).toBe(false);
    });

    it('sends the section-words switch on yue2 same style, on by default, and off when unchecked; never on acestep', () => {
        const f = { ...emptySimilarForm(local), caption: 'folk', captionEdited: true };
        expect(f.sectionWordsFirst).toBe(true);
        const on = validateSimilarForm(f);
        expect(on.ok && on.params.section_words_first).toBe(true);
        const off = validateSimilarForm({ ...f, sectionWordsFirst: false });
        expect(off.ok && off.params.section_words_first).toBe(false);
        expect(off.ok && buildSimilarRequest({ ...f, sectionWordsFirst: false }, off.params).form?.section_words_first).toBe(false);
        const ace = validateSimilarForm({ ...f, engine: 'acestep' });
        expect(ace.ok).toBe(false);                                           // withdrawn: no request carries it at all
        const cover = validateSimilarForm({ ...emptySimilarForm(local, 'cover'), caption: 'bossa', captionEdited: true });
        expect(cover.ok && 'section_words_first' in cover.params).toBe(false);
    });

    it('holds the opening section to 10-60 s of the track and the new part under 360 s with it', () => {
        const f = { ...emptySimilarForm(local), caption: 'folk', captionEdited: true };
        for (const [a, b] of [['0', '9'], ['0', '61'], ['200', '230'], ['-1', '20'], ['x', '20']]) {
            const v = validateSimilarForm({ ...f, sectionStart: a, sectionEnd: b });
            expect(!v.ok && v.errors.form).toMatch(/Opening section/);
        }
        const over = validateSimilarForm({ ...f, sectionEnd: '60', durationS: '301' });
        expect(!over.ok && over.errors.duration).toMatch(/new part.*300/);
        expect(validateSimilarForm({ ...f, sectionEnd: '60', durationS: '300' }).ok).toBe(true);
        expect(emptySimilarForm({ ...local, durationS: 20.01 }).sectionEnd).toBe('20');
    });

    it('takes the waveform selection as the opening section when it is long enough', () => {
        expect(sectionFromRegion({ start: 70.013, end: 100.03 })).toEqual({ start: '70', end: '100.04' });
        expect(sectionFromRegion({ start: 10, end: 95 })).toEqual({ start: '10', end: '70' });   // held to 60 s
        expect(sectionFromRegion({ start: 10, end: 15 })).toBeNull();
        expect(sectionFromRegion(null)).toBeNull();
    });

    it('fills the empty fields from a description and leaves what was typed', () => {
        const f = emptySimilarForm(local);
        f.keepValues.genre = 'my folk';
        const d = applyDescription(f, { caption: 'kazakh folk ballad, dombra', keep: { genre: 'kazakh folk', bpm: 96, vocals: 'vocals' } });
        expect(d.keepValues.genre).toBe('my folk');
        expect(d.keepValues.bpm).toBe('96');
        expect(d.keepValues.vocals).toBe('vocals');
        expect(d.caption).toBe('kazakh folk ballad, dombra');
        expect(d.captionEdited).toBe(true);
        const typed = applyDescription({ ...f, caption: 'mine', captionEdited: true }, { caption: 'theirs', keep: {} });
        expect(typed.caption).toBe('mine');
    });

    it('sends filled and edited Keep values alongside the described caption on yue2', () => {
        let f = emptySimilarForm(local);
        f = applyDescription(f, {
            caption: 'kazakh folk ballad, dombra, male vocals, wistful',
            keep: { genre: 'kazakh folk', bpm: 96, key: 'D minor', timesig: '3/4', mood: 'wistful', vocals: 'vocals' },
        });
        f.keepValues.bpm = '128';
        f.keep.key = true;
        const v = validateSimilarForm(f);
        expect(v).toEqual({
            ok: true,
            type: 'generate_similar',
            trackId: 'trk_1',
            params: {
                caption: 'kazakh folk ballad, dombra, male vocals, wistful',
                variants: 2,
                engine: 'yue2',
                source_section: { start_s: 0, end_s: 30 },
                section_words_first: true,
                duration_s: 212,
                keep: { genre: 'kazakh folk', bpm: 128, key: 'D minor', mood: 'wistful', vocals: 'vocals' },
                lyrics_mode: 'none',
            },
        });
    });

    it('starts same style on the engine the report says runs, and reads the describer', () => {
        const same = (yue2: string, fallback: string | null) => ({ features: { same_style: { default_engine: 'yue2',
            fallback_engine: fallback, same_style_engines: { yue2: { status: yue2, reason: 'r' }, acestep: { status: 'supported' } } },
            describe: { status: 'supported', alias: 'music_flamingo', reason: 'ok' } } });
        expect(defaultSameStyleEngine(same('supported', null))).toBe('yue2');
        expect(defaultSameStyleEngine(same('unsupported', 'acestep'))).toBe('yue2');   // ACE-Step's same style is withdrawn
        expect(defaultSameStyleEngine({ features: {} })).toBe('yue2');
        expect(defaultSameStyleEngine(null)).toBe('yue2');
        expect(defaultEngine(same('unsupported', 'acestep'), 'cover')).toBe('yue2');
        expect(describerOf(same('supported', null))).toEqual({ ok: true, alias: 'music_flamingo', reason: 'ok' });
        expect(describerOf(null).ok).toBe(false);
        const caps = { job_types: { generate_similar: { status: 'supported' } }, ...same('unsupported', 'acestep') };
        expect(songSupport(caps, emptySimilarForm(local))).toEqual({ ok: false, reason: 'r' });
    });

    it('maps a core refusal to its field', () => {
        expect(similarFieldOf('duration_s')).toBe('duration');
        expect(similarFieldOf('track_id')).toBe('source');
        expect(similarFieldOf('lyrics')).toBe('form');
    });
});

describe('Open in form on a cover job (the form from the job\'s parameters)', () => {
    const job = (params: Record<string, unknown>) => ({ params: { source_track_id: 'trk_1', ...params } });
    const sent = (f: ReturnType<typeof coverFormFromJob>) => {
        const v = validateSimilarForm(f);
        return v.ok ? v.params : null;
    };

    it('keeps RS-FTW v2, the seed, the style and the score of a yue2 cover, and sends them', () => {
        const f = coverFormFromJob(local, job({
            engine: 'yue2', backbone: 'rs-ftw-4.6b-v2', caption: 'bossa nova, nylon guitar', seed: 4242, variants: 3,
            cot: 'melody', vocal_only: true, lyrics_mode: 'reuse', vocal_notes: 'rosvot',
        }));
        expect(f).toMatchObject({ mode: 'cover', engine: 'yue2', engineChosen: true, backbone: 'rs-ftw-4.6b-v2',
            caption: 'bossa nova, nylon guitar', seed: '4242', variants: 3, coverScore: 'vocal', coverLyrics: 'reuse', vocalNotes: '' });   // Mike, team chat 946: not carried
        expect(sent(f)).toEqual({ caption: 'bossa nova, nylon guitar', variants: 3, engine: 'yue2', lyrics_mode: 'reuse',
            cot: 'melody', vocal_only: true, backbone: 'rs-ftw-4.6b-v2', seed: 4242 });
    });

    it('carries no vocal notes from a job, ROSVOT or SheetSage2, and sends none', () => {
        for (const notes of ['rosvot', 'sheetsage2']) {
            const f = coverFormFromJob(local, job({ engine: 'yue2', caption: 'x', vocal_notes: notes }));
            expect(f.vocalNotes).toBe('');
            expect(sent(f)).not.toHaveProperty('vocal_notes');
        }
    });

    it('takes no lyrics from the job: the form asks the core for the track\'s current ones', () => {
        const f = coverFormFromJob(local, job({ engine: 'yue2', caption: 'x', lyrics: ['old line'], lyrics_times: [1.5],
            lyrics_source: 'stored', lyrics_mode: 'reuse' }));
        const p = sent(f)!;
        expect(p).not.toHaveProperty('lyrics');
        expect(p).not.toHaveProperty('lyrics_times');
        expect(p).not.toHaveProperty('lyrics_source');
        expect(p.lyrics_mode).toBe('reuse');
    });

    it('reads a job without a backbone as stock (not sent, the core default), and full score as full', () => {
        const f = coverFormFromJob(local, job({ engine: 'yue2', caption: 'punk', cot: 'full' }));
        expect(f.backbone).toBe('stock');
        expect(f.coverScore).toBe('full');
        expect(sent(f)).not.toHaveProperty('backbone');
        // an unknown backbone word does not become a choice either
        expect(coverFormFromJob(local, job({ engine: 'yue2', caption: 'a', backbone: 'nope' })).backbone).toBe('stock');
    });

    it('maps an acestep cover: strength, vocal language, no backbone, no score', () => {
        const f = coverFormFromJob(local, job({ engine: 'acestep', caption: 'jazz', cover_strength: 0.4, seed: 7,
            lyrics_mode: 'none', vocal_language: 'en', backbone: 'rs-ftw-4.6b-v2' }));
        expect(f).toMatchObject({ engine: 'acestep', coverStrength: 0.4, coverLyrics: 'none', backbone: 'stock', seed: '7' });
        expect(sent(f)).toEqual({ caption: 'jazz', variants: 2, engine: 'acestep', lyrics_mode: 'none', cover_strength: 0.4, seed: 7 });
    });

    it('leaves an empty or bad seed to the core, and refuses an out-of-range one typed in the form', () => {
        expect(coverFormFromJob(local, job({ engine: 'yue2', caption: 'a', seed: null })).seed).toBe('');
        const f = coverFormFromJob(local, job({ engine: 'yue2', caption: 'a' }));
        expect(sent(f)).not.toHaveProperty('seed');
        expect(validateSimilarForm({ ...f, seed: '99999999999' }).ok).toBe(false);
        expect(validateSimilarForm({ ...f, seed: 'abc' }).ok).toBe(false);
        expect(validateSimilarForm({ ...f, seed: ' 12 ' })).toMatchObject({ ok: true, params: { seed: 12 } });
    });

    it('finds the source track in params, else in the job', () => {
        expect(coverJobSourceId({ params: { source_track_id: 'a' }, track_id: 'b' })).toBe('a');
        expect(coverJobSourceId({ params: {}, track_id: 'b' })).toBe('b');
        expect(coverJobSourceId({ params: {} })).toBeNull();
    });

    it('a plain Cover form still sends no backbone and no seed', () => {
        const f = { ...emptySimilarForm(local, 'cover'), caption: 'bossa', captionEdited: true };
        const p = sent(f)!;
        expect(p).not.toHaveProperty('backbone');
        expect(p).not.toHaveProperty('seed');
        expect(p).not.toHaveProperty('vocal_notes');
    });
});

describe('a cover on another backbone (review P1-6, P2)', () => {
    const door = (status: string, reason = '') => ({ status, reason });
    const capsOf = (opts: { stock?: string; sheet?: boolean; rsftw?: boolean }) => ({
        engines: { yue2: { backbones: {
            stock: { present: true },
            'rs-ftw-4.6b-v2': { present: opts.rsftw ?? true },   // the real shape: `present` on the backbone (capabilities.py)
        } } },
        audiocpp: { packages: [{ family: 'sheetsage2', present: opts.sheet ?? true }] },
        features: { cover: { cover_engines: { yue2: door(opts.stock ?? 'unsupported', 'stock door shut'), acestep: door('supported') } } },
    });
    const cover = (backbone: string) => ({ ...emptySimilarForm(local, 'cover'), backbone });

    it('RS-FTW runs without the stock door, but not without SheetSage2 or its package', () => {
        expect(songSupport(capsOf({}), cover('rs-ftw-4.6b-v2')).ok).toBe(true);
        expect(songSupport(capsOf({ sheet: false }), cover('rs-ftw-4.6b-v2'))).toEqual({ ok: false, reason: "audio.cpp's SheetSage2 package is not downloaded." });
        expect(songSupport(capsOf({ rsftw: false }), cover('rs-ftw-4.6b-v2')).reason).toBe('RS-FTW 4.6B v2 (audio.cpp): not installed');
    });

    it('stock follows the door as before', () => {
        expect(songSupport(capsOf({}), cover('stock'))).toEqual({ ok: false, reason: 'stock door shut' });
        expect(songSupport(capsOf({ stock: 'supported' }), cover('stock')).ok).toBe(true);
    });

    describe('with the per-backbone verdict (features.cover.cover_by_backbone)', () => {
        const verdicts = (v: Record<string, [string, string?]>, opts = {}) => {
            const c = capsOf(opts) as any;
            c.features.cover.cover_by_backbone = Object.fromEntries(
                Object.entries(v).map(([k, [status, reason = '']]) => [k, { status, reason }]));
            return c;
        };
        it('RS-FTW follows its own verdict, whatever the packages list or the stock door say', () => {
            const ok = verdicts({ stock: ['unsupported', 'x'], 'rs-ftw-4.6b-v2': ['supported'] }, { sheet: false });
            expect(songSupport(ok, cover('rs-ftw-4.6b-v2'))).toEqual({ ok: true, reason: '' });
            const no = verdicts({ 'rs-ftw-4.6b-v2': ['unsupported', 'ffmpeg is not on PATH'] });
            expect(songSupport(no, cover('rs-ftw-4.6b-v2'))).toEqual({ ok: false, reason: 'ffmpeg is not on PATH' });
        });
        it('a backbone file that is not here is said first, and a backbone the report omits falls back', () => {
            const c = verdicts({ 'rs-ftw-4.6b-v2': ['supported'] }, { rsftw: false });
            expect(songSupport(c, cover('rs-ftw-4.6b-v2')).reason).toMatch(/not installed/);
            const partial = verdicts({ stock: ['supported'] }, { stock: 'supported' });
            expect(songSupport(partial, cover('rs-ftw-4.6b-v2')).ok).toBe(true);              // fallback: SheetSage2 here
        });
    });

    it('an acestep cover ignores the backbone', () => {
        expect(songSupport(capsOf({ sheet: false }), { ...cover('rs-ftw-4.6b-v2'), engine: 'acestep' }).ok).toBe(true);
    });

    it('seed 0 is a seed: it is carried and sent; the neighbour, 1', () => {
        const f = coverFormFromJob(local, { params: { source_track_id: 't', engine: 'yue2', caption: 'a', seed: 0 } });
        expect(f.seed).toBe('0');
        expect(validateSimilarForm(f)).toMatchObject({ ok: true, params: { seed: 0 } });
        expect(coverFormFromJob(local, { params: { engine: 'yue2', caption: 'a', seed: 1 } }).seed).toBe('1');
        const v = validateSimilarForm({ ...f, seed: '0' });
        expect(v.ok && buildSimilarRequest(f, v.params).form).toMatchObject({ seed: 0 });
    });

    it('opening a job carries its title', () => {
        const f = coverFormFromJob(local, { params: { engine: 'yue2', caption: 'a' }, request: { title: 'My rework' } });
        expect(f.title).toBe('My rework');
        expect(coverFormFromJob(local, { params: { engine: 'yue2', caption: 'a' }, request: null }).title).toBe('');
        expect(coverFormFromJob(local, { params: { engine: 'yue2', caption: 'a' } }).title).toBe('');
    });

    it('ROSVOT is sent with stock and RS-FTW', () => {
        const base = { ...emptySimilarForm(local, 'cover'), caption: 'a', captionEdited: true, vocalNotes: 'rosvot' };
        const p = (backbone: string) => { const v = validateSimilarForm({ ...base, backbone }); return v.ok ? v.params : null; };
        expect(p('stock')).toMatchObject({ vocal_notes: 'rosvot' });
        expect(p('rs-ftw-4.6b-v2')).toMatchObject({ vocal_notes: 'rosvot' });
    });

    it('a seed error does not hide the missing-lyrics error that carries the acestep offer', () => {
        const f = { ...emptySimilarForm(local, 'cover'), caption: 'a', captionEdited: true, coverLyrics: 'none' as const, seed: 'abc' };
        const v = validateSimilarForm(f);
        expect(!v.ok && v.errors.form).toBe(MISSING_LYRICS);
        const w = validateSimilarForm({ ...f, coverLyrics: 'reuse' });
        expect(!w.ok && w.errors.form).toMatch(/Seed must be/);
    });
});

describe('a same-style song on another backbone (core generate_similar takes `backbone` as a cover does)', () => {
    const sameStyle = (backbone: string) => ({ ...emptySimilarForm(local, 'same_style'), engine: 'yue2' as const, backbone });
    const capsOf = (verdicts: Record<string, [string, string?]> | null) => ({
        job_types: { generate_similar: { status: 'supported' } },
        engines: { yue2: { backbones: { stock: { present: true }, 'rs-ftw-4.6b-v2': { present: true } } } },
        features: { same_style: {
            same_style_engines: { yue2: { status: 'supported', reason: 'stock door' }, acestep: { status: 'supported' } },
            ...(verdicts ? { same_style_by_backbone: Object.fromEntries(
                Object.entries(verdicts).map(([k, [status, reason = '']]) => [k, { status, reason }])) } : {}) } },
    });

    it('sends the backbone it names, and nothing for stock or on acestep', () => {
        const rs = validateSimilarForm(sameStyle('rs-ftw-4.6b-v2'));
        expect(rs.ok && rs.params.backbone).toBe('rs-ftw-4.6b-v2');
        const stock = validateSimilarForm(sameStyle('stock'));
        expect(stock.ok && 'backbone' in stock.params).toBe(false);
        const empty = validateSimilarForm(sameStyle(''));
        expect(empty.ok && 'backbone' in empty.params).toBe(false);
        const onAcestep = validateSimilarForm({ ...sameStyle('rs-ftw-4.6b-v2'), engine: 'acestep' as const });
        expect(onAcestep.ok).toBe(false);                                     // withdrawn: nothing is sent
    });

    it('is judged by the backbone\'s own verdict, not the stock door', () => {
        const caps = capsOf({ stock: ['supported'], 'rs-ftw-4.6b-v2': ['unsupported', 'needs the audio tokenizer'] });
        expect(songSupport(caps, sameStyle('rs-ftw-4.6b-v2'))).toEqual({ ok: false, reason: 'needs the audio tokenizer' });
        expect(songSupport(caps, sameStyle('stock')).ok).toBe(true);
        const open = capsOf({ 'rs-ftw-4.6b-v2': ['supported'] });
        expect(songSupport(open, sameStyle('rs-ftw-4.6b-v2'))).toEqual({ ok: true, reason: '' });
    });

    it('says a backbone whose file is not here first, and an older core without verdicts falls back to the engine door', () => {
        const c = capsOf({ 'rs-ftw-4.6b-v2': ['supported'] }) as any;
        c.engines.yue2.backbones['rs-ftw-4.6b-v2'].present = false;
        expect(songSupport(c, sameStyle('rs-ftw-4.6b-v2')).reason).toBe('RS-FTW 4.6B v2 (audio.cpp): not installed');
        expect(songSupport(capsOf(null), sameStyle('stock'))).toEqual({ ok: true, reason: 'stock door' });
    });

    it('on an older core, an RS-FTW backbone needs audio.cpp\'s audio tokenizer package; stock does not (review 1031, P1-5)', () => {
        const withTokenizer = (present: boolean | null) => {
            const c = capsOf(null) as any;
            c.audiocpp = { packages: present === null ? [] : [{ family: 'yue2_audio_tokenizer', present }] };
            return c;
        };
        const missing = { ok: false, reason: "audio.cpp's YuE2 audio tokenizer package is not downloaded." };
        expect(songSupport(withTokenizer(false), sameStyle('rs-ftw-4.6b-v2'))).toEqual(missing);
        expect(songSupport(withTokenizer(null), sameStyle('rs-ftw-4.6b-v2'))).toEqual(missing);
        expect(songSupport(withTokenizer(true), sameStyle('rs-ftw-4.6b-v2'))).toEqual({ ok: true, reason: '' });
        // the neighbour: yue2.cpp's own stock backbone does not read the package
        expect(songSupport(withTokenizer(false), sameStyle('stock')).ok).toBe(true);
        // a core that reports the verdict keeps the last word, whatever the packages list
        const verdict = capsOf({ 'rs-ftw-4.6b-v2': ['supported'] }) as any;
        verdict.audiocpp = { packages: [] };
        expect(songSupport(verdict, sameStyle('rs-ftw-4.6b-v2'))).toEqual({ ok: true, reason: '' });
    });
});
