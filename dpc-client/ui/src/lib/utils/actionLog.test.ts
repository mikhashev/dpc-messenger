import { describe, it, expect, afterEach } from 'vitest';
import { setLogSender, clearLogSender } from '../logger';
import { classifyActionEvent, formatActionLine, logAction } from './actionLog';
import { stopPressDecision, killPressDecision } from './stopButton';

import agentProgress from '../components/AgentProgressCollapsible.svelte?raw';
import chatPanel from '../panels/ChatPanel.svelte?raw';
import sessionControls from '../components/SessionControls.svelte?raw';
import page from '../../routes/+page.svelte?raw';
import sidebar from '../components/Sidebar.svelte?raw';
import groupSettings from '../components/GroupSettingsDialog.svelte?raw';
import knowledgeDialog from '../components/KnowledgeCommitDialog.svelte?raw';
import newSessionDialog from '../components/NewSessionDialog.svelte?raw';
import shellDialog from '../components/ShellApprovalDialog.svelte?raw';
import scheduleDialog from '../components/ScheduleApprovalDialog.svelte?raw';
import extractionDialog from '../components/ExtractionConsentDialog.svelte?raw';
import fileTransferUI from '../components/FileTransferUI.svelte?raw';
import modelDownloadDialog from '../components/ModelDownloadDialog.svelte?raw';

describe('actionLog classification and ui.log formatting', () => {
    afterEach(() => clearLogSender());

    it('distinguishes pointer click, keyboard press, keyboard repeat, and programmatic calls', () => {
        const pointerClick = { type: 'click', pointerType: 'mouse', detail: 1 } as unknown as Event;
        const keyClick = { type: 'click', detail: 0, isTrusted: true, pointerId: -1 } as unknown as Event;
        const keydown = { type: 'keydown', key: 'Enter', repeat: false } as unknown as Event;
        const keyRepeat = { type: 'keydown', key: 'Enter', repeat: true } as unknown as Event;

        expect(classifyActionEvent(pointerClick)).toBe('pointer');
        expect(classifyActionEvent(keyClick)).toBe('keyboard');
        expect(classifyActionEvent(keydown)).toBe('keyboard');
        expect(classifyActionEvent(keyRepeat)).toBe('keyboard repeat');
        expect(classifyActionEvent(undefined)).toBe('programmatic');
    });

    it('logs different event kinds for Stop pointer vs keyboard and ignores keyboard repeat', () => {
        const relayed: Array<{ level: string; context: string; message: string }> = [];
        setLogSender((level, context, message) => relayed.push({ level, context, message }));

        const pointerKind = logAction('stop', 'group-game', { type: 'click', pointerType: 'mouse', detail: 1 } as unknown as Event);
        const keyboardKind = logAction('stop', 'group-game', { type: 'keydown', key: 'Enter', repeat: false } as unknown as Event);
        const repeatKind = logAction('stop', 'group-game', { type: 'keydown', key: ' ', repeat: true } as unknown as Event, 'ignore_repeat');
        logAction('send', 'group-game', { type: 'click', detail: 0, isTrusted: true } as unknown as Event);

        expect(pointerKind).toBe('pointer');
        expect(keyboardKind).toBe('keyboard');
        expect(repeatKind).toBe('keyboard repeat');

        expect(stopPressDecision('idle', null, 5000, repeatKind)).toBe('ignore_repeat');
        expect(killPressDecision('stopping', 1000, 3000, repeatKind)).toBe('ignore_repeat');

        expect(relayed).toHaveLength(4);
        expect(relayed[0].context).toBe('UIAction');
        expect(relayed[0].message).toContain('control=stop target=group-game event=pointer time=');
        expect(relayed[1].message).toContain('control=stop target=group-game event=keyboard time=');
        expect(relayed[2].message).toContain('control=stop target=group-game event=keyboard repeat time=');
        expect(relayed[2].message).toContain('note=ignore_repeat');
        expect(relayed[3].message).toContain('control=send target=group-game event=keyboard time=');
    });

    it('formatActionLine outputs single-line tokens with ISO timestamp and no message text', () => {
        const line = formatActionLine('vote', 'prop-1:approve', 'pointer', undefined, new Date('2026-12-06T06:16:00.000Z'));
        expect(line).toBe('control=vote target=prop-1:approve event=pointer time=2026-12-06T06:16:00.000Z');
    });
});

describe('UI controls wire logAction and separate Kill from Stop', () => {
    it('AgentProgressCollapsible renders Kill as a separate button, debounces, and guards key repeat', () => {
        expect(agentProgress).toContain('class="kill-btn"');
        expect(agentProgress).toContain('showKillButton(stopState)');
        expect(agentProgress).toContain("handleControlKeydown('stop'");
        expect(agentProgress).toContain("handleControlKeydown('kill'");
        expect(agentProgress).toContain("logAction('stop'");
        expect(agentProgress).toContain("logAction('kill'");
        expect(agentProgress).toContain('stopPressDecision');
        expect(agentProgress).toContain('killPressDecision');
    });

    it('every control surface calls shared logAction with no message text', () => {
        expect(chatPanel).toContain("logAction('send', activeChatId");
        expect(chatPanel).not.toMatch(/logAction\([^)]*currentInput/);
        expect(chatPanel).toContain("logAction('send_voice', activeChatId");
        expect(sessionControls).toContain("logAction('start_session', showForChatId");
        expect(sessionControls).toContain("'end_session'");
        expect(page).toContain("logAction('block', activeChatId");
        expect(page).toContain("logAction('unblock', activeChatId");
        expect(page).toContain("logAction('confirm_start_session'");
        expect(sidebar).toContain("logAction('delete', agent.agent_id");
        expect(sidebar).toContain("logAction('delete', chatId");
        expect(sidebar).toContain("logAction('block', peerId");
        expect(groupSettings).toContain("logAction('delete', group?.group_id");
        expect(groupSettings).toContain("logAction('leave_group', group?.group_id");
        expect(knowledgeDialog).toContain("logAction('vote'");
        expect(newSessionDialog).toContain("logAction('vote'");
        expect(shellDialog).toContain("logAction(addToWhitelist ? 'approve_whitelist' : 'approve'");
        expect(shellDialog).toContain("logAction('reject'");
        expect(scheduleDialog).toContain("logAction('approve', request.request_id");
        expect(scheduleDialog).toContain("logAction('reject', request.request_id");
        expect(extractionDialog).toContain("logAction('approve', 'extraction_consent'");
        expect(extractionDialog).toContain("logAction('reject', 'extraction_consent'");
        expect(fileTransferUI).toContain("logAction('approve'");
        expect(fileTransferUI).toContain("logAction('reject'");
        expect(modelDownloadDialog).toContain("logAction('approve'");
        expect(modelDownloadDialog).toContain("logAction('reject'");
    });
});
