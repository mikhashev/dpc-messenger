<!-- SessionArchiveDialog.svelte - the chat's closed sessions, newest first; a click shows one in the chat -->

<script lang="ts">
  import { archiveTitle, messagesWord, newestFirst, type SessionArchive } from '$lib/utils/sessionArchives';

  let { archives, onPick, onClose }: {
    archives: SessionArchive[];
    onPick: (archive: SessionArchive) => void;
    onClose: () => void;
  } = $props();

  let closeButton = $state<HTMLButtonElement>();
  $effect(() => { closeButton?.focus(); });

  // A vote may open over this list: Escape then belongs to the vote. Asked in the capture
  // phase, before the vote's own handler takes it off the page.
  let dialog = $state<HTMLElement>();
  function onKey(e: KeyboardEvent) {
    if (e.key !== 'Escape') return;
    const open = document.querySelectorAll('[role="dialog"]');
    if (open[open.length - 1] === dialog) onClose();
  }
</script>

<svelte:window onkeydowncapture={onKey} />

<div class="modal-overlay" role="presentation" onclick={(e) => { if (e.target === e.currentTarget) onClose(); }}>
  <div class="modal" role="dialog" aria-modal="true" aria-labelledby="session-archive-title" tabindex="-1" bind:this={dialog}>
    <div class="modal-header">
      <h2 id="session-archive-title">Archived sessions</h2>
      <button type="button" class="close-btn" aria-label="Close" bind:this={closeButton} onclick={onClose}>&times;</button>
    </div>
    <p class="note">For viewing only: an opened session is not in the agents' context.</p>
    <ul>
      {#each newestFirst(archives) as archive (archive.filename)}
        <li>
          <button type="button" class="row" onclick={() => onPick(archive)}>
            <span class="row-head">
              <strong>{archiveTitle(archive)}</strong>
              <span class="count">{messagesWord(archive.message_count)}</span>
            </span>
            {#if archive.first_message}
              <span class="first">{archive.first_message.sender_name ? `${archive.first_message.sender_name}: ` : ''}{archive.first_message.content}</span>
            {/if}
          </button>
        </li>
      {:else}
        <li class="note">No archived sessions on this node</li>
      {/each}
    </ul>
  </div>
</div>

<style>
  .modal-overlay {
    position: fixed;
    inset: 0;
    background: rgba(0, 0, 0, 0.5);
    display: flex;
    align-items: center;
    justify-content: center;
    z-index: 1000;
  }

  .modal {
    background: white;
    color: #333;
    border-radius: 8px;
    width: 90%;
    max-width: 640px;
    max-height: 80vh;
    display: flex;
    flex-direction: column;
    box-shadow: 0 4px 20px rgba(0, 0, 0, 0.3);
  }

  .modal-header {
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding: 0.75rem 1.25rem;
    border-bottom: 1px solid #e0e0e0;
  }

  .modal-header h2 {
    margin: 0;
    font-size: 1.2rem;
  }

  .close-btn {
    background: none;
    border: none;
    font-size: 1.6rem;
    line-height: 1;
    color: #777;
    cursor: pointer;
  }

  .note {
    margin: 0;
    padding: 0.6rem 1.25rem;
    font-size: 0.85rem;
    color: #666;
  }

  ul {
    list-style: none;
    margin: 0;
    padding: 0 0 0.5rem;
    overflow-y: auto;
  }

  .row {
    display: block;
    width: 100%;
    padding: 0.6rem 1.25rem;
    border: none;
    border-top: 1px solid #eee;
    background: transparent;
    color: inherit;
    font: inherit;
    text-align: left;
    cursor: pointer;
  }

  .row:hover,
  .row:focus-visible {
    background: #f0f6ff;
  }

  .row-head {
    display: flex;
    justify-content: space-between;
    gap: 1rem;
    font-size: 0.9rem;
  }

  .count {
    color: #666;
    white-space: nowrap;
  }

  .first {
    display: block;
    margin-top: 0.2rem;
    font-size: 0.85rem;
    color: #666;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
</style>
