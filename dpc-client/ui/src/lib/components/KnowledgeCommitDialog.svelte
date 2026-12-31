<!-- KnowledgeCommitDialog.svelte -->
<!-- Displays knowledge commit proposals for user approval -->

<script lang="ts">
  import { createEventDispatcher } from 'svelte';
  import type { KnowledgeCommitProposal, KnowledgeEntry } from '$lib/types.js';
  import { getKnowledgeExtractionConfig, saveKnowledgeExtractionConfig } from '$lib/coreService';
  import { lacksExplanation } from '$lib/services/openVotes';
  import { logAction } from '$lib/utils/actionLog';

  // Props
  export let proposal: KnowledgeCommitProposal | null = null;
  export let open: boolean = false;
  export let sourceChat: string = '';
  // A refused vote — the session closed before this click reached it — used to
  // vanish: the dialog closed on click and the backend's refusal went nowhere.
  export let voteError: string = '';
  // This node's id: a proposal with any other participant cannot be edited here,
  // because an edit changes this node's copy only and the commit hash would differ.
  export let selfNodeId: string = '';
  // The votes counted so far, by node id. Who is awaited is shown, how they voted is not:
  // that comes with the result.
  export let votes: Record<string, { vote: string }> = {};
  export let nameOf: (nodeId: string) => string = (id) => id;

  const VOTED_AS: Record<string, string> = {
    approve: 'approve', reject: 'reject', request_changes: 'request changes', abstain: 'abstain',
  };
  $: myVote = selfNodeId ? votes[selfNodeId]?.vote : undefined;
  $: awaited = (proposal?.participants ?? []).filter((p) => !votes[p]);
  // "Bob | dpc-node-…" in one line of text is the name alone; the full ids stand under Participants.
  const shortName = (id: string) => (id === selfNodeId ? 'you' : nameOf(id).split(' | ')[0].slice(0, 40));
  $: canWithdraw = !!proposal && !!selfNodeId && proposal.proposed_by === selfNodeId;

  // selfNodeId is empty while the socket is down or restarting; a lone participant
  // is still a solo proposal then, so Edit stays. The backend decides in the end.
  $: canEdit = !!proposal && (selfNodeId
    ? proposal.participants.every((p) => p === selfNodeId)
    : proposal.participants.length === 1);

  const dispatch = createEventDispatcher();

  let voteComment = '';
  let commentField: HTMLTextAreaElement;
  // Request Changes was pressed with nothing written: the field says so until there is text.
  let askForComment = false;
  $: if (voteComment.trim()) askForComment = false;
  let showDetails = false;

  // Phase 5: Inline editing state
  let editMode = false;
  let editedEntries: KnowledgeEntry[] = [];
  let editedSummary = '';
  let currentUserId = ''; // Will be set from nodeStatus
  // Set only when Save changed something: an untouched proposal goes back to
  // the backend as nothing, never as a copy of itself.
  let edited = false;
  let editedFor: KnowledgeCommitProposal | null = null;
  // Another proposal, or a revision under the same id, starts clean; a closed dialog (null)
  // keeps what was written and how far it was read, for the same proposal opened again.
  $: if (proposal && proposal !== editedFor) {
    editedFor = proposal;
    edited = false;
    editMode = false;
    voteComment = '';
    askForComment = false;
    readTo = 0;
  }

  let readTo = 0;
  function keepPlace(body: HTMLElement) {
    body.scrollTop = readTo;
    const note = () => { readTo = body.scrollTop; };
    body.addEventListener('scroll', note);
    return { destroy: () => body.removeEventListener('scroll', note) };
  }

  // Initialize edited entries when entering edit mode
  function startEditing() {
    if (proposal) {
      editedEntries = JSON.parse(JSON.stringify(proposal.entries)); // Deep copy
      editedSummary = proposal.summary;
      editMode = true;
    }
  }

  function cancelEditing() {
    editMode = false;
    editedEntries = [];
    editedSummary = '';
  }

  function saveEdits() {
    if (proposal) {
      const changed =
        editedSummary !== proposal.summary ||
        JSON.stringify(editedEntries) !== JSON.stringify(proposal.entries);
      if (changed) {
        // Update entries with edit attribution
        const now = new Date().toISOString();
        editedEntries = editedEntries.map(entry => ({
          ...entry,
          edited_by: currentUserId || 'user',
          edited_at: now
        }));
        proposal.entries = editedEntries;
        proposal.summary = editedSummary;
        edited = true;
      }
    }
    editMode = false;
  }

  function deleteEntry(index: number) {
    editedEntries = editedEntries.filter((_, i) => i !== index);
  }

  function addEntry() {
    editedEntries = [...editedEntries, {
      content: '',
      tags: [],
      source: { type: 'manual' },
      confidence: 1.0,
      last_updated: new Date().toISOString(),
      edited_by: currentUserId || 'user',
      edited_at: new Date().toISOString(),
      usage_count: 0,
      effectiveness_score: 1.0,
      review_due: null,
      cultural_specific: false,
      requires_context: [],
      alternative_viewpoints: []
    } as KnowledgeEntry];
  }

  function handleVote(vote: 'approve' | 'reject' | 'request_changes', event?: Event) {
    if (lacksExplanation(vote, voteComment)) {
      askForComment = true;
      commentField?.focus();
      return;
    }
    logAction('vote', `${proposal?.proposal_id ?? 'proposal'}:${vote}`, event);
    dispatch('vote', {
      proposal_id: proposal?.proposal_id,
      vote,
      comment: voteComment,
      // The backend is authoritative: it refuses an edit on a shared proposal.
      // Gating here on selfNodeId dropped an edit the dialog still showed.
      entries: edited ? proposal?.entries : undefined,
      summary: edited ? proposal?.summary : undefined
    });
    // The comment stays: a refused vote is sent again with it, another proposal clears it.
  }

  function withdraw() {
    dispatch('withdraw', { proposal_id: proposal?.proposal_id });
  }

  function close() {
    dispatch('close');
  }

  function handleKeydown(event: KeyboardEvent) {
    if (event.key === 'Escape') {
      close();
    }
  }

  // The [knowledge] keys of the Extract Knowledge action (config-parity card, order 7).
  // They are read at every extraction, so a save here applies to the next one — this
  // dialog opens when an extraction is done, which is when the person sees what the
  // next one would use. Loaded once per proposal.
  let exLoadedFor = '';
  let culturalDraft = false;
  let coldDraft = '';
  let exBusy = false;
  let exError = '';
  let exSaved = false;

  $: if (open && proposal && (proposal.proposal_id ?? '') !== exLoadedFor) {
    exLoadedFor = proposal.proposal_id ?? '';
    void loadExtractionSettings();
  }

  async function loadExtractionSettings() {
    exSaved = false;
    exError = '';
    try {
      const r = await getKnowledgeExtractionConfig();
      if (r?.status === 'success') {
        culturalDraft = r.cultural_perspectives_enabled === true;
        coldDraft = typeof r.cold_fallback_provider === 'string' ? r.cold_fallback_provider : '';
      }
    } catch { /* the defaults stand; saving still works */ }
  }

  async function saveExtractionSettings() {
    exBusy = true;
    exError = '';
    exSaved = false;
    try {
      const r = await saveKnowledgeExtractionConfig({
        cultural_perspectives_enabled: culturalDraft,
        cold_fallback_provider: coldDraft,
      });
      if (r?.status === 'success') {
        exSaved = true;
      } else {
        exError = r?.message || 'Could not save the extraction settings';
      }
    } catch (error) {
      exError = `Error: ${error}`;
    } finally {
      exBusy = false;
    }
  }
