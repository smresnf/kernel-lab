"""One private Codex app-server, multiple explicitly bound remote threads."""

import asyncio
import json
import os
import shutil
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path

from . import model_stream
from .records import now
from .sandbox import terminate


class Disconnected(ConnectionError):
    """The transport disappeared, independently of the model's decision."""


class RpcError(RuntimeError):
    pass


def thread_file(source, thread):
    files = list(source.glob(f"*/*/*/rollout-*-{thread}.jsonl"))
    if len(files) != 1 or not files[0].is_file() or files[0].resolve() != files[0]:
        raise ValueError("原开发线程存档缺失")
    path = files[0]
    with path.open("rb") as stream:
        header = json.loads(stream.readline())
    if header.get("type") != "session_meta" or header["payload"]["id"] != thread:
        raise ValueError("原开发线程存档与记录不一致")
    return path


def restore_thread(source, destination, thread):
    """Resume a private copy. The previous round's rollout must remain immutable."""
    path = thread_file(source, thread)
    target = destination / path.relative_to(source)
    target.parent.mkdir(parents=True, exist_ok=True)
    with path.open("rb") as src, target.open("xb") as dst:
        shutil.copyfileobj(src, dst)


class AppServer:
    def __init__(self, process, persistent=False):
        self.persistent = persistent
        self.process = process
        self.seq = 0
        self.pending = {}
        self.threads = {}
        self.reader = asyncio.create_task(self.read())

    async def send(self, **message):
        self.process.stdin.write(json.dumps(message).encode() + b"\n")
        await self.process.stdin.drain()

    async def call(self, method, **params):
        if self.reader.done():
            raise Disconnected("Codex app-server 已退出")
        self.seq += 1
        key = self.seq
        future = self.pending[key] = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(60):
                await self.send(id=key, method=method, params=params)
                return await future
        except TimeoutError as exc:
            raise Disconnected(f"Codex {method} 请求超时") from exc
        finally:
            self.pending.pop(key, None)

    async def read(self):
        try:
            async for line in self.process.stdout:
                msg = json.loads(line)
                if "id" in msg:
                    if "method" in msg:
                        # No interactive approvals, credentials or host tools.
                        await self.send(
                            id=msg["id"], error={"code": -32601, "message": "Unsupported request"}
                        )
                        continue
                    future = self.pending.get(msg["id"])
                    if future and not future.done():
                        if "error" in msg:
                            future.set_exception(RpcError(msg["error"]["message"][:600]))
                        else:
                            future.set_result(msg["result"])
                    continue
                params = msg.get("params") or {}
                queue = self.threads.get(params.get("threadId"))
                if queue is not None and msg.get("method") in (
                    "error",
                    "item/started",
                    "item/completed",
                    "thread/tokenUsage/updated",
                    "turn/completed",
                    "thread/settings/updated",
                    "model/rerouted",
                ):
                    queue.put_nowait((msg["method"], params))
        finally:
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(Disconnected("Codex app-server 连接中断"))
            for queue in self.threads.values():
                queue.put_nowait(None)

    async def initialize(self):
        await self.call(
            "initialize",
            clientInfo={"name": "kernel_lab", "version": "0.1.0"},
            capabilities={"experimentalApi": True},
        )
        await self.send(method="initialized", params={})
        try:
            await self.call("environment/info", environmentId="local")
        except RpcError as exc:
            if "unknown environment" not in str(exc):
                raise
        else:
            raise RuntimeError("Codex 未禁用本机工作区，停止远程开发")
        account = (await self.call("account/read", refreshToken=False)).get("account")
        if not account or account.get("type") != "chatgpt":
            raise RuntimeError("需要本机 Codex 的 ChatGPT 登录")

    async def develop(
        self, name, url, token, choice, prompt, event, *, resume=None, existing=False, schema=None
    ):
        if not existing:
            await self.call(
                "environment/add",
                environmentId=name,
                execServerUrl=url,
                authBearerToken=token,
                connectTimeoutMs=10000,
            )
        info = await self.call("environment/info", environmentId=name)
        if info.get("cwd") not in ("/work", "file:///work"):
            raise RuntimeError("执行器工作区不匹配")
        selected = [{"environmentId": name, "cwd": "/work"}]
        params = {"cwd": "/work", "environments": selected, "approvalPolicy": "never"}
        selection = (
            {"model": choice.model, "config": {"model_reasoning_effort": choice.effort}}
            if choice
            else {}
        )
        if resume:
            start = await self.call(
                "thread/resume", threadId=resume, cwd="/work", approvalPolicy="never", **selection
            )
            if start["thread"]["id"] != resume:
                raise RuntimeError("Codex 没有恢复指定的开发线程")
        else:
            start = await self.call(
                "thread/start",
                **params,
                ephemeral=not self.persistent,
                **selection,
            )
        thread = start["thread"]
        actual = [(e["environmentId"], e["cwd"]) for e in thread.get("environments", [])]
        # Resuming a stored thread restores the previous environment (possibly disconnected).
        # turn/start overrides the selection with the freshly verified Pod, never the local machine.
        if (not resume and actual != [(name, "/work")]) or thread["id"] in self.threads:
            raise RuntimeError("Codex 会话未独占指定工作区")
        tid = thread["id"]
        stream = self.threads[tid] = asyncio.Queue()
        event("thread", tid)
        if resume:
            event("resumed_thread", tid)

        def observe(settings, source):
            if settings.get("model"):
                event("model", settings["model"])
                event("effort", settings.get("effort", settings.get("reasoningEffort")))
                event("reported_by", source)

        observe(start, "thread/resume" if resume else "thread/start")
        event("instruction_sources", start.get("instructionSources") or [])
        request = dict(
            **params,
            threadId=tid,
            **({"model": choice.model, "effort": choice.effort} if choice else {}),
            input=[{"type": "text", "text": prompt}],
            **({"outputSchema": schema} if schema else {}),
            sandboxPolicy={"type": "externalSandbox", "networkAccess": "restricted"},
        )
        try:
            for attempt in (1, 2):
                result = await self.call("turn/start", **request)
                turn = result["turn"]["id"]
                event("turn", turn)
                response = model_stream.Response(event, attempt)
                answer = await self.receive(tid, turn, stream, event, observe, response)
                if answer is not None:
                    return answer
                response.recovered(turn)
        finally:
            self.threads.pop(tid, None)

    async def receive(self, tid, turn, stream, event, observe, response):
        answer = ""
        try:
            while True:
                pair = await response.next(stream)
                if pair is None:
                    raise Disconnected("Codex 会话意外中断")
                method, data = pair
                if data.get("turnId", turn) != turn:
                    continue
                if method == "check":
                    current = await model_stream.inspect_turn(self.call, tid, turn)
                    if not model_stream.empty_turn(current):
                        response.activity()
                        continue
                    if not stream.empty():
                        continue
                    if current["status"] != "inProgress":
                        raise Disconnected("Codex 回合已结束但缺少完成通知，未重发")
                    if current.get("error") and not model_stream.transient(current["error"]):
                        raise RuntimeError("模型服务拒绝请求，未重发")
                    response.stopping = asyncio.get_running_loop().time()
                    response.report(interrupt_requested=now())
                    await self.call("turn/interrupt", threadId=tid, turnId=turn)
                    continue
                if method == "error":
                    response.error(data.get("error"), bool(data.get("willRetry")))
                    continue
                if method == "thread/settings/updated":
                    observe(data["threadSettings"], method)
                    continue
                if method == "model/rerouted":
                    event("rerouted_from", data["fromModel"])
                    observe({"model": data["toModel"]}, method)
                    continue
                if method == "turn/completed":
                    end = data["turn"]
                    if end["id"] != turn:
                        continue
                    finished, turn = turn, None
                    response.report(ended=now(), status=end["status"], will_retry=False)
                    if end["status"] != "completed":
                        error = end.get("error")
                        if error:
                            response.error(error, False)
                        transport = end["status"] == "failed" and model_stream.transient(error)
                        stopped = end["status"] == "interrupted" and response.stopping is not None
                        if (transport or stopped) and response.may_repeat():
                            current = await model_stream.inspect_turn(self.call, tid, finished)
                            if (
                                current["status"] == end["status"]
                                and model_stream.empty_turn(current)
                                and not any(
                                    it.get("type") != "userMessage" for it in end.get("items", [])
                                )
                                and (
                                    not current.get("error") or model_stream.transient(current["error"])
                                )
                            ):
                                return None
                        if stopped or transport:
                            raise Disconnected("模型连接未恢复，已停止自动重试")
                        raise RuntimeError("Codex 回合失败 · " + model_stream.failure(error)[0])
                    if not answer:
                        raise RuntimeError("Codex 未返回会话报告")
                    return answer
                if method == "thread/tokenUsage/updated":
                    usage = data["tokenUsage"]["total"]
                    event(
                        "usage",
                        dict(
                            input_tokens=usage["inputTokens"],
                            cached_input_tokens=usage["cachedInputTokens"],
                            output_tokens=usage["outputTokens"],
                        ),
                    )
                else:
                    item = data["item"]
                    if item["type"] != "userMessage":
                        response.activity()
                    if item["type"] == "commandExecution":
                        event(method, item)
                    if item["type"] == "agentMessage" and method == "item/completed":
                        answer = item["text"]
        finally:
            if turn and response.stopping is None and not self.reader.done():
                try:
                    async with asyncio.timeout(3):
                        await self.call("turn/interrupt", threadId=tid, turnId=turn)
                except (TimeoutError, RuntimeError, OSError):
                    pass


