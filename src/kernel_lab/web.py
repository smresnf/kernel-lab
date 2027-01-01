"""Loopback service with an optional authenticated HTTPS gateway."""

import argparse
import asyncio
import fcntl
import hashlib
import hmac
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import Field, TypeAdapter

from . import (
    context,
    feedback,
    local_inputs,
    models,
    repo,
    samples,
    sources,
    storage,
    volume_policy,
)
from .config import Goal, Harness, Launch, Minutes, Settings, Strict, state_dir, valid_id
from .insights import compiles
from .nodes import Monitor
from .projects import NewProject, Projects, Selection
from .records import ACTIVE, receipt, summary, write
from .runner import Controller
from .runtime import Lab

STATIC = Path(__file__).parent / "static"


class Continuation(Strict):
    request_id: UUID
    minutes: Minutes | None = None
    role_models: models.Choices | None = None
    goal: Goal | None = None


class Replay(Strict):
    request_id: UUID
    blind: bool = False
    role_models: models.Choices | None = None
    agent: str = Field(pattern=r"^(delivery|d[1-9][0-9]*(v[1-9][0-9]*)?)$")
    minutes: Minutes | None = None


def check_session_mode(harness: Harness):
    """Apply the public session modes without changing old run or replay specifications."""
    if not harness.coordinated and (harness.developers != 1 or harness.reviewers > 1):
        raise ValueError("普通会话只分配一个开发和至多一个验收 Agent。并行分工请选择主 Agent 协调。")


def session_title(record):
    return {
        "id": record["id"],
        "spec": {k: record["spec"][k] for k in ("goal", "project")},
        "state": record["state"],
        "created": record["created"],
        "base": record["base"],
        "replay": record.get("replay"),
        "continued_from": record.get("continued_from"),
        "commits": [row["candidate"]["sha"] for row in record["agents"] if row.get("candidate")],
    }


def session_actor(row):
    # Large per-file manifests stay in the original record and the on-demand context endpoint.
    result = {
        k: v
        for k, v in row.items()
        if k not in ("attachment_sha256", "probe_hashes", "local_inputs", "samples")
    }
    if row.get("samples"):
        result["sample_count"] = len(row["samples"])
    if executor := row.get("executor"):
        result["executor"] = {
            k: v for k, v in executor.items() if k not in ("input_sha256", "attachment_sha256")
        }
    for key in ("peers", "commands"):
        if key in row:
            result[key] = [session_actor(child) for child in row[key]]
    return result


def conversation(rows, tail, focus):
    """Keep the workspace picker, commit links and totals available outside the visible window."""
    start = len(rows) - tail if tail is not None else 0
    for index, row in enumerate(rows):
        if index >= start or row["id"] == focus or row["state"] in ("waiting", "running"):
            yield session_actor(row)
            continue
        item = receipt(row) | {
            "deferred": True,
            "candidate_of": row.get("candidate_of"),
            "reused_candidate": row.get("reused_candidate", False),
        }
        if peers := row.get("peers"):
            item["peers"] = [{"id": p["id"], "state": p["state"]} for p in peers]
        yield item


