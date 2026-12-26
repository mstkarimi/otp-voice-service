"""Full path against a fake AMI server: real TCP, real panoramisk, real SQLite."""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.ami import event_handler as eh
from src.ami.client import init_ami_client
from src.ami.originator import init_originator
from src.api import routes
from src.core.rate_limiter import init_rate_limiter
from src.storage import db

STATE = {"ringing": 5, "up": 6}


class FakeAsterisk:
    """Plays the events listed for the dialled number."""

    def __init__(self, scripts):
        self.scripts = scripts
        self.logins = 0
        self.writers = []

    async def start(self):
        self.server = await asyncio.start_server(self.client, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def client(self, reader, writer):
        self.writers.append(writer)
        writer.write(b"Asterisk Call Manager/4.0.3\r\n")
        while True:
            try:
                raw = await reader.readuntil(b"\r\n\r\n")
            except (asyncio.IncompleteReadError, ConnectionError):
                return
            msg = dict(l.split(": ", 1) for l in raw.decode().strip().split("\r\n"))
            aid = msg["ActionID"]
            if msg["Action"] == "Login":
                self.logins += 1
                self.send(writer, Response="Success", ActionID=aid, Message="Authentication accepted")
            elif msg["Action"] == "Originate":
                self.send(writer, Response="Success", ActionID=aid,
                          Message="Originate successfully queued")
                asyncio.ensure_future(self.play(writer, msg))

    def send(self, writer, **headers):
        writer.write(("".join("%s: %s\r\n" % (k.replace("_", "-"), v)
                              for k, v in headers.items()) + "\r\n").encode())

    async def play(self, writer, msg):
        uid, rid = msg["ChannelId"], msg["Variable"].split("OTP_REQUEST_ID=")[1]
        for step in self.scripts[msg["Channel"].rsplit("/", 1)[1]]:
            kind, _, arg = step.partition(":")
            if kind == "wait":
                await asyncio.sleep(float(arg))
            elif kind == "state":
                self.send(writer, Event="Newstate", Uniqueid=uid, Channel="SIP/t-1",
                          ChannelState=STATE[arg], ChannelStateDesc=arg.capitalize())
            elif kind == "user":
                self.send(writer, Event="UserEvent", UserEvent=arg, Uniqueid=uid, RequestID=rid)
            elif kind == "hangup":
                self.send(writer, Event="Hangup", Uniqueid=uid, Channel="SIP/t-1",
                          Cause=arg, Cause_txt="x")
            elif kind == "resp":
                self.send(writer, Event="OriginateResponse", ActionID=msg["ActionID"],
                          Response="Success" if arg == "4" else "Failure",
                          Reason=arg, Uniqueid=uid)
            await asyncio.sleep(0)


START, END = "user:OTPPlaybackStart", "user:OTPPlaybackComplete"
# number -> (events, status, answered, playback_completed)
CASES = {
    "09000000001": (["state:ringing", "state:up", "resp:4", START, END, "hangup:16"],
                    "completed", True, 1),
    "09000000002": (["state:ringing", "state:up", "resp:4", START, "hangup:16"],
                    "completed", True, 0),
    # no UserEvents at all (AMI user without the "user" class)
    "09000000003": (["resp:4", "wait:0.1", "hangup:16"], "completed", True, None),
    "09000000004": (["state:ringing", "resp:3", "hangup:0"], "no_answer", False, None),
    "09000000005": (["state:ringing", "hangup:16", "resp:3"], "no_answer", False, None),
    "09000000006": (["hangup:17", "resp:5"], "busy", False, None),
    "09000000007": (["state:ringing", "hangup:21", "resp:5"], "rejected", False, None),
    "09000000008": (["resp:8"], "congestion", False, None),
    "09000000009": (["resp:8", "hangup:1"], "unreachable", False, None),
    "09000000010": (["resp:0"], "failed", False, None),
    # the line drops the call and no closing event ever comes
    "09000000011": (["state:up", "resp:4"], "failed", True, None),
}


async def call(number):
    rid = await db.create_call_record(number, "0482", "0**2")
    await routes._admit(number)
    await routes._execute_call(rid, number, "0482", 1)
    names = [e["event"] for e in await db.get_events(rid)]
    return await db.get_call_record(rid), names


async def until(check):
    for _ in range(100):
        if check():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition not met")


@pytest.mark.asyncio
async def test_status_machine_and_reconnect(tmp_path, monkeypatch):
    monkeypatch.setattr(routes, "_MAX_CALL_SECONDS", 2)
    monkeypatch.setattr(eh, "_SETTLE_SECONDS", 0.3)
    fake = FakeAsterisk({n: c[0] for n, c in CASES.items()})
    port = await fake.start()
    await db.init_db(str(tmp_path / "t.db"))
    limiter = init_rate_limiter(3, 10, 50, 500)
    ami = init_ami_client("127.0.0.1", port, "u", "s", reconnect_delay=1)
    await ami.connect(on_manager=eh.init_event_handler().register)
    init_originator("trunk", "1")
    await until(lambda: ami.is_connected)

    async def check_all():
        results = await asyncio.gather(*(call(n) for n in CASES))
        for (number, (_, *want)), (rec, names) in zip(CASES.items(), results):
            got = [rec["status"], "answered" in names, rec["playback_completed"]]
            assert got == want, (number, got, names)
            assert names.count("answered") <= 1
        assert limiter.active_calls == 0

    await check_all()

    fake.writers[0].close()                       # AMI drops
    await until(lambda: not ami.is_connected)
    await until(lambda: ami.is_connected)
    await check_all()                             # each event still handled once
    assert fake.logins == 2                       # one session per connection

    await ami.close()
    await db.close_db()


@pytest.mark.asyncio
async def test_slot_is_returned_when_limits_reject():
    limiter = init_rate_limiter(1, 10, 1, 500)
    await routes._admit("09120000000")
    with pytest.raises(routes.HTTPException) as e:
        await routes._admit("09120000001")
    assert e.value.status_code == 503
    limiter.release_slot()
    with pytest.raises(routes.HTTPException) as e:
        await routes._admit("09120000000")
    assert e.value.status_code == 429 and limiter.active_calls == 0
