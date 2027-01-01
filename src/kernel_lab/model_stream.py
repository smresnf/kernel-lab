"""Observe a Codex turn without retaining model text or transport credentials."""

import asyncio
import logging

from .records import now

WARN_AFTER = 90
CHECK_AFTER = 180
STOP_GRACE = 30
CONNECTION_ERRORS = {
    "httpConnectionFailed",
    "responseStreamConnectionFailed",
    "responseStreamDisconnected",
    "responseTooManyFailedAttempts",
}


def failure(error):
    """Only copy bounded protocol fields. Messages can contain request bodies."""
    info = (error or {}).get("codexErrorInfo")
    # Codex reports a final SSE EOF as "other" after exhausting native retries.
    # Do not infer retriability from arbitrary server text or a provider refusal.
    if info in (None, "other") and (error or {}).get("message") == (
        "stream disconnected before completion: stream closed before response.completed"
    ):
        return "responseStreamDisconnected", None
    if isinstance(info, dict) and len(info) == 1:
        name, detail = next(iter(info.items()))
        if name in CONNECTION_ERRORS:
            code = (detail or {}).get("httpStatusCode")
            return name, code if isinstance(code, int) else None
    if isinstance(info, str) and info in {
        "unauthorized",
        "badRequest",
        "usageLimitExceeded",
        "serverOverloaded",
        "contextWindowExceeded",
        "internalServerError",
        "modelNotFound",
    }:
        return info, None
    return "other", None


def transient(error):
    name, status = failure(error)
    return name in CONNECTION_ERRORS and status in (None, 408, 502, 503, 504)


async def diagnostics(stderr):
    """Drain stderr independently. Never log arbitrary lines from Codex or tools."""
    log = logging.getLogger(__name__)
    while data := await stderr.read(8192):
        lower = data.lower()
        for signal in (
            b"stream disconnected",
            b"stream connection failed",
            b"error sending request",
            b"retrying response",
            b"connection reset",
            b"timed out",
        ):
            if signal in lower:
                log.warning("Codex transport: %s", signal.decode())
                break


class Response:
    """Only a confirmed, empty turn can be repeated. Never time out a running tool."""

    def __init__(self, event, attempt):
        self.event = event
        self.started = asyncio.get_running_loop().time()
        self.metrics = dict(started=now(), attempt=attempt, retries=0)
        self.report()
        self.blocked = False
        self.stopping = None

    def report(self, **values):
        self.metrics.update(values)
        self.event("model_response", self.metrics.copy())

    def activity(self):
        if "first_activity" not in self.metrics:
            self.report(first_activity=now(), will_retry=False)

    def error(self, error, retry):
        name, status = failure(error)
        if not transient(error):
            self.blocked = True
        self.report(
            error=name,
            http_status=status,
            will_retry=retry,
            retries=self.metrics["retries"] + int(retry),
            last_error=now(),
        )

    async def next(self, stream):
        if self.stopping is not None:
            deadline = self.stopping + STOP_GRACE
        elif "first_activity" in self.metrics:
            return await stream.get()
        else:
            deadline = self.started + (CHECK_AFTER if "warning" in self.metrics else WARN_AFTER)
        try:
            async with asyncio.timeout_at(deadline):
                return await stream.get()
        except TimeoutError:
            if self.stopping is not None:
                raise RuntimeError("无法确认旧回合已停止，未重新发送请求") from None
            if "warning" not in self.metrics:
                self.report(warning=now())
                return await self.next(stream)
            # The caller must read the exact turn before attempting to interrupt.
            return ("check", {})

    def recovered(self, turn):
        self.event("model_recovery", dict(self.metrics, turn=turn, recovered_at=now()))

    def may_repeat(self):
        return self.metrics["attempt"] == 1 and not self.blocked and "first_activity" not in self.metrics


async def inspect_turn(call, thread, turn):
    result = await call("thread/read", threadId=thread, includeTurns=True)
    data = result["thread"]
    turns = data.get("turns") or []
    if data.get("id") != thread or not turns or turns[-1].get("id") != turn:
        raise RuntimeError("无法核对当前 Codex 回合，未重新发送请求")
    current = turns[-1]
    if current.get("itemsView", "full") != "full" or not isinstance(current.get("items"), list):
        raise RuntimeError("Codex 回合历史不完整，未重新发送请求")
    return current


def empty_turn(turn):
    return all(it.get("type") == "userMessage" for it in turn["items"])