def create_app(settings, root, **options):
    monitor = Monitor(settings)
    harness_file = root / "harness.json"
    harnesses = TypeAdapter(dict[str, Harness])

    @asynccontextmanager
    async def lifespan(app):
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (root / ".lock").open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            app.state.projects = Projects(settings, root)
            app.state.harness = (
                harnesses.validate_json(harness_file.read_bytes()) if harness_file.is_file() else {}
            )
            # Explicitly injected in-process executors are used by embedders.
            backend = Lab if "execute" in options else Controller
            app.state.lab = backend(app.state.projects.settings, root, **options)
            app.state.storage = app.state.lab.storage
            try:
                yield
            finally:
                await app.state.lab.close()

    app = FastAPI(lifespan=lifespan, openapi_url=None)

    public = os.environ.get("KERNEL_LAB_PUBLIC_ORIGIN", "")
    operator = os.environ.get("KERNEL_LAB_AUTHENTIK_UID", "")
    gateway = os.environ.get("KERNEL_LAB_GATEWAY_KEY", "")
    if public:
        parsed = urlsplit(public)
        if (
            not parsed.hostname
            or parsed.username is not None
            or public != f"https://{parsed.netloc}"
            or not operator
            or len(gateway) < 32
        ):
            raise ValueError("公网入口需要完整的 HTTPS 来源、authentik 用户 UID 与网关密钥")

    def allowed(request: Request):
        headers = request.headers
        host = headers.get("host", "")
        site = headers.get("sec-fetch-site", "none")
        if len(headers.getlist("host")) != 1:
            return False
        if public and "https://" + host == public:
            if not hmac.compare_digest(
                headers.get("x-kernel-lab-gateway", "").encode(), gateway.encode()
            ) or headers.getlist("x-authentik-uid") != [operator]:
                return False
            expected = public
            if request.method != "GET" and headers.getlist("origin") != [public]:
                return False
        elif (
            request.url.hostname in ("127.0.0.1", "localhost") and "x-kernel-lab-gateway" not in headers
        ):
            expected = "http://" + host
        else:
            return False
        if "origin" in headers and headers.getlist("origin") != [expected]:
            return False
        if site not in ("same-origin", "none"):
            # The login redirect is a top-level navigation from the authentik portal.
            return (
                request.method == "GET"
                and request.url.path == "/"
                and headers.get("sec-fetch-mode") == "navigate"
            )
        return request.method == "GET" or headers.get("x-kernel-lab") == "1"

    @app.middleware("http")
    async def protect(request: Request, call_next):
        if not allowed(request):
            return JSONResponse({"detail": "访问身份或请求来源无效"}, status_code=403)
        if request.url.path.startswith("/api/"):
            app.state.lab.refresh()
        response = await call_next(request)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; style-src 'self' 'unsafe-inline'; base-uri 'none'; form-action 'self'",
            }
        )
        return response

    @app.exception_handler(ValueError)
    @app.exception_handler(RuntimeError)
    async def invalid(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    def find(run):
        if not valid_id(run) or run not in app.state.lab.records:
            raise HTTPException(404, "找不到本轮实验")
        return app.state.lab.records[run]

    def find_agent(run, agent):
        item = next((r for r in find(run)["agents"] if r["id"] == agent), None)
        if not item:
            raise HTTPException(404, "找不到会话")
        return item

    @app.get("/api/projects")
    def projects():
        settings = app.state.lab.settings
        items = []
        for key, p in settings.projects.items():
            try:
                rev = repo.revision(p.repo, p.reference)
                error = None
            except (ValueError, RuntimeError) as exc:
                rev = None
                error = str(exc)
            items.append(
                {
                    "id": key,
                    "role_models": app.state.lab.role_models(key),
                    "harness": app.state.harness.get(key) or Harness.defaults(settings, key),
                    "name": p.name,
                    "revision": rev,
                    "delivery": app.state.lab.deliveries[key].head(),
                    "repo": p.main.location if p.main else str(p.repo),
                    "ref": p.reference,
                    "brief": p.brief,
                    "check_suites": list(p.pod_check.suites) if p.pod_check else [],
                    "parallel_review": bool(p.pod_check and p.pod_check.parallel_review),
                    "check_resources": (
                        dict(cpu=p.pod_check.cpu, memory=p.pod_check.memory_mb) if p.pod_check else None
                    ),
                    "checks": list(p.checks)
                    + (
                        ["Pod · 受控测试", *(f"实时测试 · {k}" for k in p.pod_check.live_checks)]
                        if p.pod_check
                        else []
                    ),
                    "error": error,
                    "resources": {
                        alias: {
                            "path": p.mounts[alias].location if alias in p.mounts else str(path),
                            "exists": path.exists(),
                            "target": p.target(alias),
                        }
                        for alias, path in p.resources.items()
                    }
                    | {
                        name: {"shared": ref, "target": p.target(name)} for name, ref in p.shared.items()
                    },
                    "pod_development": p.pod_development,
                    "pod_cpu": p.pod_cpu or settings.pod_cpu,
                    "pod_memory": p.pod_memory_mb or settings.pod_memory_mb,
                    "pool": (settings.pool.name or "按需创建") if p.use_pool else None,
                }
            )
        return dict(
            projects=items,
            unavailable=app.state.projects.unavailable,
            max_agents=settings.max_agents,
            max_slots=settings.max_slots,
            pool_slots=settings.pool.capacity if settings.pool else 0,
            pod_cpu=settings.pod_cpu,
            pod_memory=settings.pod_memory_mb,
            cpu=settings.cpu,
            memory=settings.memory_mb,
            model=settings.model or models.DEFAULT_MODEL,
            models=models.catalog(),
            efforts=models.EFFORTS,
            defaults=models.defaults(settings),
        )

    @app.get("/api/projects/{project}/builds")
    def builds(project: str):
        if project not in app.state.lab.settings.projects:
            raise HTTPException(404, "未知项目")
        return compiles.panel(root, project)

    @app.get("/api/project-options")
    def project_options():
        return app.state.projects.options()

    @app.get("/api/storage")
    async def storage_options():
        return list((await storage.catalog(settings.cluster())).values())

    @app.post("/api/storage/directories")
    async def directories(values: storage.Browse):
        return await app.state.storage.browse(values)

    async def save_project(key, choice, *, create):
        manager = app.state.projects
        project = await asyncio.to_thread(manager.prepare, choice)
        await app.state.storage.validate(project)
        if project.inputs and project.inputs.manage_layouts and project.inputs.image_inputs:
            manager.validate(
                app.state.lab, app.state.harness.get(key), key, choice, project, create=create
            )
            executor = manager.settings.executor
            manifest = await asyncio.to_thread(
                volume_policy.layouts, project, project.reference, executor.namespace
            )
            await local_inputs.kubectl(
                executor,
                "apply",
                "--server-side",
                "--field-manager=kernel-lab",
                "-f",
                "-",
                body=manifest,
            )
        return manager.save(
            app.state.lab, app.state.harness.get(key), key, choice, project, create=create
        )

    @app.post("/api/projects", status_code=201)
    async def create_project(values: NewProject):
        return await save_project(values.id, Selection(**values.model_dump(exclude={"id"})), create=True)

    @app.post("/api/projects/{project}")
    async def edit_project(project: str, values: Selection):
        return await save_project(project, values, create=False)

    @app.post("/api/projects/{project}/role-models")
    async def role_models(project: str, values: models.Choices):
        return app.state.lab.set_role_models(project, values)

    @app.post("/api/projects/{project}/harness")
    async def save_harness(project: str, values: Harness):
        check_session_mode(values)
        values.check_limits(app.state.lab.settings, project)
        updated = app.state.harness | {project: values}
        write(harness_file, harnesses.dump_python(updated, mode="json"))
        app.state.harness = updated
        return values

    @app.get("/api/nodes")
    async def nodes():
        return await monitor.get()

    @app.get("/api/runs")
    async def runs(compact: bool = False):
        return [
            session_title(item) if compact else summary(item)
            for item in sorted(app.state.lab.records.values(), key=lambda x: x["created"], reverse=True)
        ]

    @app.post("/api/runs")
    async def start(spec: Launch):
        project = app.state.lab.settings.projects.get(spec.project)
        fresh = spec.request_id.hex not in app.state.lab.records
        if fresh:
            check_session_mode(spec)
        if fresh and project and project.main:
            await asyncio.to_thread(sources.update, project.repo, project.main.location)
            if project is not app.state.lab.settings.projects.get(spec.project):
                raise ValueError("项目刚刚更新，请刷新后重新启动")
        return app.state.lab.start(spec)

    @app.get("/api/runs/{run}")
    async def detail(
        run: str, compact: bool = False, tail: int | None = Query(None, ge=1), focus: str | None = None
    ):
        record = find(run)
        lab = app.state.lab
        detail = record | {"can_continue": lab.continuation_error(record) is None}
        if record.get("spent"):
            detail["round_spent"] = feedback.round_spent(record, lab.records)
        if compact:
            detail["agents"] = list(conversation(record["agents"], tail, focus))
        if record["state"] in ACTIVE:
            detail["remaining_seconds"] = lab.remaining(record)
        return detail

    @app.post("/api/runs/{run}/drain")
    async def drain(run: str):
        find(run)
        app.state.lab.drain(run)
        return find(run)

    @app.post("/api/runs/{run}/continue")
    async def continue_rejected(run: str, payload: Continuation):
        find(run)
        return app.state.lab.continue_rejected(
            run, payload.request_id, payload.goal, payload.role_models, minutes=payload.minutes
        )

    @app.post("/api/runs/{run}/review")
    async def review(run: str, payload: Replay):
        data = find(run)
        spec = Launch(
            **(
                Launch.legacy_minutes(data["spec"])
                | dict(
                    request_id=payload.request_id,
                    minutes=payload.minutes,
                    role_models=payload.role_models,
                    reviewers=data["spec"]["reviewers"] if payload.agent == "delivery" else 1,
                    revision=data["base"],
                )
            )
        )
        source = {"run": run, "agent": payload.agent}
        if payload.blind:
            source["blind"] = True
        return app.state.lab.start(spec, source)

    @app.get("/api/runs/{run}/{agent}/context")
    def agent_context(run: str, agent: str, peer: str | None = None):
        row = find_agent(run, agent)
        actor = row if peer is None else next((p for p in row.get("peers", []) if p["id"] == peer), None)
        if not actor or row["role"] == "integration" or (row.get("peers") and actor is row):
            raise HTTPException(404, "请选择实际的 Agent 会话")
        return context.describe(root.resolve(), find(run), row, actor)

    @app.get("/api/runs/{run}/{agent}/samples")
    def sample_list(run: str, agent: str):
        manifest = find_agent(run, agent).get("samples")
        if not manifest:
            raise HTTPException(404, "本次没有样本清单")
        return Response(
            samples.encode(manifest),
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="samples.json"'},
        )

    @app.get("/api/runs/{run}/{agent}/replays/{index}")
    def replay_log(run: str, agent: str, index: int):
        row = find_agent(run, agent)
        entry = next((e for e in row.get("probe_replays", []) if e["index"] == index), {})
        path = root / run / agent / f"probe-p{index}.log"
        if not entry.get("log_sha256") or not context.regular(path.absolute()):
            raise HTTPException(404, "没有该回放日志")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != entry["log_sha256"]:
            raise HTTPException(409, "回放日志与回执不符")
        return Response(
            data,
            media_type="text/plain",
            headers={"Content-Disposition": f'attachment; filename="probe-p{index}.log"'},
        )

    @app.get("/api/runs/{run}/{agent}/probes/{name}")
    def probe(run: str, agent: str, name: str, peer: str | None = None):
        row = find_agent(run, agent)
        folder = root / run / agent
        actor = row
        if peer is not None:
            actor = next((p for p in row.get("peers", []) if p["id"] == peer), {})
            if actor:
                folder /= f"p{actor['index']}"
        digest = actor.get("archive", {}).get("files", {}).get(name)
        if row["role"] != "review" or not digest or not feedback.PROBE.fullmatch(name):
            raise HTTPException(404, "未归档该复现文件")
        if folder.resolve() != folder.absolute():
            raise HTTPException(409, "归档路径已变更")
        data = feedback.probes(folder / "out").get(name)
        if not data or hashlib.sha256(data).hexdigest() != digest:
            raise HTTPException(409, "归档文件缺失或摘要不符")
        return Response(
            data,
            media_type="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{name}"'},
        )

    @app.get("/api/runs/{run}/{agent}/commands/{index}")
    async def output(run: str, agent: str, index: int):
        row = find_agent(run, agent)
        path = root / run / agent / f"cmd-{index}.json"
        info = next((c for c in row["commands"] if c["id"] == index), None)
        if not info:
            raise HTTPException(404, "找不到命令")
        if info.get("kind") == "verify" and not path.is_file():
            path = path.parent / f"cmd-{index}-tests" / "partial.json"
        return (json.loads(path.read_text()) if path.is_file() else {}) | {
            "meta": info,
            "state": info["state"],
        }

    @app.get("/api/runs/{run}/{agent}/patch")
    async def patch(run: str, agent: str):
        row = find_agent(run, agent)
        if not row.get("candidate"):
            raise HTTPException(404, "没有交付修改")
        return FileResponse(
            root / run / agent / "change.patch",
            media_type="application/octet-stream",
            filename=row["candidate"]["sha"][:12] + ".patch",
        )

    @app.get("/")
    async def index():
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC))
    return app


def main():
    parser = argparse.ArgumentParser(description="Kernel Lab · 本地并行研发控制面")
    parser.add_argument("--config", type=Path, default=Path.home() / ".config/kernel-lab/config.toml")
    parser.add_argument("--data", type=Path, default=state_dir())
    parser.add_argument("--port", type=int, default=7820)
    opts = parser.parse_args()
    os.umask(0o077)
    settings = Settings.load(opts.config.expanduser())
    uvicorn.run(
        create_app(settings, opts.data.resolve() / "runs"),
        host="127.0.0.1",
        port=opts.port,
        proxy_headers=False,
        access_log=False,
    )


if __name__ == "__main__":
    main()
