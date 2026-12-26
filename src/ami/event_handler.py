"""
Drives the call status from Asterisk events.

Every call gets its own channel Uniqueid (sent as ChannelId on Originate), so
Newstate and Hangup can be matched from the first moment, without the dialplan.

  Newstate Ringing / Up       -> ringing / answered
  UserEvent OTPPlaybackStart  -> playing
  UserEvent OTPPlaybackComplete -> completed (whole message was played)
  Hangup, OriginateResponse   -> final status
"""
import asyncio
import random
import time
from typing import Any, Dict, Optional

from src.core.logger import get_logger
from src.storage import db

logger = get_logger()

# Q.850 cause -> status of a call that was never answered. Causes that say
# nothing about the reason (0, 16, 31, 127) are left to OriginateResponse.
_CAUSE_TO_STATUS = {
    1: "unreachable",     # Unallocated number
    3: "unreachable",     # No route to destination
    17: "busy",
    18: "no_answer",
    19: "no_answer",
    20: "unreachable",    # Subscriber absent
    21: "rejected",
    22: "unreachable",    # Number changed
    27: "unreachable",    # Destination out of order
    28: "failed",         # Invalid number format
    34: "congestion",
    38: "congestion",
    41: "congestion",
    42: "congestion",
    44: "congestion",
    50: "failed",
    58: "congestion",
    102: "congestion",    # Recovery on timer expiry
}

# OriginateResponse Reason (an AST_CONTROL_* number) -> status
_REASON_TO_STATUS = {
    "1": "no_answer",     # Hung up before answer
    "3": "no_answer",     # Still ringing when the timeout ended
    "5": "busy",
    "8": "congestion",
}

# Hangup and OriginateResponse arrive together, in either order.
_SETTLE_SECONDS = 1.5


def new_uniqueid() -> str:
    """Same shape as Asterisk's own ids (epoch.number), so CDR readers keep working."""
    return "%d.%d" % (time.time(), random.randint(1000000000, 2147483647))


class TrackedCall:
    def __init__(self, request_id: str):
        self.request_id = request_id
        self.uniqueid = new_uniqueid()
        self.ringing = False
        self.answered_at: Optional[float] = None
        self.playing = False
        self.played = False
        self.cause: Optional[int] = None
        self.cause_text = ""
        self.reason: Optional[str] = None
        self.done = asyncio.Event()     # no more events are expected


class EventHandler:
    def __init__(self) -> None:
        self._by_uniqueid: Dict[str, TrackedCall] = {}
        self._by_request: Dict[str, TrackedCall] = {}

    def register(self, manager: Any) -> None:
        manager.register_event("Newstate", self._on_new_state)
        manager.register_event("Hangup", self._on_hangup)
        manager.register_event("UserEvent", self._on_user_event)
        logger.info("AMI event handlers registered")

    def track(self, request_id: str) -> TrackedCall:
        call = TrackedCall(request_id)
        self._by_uniqueid[call.uniqueid] = call
        self._by_request[request_id] = call
        return call

    def untrack(self, call: TrackedCall) -> None:
        self._by_uniqueid.pop(call.uniqueid, None)
        self._by_request.pop(call.request_id, None)

    # ---- events ----

    async def _on_new_state(self, manager: Any, message: Any) -> None:
        call = self._by_uniqueid.get(message.get("Uniqueid"))
        if call is None:
            return
        state = (message.get("ChannelStateDesc") or "").lower()
        if state == "ringing" and not call.ringing:
            call.ringing = True
            await db.add_event(call.request_id, "ringing", None)
            await db.update_call_status(call.request_id, "ringing")
        elif state == "up":
            await self._answered(call)

    async def _on_user_event(self, manager: Any, message: Any) -> None:
        call = self._by_request.get(message.get("RequestID"))
        if call is None:
            return
        name = message.get("UserEvent")
        if name == "OTPPlaybackStart":
            call.playing = True
            await self._answered(call)
            await db.add_event(call.request_id, "playing", None)
            await db.update_call_status(call.request_id, "playing")
        elif name == "OTPPlaybackComplete":
            call.played = True
            await db.add_event(call.request_id, "playback_complete", None)
            await db.set_fields(call.request_id, playback_completed=1)
            await db.update_call_status(call.request_id, "completed")

    async def _on_hangup(self, manager: Any, message: Any) -> None:
        call = self._by_uniqueid.get(message.get("Uniqueid"))
        if call is None or call.cause is not None:
            return
        try:
            call.cause = int(message.get("Cause") or 0)
        except (TypeError, ValueError):
            call.cause = 0
        call.cause_text = message.get("Cause-txt") or ""
        await db.add_event(
            call.request_id, "hangup", "cause=%d (%s)" % (call.cause, call.cause_text)
        )
        await db.set_fields(
            call.request_id, hangup_cause=("%d %s" % (call.cause, call.cause_text)).strip()
        )
        if call.answered_at is None and call.cause not in _CAUSE_TO_STATUS and call.reason is None:
            await asyncio.sleep(_SETTLE_SECONDS)
        await self._finish(call)

    async def on_originate_response(self, request_id: str, message: Any) -> None:
        """panoramisk returns this event from send_action instead of dispatching it."""
        call = self._by_request.get(request_id)
        if call is None:
            return
        call.reason = str(message.get("Reason") or "0")
        response = message.get("Response")
        await db.add_event(
            request_id, "originate_response", "response=%s reason=%s" % (response, call.reason)
        )
        await db.set_fields(request_id, asterisk_reason=call.reason)
        if response == "Success":
            await self._answered(call)
            return
        if call.cause is None:
            await asyncio.sleep(_SETTLE_SECONDS)
        await self._finish(call)

    # ---- state ----

    async def _answered(self, call: TrackedCall) -> None:
        if call.answered_at is not None:
            return
        call.answered_at = time.time()
        await db.add_event(call.request_id, "answered", None)
        await db.update_call_status(call.request_id, "answered")

    async def _finish(self, call: TrackedCall) -> None:
        if call.done.is_set():
            return
        if call.answered_at is not None:
            fields = {"duration": int(round(time.time() - call.answered_at))}
            if call.playing and not call.played:
                fields["playback_completed"] = 0
            await db.set_fields(call.request_id, **fields)
            status = "completed"
        else:
            status = (
                _CAUSE_TO_STATUS.get(call.cause or 0)
                or _REASON_TO_STATUS.get(call.reason or "")
                or ("no_answer" if call.ringing else "failed")
            )
        await db.update_call_status(call.request_id, status)
        call.done.set()


_handler = None  # type: Optional[EventHandler]


def init_event_handler() -> EventHandler:
    global _handler
    _handler = EventHandler()
    return _handler


def get_event_handler() -> EventHandler:
    if _handler is None:
        raise RuntimeError("EventHandler not initialized")
    return _handler
