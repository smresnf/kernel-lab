"""Protocol-level faults, no upstream model or task code required."""

import asyncio
import json
import sys
from types import SimpleNamespace

import pytest

from kernel_lab import agent, appserver, model_stream


class Peer:
    def __init__(self, mode):
        self.mode = mode
        self.stdin = self
        self.stdout = asyncio.StreamReader()
        self.calls = []
        self.turns = []
        self.ran = 0

    async def drain(self):
        pass

    def send(self, **message):
        self.stdout.feed_data(json.dumps(message).encode() + b"\n")

    def notify(self, method, **values):
        self.send(method=method, params=dict(threadId="thread", turnId=self.turns[-1]["id"], **values))

    def tool(self):
        self.ran += 1
        item = dict(id="cmd", type="commandExecution", command="compile")
        self.turns[-1]["items"].append(item)
        self.notify("item/started", item=item)

    def complete(self):
        item = dict(id="answer", type="agentMessage", text="ok")
        self.notify("item/completed", item=item)
        self.turns[-1]["status"] = "completed"
        self.notify("turn/completed", turn=self.turns[-1])

    def write(self, data):
        req = json.loads(data)
        name = req["method"]
        params = req["params"]
        self.calls.append(name)
        result = {}
        if name == "thread/start":
            result = dict(thread=dict(id="thread", environments=params["environments"]))
        if name == "environment/info":
            result = dict(cwd="/work")
        if name == "turn/start":
            assert params["threadId"] == "thread"
            turn = dict(
                id=str(len(self.turns) + 1), status="inProgress", items=[dict(type="userMessage")]
            )
            self.turns.append(turn)
            result = dict(turn=turn)
            if len(self.turns) > 1 and self.mode != "twice":
                self.tool()
                self.complete()
            elif self.mode == "hangup":
                self.stdout.feed_eof()
                return
            elif self.mode == "busy":
                self.tool()
                asyncio.get_running_loop().call_later(0.09, self.complete)
            elif self.mode in (
                "disconnect",
                "worked",
                "denied",
                "native",
                "limit",
                "partial",
                "eof",
                "unknown",
            ):
                if self.mode == "worked":
                    self.tool()
                info = {
                    "responseStreamDisconnected": {
                        "httpStatusCode": 429 if self.mode == "limit" else None
                    }
                }
                error = dict(
                    message="private detail",
                    codexErrorInfo="unauthorized" if self.mode == "denied" else info,
                )
                if self.mode in ("eof", "unknown"):
                    error["codexErrorInfo"] = "other"
                    if self.mode == "eof":
                        error["message"] = (
                            "stream disconnected before completion: stream closed before response.completed"
                        )
                self.notify("error", error=error, willRetry=self.mode == "native")
                if self.mode == "native":
                    self.complete()
                else:
                    turn.update(status="failed", error=error)
                    self.notify("turn/completed", turn=turn)
        if name == "thread/read":
            if self.mode == "partial":
                self.turns[-1]["itemsView"] = "summary"
            result = dict(thread=dict(id="thread", turns=self.turns))
        if name == "turn/interrupt":
            if self.mode == "race":
                self.tool()
            if self.mode != "noack":
                self.turns[-1]["status"] = "interrupted"
                self.notify("turn/completed", turn=self.turns[-1])
        self.send(id=req["id"], result=result)


@pytest.mark.parametrize(
    "mode,retry,success",
    [
        ("silent", True, True),
        ("disconnect", True, True),
        ("eof", True, True),
        ("unknown", False, False),
        ("twice", True, False),
        ("worked", False, False),
        ("denied", False, False),
        ("partial", False, False),
        ("limit", False, False),
        ("native", False, True),
        ("busy", False, True),
        ("race", False, False),
        ("noack", False, False),
        ("hangup", False, False),
    ],
)
def test_confirm_idle_before_recovery(monkeypatch, mode, retry, success):
    monkeypatch.setattr(model_stream, "WARN_AFTER", 0.009)
    monkeypatch.setattr(model_stream, "CHECK_AFTER", 0.03)
    monkeypatch.setattr(model_stream, "STOP_GRACE", 0.04)

    async def run():
        peer = Peer(mode)
        server = appserver.AppServer(peer, True)
        events = {}
        try:
            work = server.develop("dev", "wss://unused", "secret", None, "request", events.__setitem__)
            if success:
                assert await work == "ok"
            else:
                with pytest.raises((RuntimeError, appserver.Disconnected)) as caught:
                    await work
                assert "private detail" not in str(caught.value)
        finally:
            if not peer.stdout.at_eof():
                peer.stdout.feed_eof()
            await server.reader
        assert peer.calls.count("turn/start") == 1 + int(retry)
        assert peer.calls.count("thread/start") == 1 and peer.ran <= 1
        assert ("model_recovery" in events) == retry
        assert "private detail" not in str(events)
        if mode == "silent":
            assert events["model_recovery"]["warning"]
            assert peer.calls.count("turn/interrupt") == 1
        if mode == "busy":
            assert "turn/interrupt" not in peer.calls
        if mode == "native":
            assert events["model_response"]["retries"] == 1

    asyncio.run(asyncio.wait_for(run(), 2))


@pytest.mark.parametrize("failure", ["silent", "eof", "after_tool", "denied"])
def test_cli_recovers_only_before_first_call(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(model_stream, "WARN_AFTER", 0.06)
    monkeypatch.setattr(model_stream, "CHECK_AFTER", 0.25)
    program = tmp_path / "fake.py"
    program.write_text("""import json,sys,time,pathlib
print(json.dumps(dict(type="thread.started",thread_id="local")),flush=True)
if sys.argv[1]=='start':
    failure=sys.argv[3]
    print(json.dumps(dict(type="error",message="Reconnecting... 1/2")),flush=True)
    if failure=='silent':
        time.sleep(10)
    if failure=='after_tool':
        print(json.dumps(dict(type="item.started")),flush=True)
    message="stream disconnected before completion: stream closed before response.completed"
    if failure=='denied':
        message="unauthorized"
    print(json.dumps({"type":"turn.failed","error":{"message":message}}),flush=True)
    sys.exit(1)
else:
    print(json.dumps(dict(type="item.started")),flush=True)
    time.sleep(.32)
    pathlib.Path(sys.argv[2]).write_text("done")
    print(json.dumps({"type":"turn.completed","usage":{}}))
""")

    def arguments(settings, socket, cwd, final, review, resume, lead):
        return [sys.executable, str(program), resume or "start", str(final), failure]

    monkeypatch.setattr(agent, "arguments", arguments)
    events = {}
    request = agent.execute(
        SimpleNamespace(), tmp_path, "text", False, None, events.__setitem__, lead=True
    )
    if failure in ("after_tool", "denied"):
        with pytest.raises(RuntimeError):
            asyncio.run(request)
        assert events["model_response"]["attempt"] == 1 and "model_recovery" not in events
        return
    answer = asyncio.run(request)
    assert answer == "done"
    assert events["model_recovery"]["retries"] == 1
    if failure == "silent":
        assert events["model_recovery"]["warning"]
    assert events["thread"] == "local" and events["model_response"]["attempt"] == 2


def test_stderr_classification_drops_body(caplog):
    async def run():
        stream = asyncio.StreamReader()
        stream.feed_data(b"stream connection failed, private header and content\n")
        stream.feed_eof()
        await model_stream.diagnostics(stream)

    asyncio.run(run())
    assert "stream connection failed" in caplog.text and "private header" not in caplog.text
