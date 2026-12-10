<!-- GroupAudienceSelect.svelte - the group's audience mark (ADR-049 Decision 8). -->
<!-- One control for the chat header and Group Settings, so the two cannot diverge. -->

<script lang="ts">
  import { groupChats, setGroupAudience, noticeToast } from '$lib/coreService';
  import { confirmAsync } from '$lib/utils/dialog';
  import { audienceControlState, privateMarkQuestion } from '$lib/utils/chatKind';

  let { groupId, className = '' }: { groupId: string; className?: string } = $props();

  const group = $derived($groupChats.get(groupId));
  const state = $derived(audienceControlState(group?.kind));

  function notice(message: string) {
    noticeToast.set({ title: 'Audience mark', message, kind: 'error', duration: 10000 });
  }

  async function onChange(e: Event) {
    const select = e.currentTarget as HTMLSelectElement;
    const stored = group?.audience || '';
    const value = select.value;
    const revert = () => { select.value = stored; };
    const question = privateMarkQuestion(group?.roster_kind, value);
    if (question && !(await confirmAsync(question, { title: 'Mark private', kind: 'warning' }))) {
      revert();
      return;
    }
    try {
      const r = await setGroupAudience(groupId, value);
      if (!r || r.status !== 'success') {
        notice(`The mark was not changed: ${r?.message || 'unknown error'}`);
        revert();
      }
    } catch (err) {
      notice(`The mark was not changed: ${err instanceof Error ? err.message : String(err)}`);
      revert();
    }
  }
</script>

<select
  class={className}
  title={state.title}
  disabled={state.disabled}
  value={group?.audience || ''}
  onchange={onChange}
>
  <option value="">By members</option>
  <option value="private">Private</option>
  <option value="shared">Shared</option>
</select>
