"""One question to a model in an AI chat while it is being answered.

An agent's turn has a loop to show and to stop; an AI chat has one model call. The parts of its
answer go to the UI as they are written, on the events an agent's turn uses, and a Stop
cancels the call. What was written by then is the answer the chat keeps.
"""

import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

from .providers.base import parse_thinking_tags

logger = logging.getLogger(__name__)

_OPEN_THINK_TAG = re.compile(r"<think\s*>(.*)\Z", re.DOTALL | re.IGNORECASE)


class AiChatTurns:
    """The model calls under way in this node's AI chats, by conversation."""

    def __init__(self, broadcast: Callable[[str, Dict[str, Any]], Awaitable[Any]]):
        self._broadcast = broadcast
        self._turns: Dict[str, List["_Turn"]] = {}

    def conversations(self) -> List[str]:
        return list(self._turns)

    async def run(self, conversation_id: str, call: Callable[["_Turn"], Awaitable[Dict[str, Any]]],
                  **about: Any) -> Dict[str, Any]:
        """The result of `call(turn)`, or, where a person stopped it, a result of the same
        shape made of what was written. `about` (`model`, `provider`, `compute_host`) fills
        such a result: the call never came to say it."""
        turn = _Turn(self, conversation_id)
        turn.task = asyncio.ensure_future(call(turn))
        self._turns.setdefault(conversation_id, []).append(turn)
        try:
            await self._say("agent_progress", conversation_id, agent_id="", agent_name="",
                            message="thinking", tool_name=None)
            return await turn.task
        except (asyncio.CancelledError, Exception):
            if not turn.is_stopped or not turn.task.done():
                raise  # a failure, or the command itself was cancelled: this node is shutting down
            return {**about, **turn.what_is_left()}
        finally:
            turn.task.cancel()
            others = self._turns[conversation_id]
            others.remove(turn)
            if not others:
                del self._turns[conversation_id]

    async def is_over(self, conversation_id: str) -> None:
        """Said after the answer, so a window that shows the parts never shows neither."""
        if conversation_id not in self._turns:
            await self._say("agent_progress_clear", conversation_id)

    def stop(self, conversation_id: str, who: str = "") -> bool:
        """Whether there was a call to stop. A press after it, while it ends, is one too."""
        turns = self._turns.get(conversation_id, [])
        for turn in turns:
            if not turn.task.done() and not turn.is_stopped:
                turn.is_stopped, turn.stopped_by = True, (who or "").strip()
                turn.task.cancel()
        return bool(turns)

    async def _say(self, event: str, conversation_id: str, **payload: Any) -> None:
        # inside a provider's stream an error of the UI's link would read as the engine's
        try:
            await self._broadcast(event, {
                "conversation_id": conversation_id, **payload,
                "ts": datetime.now(timezone.utc).isoformat(),
            })
        except Exception as e:
            logger.debug("%s of %s was not told: %s", event, conversation_id, e)


class _Turn:
    def __init__(self, turns: AiChatTurns, conversation_id: str):
        self._turns = turns
        self._conversation_id = conversation_id
        self._text: List[str] = []
        self._thinking: List[str] = []
        self.task: Optional[asyncio.Future] = None
        self.is_stopped = False
        self.stopped_by = ""

    async def on_chunk(self, text: str, _conversation_id: Any = None) -> None:
        if text:
            self._text.append(text)
            await self._turns._say("agent_text_chunk", self._conversation_id, chunk=text)

    async def on_reasoning(self, text: str, _conversation_id: Any = None) -> None:
        self._thinking.append(text)

    def what_is_left(self) -> Dict[str, Any]:
        """The result of a stopped call."""
        from .dpc_agent.loop import _STOPPED_BY_USER_OPENING  # the words an agent stopped so leaves
        text, thinking = parse_thinking_tags("".join(self._text))
        if unfinished := _OPEN_THINK_TAG.search(text):
            text, thinking = text[:unfinished.start()], unfinished.group(1)
        return {
            "response": text.strip() or _STOPPED_BY_USER_OPENING,
            "thinking": "".join(self._thinking) or thinking or None,
            "turn_end": "stopped",
            "stop_notes": [{
                "kind": "pressed", "who": self.stopped_by,
                "ts": datetime.now(timezone.utc).isoformat(),
                "text": f"Stopped by {self.stopped_by or 'the user'}",
            }],
        }
