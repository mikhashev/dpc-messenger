/**
 * The question about incoming files is the floating card of the shell and schedule
 * approvals, over any chat, and an offer is not in Active Transfers before it is taken.
 *
 * Vitest runs without a DOM here, so this reads the sources (see approvalCardContrast.test.ts).
 */
import { describe, expect, it } from 'vitest';
import card from './FileApprovalDialog.svelte?raw';
import schedule from './ScheduleApprovalDialog.svelte?raw';
import transfers from './FileTransferUI.svelte?raw';
import page from '../../routes/+page.svelte?raw';
import core from '../coreService.ts?raw';

const rule = (source: string, selector: string) => source.match(new RegExp(`\\${selector}\\s*\\{([\\s\\S]*?)\\}`))?.[1] ?? '';
const value = (body: string, property: string) => body.match(new RegExp(`(?:^|[\\s;])${property}\\s*:\\s*([^;]+);`))?.[1];

describe('the file approval card', () => {
    it('is mounted once, on the page and not in a chat', () => {
        expect(page.match(/<FileApprovalDialog/g)).toHaveLength(1);
        expect(transfers).not.toContain('Reject');
    });

    it('stands where the schedule card does, on the same surface', () => {
        const scheduleRoot = schedule.match(/<div class="([\w-]+)" role="dialog"/)?.[1]
            ?? schedule.match(/\{#if[^}]*\}\s*<div class="([\w-]+)/)?.[1];
        const [ours, theirs] = [rule(card, '.file-approval'), rule(schedule, `.${scheduleRoot}`)];
        for (const property of ['position', 'bottom', 'right', 'background']) {
            expect(value(ours, property), property).toBeTruthy();
            expect(value(ours, property), property).toBe(value(theirs, property));
        }
    });

    it('offers all, some, none, the always-allow box, the time left and how many more wait', () => {
        for (const words of ['Accept all', 'Reject all', 'alwaysAllowLabel', 'timeLeftText', 'more</span>', 'announcedCount']) {
            expect(card).toContain(words);
        }
    });

    it('closes an offer that starts without its own answer', () => {
        const started = core.split('"file_transfer_started"')[1].split('else if (message.event')[0];
        expect(started).toContain("closeFileOffer(message.payload.transfer_id, 'accepted')");
    });

    it('asks core for the open questions when the window connects', () => {
        expect(core).toContain("'get_file_offers'");
        expect(core).not.toContain('currentFileOffer');
    });
});
