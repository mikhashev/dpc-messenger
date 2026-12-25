/**
 * The payload the "Agent <name> Configuration" dialog sends.
 *
 * Extracted from Sidebar.svelte because the difference between "the user chose
 * Default (global)" and "the caller did not mention this field" lives here, and
 * it was wrong: the dialog turned an empty selection into `null`, and the
 * backend reads `null` as "leave unchanged". So the three optional model
 * dropdowns could be set but never cleared — the dialog reopened showing the
 * old model and it looked like saving was broken.
 *
 * The two meanings are kept apart deliberately:
 *   ''    — the user picked `<option value="">Default (global)</option>`; clear it
 *   null  — this call is not about that field at all
 */
export type AgentModelConfigState = {
  providerAlias: string;
  sleepProvider: string;
  snapshotProvider: string;
  snapshotThreshold: number | string;
  compactionEnabled: boolean;
  compactionProvider: string;
  compactionThreshold: number | string;
  retrievalVector: 'native' | 'grafeo';
  retrievalText: 'native' | 'grafeo';
  reasoningEffort: string;
  /** The agent's own Voice (transcription) model; '' = the global voice provider. */
  voiceProvider?: string;
  /** Rounds without text and without progress before the agent is stopped; '' = leave as it is. */
  researchLimitRounds?: number | string;
  /**
   * The Main LLM the dialog opened with. When the selection is still that, the
   * payload says nothing about it (`null`): the backend re-resolves a named
   * alias to a host from the peers it can see, and an alias whose peer is offline
   * resolves to none, which would clear the agent's `compute_host`.
   */
  loadedProviderAlias?: string;
};

export type AgentModelConfigPayload = {
  provider_alias: string | null;
  sleep_provider_alias: string;
  snapshot_summarize_provider: string;
  snapshot_summarize_threshold: number | null;
  compaction_enabled: boolean;
  compaction_provider: string;
  compaction_threshold: number | null;
  retrieval_vector: 'native' | 'grafeo';
  retrieval_text: 'native' | 'grafeo';
  reasoning_effort: string;
  voice_provider_alias?: string;
  research_limit_rounds?: number | null;
};

export function buildAgentModelConfigPayload(
  state: AgentModelConfigState,
): AgentModelConfigPayload {
  return {
    provider_alias:
      state.loadedProviderAlias !== undefined && state.providerAlias === state.loadedProviderAlias
        ? null
        : state.providerAlias,
    // The three below carry the empty string through on purpose — see the note
    // above. The numeric fields keep `null` for "unset", where there is no
    // "clear to default" to express: both have a documented default value.
    sleep_provider_alias: state.sleepProvider,
    snapshot_summarize_provider: state.snapshotProvider,
    snapshot_summarize_threshold:
      Number(state.snapshotThreshold) > 0 ? Number(state.snapshotThreshold) : null,
    compaction_enabled: state.compactionEnabled,
    compaction_provider: state.compactionProvider,
    compaction_threshold:
      Number(state.compactionThreshold) > 0 ? Number(state.compactionThreshold) : null,
    retrieval_vector: state.retrievalVector,
    retrieval_text: state.retrievalText,
    // Carries '' through like the provider fields above: the empty option
    // clears the agent's own level rather than leaving it untouched.
    reasoning_effort: state.reasoningEffort,
    // '' carries through like the provider fields above; absent = not this call's business.
    ...(state.voiceProvider !== undefined ? { voice_provider_alias: state.voiceProvider } : {}),
    // Sent as typed, so a number out of range or with a fraction comes back as the
    // backend's refusal on the dialog rather than being dropped here without a word.
    // An empty box says nothing about the field.
    ...(state.researchLimitRounds !== undefined
      ? {
          research_limit_rounds:
            String(state.researchLimitRounds).trim() === '' ? null : Number(state.researchLimitRounds),
        }
      : {}),
  };
}
