import { describe, it, expect } from 'vitest';
import { buildAgentModelConfigPayload, type AgentModelConfigState } from './agentModelConfig';

/**
 * Reproduces what the dialog actually sent on 2026-08-18:
 *
 *   {'agent_id': 'agent_001', 'provider_alias': 'deepseek_flash',
 *    'sleep_provider_alias': None, 'snapshot_summarize_provider': None,
 *    'compaction_provider': None, ...}
 *
 * and `agent_001/config.json` kept `qwen3.8:latest` in exactly those three
 * fields, because the backend reads a missing value as «leave unchanged».
 */

const base: AgentModelConfigState = {
  providerAlias: 'deepseek_flash',
  sleepProvider: 'qwen3.8:latest',
  snapshotProvider: 'qwen3.8:latest',
  snapshotThreshold: 8000,
  compactionEnabled: true,
  compactionProvider: 'qwen3.8:latest',
  compactionThreshold: 0.3,
  retrievalVector: 'native',
  retrievalText: 'native',
  reasoningEffort: 'high',
};

describe('agent model config payload', () => {
  it('sends the empty choice as an empty string, not as null', () => {
    // «Default (global)» is <option value=""> in all three dropdowns.
    const payload = buildAgentModelConfigPayload({
      ...base,
      sleepProvider: '',
      snapshotProvider: '',
      compactionProvider: '',
    });

    expect(payload.sleep_provider_alias).toBe('');
    expect(payload.snapshot_summarize_provider).toBe('');
    expect(payload.compaction_provider).toBe('');
    // The distinction that matters: none of them may be null, which the
    // backend would read as "the caller said nothing about this field".
    expect(payload.sleep_provider_alias).not.toBeNull();
    expect(payload.snapshot_summarize_provider).not.toBeNull();
    expect(payload.compaction_provider).not.toBeNull();
  });

  it('passes a chosen model through unchanged', () => {
    const payload = buildAgentModelConfigPayload(base);

    expect(payload.provider_alias).toBe('deepseek_flash');
    expect(payload.sleep_provider_alias).toBe('qwen3.8:latest');
    expect(payload.compaction_provider).toBe('qwen3.8:latest');
  });

  it('keeps null for the numeric fields, where there is no default to clear to', () => {
    const payload = buildAgentModelConfigPayload({
      ...base,
      snapshotThreshold: 0,
      compactionThreshold: '',
    });

    expect(payload.snapshot_summarize_threshold).toBeNull();
    expect(payload.compaction_threshold).toBeNull();
  });

  it('clears the agent level with an empty string, so the alias decides again', () => {
    const chosen = buildAgentModelConfigPayload(base);
    const cleared = buildAgentModelConfigPayload({ ...base, reasoningEffort: '' });

    expect(chosen.reasoning_effort).toBe('high');
    expect(cleared.reasoning_effort).toBe('');
    // Same rule as the model dropdowns: null would mean «not mentioned», and
    // the level could then be set but never removed.
    expect(cleared.reasoning_effort).not.toBeNull();
  });

  it('carries the flags and the retrieval backends verbatim', () => {
    const payload = buildAgentModelConfigPayload({
      ...base,
      compactionEnabled: false,
      retrievalVector: 'grafeo',
      retrievalText: 'grafeo',
    });

    expect(payload.compaction_enabled).toBe(false);
    expect(payload.retrieval_vector).toBe('grafeo');
    expect(payload.retrieval_text).toBe('grafeo');
  });

  it('says nothing about the Main LLM while it is the one the dialog opened with', () => {
    // The backend re-resolves a named alias to a host from the peers it can see;
    // an alias whose peer is offline resolves to none and the agent's compute_host
    // is cleared. Muse, 2026-10-31: llamacpp_qwen38_27b on an offline peer.
    const payload = buildAgentModelConfigPayload({
      ...base,
      providerAlias: 'llamacpp_qwen38_27b',
      loadedProviderAlias: 'llamacpp_qwen38_27b',
    });

    expect(payload.provider_alias).toBeNull();
    // The other fields still go: the dialog is saving, not skipping.
    expect(payload.sleep_provider_alias).toBe('qwen3.8:latest');
  });

  it('sends the Main LLM once the user changed it, and again when it is changed back to something else', () => {
    const changed = buildAgentModelConfigPayload({
      ...base,
      providerAlias: 'deepseek_flash',
      loadedProviderAlias: 'llamacpp_qwen38_27b',
    });

    expect(changed.provider_alias).toBe('deepseek_flash');
  });
});

describe('the agent\'s own Voice model (follow-up 13)', () => {
  it('sends a chosen model and the empty choice as they are', () => {
    const chosen = buildAgentModelConfigPayload({ ...base, voiceProvider: 'whisper' });
    expect(chosen.voice_provider_alias).toBe('whisper');
    const cleared = buildAgentModelConfigPayload({ ...base, voiceProvider: '' });
    expect(cleared.voice_provider_alias).toBe('');
  });

  it('says nothing about them when the caller did not mention them', () => {
    const payload = buildAgentModelConfigPayload(base);
    expect('voice_provider_alias' in payload).toBe(false);
  });
});

describe('rounds without progress before the agent must answer', () => {
  it('sends the number typed, as a number', () => {
    expect(buildAgentModelConfigPayload({ ...base, researchLimitRounds: 40 }).research_limit_rounds).toBe(40);
    expect(buildAgentModelConfigPayload({ ...base, researchLimitRounds: '40' }).research_limit_rounds).toBe(40);
  });

  it('passes a number out of range or with a fraction through, for the backend to refuse aloud', () => {
    expect(buildAgentModelConfigPayload({ ...base, researchLimitRounds: 61 }).research_limit_rounds).toBe(61);
    expect(buildAgentModelConfigPayload({ ...base, researchLimitRounds: '12.5' }).research_limit_rounds).toBe(12.5);
  });

  it('reads an empty box as leave it, and an absent field as not this call\'s business', () => {
    expect(buildAgentModelConfigPayload({ ...base, researchLimitRounds: '' }).research_limit_rounds).toBeNull();
    expect(buildAgentModelConfigPayload({ ...base, researchLimitRounds: '  ' }).research_limit_rounds).toBeNull();
    expect('research_limit_rounds' in buildAgentModelConfigPayload(base)).toBe(false);
  });
});
