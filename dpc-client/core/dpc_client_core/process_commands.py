"""A person's Kill of one live process row of the Agent map, as a `local_api` command.

`ProcessCommandsMixin` is mixed into `CoreService`, as the card lease's and the music commands are:
`local_api` dispatches a command by `getattr(core_service, command)`, and `kill_process` is in
`local_api.ALLOWED_COMMANDS`. The row names its entry by `pid` and `started_at`, as `list_processes`
returns them; the backend's own pid, an ancestor's, a pid the registry does not hold open and a pid
that now belongs to another process are refused (`ProcessRegistry.open_entry_of`).

The kill goes through whoever owns the process, so the owner's own state stays true:

- a `model_child`: its `ModelChild` supervisor (`stop_by_hand`), and a Whisper provider holding that
  supervisor resets as it does for a child that died (`_reset_child_state`: model unloaded, card
  lease let go, the `whisper_model_unloaded` event with reason `ui_stop`). GLiNER and the embedding
  model read `is_running` on their next call and start a new child;
- a local engine (`strata`, `llamacpp_server`): `stop_local_engine` with the alias that runs it;
- a music engine (`acestep_server`, `yue2_server`, `audiocpp_server`): `stop_music_engine` with `force` (a job running
  on it fails, as the card holder's armed Stop does);
- the ComfyUI DPC started (`comfyui_server`, ADR-057 D1): its supervisor's stop, with the music
  engines' grace (a job rendering on it fails as for a ComfyUI that went away); the next job starts
  it again;
- an agent's command, anything else, and a process its owner no longer holds: the registry's own
  kill (`ProcessRegistry.kill_by_hand`, the Kill's kill for one entry; the call waiting on a command
  is answered and the turn goes on).

Every route ends the entry `stopped` with `ui_stop`, which the row then shows.
"""

import asyncio
import logging
import sys
from typing import Any, Dict, Optional, Tuple

from .local_api import slow_command

logger = logging.getLogger(__name__)

# How long the answer waits for the owner's stop to reach the registry's record.
_RECORD_WAIT_S = 3.0
_RECORD_POLL_S = 0.05

_LOCAL_ENGINE_LAUNCHERS = ("strata", "llamacpp_server")

_WHISPER_MODULE = "dpc_client_core.providers.whisper_provider"


def stop_model_child_by_hand(pid: int) -> Optional[str]:
    """Kill the model child `pid` through the supervisor that holds it and tell its Whisper
    provider, if one holds it; what happened, or None when no supervisor in this process holds
    the pid (the registry's kill is then the way). Blocks: call it off the event loop."""
    from .model_child.supervisor import supervisor_holding

    child = supervisor_holding(pid)
    if child is None or not child.stop_by_hand():
        return None
    _tell_whisper_its_child_was_stopped(child)
    return f"the model child {child.config.model_name} was killed"


def _tell_whisper_its_child_was_stopped(child: Any) -> None:
    """The Whisper provider that holds `child` takes the path of a child that died: its model is
    unloaded, its card lease let go, the UI told. Read from the module only when it is loaded:
    with no Whisper provider built, no provider holds a child."""
    module = sys.modules.get(_WHISPER_MODULE)
    if module is None:
        return
    with module._LIVE_PROVIDERS_LOCK:
        providers = list(module._LIVE_PROVIDERS)
    for provider in providers:
        if getattr(provider, "_child", None) is not child:
            continue
        try:
            provider._reset_child_state(
                expected_child=child, release_lease_reason="stopped by hand", notify_reason="ui_stop")
        except Exception:
            logger.warning("kill_process: Whisper '%s' could not reset after its model child was killed",
                           getattr(provider, "alias", "?"), exc_info=True)


def _error(reason: str, message: str, **extra: Any) -> Dict[str, Any]:
    return {"status": "error", "reason": reason, "message": message, **extra}


