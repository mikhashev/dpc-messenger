/**
 * The background models form's option lists and its one guard
 * (A-NODE-HAS-NO-ONE-SWITCH-THAT-KEEPS-ITS-BACKGROUND-MODELS-OFF-THE-GPU): a select must
 * always hold one of its options whatever a command answered, and the lists are the
 * backend readers' own sets — the embedding model knows mps, GLiNER does not.
 */

/** Where the embedding model may run ([memory] embedding_device — the only source;
 * the per-profile copies were migrated into it once and retired). `auto` = cuda,
 * then mps, then cpu. */
export const EMBEDDING_DEVICES: readonly string[] = ['auto', 'cpu', 'cuda', 'mps'];

/** Where the GLiNER entity model may run ([knowledge_graph] gliner_device). `auto` =
 * an agent's own gliner_device in its config.json, else cuda when torch sees a card,
 * else cpu — no mps in the reader's set. */
export const GLINER_DEVICES: readonly string[] = ['auto', 'cpu', 'cuda'];

/** The agent graph stores ([knowledge_graph] backend). An agent's own kg_backend
 * override in its config.json still wins over this. */
export const KG_BACKENDS: readonly string[] = ['sqlite', 'grafeo'];

/** `text` when it names one of `allowed` (lowercased), else `fallback` — a select's
 * value must always be one of its options, whatever a command answered. */
export function allowedValue(text: unknown, allowed: readonly string[], fallback: string): string {
    const value = typeof text === 'string' ? text.trim().toLowerCase() : '';
    return allowed.includes(value) ? value : fallback;
}

/** Format `[background_models] whisper_idle_s` for the text input, falling back cleanly. */
export function formatWhisperIdleSeconds(value: unknown, fallback = '30'): string {
    if (typeof value === 'number' && Number.isFinite(value) && value >= 0) {
        return Number.isInteger(value) ? String(value) : String(value);
    }
    if (typeof value === 'string') {
        const trimmed = value.trim();
        if (trimmed) {
            const parsed = Number(trimmed);
            if (Number.isFinite(parsed) && parsed >= 0) {
                return Number.isInteger(parsed) ? String(parsed) : String(parsed);
            }
        }
    }
    return fallback;
}

/** Validate an idle-exit key of `[background_models]` (`whisper_idle_s`, `gliner_idle_s`,
 * `embedding_idle_s`)
 * before sending to the backend; the error names the key. */
export function parseIdleSeconds(
    raw: unknown,
    key: string
): { ok: true; value: number } | { ok: false; error: string } {
    const bad = `${key} must be a non-negative number (0 = never).`;
    if (typeof raw === 'number') {
        if (Number.isFinite(raw) && raw >= 0) {
            return { ok: true, value: raw };
        }
        return { ok: false, error: bad };
    }
    if (typeof raw === 'string') {
        const trimmed = raw.trim();
        if (!trimmed) {
            return {
                ok: false,
                error: `${key} cannot be empty (enter 0 or a positive number of seconds).`,
            };
        }
        const parsed = Number(trimmed);
        if (Number.isFinite(parsed) && parsed >= 0) {
            return { ok: true, value: parsed };
        }
    }
    return { ok: false, error: bad };
}

/** Validate `[background_models] whisper_idle_s` before sending to the backend. */
export function parseWhisperIdleSeconds(
    raw: unknown
): { ok: true; value: number } | { ok: false; error: string } {
    return parseIdleSeconds(raw, 'whisper_idle_s');
}

/** The documented default of `[comfyui] api_url` (the backend's seed table; Mike, DPC Project
 * #173): this node's ComfyUI server, which the person sets here. */
export const COMFYUI_DEFAULT_API_URL = 'http://127.0.0.1:8188';

/** Validate `[comfyui] api_url` before sending it: an http:// or https:// address with a host,
 * returned without its trailing slash, as the backend's own check takes it. */
export function parseComfyuiApiUrl(
    raw: unknown
): { ok: true; value: string } | { ok: false; error: string } {
    const bad = 'api_url must be an http:// or https:// address with a host, such as http://127.0.0.1:8188.';
    if (typeof raw !== 'string') return { ok: false, error: bad };
    const text = raw.trim().replace(/\/+$/, '');
    let parsed: URL;
    try {
        parsed = new URL(text);
    } catch {
        return { ok: false, error: bad };
    }
    if ((parsed.protocol !== 'http:' && parsed.protocol !== 'https:') || !parsed.hostname) {
        return { ok: false, error: bad };
    }
    return { ok: true, value: text };
}

/** `[comfyui] install_dir` and `python` go together (ADR-057 D1): DPC starts ComfyUI only with
 * both, and one without the other is refused, as the backend's save refuses it
 * (settings.set_comfyui_settings). Returns both trimmed. */
export function parseComfyuiInstall(
    installDir: unknown,
    python: unknown
): { ok: true; install_dir: string; python: string } | { ok: false; error: string } {
    const dir = typeof installDir === 'string' ? installDir.trim() : '';
    const py = typeof python === 'string' ? python.trim() : '';
    if (Boolean(dir) !== Boolean(py)) {
        return {
            ok: false,
            error: 'The ComfyUI folder and its Python go together: fill in both for DPC to start ComfyUI, or leave both empty.',
        };
    }
    return { ok: true, install_dir: dir, python: py };
}

// The flags DPC passes itself when it starts ComfyUI (ADR-057 D1), from the address.
const COMFYUI_FLAGS_DPC_SETS = ['--listen', '--port'];

/** Validate `[comfyui] extra_args` as the backend reads it (settings.split_comfyui_extra_args):
 * split on whitespace, single or double quotes group, a backslash is a plain character. An
 * unclosed quote is refused, and so is `--listen` or `--port` in any form argparse would take
 * (`--port=8189`, the prefix `--po`). Returns the text trimmed, as it is stored. */
export function parseComfyuiExtraArgs(
    raw: unknown
): { ok: true; value: string } | { ok: false; error: string } {
    if (raw !== undefined && raw !== null && typeof raw !== 'string') {
        return { ok: false, error: 'extra_args must be text.' };
    }
    const text = (raw ?? '').trim();
    const tokens: string[] = [];
    let buf = '';
    let inToken = false;
    let quote = '';
    for (const ch of text) {
        if (quote) {
            if (ch === quote) quote = '';
            else buf += ch;
            continue;
        }
        if (ch === '"' || ch === "'") {
            quote = ch;
            inToken = true;
            continue;
        }
        if (/\s/.test(ch)) {
            if (inToken) tokens.push(buf);
            buf = '';
            inToken = false;
            continue;
        }
        buf += ch;
        inToken = true;
    }
    if (quote) {
        return { ok: false, error: 'extra_args has a quote that is never closed.' };
    }
    if (inToken) tokens.push(buf);
    for (const token of tokens) {
        const flag = token.split('=', 1)[0];
        if (flag.length > 2 && flag.startsWith('--') && COMFYUI_FLAGS_DPC_SETS.some((full) => full.startsWith(flag))) {
            return {
                ok: false,
                error: `extra_args may not carry ${flag}: DPC sets --listen 127.0.0.1 and the port of the ComfyUI address itself.`,
            };
        }
    }
    return { ok: true, value: text };
}
