/**
 * How long the UI waits for a command that sends a file.
 *
 * The backend hashes the file before it answers, so the wait grows with the
 * size: base 60 s + 40 s per GB + a 20 s margin (1 GB = 120 s, 10 GB = 480 s).
 * `send_file` had this alone; `send_group_file` and `send_group_image` ran on
 * the 60 s default and timed out on a large file that was still being hashed.
 */

const BASE_MS = 60_000;
const PER_GB_MS = 40_000;
const SAFETY_MARGIN_MS = 20_000;
const GB = 1024 * 1024 * 1024;

/** Commands whose answer waits for the file(s) to be hashed. */
const FILE_SEND_COMMANDS = new Set([
    'send_file',
    'send_group_file',
    'send_group_image',
    'send_group_attachments',
    'send_p2p_attachments',
]);

export function fileSendTimeoutMs(sizeBytes: number): number {
    const size = Number.isFinite(sizeBytes) && sizeBytes > 0 ? sizeBytes : 0;
    return BASE_MS + (size / GB) * PER_GB_MS + SAFETY_MARGIN_MS;
}

/** Bytes behind a `data:...;base64,` URL (or bare base64): 3 bytes per 4 characters, less padding. */
export function dataUrlBytes(dataUrl: unknown): number {
    if (typeof dataUrl !== 'string') return 0;
    const comma = dataUrl.indexOf(',');
    const b64 = dataUrl.startsWith('data:') && comma >= 0 ? dataUrl.slice(comma + 1) : dataUrl;
    const padding = b64.endsWith('==') ? 2 : b64.endsWith('=') ? 1 : 0;
    return Math.max(0, Math.floor((b64.length * 3) / 4) - padding);
}

export class CommandTimeoutError extends Error {
    readonly isCommandTimeout = true;
    readonly command: string;
    readonly timeoutSeconds: number;

    constructor(command: string, timeoutSeconds: number) {
        super(`Command '${command}' timed out after ${timeoutSeconds} seconds`);
        this.name = 'CommandTimeoutError';
        this.command = command;
        this.timeoutSeconds = timeoutSeconds;
    }
}

export function isCommandTimeoutError(err: unknown): boolean {
    return err instanceof CommandTimeoutError
        || (typeof err === 'object' && err !== null && (err as any).isCommandTimeout === true);
}

export class SocketClosedError extends Error {
    readonly isSocketClosed = true;
    readonly code?: number;
    readonly reason?: string;

    constructor(message: string = 'WebSocket connection closed', code?: number, reason?: string) {
        super(message);
        this.name = 'SocketClosedError';
        this.code = code;
        this.reason = reason;
    }
}

export function isSocketClosedError(err: unknown): boolean {
    return err instanceof SocketClosedError
        || (typeof err === 'object' && err !== null && (err as any).isSocketClosed === true);
}

export interface PendingCommandEntry {
    resolve: (value: any) => void;
    reject: (reason: any) => void;
    resetTimeout?: () => void;
    turnConversationId?: string;
}

/**
 * Reject pending UI commands when the local Core WebSocket closes so in-flight
 * sends stop waiting immediately instead of hanging until a multi-minute timeout.
 * By default (`includeTurnCommands = false`), agent turn commands stay tracked
 * because reconnect re-seeds them via `listAgents()` (unless disconnecting manually).
 */
export function rejectPendingOnSocketClose<T extends PendingCommandEntry>(
    pending: Map<string, T>,
    code?: number,
    reason?: string,
    includeTurnCommands: boolean = false,
): number {
    let rejected = 0;
    const suffix = reason ? ` (${reason})` : code !== undefined ? ` (code ${code})` : '';
    const msg = `Connection to backend closed${suffix}`;
    for (const [id, cmd] of [...pending.entries()]) {
        if (!includeTurnCommands && cmd.turnConversationId) continue;
        pending.delete(id);
        cmd.reject(new SocketClosedError(msg, code, reason));
        rejected += 1;
    }
    return rejected;
}

/**
 * The size-scaled timeout for a command, or null when the command is not a file
 * send (the caller keeps its own default). Returns `Infinity` when a group image
 * send waits on VL (`describe_for_agents`): only the backend's 30 s card-wait
 * limit applies, and a running description is never cut by a wall-clock timeout
 * (Mike's decision, 2026-11-03 & 2026-12-16). A socket close rejects immediately
 * with `SocketClosedError`.
 */
export function fileSendTimeoutFor(
    command: string,
    payload: any,
    options?: { onlineMembers?: number },
): number | null {
    if (!FILE_SEND_COMMANDS.has(command)) return null;
    if (command === 'send_group_attachments' || command === 'send_p2p_attachments') {
        const items = Array.isArray(payload?.attachments) ? payload.attachments : [];
        let total = 0;
        let imageCount = 0;
        for (const item of items) {
            if (!item || typeof item !== 'object') continue;
            const kind = String(item.kind ?? '').toLowerCase();
            const name = String(item.filename ?? item.file_path ?? '').toLowerCase();
            if (kind === 'image' && typeof item.image_base64 === 'string' && item.image_base64) {
                total += dataUrlBytes(item.image_base64);
            } else {
                total += Number(item.file_size_bytes) || 0;
            }
            if (kind === 'image' || /\.(png|jpe?g|webp|gif|bmp)$/.test(name)) {
                imageCount += 1;
            }
        }
        if (command === 'send_group_attachments' && payload?.describe_for_agents && imageCount > 0) {
            return Infinity;
        }
        let timeout = fileSendTimeoutMs(total);
        const online = command === 'send_group_attachments' ? Math.max(1, options?.onlineMembers ?? 1) : 1;
        const totalTransfers = items.length * online;
        if (totalTransfers > 3) {
            timeout += Math.min(Math.ceil(totalTransfers / 3) * 60_000, 600_000);
        }
        return timeout;
    }
    if (command === 'send_group_image' && payload?.describe_for_agents) {
        return Infinity;
    }
    const size = command === 'send_group_image'
        ? dataUrlBytes(payload?.image_base64)
        : Number(payload?.file_size_bytes) || 0;
    return fileSendTimeoutMs(size);
}

/** Size of a local file in bytes via the Tauri shell; 0 when it cannot be read (the default timeout then applies). */
export async function getLocalFileSize(filePath: string): Promise<number> {
    try {
        const { invoke } = await import('@tauri-apps/api/core');
        const metadata = await invoke('get_file_metadata', { path: filePath });
        return Number((metadata as any).size) || 0;
    } catch (e) {
        console.warn('Could not get file size for timeout calculation:', e);
        return 0;
    }
}