</script>

{#if open && proposal}
  <!-- svelte-ignore a11y-no-static-element-interactions -->
  <div class="modal-overlay" on:keydown={handleKeydown} role="presentation">
    <div class="modal" role="dialog" aria-labelledby="dialog-title" tabindex="-1">
      <div class="modal-header">
        <div class="title-block">
          <h2 id="dialog-title">Knowledge Commit Proposal</h2>
          {#if sourceChat}
            <div class="source-chat">
              <span class="source-chat-label">chat</span>
              <span class="source-chat-name">{sourceChat}</span>
            </div>
          {/if}
        </div>
        <div class="header-actions">
          {#if !editMode}
            {#if canEdit}
              <button class="btn-edit" on:click={startEditing}>Edit</button>
            {/if}
          {:else}
            <button class="btn-save" on:click={saveEdits}>Save</button>
            <button class="btn-cancel" on:click={cancelEditing}>Cancel</button>
          {/if}
          <button class="close-btn" on:click={close}>&times;</button>
        </div>
      </div>

      <div class="modal-body" use:keepPlace>
        <!-- Summary -->
        <div class="section">
          <h3>Summary</h3>
          {#if editMode}
            <textarea class="summary-edit" bind:value={editedSummary} rows="3" placeholder="Edit summary..."></textarea>
          {:else}
            <p class="summary">{proposal.summary}</p>
          {/if}
        </div>

        <!-- Topic -->
        <div class="section">
          <strong>Topic:</strong> {proposal.topic}
        </div>

        <!-- Knowledge Entries -->
        <div class="section">
          <h3>Proposed Knowledge ({editMode ? editedEntries.length : proposal.entries.length} entries)</h3>
          {#each (editMode ? editedEntries : proposal.entries) as entry, i}
            <div class="entry">
              <div class="entry-header">
                <span class="entry-number">#{i + 1}</span>
                {#if editMode}
                  <button class="btn-delete-entry" on:click={() => deleteEntry(i)} title="Delete entry">&times;</button>
                {/if}
                <span class="confidence" class:high={entry.confidence >= 0.8} class:medium={entry.confidence >= 0.5 && entry.confidence < 0.8} class:low={entry.confidence < 0.5}>
                  {Math.round(entry.confidence * 100)}% confidence
                </span>
                {#if entry.edited_by}
                  <span class="edited-badge" title="Edited by {entry.edited_by} at {new Date(entry.edited_at || '').toLocaleString()}">
                    ✏️ Edited
                  </span>
                {/if}
              </div>

              {#if editMode}
                <textarea
                  class="entry-edit"
                  bind:value={entry.content}
                  rows="4"
                  placeholder="Edit knowledge entry..."
                ></textarea>
              {:else}
                <p class="entry-content">{entry.content}</p>
              {/if}

              {#if entry.tags.length > 0}
                <div class="tags">
                  {#each entry.tags as tag}
                    <span class="tag">{tag}</span>
                  {/each}
                </div>
              {/if}

              {#if entry.cultural_specific}
                <div class="warning">
                  Cultural Context Required: {entry.requires_context.join(', ')}
                </div>
              {/if}

              {#if entry.alternative_viewpoints.length > 0}
                <details class="alternatives">
                  <summary>Alternative Viewpoints ({entry.alternative_viewpoints.length})</summary>
                  <ul>
                    {#each entry.alternative_viewpoints as alt}
                      <li>{alt}</li>
                    {/each}
                  </ul>
                </details>
              {/if}
            </div>
          {/each}
          {#if editMode}
            <button class="btn-add-entry" on:click={addEntry}>+ Add Entry</button>
          {/if}
        </div>

        <!-- Bias Mitigation Info -->
        <div class="section bias-section">
          <h3>Bias Mitigation</h3>

          {#if proposal.cultural_perspectives && proposal.cultural_perspectives.length > 0}
            <div class="bias-item">
              <strong>Cultural Perspectives Considered:</strong>
              <div class="perspectives">
                {#each proposal.cultural_perspectives as perspective}
                  <span class="perspective-badge">{perspective}</span>
                {/each}
              </div>
            </div>
          {/if}

          <div class="bias-item">
            <strong>AI Confidence:</strong>
            <span class="confidence-score">{Math.round(proposal.avg_confidence * 100)}%</span>
          </div>

          {#if proposal.devil_advocate}
            <details class="devil-advocate" open>
              <summary><strong>Devil's Advocate (Critical Analysis)</strong></summary>
              <p class="critique">{proposal.devil_advocate}</p>
            </details>
          {/if}

          {#if proposal.alternatives.length > 0}
            <details class="alternatives">
              <summary><strong>Alternative Interpretations</strong></summary>
              <ul>
                {#each proposal.alternatives as alt}
                  <li>{alt}</li>
                {/each}
              </ul>
            </details>
          {/if}
        </div>

        <!-- Review Checklist -->
        <div class="section checklist">
          <h3>Review Checklist</h3>
          <ul>
            {#if proposal.cultural_perspectives && proposal.cultural_perspectives.length > 0}
              <li>Is this culturally neutral or are assumptions flagged?</li>
            {/if}
            <li>Are confidence scores reasonable?</li>
            <li>Are alternative views represented?</li>
            {#if proposal.cultural_perspectives && proposal.cultural_perspectives.length > 0}
              <li>Would this work in different cultural contexts?</li>
            {/if}
          </ul>
        </div>

        <!-- Participants -->
        <div class="section participants">
          <strong>Participants:</strong> {proposal.participants.map(nameOf).join(', ')}
        </div>

        <!-- Extraction settings ([knowledge] keys, config-parity card order 7) -->
        <details class="section extraction-settings">
          <summary>Extraction settings</summary>
          <label class="ex-check">
            <input type="checkbox" bind:checked={culturalDraft} />
            <span>Cultural perspectives — ask the extractor to flag cultural context and assumptions</span>
          </label>
          <label class="ex-alias" for="ex-cold-fallback">
            <span>Cold fallback provider</span>
            <input id="ex-cold-fallback" type="text" placeholder="(auto — the first local provider)" bind:value={coldDraft} />
          </label>
          <p class="ex-note">
            Both are read at every extraction, so a save applies to the next one. The fallback
            names who extracts a conversation nobody has answered in yet: an alias of a loaded
            provider, or empty for auto. Mind what it names — that provider receives the whole
            conversation.
          </p>
          {#if exError}
            <p class="ex-error" role="alert">{exError}</p>
          {:else if exSaved}
            <p class="ex-saved" role="status">Saved.</p>
          {/if}
          <button class="btn-ex-save" on:click={saveExtractionSettings} disabled={exBusy}>
            {exBusy ? 'Saving…' : 'Save extraction settings'}
          </button>
        </details>

        <!-- Comment -->
        {#if !myVote}
          <div class="section">
            <label for="comment">Your Comment (optional{canEdit ? '' : '; Request Changes needs one'}):</label>
            <textarea
              id="comment"
              bind:this={commentField}
              bind:value={voteComment}
              aria-invalid={askForComment}
              aria-describedby={askForComment ? 'comment-needed' : undefined}
              placeholder="Add any notes or suggestions..."
              rows="3"
            ></textarea>
            {#if askForComment}
              <p id="comment-needed" class="comment-needed" role="alert">Write what to change, then press Request Changes again.</p>
            {/if}
          </div>
        {/if}
      </div>

      {#if voteError}
        <div class="vote-error" role="alert">{voteError}</div>
      {/if}

      {#if !canEdit}
        <div class="vote-standing" role="status">
          <span>
            {#if myVote}You voted: {VOTED_AS[myVote] ?? myVote}.{:else}No time limit: take the time to read. You can close this and open it again from the chat.{/if}
            {#if awaited.length > 0}Waiting for: {awaited.map(shortName).join(', ')}.{/if}
          </span>
          {#if canWithdraw}
            <button class="btn-withdraw" on:click={withdraw}>Withdraw the proposal</button>
          {/if}
        </div>
      {/if}

      {#if !myVote}
        <div class="modal-footer">
          <button class="btn btn-approve" on:click={(e) => handleVote('approve', e)}>
            Approve
          </button>
          <!-- A solo proposal is fixed with Edit; Request Changes there ended in
               revision_needed with nobody to revise. Mike's call, 2026-11-16. -->
          {#if !canEdit}
            <button class="btn btn-changes" on:click={(e) => handleVote('request_changes', e)}>
              Request Changes
            </button>
          {/if}
          <button class="btn btn-reject" on:click={(e) => handleVote('reject', e)}>
            Reject
          </button>
        </div>
      {/if}
    </div>
  </div>
{/if}

<style>
  .vote-standing {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 0.75rem;
    padding: 0.75rem 1.5rem;
    border-top: 1px solid #e0e0e0;
    font-size: 0.9rem;
    color: #555;
  }

  .btn-withdraw {
    flex-shrink: 0;
    padding: 0.4rem 0.8rem;
    border: 1px solid #bbb;
    border-radius: 6px;
    background: none;
    color: #555;
    font-size: 0.9rem;
    cursor: pointer;
  }

  .btn-withdraw:hover {
    background: #f0f0f0;
  }

  .comment-needed {
    margin: 0.5rem 0 0;
    color: #c62828;
    font-size: 0.9rem;
  }

  .vote-error {
    margin: 0 1.5rem 0.75rem;
    padding: 0.6rem 0.8rem;
    border-radius: 6px;
    background: rgba(220, 53, 69, 0.12);
    border: 1px solid rgba(220, 53, 69, 0.45);
    color: #dc3545;
    font-size: 0.9rem;
  }

  .modal-overlay {
    position: fixed;
    top: 0;
    left: 0;
    width: 100%;
    height: 100%;
    background: rgba(0, 0, 0, 0.5);
    display: flex;
    align-items: center;
    justify-content: center;
    z-index: 1000;
  }

  .modal {
    background: white;
    border-radius: 8px;
    width: 90%;
    max-width: 700px;
    max-height: 90vh;
    display: flex;
    flex-direction: column;
    box-shadow: 0 4px 20px rgba(0, 0, 0, 0.3);
  }

  .modal-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding: 1rem 1.5rem;
    border-bottom: 1px solid #e0e0e0;
  }

  .modal-header h2 {
    margin: 0;
    font-size: 1.5rem;
    color: #333;
  }

  .title-block {
    display: flex;
    flex-direction: column;
    gap: 0.2rem;
    min-width: 0;
  }

  .source-chat {
    display: inline-flex;
    align-items: center;
    gap: 0.45rem;
    align-self: flex-start;
    padding: 0.25rem 0.7rem;
    border-radius: 999px;
    background: #e3f2fd;
    border: 1px solid #64b5f6;
    color: #0d47a1;
  }

  .source-chat-label {
    font-size: 0.7rem;
    font-weight: 600;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: #1976d2;
  }

  .source-chat-name {
    font-size: 1rem;
    font-weight: 700;
  }

  .close-btn {
    background: none;
    border: none;
    font-size: 2rem;
    cursor: pointer;
    color: #999;
    line-height: 1;
  }

  .close-btn:hover {
    color: #333;
  }

  .header-actions {
    display: flex;
    align-items: center;
    gap: 0.5rem;
  }

  .btn-edit, .btn-save, .btn-cancel {
    padding: 0.5rem 1rem;
    border: none;
    border-radius: 4px;
    font-size: 0.9rem;
    cursor: pointer;
    transition: all 0.2s;
  }

  .btn-edit {
    background: #2196F3;
    color: white;
  }

  .btn-edit:hover {
    background: #1976D2;
  }

  .btn-save {
    background: #4CAF50;
    color: white;
  }

  .btn-save:hover {
    background: #45a049;
  }

  .btn-cancel {
    background: #f44336;
    color: white;
  }

  .btn-cancel:hover {
    background: #da190b;
  }

  .modal-body {
    padding: 1.5rem;
    overflow-y: auto;
    flex: 1;
  }

  .section {
    margin-bottom: 1.5rem;
  }

  .section h3 {
    margin: 0 0 0.75rem 0;
    font-size: 1.1rem;
    color: #555;
  }

  .summary {
    font-size: 1.1rem;
    font-weight: 500;
    color: #333;
    padding: 0.75rem;
    background: #f5f5f5;
    border-radius: 4px;
  }

  .summary-edit {
    width: 100%;
    font-size: 1rem;
    padding: 0.75rem;
    border: 2px solid #4a90d9;
    border-radius: 4px;
    resize: vertical;
    box-sizing: border-box;
  }

  .btn-delete-entry {
    background: #e74c3c;
    color: white;
    border: none;
    border-radius: 50%;
    width: 24px;
    height: 24px;
    cursor: pointer;
    font-size: 14px;
    line-height: 1;
    margin-left: 0.5rem;
  }

  .btn-delete-entry:hover {
    background: #c0392b;
  }

  .btn-add-entry {
    display: block;
    width: 100%;
    padding: 0.75rem;
    margin-top: 0.5rem;
    background: #f0f7ff;
    border: 2px dashed #4a90d9;
    border-radius: 6px;
    color: #4a90d9;
    font-weight: 600;
    cursor: pointer;
    font-size: 0.95rem;
  }

  .btn-add-entry:hover {
    background: #dceeff;
  }

  .entry {
    border: 1px solid #e0e0e0;
    border-radius: 6px;
    padding: 1rem;
    margin-bottom: 0.75rem;
    background: #fafafa;
  }

  .entry-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    margin-bottom: 0.5rem;
  }

  .entry-number {
    font-weight: bold;
    color: #666;
  }

  .confidence {
    font-size: 0.85rem;
    padding: 0.25rem 0.5rem;
    border-radius: 4px;
    font-weight: 500;
  }

  .confidence.high {
    background: #d4edda;
    color: #155724;
  }

  .confidence.medium {
    background: #fff3cd;
    color: #856404;
  }

  .confidence.low {
    background: #f8d7da;
    color: #721c24;
  }

  .entry-content {
    margin: 0.5rem 0;
    line-height: 1.5;
    color: #333;
  }

  .entry-edit {
    width: 100%;
    margin: 0.5rem 0;
    padding: 0.75rem;
    border: 2px solid #2196F3;
    border-radius: 4px;
    font-family: inherit;
    font-size: 1rem;
    line-height: 1.5;
    resize: vertical;
  }

  .entry-edit:focus {
    outline: none;
    border-color: #1976D2;
    box-shadow: 0 0 0 2px rgba(33, 150, 243, 0.1);
  }

  .edited-badge {
    background: #ffeb3b;
    color: #333;
    padding: 0.25rem 0.5rem;
    border-radius: 12px;
    font-size: 0.75rem;
    font-weight: 500;
    margin-left: 0.5rem;
  }

  .tags {
    display: flex;
    flex-wrap: wrap;
    gap: 0.5rem;
    margin-top: 0.5rem;
  }

  .tag {
    background: #e3f2fd;
    color: #0d47a1;
    padding: 0.25rem 0.5rem;
    border-radius: 12px;
    font-size: 0.85rem;
  }

  .warning {
    background: #fff8e1;
    border-left: 3px solid #ffa000;
    padding: 0.5rem;
    margin-top: 0.5rem;
    font-size: 0.9rem;
    color: #ff6f00;
  }

  .alternatives, .devil-advocate {
    margin-top: 0.75rem;
  }

  .alternatives summary, .devil-advocate summary {
    cursor: pointer;
    font-weight: 500;
    color: #1976d2;
    padding: 0.5rem;
    background: #f5f5f5;
    border-radius: 4px;
  }

  .alternatives ul {
    margin: 0.5rem 0 0 0;
    padding-left: 1.5rem;
  }

  .alternatives li {
    margin: 0.25rem 0;
  }

  .critique {
    margin: 0.5rem 0;
    padding: 0.75rem;
    background: #fff3e0;
    border-left: 3px solid #ff6f00;
    font-style: italic;
    color: #e65100;
  }

  .bias-section {
    background: #f0f7ff;
    padding: 1rem;
    border-radius: 6px;
    border: 1px solid #bbdefb;
  }

  .bias-item {
    margin-bottom: 0.75rem;
  }

  .perspectives {
    display: flex;
    flex-wrap: wrap;
    gap: 0.5rem;
    margin-top: 0.25rem;
  }

  .perspective-badge {
    background: #1976d2;
    color: white;
    padding: 0.25rem 0.75rem;
    border-radius: 12px;
    font-size: 0.85rem;
  }

  .confidence-score {
    font-weight: bold;
    color: #1976d2;
    font-size: 1.1rem;
  }

  .checklist ul {
    list-style: none;
    padding-left: 0;
  }

  .checklist li {
    padding: 0.5rem 0;
    border-bottom: 1px solid #e0e0e0;
  }

  .checklist li:last-child {
    border-bottom: none;
  }

  .participants {
    font-size: 0.9rem;
    color: #666;
  }

  /* Extraction settings ([knowledge] keys, config-parity card order 7): a folded
     section, so the vote stays the dialog's main act. */
  .extraction-settings summary {
    cursor: pointer;
    color: #1976d2;
    font-weight: 500;
  }

  .extraction-settings .ex-check {
    display: flex;
    align-items: flex-start;
    gap: 0.5rem;
    margin: 0.75rem 0 0;
    font-size: 0.9rem;
    color: #333;
  }

  .extraction-settings .ex-alias {
    display: flex;
    flex-direction: column;
    gap: 0.25rem;
    margin: 0.75rem 0 0;
    font-size: 0.9rem;
    color: #333;
  }

  .extraction-settings .ex-alias input {
    padding: 0.45rem;
    border: 1px solid #ccc;
    border-radius: 4px;
    font-size: 0.95rem;
  }

  .extraction-settings .ex-note {
    margin: 0.75rem 0 0;
    font-size: 0.8rem;
    color: #888;
  }

  .extraction-settings .ex-error {
    margin: 0.75rem 0 0;
    padding: 0.5rem 0.8rem;
    border-radius: 6px;
    background: rgba(220, 53, 69, 0.12);
    border: 1px solid rgba(220, 53, 69, 0.45);
    color: #dc3545;
    font-size: 0.85rem;
  }

  .extraction-settings .ex-saved {
    margin: 0.75rem 0 0;
    padding: 0.5rem 0.8rem;
    border-radius: 6px;
    background: #d4edda;
    border: 1px solid #c3e6cb;
    color: #155724;
    font-size: 0.85rem;
  }

  .extraction-settings .btn-ex-save {
    margin-top: 0.75rem;
    padding: 0.5rem 1rem;
    background: #1976d2;
    color: white;
    border: none;
    border-radius: 4px;
    font-size: 0.9rem;
    cursor: pointer;
  }

  .extraction-settings .btn-ex-save:disabled {
    opacity: 0.6;
    cursor: not-allowed;
  }

  textarea {
    width: 100%;
    padding: 0.75rem;
    border: 1px solid #ccc;
    border-radius: 4px;
    font-family: inherit;
    resize: vertical;
  }

  .modal-footer {
    display: flex;
    gap: 0.75rem;
    padding: 1rem 1.5rem;
    border-top: 1px solid #e0e0e0;
  }

  .btn {
    flex: 1;
    padding: 0.75rem 1.5rem;
    border: none;
    border-radius: 6px;
    font-size: 1rem;
    font-weight: 500;
    cursor: pointer;
    transition: all 0.2s;
  }

  .btn-approve {
    background: #4caf50;
    color: white;
  }

  .btn-approve:hover {
    background: #45a049;
  }

  .btn-changes {
    background: #ff9800;
    color: white;
  }

  .btn-changes:hover {
    background: #f57c00;
  }

  .btn-reject {
    background: #f44336;
    color: white;
  }

  .btn-reject:hover {
    background: #d32f2f;
  }
</style>
