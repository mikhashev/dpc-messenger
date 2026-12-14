<script lang="ts">
    /**
     * ShellApprovalDialog — ADR-030 v2 approval UI.
     *
     * Shows pending shell command approval requests as floating cards.
     * User can Approve, Approve+Whitelist, or Reject each command.
     * Also shows execution results briefly after approval/rejection.
     */
    import { pendingShellApprovals, shellExecutionResults } from "$lib/services/shellApproval";
    import { sendCommand } from "$lib/coreService";
    import { askerLine } from "$lib/utils/scheduleApprovalText";
    import { logAction } from "$lib/utils/actionLog";

    const MAX_VISIBLE_CARDS = 3;
    const RESULT_DISPLAY_MS = 8000;

    async function approve(requestId: string, addToWhitelist = false, event?: Event) {
        logAction(addToWhitelist ? 'approve_whitelist' : 'approve', requestId, event);
        pendingShellApprovals.update(list => list.filter(r => r.request_id !== requestId));
        await sendCommand("shell_approve_command", {
            request_id: requestId,
            add_to_whitelist: addToWhitelist,
        });
    }

    async function reject(requestId: string, event?: Event) {
        logAction('reject', requestId, event);
        pendingShellApprovals.update(list => list.filter(r => r.request_id !== requestId));
        await sendCommand("shell_reject_command", {
            request_id: requestId,
        });
    }

    function dismissResult(requestId: string) {
        shellExecutionResults.update(list =>
            list.filter(r => r.request_id !== requestId)
        );
    }

    $: visibleApprovals = $pendingShellApprovals.slice(0, MAX_VISIBLE_CARDS);
    $: hiddenCount = Math.max(0, $pendingShellApprovals.length - MAX_VISIBLE_CARDS);

    $: {
        for (const result of $shellExecutionResults) {
            const rid = result.request_id;
            setTimeout(() => dismissResult(rid), RESULT_DISPLAY_MS);
        }
    }
</script>

