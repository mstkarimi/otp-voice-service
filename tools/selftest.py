"""
Checks the call status machine against the real Asterisk. Run on the server:

  cd /opt/otp-service && venv/bin/python /path/selftest.py            # no phone line used
  cd /opt/otp-service && venv/bin/python /path/selftest.py 09XXXXXXXXX  # one real call, code 0482

Uses the service's own code and config with a temporary database.
"""
import asyncio
import os
import sys
import tempfile

sys.path.insert(0, "/opt/otp-service")

from src.ami.client import init_ami_client
from src.ami.event_handler import init_event_handler
from src.ami.originator import init_originator
from src.api import routes
from src.config import Config
from src.core.rate_limiter import init_rate_limiter
from src.storage import db

# destination -> (ring timeout, expected status, answered, whole message played)
CASES = {
    "answer": (15, "completed", True, 1),
    "drop": (15, "completed", True, 0),
    "busy": (15, "busy", False, None),
    "ring": (5, "no_answer", False, None),
}


async def run(originator, mobile, channel=None, timeout=30):
    rid = await db.create_call_record(mobile, "0482", "0**2")
    limiter = init_rate_limiter(9, 9, 9, 9)
    limiter.acquire_slot()

    class Target:
        async def originate(self, **kw):
            return await originator.originate(channel=channel, timeout=timeout, **kw)

    routes.get_originator = lambda: Target()
    await routes._execute_call(rid, mobile, "0482", 1)
    record, events = await db.get_call_record(rid), await db.get_events(rid)
    return record, events, limiter.active_calls


async def main():
    cfg = Config("/etc/otp-service/config.yaml")
    a = cfg.asterisk
    path = os.path.join(tempfile.mkdtemp(prefix="otp-selftest-"), "t.db")
    await db.init_db(path)
    ami = init_ami_client(a.host, a.port, a.username, a.secret, a.reconnect_delay)
    handler = init_event_handler()
    trace = []

    def seen(manager, e):       # raw events of our own calls, shown for diagnosis
        if e.get("Uniqueid") in handler._by_uniqueid or e.get("RequestID") in handler._by_request:
            trace.append("%s/%s" % (e.get("Event"), e.get("UserEvent") or e.get("ChannelStateDesc") or e.get("Cause")))

    def register(manager):
        handler.register(manager)
        manager.register_event("*", seen)

    await ami.connect(on_manager=register)
    for _ in range(50):
        if ami.is_connected:
            break
        await asyncio.sleep(0.1)
    originator = init_originator(a.trunk, a.caller_id, cfg.sounds.use_system_digits)
    failed = 0
    if len(sys.argv) > 1:
        jobs = [("real call", (sys.argv[1], None, a.call_timeout), None)]
    else:
        jobs = [
            (n, ("09000000000", "Local/%s@otp-selftest" % n, c[0]), c[1:]) for n, c in CASES.items()
        ]
    for name, args, want in jobs:
        del trace[:]
        rec, events, slots = await run(originator, *args)
        names = [e["event"] for e in events]
        got = (rec["status"], "answered" in names, rec["playback_completed"])
        ok = want is None or (got == want and slots == 0)
        failed += not ok
        print("%-9s %s  got=%s want=%s" % (name, "PASS" if ok else "FAIL", got, want))
        print("          %s | hangup=%s reason=%s duration=%s" % (
            " > ".join(names), rec["hangup_cause"], rec["asterisk_reason"], rec["duration"]))
        print("          raw: %s" % " ".join(trace))
    await ami.close()
    await db.close_db()
    sys.stdout.flush()
    os._exit(1 if failed else 0)


asyncio.get_event_loop().run_until_complete(main())
