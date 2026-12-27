/**
 * Which provider choice is worth remembering for a chat.
 *
 * The Text dropdown's value is a `uniqueId`: `local:<alias>` for a provider on
 * this machine, `remote:<node>:<alias>` for one served by a peer. The map keeps a
 * pick in that form. An entry without a prefix is the alias from the chat's own
 * record, and the record's `compute_host` says which node serves it.
 *
 * Remote picks were not stored until 2026-12-26: an earlier local pick stayed in
 * the map and was sent, while the header showed the peer's model.
 *
 * The reason any of this exists: nothing used to store the choice, so the effect
 * that restores a selection on every chat switch had nothing to find and fell to
 * `default_provider` — on the machine where this was observed, a paid alias at
 * max effort. A person who had deliberately moved to a local free model was
 * returned to it without a word, and only in that direction.
 */

const LOCAL_PREFIX = 'local:';
const REMOTE_PREFIX = 'remote:';
const AGENT_ALIAS = 'dpc_agent';

/**
 * The alias a message in this chat asks its agent to run on, or `null`: the agent's
 * configured alias. Until 2026-11-25 an agent chat's Text selector could name another
 * alias for that chat only (a second agent on it); the selector is gone and the model
 * is set in Agent Configuration, so an alias left in the map from then is not sent.
 *
 * @param chatProvider what the map holds for this chat
 * @param configuredAlias the chat's record of the agent's alias
 */
export function agentAliasToSend(
    chatProvider: string,
    configuredAlias: string | null | undefined,
    isAgentChat: boolean,
): string | null {
    if (chatProvider === 'dpc_agent' || isAgentChat) return configuredAlias || null;
    return null;
}

/**
 * The entry to store for this chat, or `null` when nothing should be written.
 *
 * @param uniqueId the dropdown's value
 * @param existing what the map already holds for this chat
 */
export function providerToRemember(
    uniqueId: string | null | undefined,
    existing: string | null | undefined,
): string | null {
    const { alias } = providerSelection(uniqueId);
    if (!uniqueId || !alias) return null;
    // `dpc_agent` stays bare: the callers compare the entry with that word.
    const entry = uniqueId === LOCAL_PREFIX + AGENT_ALIAS ? AGENT_ALIAS : uniqueId;
    // Writing the value it already holds would notify every subscriber for
    // nothing — including the effect that reads this map to set the dropdown.
    return entry === existing ? null : entry;
}

/** The alias a `uniqueId` names, and the peer that serves it when it is not this node. */
export function providerSelection(uniqueId: string | null | undefined): { alias: string; nodeId?: string } {
    if (!uniqueId) return { alias: '' };
    if (uniqueId.startsWith(REMOTE_PREFIX)) {
        const [, nodeId, ...rest] = uniqueId.split(':');
        return { alias: rest.join(':'), nodeId };
    }
    return { alias: uniqueId.startsWith(LOCAL_PREFIX) ? uniqueId.slice(LOCAL_PREFIX.length) : uniqueId };
}

/**
 * The `uniqueId` a chat runs on, or `null` when it has none of its own. The header
 * shows this value and the query is built from it, so the two cannot differ.
 *
 * @param entry what the map holds for this chat
 * @param recordHost the `compute_host` of the chat's record
 */
export function chatTextSelection(
    entry: string | null | undefined,
    recordHost: string | null | undefined,
): string | null {
    if (!entry || entry === 'local_ai') return null;
    if (entry.startsWith(LOCAL_PREFIX) || entry.startsWith(REMOTE_PREFIX)) return entry;
    if (recordHost && entry !== AGENT_ALIAS) return `${REMOTE_PREFIX}${recordHost}:${entry}`;
    return LOCAL_PREFIX + entry;
}

/**
 * A selection after AI Host changes: a peer's model leaves the list together with
 * its host, so it gives way to this node's `fallbackAlias`. Anything else stays.
 */
export function selectionUnderHost(
    uniqueId: string,
    host: string,
    fallbackAlias: string | null | undefined,
): string {
    const { nodeId } = providerSelection(uniqueId);
    if (!nodeId || nodeId === host) return uniqueId;
    return fallbackAlias ? LOCAL_PREFIX + fallbackAlias : '';
}