{#if $shellExecutionResults.length > 0}
    <div class="shell-result-overlay">
        {#each $shellExecutionResults as result (result.request_id)}
            <div class="shell-result-card" class:rejected={result.rejected}>
                <div class="result-header">
                    <span class="result-icon">{result.rejected ? '❌' : '✓'}</span>
                    <span class="result-title">{result.rejected ? 'Rejected' : 'Executed'}</span>
                    <span class="result-agent">{result.agent_name}</span>
                    <button class="btn-dismiss" on:click={() => dismissResult(result.request_id)}>×</button>
                </div>
                <div class="result-command"><code>{result.command}</code></div>
                {#if !result.rejected && result.output}
                    <div class="result-output"><pre>{result.output.slice(0, 500)}</pre></div>
                {/if}
            </div>
        {/each}
    </div>
{/if}

{#if visibleApprovals.length > 0}
    <div class="shell-approval-overlay">
        {#if hiddenCount > 0}
            <div class="hidden-count">+{hiddenCount} more pending...</div>
        {/if}
        {#each visibleApprovals as request (request.request_id)}
            <div class="shell-approval-card">
                <div class="approval-header">
                    <span class="approval-icon">⚡</span>
                    <span class="approval-title">Shell Command Approval</span>
                </div>
                <!-- Who is asking and from where, on its own line at full
                     contrast. In the corner at 0.7 opacity it was there and
                     still unreadable — and this is the line that makes the
                     question answerable. -->
                <div class="approval-origin-line">
                    <span class="origin-agent">{request.agent_name}</span>
                    {#if request.conversation_title || request.conversation_id}
                        <span class="origin-sep">in</span>
                        <span class="origin-chat"
                            >{request.conversation_title || request.conversation_id}</span
                        >
                    {/if}
                </div>
                {#if request.asker}
                    <!-- ADR-053 D-b: someone other than the owner asked; this is the
                         call's one card, and it says who and where it runs. -->
                    <div class="approval-asker">Asked by {askerLine(request.asker)}</div>
                {/if}
                <div class="approval-command">
                    <code>{request.command}</code>
                </div>
                {#if request.cwd}
                    <div class="approval-cwd">in <code>{request.cwd}</code></div>
                {/if}
                <div class="approval-reason">
                    {request.reason}
                </div>
                <div class="approval-actions">
                    <button
                        class="btn-approve"
                        on:click={(e) => approve(request.request_id, false, e)}
                    >
                        ✓ Approve
                    </button>
                    {#if !request.asker}
                        <!-- A stranger's request does not widen what runs unasked. -->
                        <button
                            class="btn-whitelist"
                            on:click={(e) => approve(request.request_id, true, e)}
                        >
                            ✓ Approve + Whitelist
                        </button>
                    {/if}
                    <button
                        class="btn-reject"
                        on:click={(e) => reject(request.request_id, e)}
                    >
                        ✕ Reject
                    </button>
                </div>
            </div>
        {/each}
    </div>
{/if}

<style>
    .shell-result-overlay {
        position: fixed;
        top: 80px;
        right: 20px;
        z-index: 1001;
        display: flex;
        flex-direction: column;
        gap: 8px;
        max-width: 420px;
    }

    /* The dark surface has to bring its own text colour with it. Nothing in
       this app sets one on body or :root, so anything left without a `color`
       inherits the browser default — black, which is right on the light panels
       and invisible here. ScheduleApprovalDialog already pairs the two. */
    .shell-result-card {
        background: var(--bg-secondary, #1e1e2e);
        color: var(--text-primary, #cdd6f4);
        border: 1px solid var(--border-success, #28a745);
        border-radius: 8px;
        padding: 10px;
        box-shadow: 0 4px 12px rgba(0, 0, 0, 0.3);
    }

    .shell-result-card.rejected {
        border-color: var(--border-danger, #dc3545);
    }

    .result-header {
        display: flex;
        align-items: center;
        gap: 8px;
        margin-bottom: 6px;
    }

    .result-icon { font-size: 1.1em; }
    .result-title { font-weight: 600; font-size: 0.9em; }
    .result-agent { margin-left: auto; font-size: 0.8em; opacity: 0.7; }

    .btn-dismiss {
        background: none;
        border: none;
        color: var(--text-primary, #cdd6f4);
        cursor: pointer;
        font-size: 1.1em;
        opacity: 0.5;
        padding: 0 4px;
    }
    .btn-dismiss:hover { opacity: 1; }

    .result-command {
        background: var(--bg-tertiary, #11111b);
        padding: 4px 8px;
        border-radius: 4px;
        margin-bottom: 4px;
    }
    .result-command code { font-size: 0.85em; }

    .result-output {
        background: var(--bg-tertiary, #11111b);
        padding: 6px 8px;
        border-radius: 4px;
        max-height: 150px;
        overflow-y: auto;
    }
    .result-output pre {
        margin: 0;
        font-size: 0.8em;
        white-space: pre-wrap;
        word-break: break-all;
    }

    .hidden-count {
        text-align: center;
        font-size: 0.85em;
        opacity: 0.6;
        padding: 4px;
    }

    .shell-approval-overlay {
        position: fixed;
        bottom: 80px;
        right: 20px;
        z-index: 1000;
        display: flex;
        flex-direction: column;
        gap: 8px;
        max-width: 420px;
        /* Anchored to the bottom, so anything past the ceiling leaves through
           the top of the window — where no scrollbar reaches it. Three cards
           stack here (MAX_VISIBLE_CARDS), which gets there without any one of
           them being tall. */
        max-height: calc(100vh - 100px);
        overflow-y: auto;
    }

    /* Same pairing as the result card above: the line naming the matched rule
       (`.approval-reason`) carries no colour of its own and was reaching the
       screen as the page's black on this card — 1.21:1 once its 0.7 opacity
       had blended it further into the background. */
    .shell-approval-card {
        background: var(--bg-secondary, #1e1e2e);
        color: var(--text-primary, #cdd6f4);
        border: 1px solid var(--border-warning, #f9a825);
        border-radius: 8px;
        padding: 12px;
        box-shadow: 0 4px 12px rgba(0, 0, 0, 0.3);
    }

    .approval-header {
        display: flex;
        align-items: center;
        gap: 8px;
        margin-bottom: 8px;
    }

    .approval-icon {
        font-size: 1.2em;
    }

    .approval-title {
        font-weight: 600;
        color: var(--text-warning, #f9a825);
    }

    /* Who asked and from where. Two agents can raise the same command in two
       chats in the same second, so this is the line that makes the request
       answerable — it is not decoration and does not get corner treatment. */
    .approval-origin-line {
        display: flex;
        align-items: baseline;
        gap: 6px;
        flex-wrap: wrap;
        margin-bottom: 8px;
        font-size: 0.9em;
    }

    .origin-agent {
        font-weight: 600;
        color: var(--text-primary, #e6e6e6);
    }

    .origin-sep {
        opacity: 0.6;
    }

    .origin-chat {
        font-weight: 600;
        color: var(--text-info, #4fc3f7);
    }

    .approval-command {
        background: var(--bg-tertiary, #11111b);
        padding: 8px;
        border-radius: 4px;
        margin-bottom: 8px;
        overflow-x: auto;
        /* A wrapped command grows down, and the card grows up: a docker exec
           carrying a heredoc took the title and the who-asked line off the
           screen. The command scrolls in its own box, as the result card's
           output already does. */
        max-height: 200px;
        overflow-y: auto;
    }

    .approval-command code {
        font-family: monospace;
        font-size: 0.9em;
        color: var(--text-primary, #cdd6f4);
    }

    .approval-reason {
        font-size: 0.85em;
        opacity: 0.7;
        margin-bottom: 12px;
    }

    .approval-actions {
        display: flex;
        gap: 8px;
    }

    .btn-approve, .btn-whitelist, .btn-reject {
        padding: 6px 12px;
        border: none;
        border-radius: 4px;
        cursor: pointer;
        font-size: 0.85em;
        font-weight: 500;
    }

    .btn-approve {
        background: var(--bg-success, #28a745);
        color: white;
    }

    .btn-whitelist {
        background: var(--bg-info, #17a2b8);
        color: white;
    }

    .btn-reject {
        background: var(--bg-danger, #dc3545);
        color: white;
    }

    .btn-approve:hover { opacity: 0.9; }
    .btn-whitelist:hover { opacity: 0.9; }
    .btn-reject:hover { opacity: 0.9; }
    .approval-asker {
        font-weight: 600;
        margin: 4px 0;
        word-break: break-word;
    }
    .approval-cwd {
        font-size: 0.85em;
        opacity: 0.85;
        margin: 2px 0 6px;
        word-break: break-all;
    }
</style>
