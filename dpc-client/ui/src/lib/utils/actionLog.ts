import { log } from '../logger';

export type ActionEventKind = 'pointer' | 'keyboard' | 'keyboard repeat' | 'programmatic';

function sanitizeToken(value: string | null | undefined, fallback: string): string {
    const clean = (value ?? '').replace(/[\r\n\s]+/g, ' ').trim();
    return clean ? clean.replace(/\s+/g, '_') : fallback;
}

/** Classify a DOM event into how the user or code triggered the control. */
export function classifyActionEvent(event?: Event | null): ActionEventKind {
    if (!event) return 'programmatic';
    if ('repeat' in event && Boolean((event as KeyboardEvent).repeat)) {
        return 'keyboard repeat';
    }
    if (event.type === 'keydown' || event.type === 'keyup' || event.type === 'keypress') {
        return 'keyboard';
    }
    const pointerType = (event as PointerEvent).pointerType;
    if (typeof pointerType === 'string' && pointerType !== '') {
        return 'pointer';
    }
    const detail = (event as MouseEvent).detail;
    if (typeof detail === 'number' && detail > 0) {
        return 'pointer';
    }
    if (event.type === 'click' && detail === 0) {
        if ((event as { pointerId?: number }).pointerId === -1 || event.isTrusted === true) {
            return 'keyboard';
        }
    }
    return 'programmatic';
}

export function formatActionLine(
    control: string,
    target: string | null | undefined,
    event?: Event | ActionEventKind | null,
    note?: string,
    now: Date = new Date(),
): string {
    const kind: ActionEventKind = typeof event === 'string' ? event : classifyActionEvent(event);
    const parts = [
        `control=${sanitizeToken(control, 'unknown')}`,
        `target=${sanitizeToken(target, '-')}`,
        `event=${kind}`,
        `time=${now.toISOString()}`,
    ];
    if (note) {
        parts.push(`note=${sanitizeToken(note, '')}`);
    }
    return parts.join(' ');
}

/** Record a control activation (never message text) into ui.log via the console relay. */
export function logAction(
    control: string,
    target: string | null | undefined,
    event?: Event | ActionEventKind | null,
    note?: string,
): ActionEventKind {
    const kind: ActionEventKind = typeof event === 'string' ? event : classifyActionEvent(event);
    log.info('UIAction', formatActionLine(control, target, kind, note));
    return kind;
}
