// A music engine's model files through the model download consent flow (core
// managers/music_model_fetcher.py): one download per engine, asked for by the Create
// panel's "Install model files". The panel asks again on each press.

export const MUSIC_MODEL_DOWNLOADS: readonly string[] = ['yue2-models', 'acestep-models', 'vocal-separator-models'];

export function isMusicModelDownload(modelName: string | null | undefined): boolean {
    return !!modelName && MUSIC_MODEL_DOWNLOADS.includes(modelName);
}
