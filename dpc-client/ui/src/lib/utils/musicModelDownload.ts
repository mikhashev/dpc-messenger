// A music engine's model files through the model download consent flow (core
// managers/music_model_fetcher.py): one download per engine or audio.cpp package, asked for by
// the Create panel's "Install model files" or the engine settings' Download. The panel asks again
// on each press.

export const MUSIC_MODEL_DOWNLOADS: readonly string[] = [
    'yue2-models', 'acestep-models', 'vocal-separator-models',
    // audio.cpp's packages (ADR-058), the precision each `[music] audiocpp_<package>_precision` chooses
    'audiocpp-mel-band-roformer-models', 'audiocpp-ace-music-models',
    'audiocpp-yue2-rs-ftw-4.6b-v2-models', 'audiocpp-yue2-rs-ftw-4.6b-models', 'audiocpp-yue2-stock-models',
];

export function isMusicModelDownload(modelName: string | null | undefined): boolean {
    return !!modelName && MUSIC_MODEL_DOWNLOADS.includes(modelName);
}
