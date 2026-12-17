"""The card lease's queue as a `local_api` command (Mike, 2026-11-25: the queue is visible).

`CardLeaseCommandsMixin` is mixed into `CoreService`, as the music commands are: `local_api` dispatches
a command by `getattr(core_service, command)`, and `get_card_lease_status` is in
`local_api.ALLOWED_COMMANDS`. It is read-only and has no agent tool (an agent has `card_status`, which
leaves the owner's chats out); the Agent map reads it when it opens, and `card_lease_updated` pushes
every change after that.

The service starts the publisher (`managers.card_lease_state`) when it starts and stops it when it
stops: the file CC reads, `<dpc home>/state/card_lease.json`, and the push to the UI.
"""

import logging
from typing import Any, Dict, Optional

from .local_api import slow_command

logger = logging.getLogger(__name__)


def _comfyui_waiting_jobs() -> list:
    """DPC's ComfyUI jobs not yet handed to ComfyUI (`waiting_jobs_view`); none when no ComfyUI
    job was ever queued, without making the coordinator."""
    from .managers import comfyui_card

    coordinator = comfyui_card._coordinator
    return coordinator.waiting_jobs_view() if coordinator is not None else []


def _comfyui_job_records() -> list:
    """The record of the running and the last ended DPC ComfyUI jobs (`job_details_view`)."""
    from .managers import comfyui_card

    coordinator = comfyui_card._coordinator
    return coordinator.job_details_view() if coordinator is not None else []


class CardLeaseCommandsMixin:
    """Needs `self.settings` (its `dpc_home_dir`) and `self.local_api` (its `broadcast_event`)."""

    _card_lease_publisher: Optional[Any] = None

    async def get_card_lease_status(self) -> Dict[str, Any]:
        """Who holds the GPU card, who waits for it in order, and the last few grants and releases:
        `card_lease.queue_snapshot()` with `status: "success"`, `comfyui_waiting`, DPC's ComfyUI
        jobs not yet handed to ComfyUI, and `comfyui_jobs`, the record of the running and the last
        ended ones (what the queue's rows open). Read-only; it waits for nothing."""
        from .managers import card_lease

        try:
            return {"status": "success", **card_lease.queue_snapshot(),
                    "comfyui_waiting": _comfyui_waiting_jobs(),
                    "comfyui_jobs": _comfyui_job_records()}
        except Exception as exc:
            logger.error("get_card_lease_status failed: %s", exc, exc_info=True)
            return {"status": "error", "message": f"The card queue could not be read: {exc}"}

    async def take_out_of_card_queue(
        self, where: str = "", client: str = "", arrival: Any = None,
    ) -> Dict[str, Any]:
        """Take one waiting item out of the card queue or lease line by `(where, client, arrival)`."""
        from .managers import card_lease

        if not where or not isinstance(where, str):
            return {"status": "error", "message": "where required"}
        if not client or not isinstance(client, str):
            return {"status": "error", "message": "client required"}
        if isinstance(arrival, bool) or not isinstance(arrival, int):
            return {"status": "error", "message": "arrival integer required"}
        try:
            result = await card_lease.take_out_of_card_queue(where, client, arrival)
            return {"status": "success", **result, "snapshot": card_lease.queue_snapshot()}
        except ValueError as exc:
            return {"status": "error", "message": str(exc)}
        except Exception as exc:
            logger.error("take_out_of_card_queue failed: %s", exc, exc_info=True)
            return {"status": "error", "message": f"Could not take waiter out of card queue: {exc}"}

    @slow_command
    async def cancel_comfyui_job(self, job_id: str = "", all_queued: bool = False) -> Dict[str, Any]:
        """The owner's Cancel of DPC's ComfyUI job `job_id`, or of every job not yet handed to
        ComfyUI (`all_queued`), from the Agent map's card queue (`cancelled_by: owner`). A job
        already in ComfyUI is left running and answered `in_comfyui`: Stop ComfyUI, with its
        confirmation, stops a render (Mike, team chat 361)."""
        from .managers.comfyui_card import get_comfyui_coordinator

        if isinstance(all_queued, str):
            all_queued = all_queued.strip().lower() in ("true", "1", "yes")
        if not isinstance(all_queued, bool):
            return {"status": "error", "message": "all_queued must be true or false"}
        job_id = job_id.strip() if isinstance(job_id, str) else ""
        if not job_id and not all_queued:
            return {"status": "error", "message": "job_id or all_queued required"}
        try:
            result = await get_comfyui_coordinator().cancel_jobs(
                "owner", [job_id] if job_id else [], all_queued=all_queued, queued_only=True)
        except Exception as exc:
            logger.error("cancel_comfyui_job failed: %s", exc, exc_info=True)
            return {"status": "error", "message": f"Could not cancel the ComfyUI job: {exc}"}
        return {"status": "success", **result, "comfyui_waiting": _comfyui_waiting_jobs()}

    def _start_card_lease_state(self) -> None:
        """Begin writing the queue file and pushing the queue to the UI, on the running loop. A
        failure is logged and leaves the backend starting."""
        import asyncio

        try:
            from .managers.card_lease_state import CardLeaseStatePublisher, state_file_path

            local_api = getattr(self, "local_api", None)
            broadcast = getattr(local_api, "broadcast_event", None)
            publisher = CardLeaseStatePublisher(
                asyncio.get_running_loop(), state_file_path(self.settings.dpc_home_dir), broadcast)
            publisher.start()
            self._card_lease_publisher = publisher
        except Exception:
            logger.warning("The card queue file and push did not start", exc_info=True)

    def _stop_card_lease_state(self) -> None:
        publisher, self._card_lease_publisher = self._card_lease_publisher, None
        if publisher is not None:
            try:
                publisher.stop()
            except Exception:
                logger.debug("The card queue publisher did not stop cleanly", exc_info=True)
