import { describe, it, expect } from 'vitest';
import { modelDownloadFailedToast } from './modelDownloadFailedToast';

const VM = 'uv sync --extra voice-memory --inexact';
const NER = 'uv sync --extra graph-ner --inexact';

describe('a model_download_failed toast', () => {
    it('is a notice with the command when the voice-memory extra is missing', () => {
        const t = modelDownloadFailedToast({
            model_name: 'BAAI/bge-m3', error: 'BAAI/bge-m3 needs the voice-memory extra', extra: 'voice-memory', command: VM,
        });
        expect(t.type).toBe('info');
        expect(t.command).toBe(VM);
        expect(t.message).toContain('memory search');
        expect(t.message).toContain(VM);
        expect(t.message).not.toContain('❌');
    });

    it('is a notice with the command when the graph-ner extra is missing', () => {
        const t = modelDownloadFailedToast({
            model_name: 'urchade/gliner_multi-v2.1', error: 'x', extra: 'graph-ner', command: NER,
        });
        expect(t.type).toBe('info');
        expect(t.command).toBe(NER);
        expect(t.message).toContain('GLiNER');
        expect(t.message).toContain(NER);
    });

    it('stays the red error text exactly when there is no extra', () => {
        const t = modelDownloadFailedToast({ model_name: 'BAAI/bge-m3', error: 'network down' });
        expect(t).toEqual({ message: '❌ BAAI/bge-m3 download failed: network down', type: 'error', command: null });
    });

    it('stays the error when extra comes without a command or with an unknown name', () => {
        const noCommand = modelDownloadFailedToast({ model_name: 'm', error: 'e', extra: 'voice-memory' });
        expect(noCommand.type).toBe('error');
        const unknown = modelDownloadFailedToast({ model_name: 'm', error: 'e', extra: 'other' as any, command: 'c' });
        expect(unknown.message).toBe('❌ m download failed: e');
    });
});