class ProcessCommandsMixin:
    """Needs `stop_local_engine` (CoreService) and `stop_music_engine` (MusicCommandsMixin)."""

    @slow_command
    async def kill_process(self, pid: Any = None, started_at: Any = None) -> Dict[str, Any]:
        """Kill one live process of the process registry by its owner's way (the module's docstring).
        Success carries `through` (`model_child`, `stop_local_engine`, `stop_music_engine`,
        `comfyui_server` or `process_registry`), `message` and `process`, the entry as it ended. A refusal is
        `status: error` with `reason`: `no_entry`, `own_process`, `ended`, `other_process`,
        `not_running`, `unverifiable`, `unreadable` (the entry), `refused` (its owner said no) or
        `still_running` (it lives on after the kill), and `message`. Slow: a local engine's stop
        lets a running generation finish first."""
        from . import process_registry

        registry = process_registry.get_registry()
        entry, reason, message = await asyncio.to_thread(registry.open_entry_of, pid, started_at)
        if entry is None:
            return _error(reason, message)
        logger.info("kill_process: pid %s (%s, %s) by hand", entry.pid, entry.launcher, entry.launcher_kind)
        try:
            through, ok, said = await self._kill_through_its_owner(entry)
        except Exception as exc:
            logger.error("kill_process: pid %s could not be killed: %s", entry.pid, exc, exc_info=True)
            return _error("refused", f"process {entry.pid} could not be killed: {exc}")
        after = await self._the_record_of(registry, entry, wait=ok)
        row = after.to_dict() if after is not None else None
        if not ok:
            return _error("refused", said, through=through, process=row)
        if after is None or after.is_open:
            return _error("still_running", f"process {entry.pid} is still running after the kill: {said}",
                          through=through, process=row)
        logger.info("kill_process: pid %s ended %s/%s through %s", entry.pid, after.exit_reason,
                    after.stop_kind, through)
        return {"status": "success", "pid": entry.pid, "started_at": entry.started_at,
                "through": through, "message": said, "process": row}

    async def _kill_through_its_owner(self, entry: Any) -> Tuple[str, bool, str]:
        """(the route, whether the owner did it, what it said)."""
        from . import process_registry

        if entry.launcher_kind == "subsystem":
            if entry.launcher == "model_child":
                said = await asyncio.to_thread(stop_model_child_by_hand, entry.pid)
                if said is not None:
                    return "model_child", True, said
            elif entry.launcher in _LOCAL_ENGINE_LAUNCHERS:
                from .providers.llamacpp_server_provider import local_engine_alias_of

                alias = local_engine_alias_of(entry.pid)
                if alias is not None:
                    # Kill does not wait for a running generation (Mike, DPC Project #198).
                    answer = await self.stop_local_engine(alias, timeout=0.0)
                    if answer.get("status") == "success":
                        return "stop_local_engine", True, f"the local engine '{alias}' was stopped"
                    return "stop_local_engine", False, answer.get("message") or f"'{alias}' did not stop"
            elif entry.launcher == "comfyui_server":
                from .managers.comfyui_server_supervisor import get_comfyui_server_supervisor

                supervisor = get_comfyui_server_supervisor()
                if supervisor.owns_pid(entry.pid):
                    if await supervisor.stop("ui_stop"):
                        return "comfyui_server", True, "the ComfyUI DPC started was stopped"
                    return "comfyui_server", False, "the ComfyUI DPC started did not stop"
            else:
                key = self._music_engine_running(entry)
                if key is not None:
                    answer = await self.stop_music_engine(key, force=True)
                    if answer.get("status") == "ok":
                        return "stop_music_engine", True, f"the music engine {key} was stopped"
                    return "stop_music_engine", False, answer.get("message") or f"{key} did not stop"
        after, verdict, message = await asyncio.to_thread(
            process_registry.get_registry().kill_by_hand, entry.pid, entry.started_at)
        if after is None:
            return "process_registry", False, message
        return "process_registry", True, verdict

    def _music_engine_running(self, entry: Any) -> Optional[str]:
        """The key of the music engine whose live child is `entry`, or None. Only engines already
        built: none built means no music engine child of this backend runs."""
        engines = getattr(self, "_music_engines_instance", None)
        if engines is None:
            return None
        for key, engine in engines.items():
            proc = getattr(engine, "_proc", None)
            if (getattr(engine, "PROCESS_LAUNCHER", None) == entry.launcher and proc is not None
                    and getattr(proc, "pid", None) == entry.pid and proc.returncode is None):
                return key
        return None

    @staticmethod
    async def _the_record_of(registry: Any, entry: Any, *, wait: bool = True) -> Optional[Any]:
        """The entry after the kill; an owner's stop may record the end a moment after it returns,
        so a stop that was done is given `_RECORD_WAIT_S` to show in the record."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _RECORD_WAIT_S
        while True:
            found = [e for e in registry.entries() if e.pid == entry.pid and e.started_at == entry.started_at]
            after = found[-1] if found else None
            if not wait or after is None or not after.is_open or loop.time() >= deadline:
                return after
            await asyncio.sleep(_RECORD_POLL_S)
