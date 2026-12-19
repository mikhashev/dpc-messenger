// What a library row says when the pointer rests on it: when the track came, how long and large it is, and for a
// generated one the job, its variant, the engine and seed, the style and the licence (Mike, team chat 786 and 789:
// a plain tooltip now, a card of its own later if this is not enough). Everything is read from the library entry
// and, when the jobs list still holds it, the job that made it; a field that is not known is left out.

import type { LibraryEntry } from './musicPlayer';
import type { MusicJob } from './musicCreate';

const RELATIONS: Record<string, string> = {
    song_from_own_text: 'Song from your text',
    region_edit: 'Edit of a track',
    vocal_separation: 'Vocals and instrumental of a track',
};

function relationText(relation: string): string {
    const known = RELATIONS[relation];
    if (known) return known;
    const words = relation.replace(/_/g, ' ');
    return words.charAt(0).toUpperCase() + words.slice(1);
}

function sizeText(bytes: number): string {
    if (bytes < 1e6) return `${Math.max(1, Math.round(bytes / 1e3))} KB`;
    if (bytes < 1e9) return `${(bytes / 1e6).toFixed(1)} MB`;
    return `${(bytes / 1e9).toFixed(2)} GB`;
}

function durationText(seconds: number): string {
    const s = Math.round(seconds);
    return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

function formatOf(entry: LibraryEntry): string {
    const mime = entry.source?.mime ?? '';
    if (mime.startsWith('audio/')) return mime.slice(6).replace(/^x-/, '').replace(/^mpeg$/, 'mp3').toUpperCase();
    const ext = /\.([A-Za-z0-9]+)$/.exec(entry.source?.name ?? '');
    return ext ? ext[1].toUpperCase() : '';
}

export function dateText(iso: string): string {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return '';
    return d.toLocaleString('en-GB', { day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit' });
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
        lines.push([lineage.relation ? relationText(lineage.relation) : '', lineage.job_id ?? '', variant]
            .filter(Boolean).join(' · '));
    }
    const prov = entry.provenance;
    if (prov || job) {
        const engine = [job?.params?.engine === 'yue2' ? 'YuE2' : job?.params?.engine,
                        job?.params?.backbone, prov?.engine,
                        prov?.seed != null ? `seed ${prov.seed}` : ''].filter(Boolean);
        if (engine.length) lines.push(engine.join(' · '));
    }
    const style = job?.prompt || job?.params?.style;
    if (style) lines.push(`Style: ${style}`);
    if (prov?.licence_key) lines.push(`Licence: ${prov.licence_key}${prov.non_commercial ? ' (non-commercial)' : ''}`);
    if (!generated && (entry.artist || entry.album)) {
        lines.push([entry.artist, entry.album].filter(Boolean).join(' · '));
    }
    if (entry.path) lines.push(`File: ${entry.path}`);
    lines.push(action);
    return lines.filter(Boolean).join('\n');
}
