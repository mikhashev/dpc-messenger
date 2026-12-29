<!-- src/lib/panels/TelegramPanel.svelte -->
<!-- Telegram incoming-message effects panel (Phase 3 Step 8) -->
<!-- Logic-only panel — no markup, no styles. -->
<!-- Manages: $telegramMessageReceived, $telegramVoiceReceived, $telegramImageReceived, $telegramFileReceived effects -->

<script lang="ts">
  import type { Writable } from 'svelte/store';
  import {
    telegramMessageReceived,
    telegramVoiceReceived,
    telegramImageReceived,
    telegramFileReceived,
    sendCommand,
  } from '$lib/coreService';
  import { showNotificationIfBackground } from '$lib/notificationService';
  import { normalizeTranscription, telegramBubbleId, telegramBubbleTime, upsertById } from '$lib/utils/telegramLiveMessage';

  // ---------------------------------------------------------------------------
  // Types
  // ---------------------------------------------------------------------------
  type AIChatMeta = {
    name: string;
    provider: string;
    instruction_set_name?: string;
    profile_name?: string;
    llm_provider?: string;
    compute_host?: string;
  };

  // ---------------------------------------------------------------------------
  // Props
  // ---------------------------------------------------------------------------
  let {
    aiChats,
    chatHistories,
  }: {
    aiChats: Writable<Map<string, AIChatMeta>>;
    chatHistories: Writable<Map<string, any[]>>;
  } = $props();

  // ---------------------------------------------------------------------------
  // Internal helper — auto-create Telegram conversation in aiChats, name it in the backend
  // ---------------------------------------------------------------------------
  function ensureTelegramChat(conversation_id: string, sender_name: string) {
    if ($aiChats.has(conversation_id) || conversation_id.startsWith('dpc-node-')) return;

    aiChats.update(chats => {
      const newMap = new Map(chats);
      newMap.set(conversation_id, {
        name: `📱 Telegram (${sender_name})`,
        provider: 'telegram',
        instruction_set_name: 'general'
      });
      return newMap;
    });
    console.log(`[Telegram] Auto-created chat ${conversation_id} in sidebar`);

    // The name goes to the backend's record of the chat, not to localStorage:
    // the chat itself exists because the bridge has a link for it (2026-10-19).
    if (conversation_id.startsWith('telegram-')) {
      const sent = sendCommand('save_ai_chat', {
        conversation_id,
        record: { name: `📱 Telegram (${sender_name})`, provider: 'telegram' },
      });
      if (sent && typeof sent === 'object') {
        sent.catch((error: unknown) => console.error('[Telegram] Failed to save the chat name:', error));
      }
    }
  }

  // ---------------------------------------------------------------------------
  // Effects
  // ---------------------------------------------------------------------------

  // Handle Telegram text messages
  $effect(() => {
    if ($telegramMessageReceived) {
      const { conversation_id, telegram_chat_id, sender_name, text } = $telegramMessageReceived;
      const bubbleId = telegramBubbleId($telegramMessageReceived, 'text');
      const messageTime = telegramBubbleTime($telegramMessageReceived);
      console.log(`[Telegram] Adding message to chat ${conversation_id} (${text?.length ?? 0} chars)`);

      ensureTelegramChat(conversation_id, sender_name);

      // B2 Fix 3: Skip append for agent conversations — agent_history_updated
      // already includes the Telegram message, so appending here causes duplicates
      // and race conditions with AgentPanel's history replacement.
      const isAgentChat = conversation_id.startsWith('agent_') || conversation_id.startsWith('agent-');
      if (!isAgentChat) {
        chatHistories.update(map => {
          const newMap = new Map(map);
          const currentMessages = newMap.get(conversation_id) || [];
          newMap.set(conversation_id, upsertById(currentMessages, {
            id: bubbleId,
            sender: `telegram-${telegram_chat_id}`,
            senderName: sender_name,
            text: text,
            timestamp: messageTime
          }));
          return newMap;
        });
      }

      (async () => {
        const messagePreview = text.length > 50 ? text.slice(0, 50) + '...' : text;
        const notified = await showNotificationIfBackground({ title: sender_name, body: messagePreview });
        console.log(`[Notifications] Telegram message notification: ${notified ? 'system' : 'skip'}`);
      })();

      telegramMessageReceived.set(null);
    }
  });

  // Handle Telegram voice messages
  $effect(() => {
    if ($telegramVoiceReceived) {
      const { conversation_id, telegram_chat_id, sender_name, filename, file_path, duration_seconds, transcription, transcription_provider } = $telegramVoiceReceived;
      const voiceEvent = $telegramVoiceReceived;
      console.log(`[Telegram] Adding voice message to chat ${conversation_id}: ${filename}`);

      ensureTelegramChat(conversation_id, sender_name);

      const voiceTime = telegramBubbleTime(voiceEvent);
      chatHistories.update(map => {
        const newMap = new Map(map);
        const currentMessages = newMap.get(conversation_id) || [];
        newMap.set(conversation_id, upsertById(currentMessages, {
          id: telegramBubbleId(voiceEvent, 'voice'),
          sender: `telegram-${telegram_chat_id}`,
          senderName: sender_name,
          text: transcription ? transcription : 'Voice message',
          timestamp: voiceTime,
          attachments: [{
            type: 'voice',
            filename: filename,
            file_path: file_path,
            size_bytes: 0,
            mime_type: 'audio/ogg',
            voice_metadata: {
              duration_seconds: duration_seconds,
              sample_rate: 48000,
              channels: 1,
              codec: 'opus',
              recorded_at: new Date(voiceTime).toISOString()
            },
            transcription: normalizeTranscription(transcription, transcription_provider || 'unknown')
          }]
        }));
        return newMap;
      });

      (async () => {
        const notified = await showNotificationIfBackground({
          title: sender_name,
          body: `🎤 Voice message (${duration_seconds}s)`
        });
        console.log(`[Notifications] Telegram voice notification: ${notified ? 'system' : 'skip'}`);
      })();

      telegramVoiceReceived.set(null);
    }
  });

  // Handle Telegram image messages
  $effect(() => {
    const imageEvent = $telegramImageReceived;
    if (imageEvent) {
      const { conversation_id, telegram_chat_id, sender_name, filename, file_path, caption, size_bytes } = imageEvent;
      const imageTime = telegramBubbleTime(imageEvent);
      console.log(`[Telegram] Adding image to chat ${conversation_id}: ${filename}`);

      ensureTelegramChat(conversation_id, sender_name);

      chatHistories.update(map => {
        const newMap = new Map(map);
        const currentMessages = newMap.get(conversation_id) || [];
        newMap.set(conversation_id, upsertById(currentMessages, {
          id: telegramBubbleId(imageEvent, 'image'),
          sender: `telegram-${telegram_chat_id}`,
          senderName: sender_name,
          text: caption || "Image",
          timestamp: imageTime,
          attachments: [{
            type: 'image',
            filename: filename,
            file_path: file_path,
            size_bytes: size_bytes || 0
          }]
        }));
        return newMap;
      });

      (async () => {
        const notified = await showNotificationIfBackground({
          title: sender_name,
          body: `📷 Photo${caption ? ': ' + caption.slice(0, 30) : ''}`
        });
        console.log(`[Notifications] Telegram image notification: ${notified ? 'system' : 'skip'}`);
      })();

      telegramImageReceived.set(null);
    }
  });

  // Handle Telegram file/document messages
  $effect(() => {
    const fileEvent = $telegramFileReceived;
    if (fileEvent) {
      const { conversation_id, telegram_chat_id, sender_name, filename, file_path, caption, size_bytes, mime_type } = fileEvent;
      const fileTime = telegramBubbleTime(fileEvent);
      console.log(`[Telegram] Adding file to chat ${conversation_id}: ${filename}`);

      ensureTelegramChat(conversation_id, sender_name);

      const isImage = mime_type?.startsWith('image/');

      chatHistories.update(map => {
        const newMap = new Map(map);
        const currentMessages = newMap.get(conversation_id) || [];
        newMap.set(conversation_id, upsertById(currentMessages, {
          id: telegramBubbleId(fileEvent, 'file'),
          sender: `telegram-${telegram_chat_id}`,
          senderName: sender_name,
          text: caption || filename,
          timestamp: fileTime,
          attachments: [{
            type: isImage ? 'image' : 'file',
            filename: filename,
            file_path: file_path,
            size_bytes: size_bytes || 0,
            mime_type: mime_type
          }]
        }));
        return newMap;
      });

      (async () => {
        const notified = await showNotificationIfBackground({
          title: sender_name,
          body: `📎 File: ${filename}`
        });
        console.log(`[Notifications] Telegram file notification: ${notified ? 'system' : 'skip'}`);
      })();

      telegramFileReceived.set(null);
    }
  });
</script>

<!-- No markup — logic-only panel -->
