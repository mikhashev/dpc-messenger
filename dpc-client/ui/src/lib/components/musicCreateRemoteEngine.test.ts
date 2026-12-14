import { describe, it, expect } from 'vitest';
import createRaw from './music/MusicCreate.svelte?raw';
import jobsRaw from '../services/musicJobs.ts?raw';
import coreRaw from '../coreService.ts?raw';

// ADR-054 S1/S2, checked in the source like the rest of the Create panel (musicCreatePanel.test.ts):
// the panel asks the peers on open and lists "engine on node X"; S2 lets YuE2 there be chosen.

const create = createRaw.replace(/\r\n/g, '\n');
const jobs = jobsRaw.replace(/\r\n/g, '\n');
const core = coreRaw.replace(/\r\n/g, '\n');

describe('Create shows an engine another node shares, and runs YuE2 there (ADR-054 S2)', () => {
    it('asks the connected peers when the panel opens, through the core command', () => {
        expect(create).toContain('void loadRemoteMusicSources();');
        expect(jobs).toContain('const a = await queryRemoteMusicCapabilities();');
        expect(core).toContain("callMusic(sendCommand, 'query_remote_music_capabilities', nodeId ? { node_id: nodeId } : {})");
    });

    it('lists each node as an option, choosable only where it runs now (S2: YuE2), and sends compute', () => {
        expect(create).toContain('{#each remoteEngineSources(caps, choice.key) as src (src.node_id)}');
        expect(create).toContain('<option value={engineOptionValue(choice.key, src.node_id)} disabled={!src.runnable} data-remote-engine={src.node_id}>');
        expect(create).toContain('on node {src.label}');
        expect(create).toContain('computeOf($musicCreateDraft)');
        expect(jobs).toContain('const a = await proposeMusicJob(FROM_TEXT, params, idempotencyKey, request, compute);');
        expect(core).toContain('if (compute) args.compute = compute;');
    });
});
