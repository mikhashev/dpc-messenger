"""Handler for FILE_COMPLETE command - file transfer completed successfully."""

from datetime import datetime, timezone
from typing import Dict, Any, Optional
from . import MessageHandler
from ..managers.file_transfer_manager import group_file_ui_key
from ..sent_files import remember_sent_file


class FileCompleteHandler(MessageHandler):
    """Handles FILE_COMPLETE messages (transfer finished successfully)."""

    @property
    def command_name(self) -> str:
        return "FILE_COMPLETE"

    async def handle(self, sender_node_id: str, payload: Dict[str, Any]) -> Optional[Any]:
        """
        Handle FILE_COMPLETE message.

        Flow:
        1. Verify hash matches (if provided)
        2. Mark transfer as completed
        3. Notify UI
        4. Update conversation history with attachment metadata

        Args:
            sender_node_id: Node ID of peer
            payload: Contains transfer_id, hash (optional)
        """
        transfer_id = payload.get("transfer_id")
        hash_value = payload.get("hash")

        self.logger.info(f"FILE_COMPLETE from {sender_node_id} for transfer {transfer_id}")

        # Get transfer info BEFORE calling handle_file_complete (which deletes it)
        file_transfer_manager = self.service.file_transfer_manager
        transfer = file_transfer_manager.active_transfers.get(transfer_id)
        if not transfer:
            self.logger.warning(f"FILE_COMPLETE for unknown transfer: {transfer_id}")
            return None

        # Delegate to FileTransferManager (will cleanup/delete the transfer)
        await file_transfer_manager.handle_file_complete(sender_node_id, payload)

        # Broadcast completion event to UI
        completion_event = {
            "transfer_id": transfer_id,
            "node_id": sender_node_id,
            "filename": transfer.filename,
            "size_bytes": transfer.size_bytes,
            "size_mb": round(transfer.size_bytes / (1024 * 1024), 2),
            "direction": transfer.direction,
            "hash": transfer.hash,
            "mime_type": transfer.mime_type,
            "status": "completed"
        }
        if transfer.group_id:
            completion_event["group_id"] = transfer.group_id
        await self.service.local_api.broadcast_event("file_transfer_complete", completion_event)

        # Add to conversation history and broadcast chat message
        # For sender (upload): Show "You sent file X" now that transfer succeeded
        # For receiver (download): Already handled in file_transfer_manager._finalize_download()

        if transfer.direction == "upload" and transfer.group_relay:
            # A group file this node passed on for its author: the author's
            # message, not ours. It already has its record here, from the receive.
            self.logger.debug(f"Relay of group file {transfer.filename} delivered to {sender_node_id}")
        elif transfer.direction == "upload" and transfer.request_id:
            # A file a peer asked for (FILE_REQUEST): the record it completes is
            # already in this node's history, the one the file was served from.
            self.logger.info(f"Requested file {transfer.filename} delivered to {sender_node_id}")
        elif transfer.direction == "upload":
            # Sender side: Broadcast "You sent file X" message now that receiver accepted and completed
            import hashlib
            import time
            # A group file carries the id it was offered under, so the record
            # here and every member's copy of it share one id. A one-to-one file
            # with a signed description (ADR-047 phase 1) takes the id the
            # description was signed under: it is this record's id.
            own_description = (transfer.file_description
                               if (transfer.file_description or {}).get("sender_node_id")
                               == self.service.p2p_manager.node_id else None)
            message_id = transfer.message_id or (own_description or {}).get("message_id") or hashlib.sha256(
                f"{self.service.p2p_manager.node_id}:file-send:{transfer_id}:{int(time.time() * 1000)}".encode()
            ).hexdigest()[:16]
            bundle_id = getattr(transfer, "bundle_message_id", None)
            if (bundle_id and not getattr(transfer, "group_id", None)
                    and bundle_id in getattr(self.service, "_failed_p2p_bundles", ())):
                # The bundle's own record could not be written: an item that
                # completes now is recorded alone, under an id of its own, so two
                # late items do not land under the one bundle id.
                message_id = hashlib.sha256(
                    f"{self.service.p2p_manager.node_id}:p2p-fallback:{bundle_id}:{transfer_id}".encode()
                ).hexdigest()[:16]

            size_mb = round(transfer.size_bytes / (1024 * 1024), 2)

            from ..managers.file_transfer_manager import MAX_VL_DESCRIPTION_CHARS, sanitize_peer_vl_error
            is_image = bool(
                transfer.mime_type and transfer.mime_type.startswith("image/")
                and transfer.image_metadata is not None
                and transfer.image_metadata.get("source") != "file"
            )
            is_voice = transfer.voice_metadata is not None

            # Build attachment
            attachment = {
                "type": "image" if is_image else ("voice" if is_voice else "file"),
                "filename": transfer.filename,
                "size_bytes": transfer.size_bytes,
                "size_mb": size_mb,
                "hash": transfer.hash,
                "mime_type": transfer.mime_type,
                "transfer_id": transfer_id,
                "status": "completed"
            }
            if own_description:
                # The author's record keeps what it signed, to re-serve it
                attachment["file_description"] = own_description

            # Add image-specific fields
            if is_image:
                # No file_path for a screenshot that is not kept: its delete may
                # still be waiting for the upload to close the file, and a record
                # pointing at it would outlive it. The thumbnail is the preview.
                if (transfer.save_to_disk is not False
                        and transfer.file_path and transfer.file_path.exists()):
                    attachment["file_path"] = str(transfer.file_path)
                if transfer.image_metadata:
                    attachment["dimensions"] = transfer.image_metadata.get("dimensions", {})
                    attachment["thumbnail"] = transfer.image_metadata.get("thumbnail_base64", "")
                    if transfer.image_metadata.get("vision_analyzed"):
                        attachment["vision_analyzed"] = True
                    vr = transfer.image_metadata.get("vision_result")
                    if isinstance(vr, str) and vr.strip():
                        attachment["vision_result"] = vr.strip()[:MAX_VL_DESCRIPTION_CHARS]
                    ve_code = sanitize_peer_vl_error(transfer.image_metadata.get("vision_error"))
                    if ve_code:
                        attachment["vision_error"] = ve_code
            elif transfer.image_metadata and not is_voice:
                if transfer.image_metadata.get("vision_analyzed"):
                    attachment["vision_analyzed"] = True
                vr = transfer.image_metadata.get("vision_result")
                if isinstance(vr, str) and vr.strip():
                    attachment["vision_result"] = vr.strip()[:MAX_VL_DESCRIPTION_CHARS]
                ve_code = sanitize_peer_vl_error(transfer.image_metadata.get("vision_error"))
                if ve_code:
                    attachment["vision_error"] = ve_code

            # Add voice-specific fields (v0.13.0+)
            if is_voice:
                # Voice messages always need file_path for playback
                if transfer.file_path and transfer.file_path.exists():
                    attachment["file_path"] = str(transfer.file_path)
                if transfer.voice_metadata:
                    attachment["voice_metadata"] = transfer.voice_metadata

            # Extract text caption from image_metadata if available; a plain
            # file carries what was written with it on the transfer.
            caption_text = ""
            if is_image and transfer.image_metadata:
                caption_text = transfer.image_metadata.get("text", "")
            elif not is_image and not is_voice and transfer.text:
                caption_text = transfer.text
            # A plain file's words are its record's text, one message with the
            # file; a screenshot's record keeps its "Sent screenshot" line.
            file_text = caption_text if not is_image and not is_voice else ""

            # Route to group chat or P2P chat based on group_id
            message_event = {
                "sender_node_id": "user",
                "sender_name": "You",
                "text": caption_text,  # User's caption (empty if not provided)
                "message_id": message_id,
                "attachments": [attachment]
            }

            if transfer.group_id:
                # Dedup: for group sends, one transfer per recipient all complete separately.
                # Only show in UI and add to history once (on the first FILE_COMPLETE).
                ui_dedup_key = group_file_ui_key(transfer.group_id, transfer.filename)
                if (ui_dedup_key not in self.service._processed_message_ids
                        and self._sender_record_exists(transfer)):
                    # The send path wrote the record (local-first) and its key has
                    # since left the bounded window: a large file can take longer
                    # to upload than a thousand other messages take to arrive.
                    self.service._processed_message_ids.add(ui_dedup_key)
                if ui_dedup_key not in self.service._processed_message_ids:
                    self.service._processed_message_ids.add(ui_dedup_key)
                    message_event["group_id"] = transfer.group_id
                    await self.service.local_api.broadcast_event("group_file_received", message_event)

                    monitor_key = transfer.group_id
                    conversation_monitor = self.service._get_or_create_conversation_monitor(monitor_key)
                    if conversation_monitor:
                        file_type = 'screenshot' if is_image else ('voice message' if is_voice else 'file')
                        message_content = file_text or f"Sent {file_type}: {transfer.filename} ({size_mb} MB)"
                        # We sent it, so we are the author of this note. Stamped
                        # here rather than left to the default so the record
                        # reads the same as any other message we wrote.
                        conversation_monitor.add_message(
                            "user", message_content, [attachment],
                            timestamp=datetime.now(timezone.utc).isoformat(),
                            sender_node_id=self.service.p2p_manager.node_id,
                            message_id=message_id,
                        )
                        self.logger.debug(f"Added sent {file_type} to conversation history: {transfer.filename}")
                else:
                    self.logger.debug(f"Group file UI already shown for {transfer.filename}, skipping duplicate")
            elif bundle_id and bundle_id in getattr(self.service, "_in_flight_p2p_bundles", ()):
                self.logger.debug(f"P2P bundle file {transfer.filename} still in flight, deferring echo until bundle record lands")
                deferred = getattr(self.service, "_deferred_p2p_bundle_completions", None)
                if deferred is None:
                    deferred = {}
                    self.service._deferred_p2p_bundle_completions = deferred
                file_type = 'screenshot' if is_image else ('voice message' if is_voice else 'file')
                deferred_att = dict(attachment)
                if "file_path" not in deferred_att and transfer.file_path and transfer.file_path.exists():
                    deferred_att["file_path"] = str(transfer.file_path)
                deferred.setdefault(bundle_id, []).append({
                    "sender_node_id": sender_node_id,
                    "message_event": dict(message_event),
                    "attachment": deferred_att,
                    "content": file_text or f"Sent {file_type}: {transfer.filename} ({size_mb} MB)",
                    "own_description": own_description,
                    "message_id": message_id,
                })
            elif bundle_id and self._sender_record_exists(transfer):
                self.logger.debug(f"P2P bundle file {transfer.filename} already recorded local-first, skipping echo")
            else:
                await self.service.local_api.broadcast_event("new_p2p_message", message_event)

                # Add to conversation history (SENDER SIDE, P2P only — group handled above)
                conversation_monitor = self.service._get_or_create_conversation_monitor(sender_node_id)
                if conversation_monitor:
                    file_type = 'screenshot' if is_image else ('voice message' if is_voice else 'file')
                    message_content = file_text or f"Sent {file_type}: {transfer.filename} ({size_mb} MB)"
                    if own_description:
                        # The record carries the id the description names, the one
                        # the broadcast above carried too.
                        conversation_monitor.add_message(
                            "user", message_content, [attachment],
                            timestamp=datetime.now(timezone.utc).isoformat(),
                            sender_node_id=self.service.p2p_manager.node_id,
                            message_id=message_id,
                        )
                    else:
                        conversation_monitor.add_message(
                            "user", message_content, [attachment],
                            timestamp=datetime.now(timezone.utc).isoformat(),
                            sender_node_id=self.service.p2p_manager.node_id,
                        )
                    self.logger.debug(f"Added sent {file_type} to conversation history: {transfer.filename}")

            # Where this node's file lay when it was sent, so its own record
            # finds it again when it comes back from a peer naming the peer's
            # disk (card A-SYNCED-ATTACHMENT-PATH-CAN-MAKE-THIS-NODE-SERVE-ANY-
            # FILE-ON-ITS-DISK, option B, Mike #364). A one-to-one file is sent
            # from where it lies, outside the chat's `files` folder. A
            # screenshot that is not kept is about to be deleted: nothing to note.
            # In a worker thread (the note stats every file it remembers), and
            # after the record and the broadcast, which keep their order.
            if not (is_image and transfer.save_to_disk is False):
                import asyncio
                await asyncio.to_thread(
                    remember_sent_file, transfer.group_id or sender_node_id, transfer.file_path,
                    size_bytes=transfer.size_bytes, file_hash=transfer.hash,
                    transfer_id=transfer_id)

            # Auto-transcribe if sender_transcribes enabled (v0.13.2+)
            if is_voice:
                import asyncio
                asyncio.create_task(
                    self.service._maybe_transcribe_voice_message(
                        transfer_id=transfer_id,
                        node_id=sender_node_id,
                        file_path=transfer.file_path,
                        voice_metadata=transfer.voice_metadata,
                        is_sender=True,
                        group_id=transfer.group_id
                    )
                )

        # Auto-transcribe voice messages on download (v0.13.2+)
        if transfer.direction == "download" and is_voice:
            import asyncio
            asyncio.create_task(
                self.service._maybe_transcribe_voice_message(
                    transfer_id=transfer_id,
                    node_id=sender_node_id,
                    file_path=transfer.file_path,
                    voice_metadata=transfer.voice_metadata,
                    is_sender=False,
                    group_id=transfer.group_id
                )
            )

        self.logger.debug(f"FILE_COMPLETE processed, transfer marked as completed: {transfer.filename}")

        return None

    def _sender_record_exists(self, transfer) -> bool:
        """Whether this node's chat history already holds its own record of the file.

        Found by the message id the file was offered under, as the receive side
        finds the author's record (`find_file_record`). False when the transfer
        carries no id or the monitor cannot say.
        """
        record_id = transfer.message_id or getattr(transfer, "bundle_message_id", None)
        if not record_id:
            return False
        monitor_key = transfer.group_id or transfer.node_id
        if not monitor_key:
            return False
        monitor = self.service._get_or_create_conversation_monitor(monitor_key)
        finder = getattr(monitor, "find_file_record", None)
        if not callable(finder):
            return False
        found = finder(self.service.p2p_manager.node_id, transfer.filename,
                       transfer.size_bytes, transfer.hash, message_id=record_id)
        return isinstance(found, dict)
