/**
 * The mark under an agent answer that reported actions its turn never performed: the turn
 * made no tool call, yet the answer carried a tool's trace (a keyed id such as `prompt_id: ...`,
 * or a `prefix_<hex>` job id) that nothing the model was given holds, in a paragraph reporting
 * an action or a job's status. A claim with no such trace ("I saved it") is only logged. The
 * loop gave the model one return round first (dpc_agent/unbacked_claim.py); the answer shown
 * with this mark is the second one, or the first when no round was left (Stop, the round or
 * budget limit, the return round off in config.ini). History `unbacked_claim`.
 */

export interface UnbackedClaim {
    claims: string[];
    traces: string[];
}

export const UNBACKED_CLAIM_MARK = '0 actions — the answer reports actions that did not happen in this turn';

function strings(value: unknown): string[] {
    return Array.isArray(value) ? value.filter((v): v is string => typeof v === 'string' && !!v) : [];
}

/** A record's mark (history `unbacked_claim`, written by the backend beside `tool_calls`) as the
 *  panel draws it; undefined for an answer without one, an old record, or a value with nothing
 *  in it. Shared by the live response and the reload. */
export function unbackedClaimOf(value: unknown): UnbackedClaim | undefined {
    if (!value || typeof value !== 'object' || Array.isArray(value)) return undefined;
    const { claims, traces } = value as { claims?: unknown; traces?: unknown };
    const mark = { claims: strings(claims), traces: strings(traces) };
    return mark.claims.length > 0 || mark.traces.length > 0 ? mark : undefined;
}

/** The mark's tooltip: what in the answer matched. */
export function unbackedClaimTitle(mark: UnbackedClaim): string {
    const parts: string[] = [];
    if (mark.claims.length > 0) parts.push(`reported: ${mark.claims.join(', ')}`);
    if (mark.traces.length > 0) parts.push(`tool traces: ${mark.traces.join(', ')}`);
    return `No tool was called in this turn. ${parts.join('; ')}`;
}
