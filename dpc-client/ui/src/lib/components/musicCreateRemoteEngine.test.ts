import { describe, it, expect } from 'vitest';
import createRaw from './music/MusicCreate.svelte?raw';
import jobsRaw from '../services/musicJobs.ts?raw';
import coreRaw from '../coreService.ts?raw';

// ADR-054 S1, checked in the source like the rest of the Create panel (musicCreatePanel.test.ts):
// the panel asks the peers on open and lists "engine on node X" as an option that cannot be chosen.

const create = createRaw.replace(/\r\n/g, '\n');
const jobs = jobsRaw.replace(/\r\n/g, '\n');
const core = coreRaw.replace(/\r\n/g, '\n');

describe('Create shows an engine another node shares, and Create on it is off', () => {
    it('asks the connected peers when the panel opens, through the core command', () => {
        expect(create).toContain('void loadRemoteMusicSources();');
        expect(jobs).toContain('const a = await queryRemoteMusicCapabilities();');
        expect(core).toContain("callMusic(sendCommand, 'query_remote_music_capabilities', nodeId ? { node_id: nodeId } : {})");
    });

    it('lists each node as a disabled option with no engine value', () => {
        expect(create).toContain('{#each remoteEngineSources(caps, choice.key) as src (src.node_id)}');
        expect(create).toContain('<option value="" disabled data-remote-engine={src.node_id}>');
        expect(create).toContain('on node {src.label}');
    });
});
