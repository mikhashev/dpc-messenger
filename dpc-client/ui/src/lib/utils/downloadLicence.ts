// The licence line of the model download consent dialog: shown before the person agrees,
// for a download that states one (a music engine's model files); nothing otherwise.

import type { DownloadLicence } from '$lib/types';

export function licenceText(licence: DownloadLicence | null | undefined): string | null {
    const key = (licence?.key ?? '').trim();
    if (!key) return null;
    const note = (licence?.note ?? '').trim();
    return note ? `${note} (${key})` : key;
}

/** The licence text's address, only when it is an http(s) link. */
export function licenceUrl(licence: DownloadLicence | null | undefined): string | null {
    const url = (licence?.url ?? '').trim();
    return /^https?:\/\//i.test(url) ? url : null;
}
