<script lang="ts">
  import { createEventDispatcher } from 'svelte';
  import { logAction } from '$lib/utils/actionLog';
  import { notAnswered, type OpenSessionVote } from '$lib/services/openSessionVotes';
  import { resultOnScreen } from '$lib/services/openVotes';

  // Props
  let { vote = null, chat = '', selfNodeId = '', nameOf = (id: string) => id, error = '' }: {
    vote: OpenSessionVote | null;
    chat?: string;
    selfNodeId?: string;
    nameOf?: (nodeId: string) => string;
    error?: string;
  } = $props();

  const dispatch = createEventDispatcher();

  const proposal = $derived(vote?.proposal ?? null);
  const isAuthor = $derived(!!proposal && proposal.initiator_node_id === selfNodeId);
  const myVote = $derived(vote?.votes[selfNodeId]);
  const waitingFor = $derived(notAnswered(proposal?.participants, vote?.votes));

  function handleVote(answer: boolean, event?: Event) {
    logAction('vote', `${proposal?.proposal_id ?? 'new_session'}:${answer ? 'approve' : 'reject'}`, event);
    dispatch('vote', { proposal_id: proposal?.proposal_id, vote: answer });
  }

  function withdraw(event?: Event) {
    logAction('withdraw', proposal?.proposal_id ?? 'new_session', event);
    dispatch('withdraw', { proposal_id: proposal?.proposal_id });
  }

  const close = () => dispatch('close');

  function formatTimestamp(isoString: string): string {
    const date = new Date(isoString);
    return Number.isNaN(date.getTime()) ? isoString : date.toLocaleString();
  }
</script>

<svelte:window onkeydown={(e) => { if (proposal && !$resultOnScreen && e.key === 'Escape') close(); }} />

{#if vote && proposal}
  <div class="modal-overlay" role="presentation">
    <div class="modal" role="dialog" aria-labelledby="dialog-title" tabindex="-1">
      <div class="modal-header">
        <h2 id="dialog-title">🔄 New Session Request</h2>
        <button class="btn-close" onclick={close} aria-label="Close" title="Close: the vote stays open">×</button>
      </div>

      <div class="modal-body">
        <!-- Proposal Info -->
        <div class="section">
          <p class="proposal-message">
            <strong>{isAuthor ? 'You' : nameOf(proposal.initiator_node_id)}</strong>
            {isAuthor ? 'want' : 'wants'} to start a new session in <strong>{chat}</strong>.
          </p>
          <p class="proposal-details">
            If everyone approves, the history of this chat is cleared for all {proposal.participants.length} participants.
            Messages written before that are cleared with it.
          </p>
        </div>

        <!-- Timestamp -->
        <div class="section timestamp-section">
          <small>Requested: {formatTimestamp(proposal.timestamp)}</small>
        </div>

        <div class="section instructions">
          {#if myVote !== undefined && !isAuthor}
            <p>You {myVote ? 'approved' : 'rejected'} this request.</p>
          {/if}
          {#if waitingFor.length}
            <p>Still to answer: {waitingFor.map((id) => (id === selfNodeId ? 'you' : nameOf(id))).join(', ')}</p>
          {/if}
          <p>There is no time limit: you can close this and open it again from the chat. {isAuthor
            ? 'The vote ends when everyone has answered or you withdraw it.'
            : 'The vote ends when everyone has answered or its author withdraws it.'}</p>
        </div>

        {#if error}
          <p class="vote-error" role="alert">{error}</p>
        {/if}
      </div>

      <div class="modal-footer">
        {#if isAuthor}
          <button class="btn-reject" onclick={withdraw}>Withdraw</button>
        {/if}
        {#if myVote === undefined}
          <button class="btn-reject" onclick={(e) => handleVote(false, e)}>
            ❌ Reject
          </button>
          <button class="btn-approve" onclick={(e) => handleVote(true, e)}>
            ✅ Approve
          </button>
        {/if}
      </div>
    </div>
  </div>
{/if}

<style>
  .modal-overlay {
    position: fixed;
    top: 0;
    left: 0;
    width: 100%;
    height: 100%;
    background: rgba(0, 0, 0, 0.7);
    display: flex;
    justify-content: center;
    align-items: center;
    z-index: 1000;
  }

  .modal {
    background: #1e1e1e;
    border: 1px solid #3c3c3c;
    border-radius: 8px;
    width: 90%;
    max-width: 500px;
    max-height: 80vh;
    display: flex;
    flex-direction: column;
    box-shadow: 0 4px 20px rgba(0, 0, 0, 0.5);
  }

  .modal-header {
    padding: 16px 20px;
    border-bottom: 1px solid #3c3c3c;
    display: flex;
    justify-content: space-between;
    align-items: center;
  }

  .modal-header h2 {
    margin: 0;
    font-size: 1.25rem;
    color: #e0e0e0;
  }

  .modal-body {
    padding: 20px;
    overflow-y: auto;
    flex: 1;
  }

  .section {
    margin-bottom: 16px;
  }

  .proposal-message {
    font-size: 1.1rem;
    color: #e0e0e0;
    margin-bottom: 8px;
  }

  .proposal-message strong {
    color: #4a9eff;
  }

  .proposal-details {
    color: #b0b0b0;
    font-size: 0.95rem;
    margin: 0;
  }

  .timestamp-section {
    color: #888;
    border-top: 1px solid #3c3c3c;
    padding-top: 12px;
  }

  .instructions {
    background: #2a2a2a;
    border-left: 3px solid #ffa500;
    padding: 12px;
    border-radius: 4px;
  }

  .instructions p {
    margin: 0 0 8px 0;
    color: #d0d0d0;
    font-size: 0.9rem;
  }

  .instructions p:last-child {
    margin-bottom: 0;
  }

  .btn-close {
    background: none;
    border: none;
    color: #b0b0b0;
    cursor: pointer;
    font-size: 1.5rem;
    line-height: 1;
  }

  .vote-error {
    color: #ff8a80;
    margin: 0;
  }

  .modal-footer {
    padding: 16px 20px;
    border-top: 1px solid #3c3c3c;
    display: flex;
    justify-content: flex-end;
    gap: 12px;
  }

  .modal-footer button {
    padding: 8px 20px;
    border: none;
    border-radius: 4px;
    font-size: 0.95rem;
    font-weight: 500;
    cursor: pointer;
    transition: all 0.2s;
  }

  .btn-approve {
    background: #28a745;
    color: white;
  }

  .btn-approve:hover {
    background: #218838;
  }

  .btn-reject {
    background: #dc3545;
    color: white;
  }

  .btn-reject:hover {
    background: #c82333;
  }

  .modal-footer button:active {
    transform: scale(0.98);
  }
</style>
