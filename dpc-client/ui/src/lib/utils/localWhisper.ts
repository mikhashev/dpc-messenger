/**
 * What a `local_whisper` alias's settings say that is not what hears it. Every local Whisper call
 * runs on audio.cpp with Whisper large-v3-turbo (ADR-058), so another model name is not used and a
 * translation is refused. The backend says the same in the voice settings (`local_whisper_notes`,
 * whisper_provider.py); the provider form says it while the person edits the alias.
 */

/** Whether `model` names large-v3-turbo under any owner, or nothing at all (the backend's own rule). */
export function isTheWhisperAudioCppHas(model: unknown): boolean {
    const text = typeof model === 'string' ? model.trim().toLowerCase() : '';
    const name = text.replace(/\\/g, '/').replace(/\/+$/, '').split('/').pop() ?? '';
    return name === '' || name === 'whisper-large-v3-turbo' || name === 'large-v3-turbo';
}

/** The line for the form, or '' when the alias is heard as it says. The refusal comes first. */
export function localWhisperNote(provider: { model?: unknown; task?: unknown } | null | undefined): string {
    if (typeof provider?.task === 'string' && provider.task.trim().toLowerCase() === 'translate') {
        return 'Local Whisper no longer translates: calls are refused until the task is transcribe.';
    }
    if (!isTheWhisperAudioCppHas(provider?.model)) {
        return `Heard by Whisper large-v3-turbo; the model named here (${provider?.model}) is not used.`;
    }
    return '';
}
