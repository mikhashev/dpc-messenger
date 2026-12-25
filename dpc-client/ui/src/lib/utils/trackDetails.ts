// What a library row says when the pointer rests on it: when the track came, how long and large it is, and for a
// generated one the job, its variant, the engine and seed, the style and the licence (Mike, team chat 786 and 789:
// a plain tooltip now, a card of its own later if this is not enough). Everything is read from the library entry
// and, when the jobs list still holds it, the job that made it; a field that is not known is left out.

import type { LibraryEntry } from './musicPlayer';
import type { MusicJob } from './musicCreate';

const RELATIONS: Record<string, string> = {
    song_from_own_text: 'Song from your text',
    region_edit: 'Edit of a track',
};

type Lineage = NonNullable<NonNullable<LibraryEntry['source']>['lineage']> & {
    source_name?: string | null; caption?: string | null; stem?: string | null; engine?: string | null };

// A relation that names a source ("cover of", "same style as") says which, else it ends at the word; a vocal
// separation says which stem (Anti's review, team chat 810: "Cover of · job_…" hung on its preposition).
function relationText(lineage: Lineage): string {
    const relation = lineage.relation ?? '';
    if (relation === 'vocal_separation') {
        return lineage.stem ? `The ${lineage.stem === 'vocal' ? 'vocals' : lineage.stem} of a track` : 'Stems of a track';
    }
    const known = RELATIONS[relation];
    if (known) return known;
    const words = relation.replace(/_/g, ' ').trim();
    const said = words.charAt(0).toUpperCase() + words.slice(1);
    if (/ (of|as)$/.test(said)) return lineage.source_name ? `${said} ${lineage.source_name}` : `${said} a track`;
    return said;
}

function sizeText(bytes: number): string {
    if (bytes < 1e6) return `${Math.max(1, Math.round(bytes / 1e3))} KB`;
    if (bytes < 1e9) return `${(bytes / 1e6).toFixed(1)} MB`;
    return `${(bytes / 1e9).toFixed(2)} GB`;
}

function durationText(seconds: number): string {
    if (!Number.isFinite(seconds) || seconds < 0) return '';
    const s = Math.round(seconds);
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = String(s % 60).padStart(2, '0');
    return h ? `${h}:${String(m).padStart(2, '0')}:${sec}` : `${m}:${sec}`;
}

function formatOf(entry: LibraryEntry): string {
    const mime = entry.source?.mime ?? '';
    // `audio/ogg; codecs=opus` is OGG: the parameters after `;` are not the format.
    const type = mime.split(';')[0].trim();
    if (type.startsWith('audio/')) return type.slice(6).replace(/^x-/, '').replace(/^mpeg$/, 'mp3').toUpperCase();
    const ext = /\.([A-Za-z0-9]+)$/.exec(entry.source?.name ?? '');
    return ext ? ext[1].toUpperCase() : '';
}

// One formatter for every row: the rows are drawn again on each jobs tick.
const DATE_FORMAT = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', year: 'numeric',
                                                       hour: '2-digit', minute: '2-digit' });

export function dateText(iso: string): string {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    return DATE_FORMAT.format(d);
}

/** The row's tooltip: one fact per line, then what a click does (`action`). */
export function trackDetailsText(entry: LibraryEntry, job: MusicJob | null | undefined, action: string): string {
    const lines: string[] = [];
    const generated = entry.origin === 'generated' || entry.source?.kind === 'generated';
    const when = entry.added_at ? dateText(entry.added_at) : '';
    const facts = [
        when ? `${generated ? 'Created' : 'Added'} ${when}` : '',
        entry.duration_s != null ? durationText(entry.duration_s) : '',
        formatOf(entry),
        entry.source?.size_bytes ? sizeText(entry.source.size_bytes) : '',
    ].filter(Boolean);
    if (facts.length) lines.push(facts.join(' · '));

    const lineage = entry.source?.lineage;
    if (lineage) {
        const variants = Number(job?.params?.variants);
        const variant = lineage.variant != null
            ? `variant ${lineage.variant}${variants > 1 ? ` of ${variants}` : ''}` : '';
        lines.push([lineage.relation ? relationText(lineage as Lineage) : '', lineage.job_id ?? '', variant]
            .filter(Boolean).join(' · '));
    }
    const prov = entry.provenance;
    if (prov || job) {
        const engine = [job?.params?.engine === 'yue2' ? 'YuE2' : job?.params?.engine,
                        job?.params?.backbone, prov?.engine ?? (lineage as Lineage | undefined)?.engine,
                        prov?.seed != null ? `seed ${prov.seed}` : ''].filter(Boolean);
        if (engine.length) lines.push(engine.join(' · '));
    }
    // A song's style: the job's, else the one the library kept; a separation's job prompt is its source's title.
    const separation = lineage?.relation === 'vocal_separation' || job?.type === 'separate_vocals';
    const style = separation ? '' : (job?.prompt || job?.params?.style || (lineage as Lineage | undefined)?.caption);
    if (style) lines.push(`Style: ${style}`);
    if (prov?.licence_key) lines.push(`Licence: ${prov.licence_key}${prov.non_commercial ? ' (non-commercial)' : ''}`);
    if (!generated && (entry.artist || entry.album)) {
        lines.push([entry.artist, entry.album].filter(Boolean).join(' · '));
    }
    if (entry.path) lines.push(`File: ${entry.path}`);
    lines.push(action);
    return lines.filter(Boolean).join('\n');
}