def server_args(directory, history=None):
    codex = shutil.which("codex")
    home = Path(os.getenv("CODEX_HOME", Path.home() / ".codex"))
    auth = home / "auth.json"
    if not codex or not auth.is_file():
        raise RuntimeError("找不到本机 Codex 或文件登录缓存")
    # Keep the user's config, MCP servers, project trees and other credentials out.
    # The normal login file stays on this host. Never stage it in a pod or run directory.
    package = Path(codex).resolve().parent
    config = directory / "environments.toml"
    config.write_text("include_local = false\n")
    args = [
        "bwrap",
        "--unshare-all",
        "--share-net",
        "--die-with-parent",
        "--new-session",
        "--cap-drop",
        "ALL",
        "--ro-bind",
        "/usr",
        "/usr",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--dir",
        "/lab/.codex",
        "--chdir",
        "/lab",
        "--ro-bind",
        str(package),
        "/opt/bin",
        "--ro-bind",
        str(config),
        "/lab/.codex/environments.toml",
        "--bind",
        str(auth),
        "/lab/.codex/auth.json",
    ]
    if history is not None:
        history.mkdir(mode=0o700, exist_ok=True)
        args.extend(["--bind", str(history.resolve()), "/lab/.codex/sessions"])
    for name in ("bin", "sbin", "lib", "lib64"):
        if Path("/", name).is_symlink():
            args.extend(["--symlink", os.readlink("/" + name), "/" + name])
    for path in [
        "/etc/" + k
        for k in (
            "ssl/certs",
            "resolv.conf",
            "hosts",
            "nsswitch.conf",
            "passwd",
            "group",
            "ld.so.cache",
            "localtime",
        )
    ]:
        if Path(path).exists():
            args.extend(["--ro-bind", path, path])
    return [
        *args,
        "/opt/bin/codex",
        "app-server",
        "--stdio",
        "--disable",
        "multi_agent",
        "--disable",
        "apps",
        "-c",
        'web_search="disabled"',
    ]


@asynccontextmanager
async def connect(history=None):
    env = {
        k: v
        for k, v in os.environ.items()
        if k.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy", "lang", "user"}
    }
    env.update(HOME="/lab", CODEX_HOME="/lab/.codex", PATH="/opt/bin:/usr/bin:/bin", SHELL="/bin/bash")
    with tempfile.TemporaryDirectory(prefix="lab-controller-") as directory:
        proc = await asyncio.create_subprocess_exec(
            *server_args(Path(directory), history),
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=16 * 1024**2,
            start_new_session=True,
        )
        diagnostics = asyncio.create_task(model_stream.diagnostics(proc.stderr))
        server = AppServer(proc, persistent=history is not None)
        try:
            await server.initialize()
            yield server
        finally:
            await terminate(proc)
            server.reader.cancel()
            diagnostics.cancel()
            await asyncio.gather(server.reader, diagnostics, return_exceptions=True)
