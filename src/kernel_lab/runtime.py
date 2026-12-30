"""Run independent sessions, bound resource usage, and retain native receipts."""

import asyncio
import hashlib
import json
import math
import secrets
import shutil
import time
from contextlib import AsyncExitStack
from pathlib import Path

from pydantic import TypeAdapter

from . import (
    agent,
    appserver,
    check_cache,
    context,
    delivery,
    failure_control,
    feedback,
    local_inputs,
    models,
    pods,
    repo,
    review_flow,
    reviews,
    samples,
    sandbox,
    sources,
    storage,
    verification,
    workspaces,
)
from .config import Launch, PodCheck, Project, Settings
from .coordinator import Coordinator, account_lead_usage
from .inputs import Projection, shared_volumes

ACTIVE = {"starting", "developing", "reviewing", "draining"}
PENDING = {"waiting", "running"}
DONE = {"completed", "drained", "failed", "interrupted"}


def incomplete_check(result):
    return bool(
        result.get("error") or result.get("timeout") or result.get("exit") in (125, 126, 127, None)
    )


def now():
    return round(time.time(), 3)


def write(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False))
    temp.replace(path)


def finish_record(record, state):
    if record.get("integration") and state != "completed":
        record["post_delivery_error"] = record.pop("error", f"发布后会话结束（{state}）")
        state = "completed"
    record.update(state=state, ended=record.get("ended") or now())
    for row in record["agents"]:
        for item in [row, *row.get("peers", []), *row.get("auxiliary", []), *row["commands"]]:
            if item["state"] in PENDING:
                item.update(
                    state="skipped" if item["state"] == "waiting" else "interrupted", ended=now()
                )


def receipt(row):
    executor = row.get("executor")
    busy = sum(c["state"] == "running" for c in row["commands"])
    if executor or row.get("peers") or row.get("auxiliary"):
        busy = int(bool(executor) and row["state"] == "running" and not executor.get("released"))
        busy += sum(
            bool(p.get("executor")) and not p["executor"].get("released")
            for p in [*row.get("peers", []), *row.get("auxiliary", [])]
            if p["state"] == "running"
        )
    return {
        "busy": busy,
        "pending_pods": sum(
            p["state"] == "waiting" for p in [*row.get("peers", []), *row.get("auxiliary", [])]
        ),
        "id": row["id"],
        "sha": row.get("sha"),
        "name": row["name"],
        "state": row["state"],
        "role": row["role"],
        "usage": row.get("usage"),
        "candidate": row.get("candidate"),
        "verdict": row.get("verdict"),
        "started": row.get("started"),
        "ended": row.get("ended"),
    }


def summary(record):
    return {k: v for k, v in record.items() if k != "agents"} | {
        "agents": [receipt(r) for r in record["agents"]]
    }


def payload_files(root, names):
    if len(names) > 64:
        raise ValueError("源文件超过 64 个")
    out = {}
    remaining = 8 * 1024**2
    for name in names:
        path = root / name
        if (
            not name
            or name.startswith("/")
            or ".git" in Path(name).parts
            or ".." in Path(name).parts
            or str(Path(name)) != name
            or path.resolve() != path
            or not path.is_file()
        ):
            raise ValueError("只能选择工作区普通文件")
        if path.stat().st_size > remaining:
            raise ValueError("源文件超过 8 MiB")
        data = path.read_bytes()
        out[name] = data
        remaining -= len(data)
    return out


class Lab:
    def __init__(self, settings: Settings, root: Path, execute=agent.execute):
        self.settings = settings
        self.storage = storage.Browser(settings.executor)
        self.root = root.resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.execute = execute
        self.model_file = self.root / "role-models.json"
        self.preferences = (
            TypeAdapter(dict[str, models.Choices]).validate_json(self.model_file.read_bytes())
            if self.model_file.is_file()
            else {}
        )
        self.agents = asyncio.Semaphore(settings.max_agents)
        self.slots = asyncio.Semaphore(settings.max_slots)
        self.pool = asyncio.Semaphore(settings.pool.capacity if settings.pool else 1)
        self.records = {}
        self.active = {}
        for path in self.root.glob("*/record.json"):
            item = json.loads(path.read_text())
            account_lead_usage(item["agents"])
            self.records[item["id"]] = item

        self.deliveries = {
            key: delivery.Delivery(self.root, key, project) for key, project in settings.projects.items()
        }
        for store in self.deliveries.values():
            store.restore(self.records.values())
        for item in self.records.values():
            store = self.deliveries.get(item["spec"]["project"]) if item.get("publication") else None
            recovered = store and store.published(item)
            if recovered:
                item["integration"] = recovered
            if recovered or item["state"] in ACTIVE:
                item.setdefault("error", "服务中断，未自动重跑")
                finish_record(item, "interrupted")
                write(self.root / item["id"] / "record.json", item)

    def role_models(self, project):
        return models.defaults(self.settings) | self.preferences.get(project, {})

    def set_role_models(self, project, values):
        if project not in self.settings.projects:
            raise ValueError("没有配置该项目")
        models.validate(values)
        updated = self.preferences | {project: self.preferences.get(project, {}) | values}
        write(self.model_file, TypeAdapter(dict[str, models.Choices]).dump_python(updated, mode="json"))
        self.preferences = updated
        return self.role_models(project)

    def continuation_error(self, record):
        if record["state"] not in DONE or record.get("replay") or not record["spec"]["reviewers"]:
            return "只能接续已经结束的开发实验"
        if any(r.get("continued_from") == record["id"] for r in self.records.values()):
            return "这一轮已接续，不能重复派发"
        if record["spec"].get("coordinated"):
            if not feedback.unfinished(feedback.rounds(record, self.records)):
                return "没有可接续的未完成任务"
        elif not feedback.rejected_tasks(feedback.rounds(record, self.records)):
            return "没有可继续开发的退回候选"
        return None

    def continue_rejected(self, run, request_id, goal=None, role_models=None, *, minutes=None):
        old = self.records[run]
        if goal is not None and not old["spec"].get("coordinated"):
            raise ValueError("只有主 Agent 接续时可调整本轮总目标")
        # An identical request must resolve to the same input even after the tip advances.
        existing = self.records.get(request_id.hex)
        revision = (
            existing["spec"]["revision"]
            if existing
            else self.deliveries[old["spec"]["project"]].head() or old["base"]
        )
        params = dict(request_id=request_id, revision=revision, goal=goal or old["spec"]["goal"])
        # Only the work is inherited. The continuation request owns its clock.
        params["minutes"] = minutes
        if role_models is not None:
            params["role_models"] = role_models
        spec = Launch(**(Launch.legacy_minutes(old["spec"]) | params))
        return self.start(spec, continued=run)

    def prepared_baseline(self, original, base):
        key = original.get("baseline_run", original["id"])
        owner = self.records.get(key)
        if owner is None or owner["base"] != base:
            return None
        # Older versions wrote mounts.json atomically at the end of preparation.
        ready = owner.get("baseline_ready")
        if ready is None:
            ready = (self.root / key / "mounts.json").is_file()
        return key if ready else None

    def start(self, spec: Launch, replay=None, *, continued=None):
        project = self.settings.projects.get(spec.project)
        if project and project.pod_development and "slots" not in spec.model_fields_set:
            spec = spec.model_copy(update={"slots": self.settings.max_slots})
        spec.validate_limits(self.settings)
        key = spec.request_id.hex
        params = spec.model_dump(mode="json", exclude_none=True)
        if not spec.coordinated:
            params.pop("coordinated")
        if key in self.records:
            old = self.records[key]
            if (
                Launch.legacy_minutes(old["spec"]) != params
                or old.get("replay") != replay
                or old.get("continued_from") != continued
            ):
                raise ValueError("同一个请求 ID 不能更改参数")
            return old
        steps = ()
        if project.pod_development and (project.pod_check or project.checks):
            steps = verification.check_steps(project, spec.check_suite)
            command = verification.script(steps)
            if project.pod_check:
                check = project.pod_check.model_copy(update={"command": command})
            else:
                env = self.settings.development_settings(project)
                check = PodCheck(
                    image=env.executor.image,
                    cpu=env.pod_cpu,
                    memory_mb=env.pod_memory_mb,
                    seconds=min(self.settings.max_command_seconds, 1800),
                    command=command,
                )
            project = project.model_copy(update={"pod_check": check})
        store = self.deliveries[spec.project]
        tip = store.head()
        if replay or continued:
            prior = continued or replay["run"]
            original = self.records[prior]
            if original["state"] not in DONE or original["spec"]["project"] != spec.project:
                raise ValueError("只能复测已结束的同项目实验")
            source = self.root / prior
            old_project = json.loads((source / "project.json").read_text())
            if Path(old_project["repo"]) != project.repo:
                raise ValueError("项目仓库已变化，不能复测该候选")
            if continued:
                old_spec = original["spec"]
                if spec.project != old_spec["project"] or spec.coordinated != old_spec.get(
                    "coordinated", False
                ):
                    raise ValueError("接续不能更换项目或协调模式")
                if original["settings"].get("pod_development", False) != project.pod_development:
                    raise ValueError("接续不能更换开发会话的执行环境")
                if error := self.continuation_error(original):
                    raise ValueError(error)
                candidates = []
            else:
                available = {
                    a["id"]: a
                    for a in original["agents"]
                    if a["role"] in ("dev", "integration") and a.get("candidate")
                }
                ids = [replay["agent"]]
                if replay["agent"] == "delivery":
                    final = available.get(original.get("integration"))
                    if not final or final["role"] != "integration" or not final["sources"]:
                        raise ValueError("未找到通过验收的整合提交")
                    ids = [*final["sources"], final["id"]]
                if not all(key in available for key in ids):
                    raise ValueError("未找到候选版本")
                candidates = [available[k] for k in ids]
            base = original["base"] if replay else tip or original["base"]
        else:
            if tip and spec.revision in ("HEAD", tip):
                base = tip
            else:
                if tip and spec.coordinated:
                    raise ValueError("项目已有更新交付，请使用最新版本或复测原实验")
                base = repo.revision(
                    project.repo, project.reference if spec.revision == "HEAD" else spec.revision
                )
            source = self.root / key
            candidates = []
        choices = self.role_models(spec.project)
        if replay or continued:
            choices.update(
                TypeAdapter(models.Choices).validate_python(original["settings"].get("role_models", {}))
            )
        choices.update(spec.role_models or {})
        models.validate(choices)
        run_dir = self.root / key
        run_dir.mkdir(mode=0o700)
        record = dict(
            id=key,
            project=project.name,
            base=base,
            state="starting",
            created=now(),
            spec=params,
            agents=[],
            replay=replay,
            continued_from=continued,
            baseline_run=(self.prepared_baseline(original, base) if continued or replay else None)
            or key,
            baseline_ready=False,
            delivery_base=original.get("delivery_base") if replay else tip if tip == base else None,
            drain=False,
            settings=dict(
                role_models={k: v.model_dump() for k, v in choices.items()},
                checks=list(project.checks),
                pod_check=bool(project.pod_check),
                pod_review=bool(spec.reviewers and project.pod_development),
                parallel_review=bool(project.pod_check and project.pod_check.parallel_review),
                resources=project.resource_names,
                pool=project.use_pool,
                pod_development=project.pod_development,
                persistent_threads=True,
            ),
        )
        write(run_dir / "project.json", project.model_dump(mode="json"))
        run = Run(self, spec, project, record, run_dir, source, candidates, steps=steps)
        self.records[key] = record
        self.active[key] = run
        run.save()
        run.task = asyncio.create_task(run.run())
        return record

    def drain(self, key):
        run = self.active.get(key)
        if run:
            run.data.update(drain=True, state="draining")
            run.save()

    async def close(self):
        for key in list(self.active):
            self.drain(key)
        await asyncio.gather(*(r.task for r in self.active.values()))
        await self.storage.close()


class Run:
    def __init__(self, lab, spec, project: Project, data, directory, source, candidates, *, steps=()):
        self.lab = lab
        self.spec = spec
        self.project = project
        self.data = data
        self.directory = directory
        self.workspaces = workspaces.Round(lab.settings.executor, directory)
        self.source = source if data["replay"] else directory
        self.base = lab.root / data["baseline_run"] / "base"
        self.prior = lab.records.get(data["continued_from"])
        self.delivery = lab.deliveries[spec.project]
        self.timeout = asyncio.timeout(spec.minutes * 60 if spec.minutes is not None else None)
        self.activity = {
            role: feedback.Activity(feedback.previous_seconds(self.prior, role) if self.prior else 0)
            for role in ("dev", "review")
        }
        if self.prior:
            self.data["spent"] = {role: tracker.used for role, tracker in self.activity.items()}
        self.reviewers = asyncio.Semaphore(spec.reviewers)
        self.history = {}
        self.parents = {}
        self.verification = asyncio.Lock()
        self.baselines = {}
        self.candidates = candidates
        self.check_steps = steps
        self.slots = asyncio.Semaphore(spec.slots)
        self.per_agent = {}
        self.mounts = {}
        self.projection = None
        self.volumes = []
        self.task = None
        self.server = None
        self.coordinator = Coordinator(self) if spec.coordinated and not data["replay"] else None

    @property
    def remaining_seconds(self):
        deadline = self.timeout.when()
        if deadline is None:
            return None
        return max(0, math.ceil(deadline - asyncio.get_running_loop().time()))

    @property
    def draining(self):
        return self.data["drain"]

    def save(self):
        write(self.directory / "record.json", self.data)

    def choice(self, row):
        return models.Choice.model_validate(self.data["settings"]["role_models"][models.role(row)])

    def local_settings(self, row):
        choice = self.choice(row)
        return self.lab.settings.model_copy(
            update={"model": choice.model, "reasoning_effort": choice.effort}
        )

    def new(self, role, index, of=None, attempt=1):
        key = {"lead": "l", "dev": "d", "integration": "d", "review": "r"}[role] + str(index)
        if attempt > 1:
            key += f"v{attempt}"
        item = dict(
            id=key,
            name={"lead": "主 Agent ", "dev": "开发 ", "integration": "整合 ", "review": "验收 "}[role]
            + f"{index:02}"
            + (f" · {attempt}" if attempt > 1 else ""),
            lane=f"d{index}",
            attempt=attempt,
            state="waiting",
            role=role,
            base=self.data["base"],
            commands=[],
            candidate_of=of,
        )
        if role == "review":
            count = sum(a.get("candidate_of") == of for a in self.data["agents"])
            if count:
                key += f"x{count + 1}"
                item.update(id=key, name=f"{item['name']} · 复验 {count}")
            source = next(c for c in self.candidates if c["id"] == of)
            if source.get("samples"):
                item["samples"] = source["samples"]
            if source.get("goal"):
                item["goal"] = source["goal"]
                # The assigned goal names these approved patches for both participants.
                if source.get("sources"):
                    item["sources"] = source["sources"]
                    if source.get("sources_run"):
                        item["sources_run"] = source["sources_run"]
            if source["role"] == "integration":
                item.update(integrated=True, name=f"整体验收 {index:02}")
                # A replay can select only the merged commit. Resolve its original scope.
                original = (
                    self.lab.records[self.data["replay"]["run"]] if self.data["replay"] else self.data
                )
                by_id = {a["id"]: a for a in original["agents"]}
                item["source_lanes"] = [by_id[k].get("lane", k) for k in source["sources"]]
                item["delivery_scope"] = [
                    {
                        "id": key,
                        "goal": by_id[key].get("goal", self.spec.goal).split("\n已验收改动可在 ")[0],
                    }
                    for key in source["sources"]
                ]
        if role != "integration":
            item["requested"] = self.choice(item).model_dump()
        self.per_agent[key] = asyncio.Semaphore(self.spec.per_agent)
        self.data["agents"].append(item)
        (self.directory / key).mkdir()
        return item

    async def run(self):
        try:
            async with self.timeout:
                await self.work()
            failed = any(a["state"] in {"failed", "timeout", "interrupted"} for a in self.data["agents"])
            if self.coordinator and not self.draining:
                failed = not self.data.get("integration")
                if failed:
                    self.data["error"] = "本轮未交付通过整体验收的提交，请查看主 Agent 和验收记录"
            finish_record(self.data, "failed" if failed else "drained" if self.draining else "completed")
        except Exception as exc:
            if self.timeout.expired():
                self.data.update(error="整轮总时限已到", budget_exhausted=True)
            else:
                self.data["error"] = self.error(exc)
            finish_record(self.data, "failed")
        except asyncio.CancelledError:
            finish_record(self.data, "interrupted")
            raise
        finally:
            await self.workspaces.close()
            self.save()
            self.lab.active.pop(self.data["id"], None)
            if self.projection:
                await asyncio.to_thread(self.projection.close)

    async def accept_delivery(self, task):
        """Publish the exact checked object. A concurrent round cannot replace a newer tip."""
        sha = await asyncio.to_thread(self.delivery.stage, self.data, task)
        if self.draining:
            return
        expected = self.data["delivery_base"]
        self.data["publication"] = dict(task=task, sha=sha, expected=expected)
        self.save()
        self.delivery.advance(sha, expected, run=self.data["id"])
        self.data["integration"] = task
        self.save()

    async def work(self):
        if self.project.shared:
            await self.lab.storage.validate(self.project)
        if self.project.mounts:
            self.project = await asyncio.to_thread(sources.pin, self.project, self.directory)
            self.data["settings"]["reference_revisions"] = self.project.revisions
            write(self.directory / "project.json", self.project.model_dump(mode="json"))
            self.save()
        if self.data["baseline_run"] != self.data["id"]:
            self.mounts = json.loads((self.base.parent / "mounts.json").read_text())
            if repo.revision(self.base) != self.data["base"]:
                raise ValueError("保存的验收基线版本异常")
            await asyncio.to_thread(repo.verify_inputs, self.base, self.mounts)
        else:
            self.mounts = await asyncio.to_thread(
                repo.prepare,
                self.project.repo,
                self.base,
                self.data["base"],
                source=self.delivery.path if self.data["delivery_base"] else None,
            )
            if repo.revision(self.base) != self.data["base"]:
                raise ValueError("准备的验收基线版本异常")
            write(self.directory / "mounts.json", self.mounts)
        self.data["baseline_ready"] = True
        self.save()
        if self.project.inputs:
            # Cancelling to_thread cannot stop it. Keep ownership of the staging
            # directory so run() can remove it even if the deadline hits here.
            staging = asyncio.create_task(
                asyncio.to_thread(Projection, self.project, self.directory, self.base, self.mounts)
            )
            try:
                self.projection = await asyncio.shield(staging)
            except asyncio.CancelledError:
                self.projection = await staging
                raise
            if self.data["delivery_base"]:
                self.projection.git_history = self.delivery.path
            self.project = self.projection.project
            self.data["settings"]["ref_sha256"] = self.projection.ref_hashes
        if self.project.pod_check and self.project.pod_check.verifier:
            verifier = self.directory / "verify.py"
            script = self.project.pod_check.verifier.read_bytes()
            verifier.write_bytes(script)
            verifier.chmod(0o400)
            self.data["settings"]["verifier_sha256"] = hashlib.sha256(script).hexdigest()
            check = self.project.pod_check.model_copy(update={"verifier": verifier})
            self.project = self.project.model_copy(update={"pod_check": check})
        async with AsyncExitStack() as stack:
            if self.project.pod_development:
                if self.mounts and not self.projection:
                    raise RuntimeError("子模块及 LFS 需要只读 PVC")
                self.server = await stack.enter_async_context(
                    appserver.connect(self.directory / "threads")
                )
                self.data["app_server"] = dict(pid=self.server.process.pid, auth="chatgpt", local=False)
            if self.data["replay"]:
                async with asyncio.TaskGroup() as group:
                    for dev in self.candidates:
                        lane = dev.get("lane", dev["id"])
                        self.history[lane] = (
                            [] if self.data["replay"].get("blind") else self.read_history(dev)
                        )
                        row = self.new("review", int(lane[1:]), dev["id"], dev.get("attempt", 1))
                        group.create_task(self.run_one(row))
            elif not self.draining:
                if self.project.pod_development:
                    pack = self.directory / "base.pack"
                    if not self.projection or not self.projection.git_cache:
                        stack.callback(pack.unlink, missing_ok=True)
                        await asyncio.to_thread(repo.export_pack, self.base, self.data["base"], pack)
                    if self.projection:
                        self.volumes = self.projection.development(pack)
                    else:
                        self.volumes = shared_volumes(self.project)
                if self.coordinator:
                    await self.coordinator.run()
                else:
                    await self.independent()

    async def independent(self):
        if self.prior:
            lanes = feedback.rejected_tasks(feedback.rounds(self.prior, self.lab.records))
            jobs = (
                self.solve(lane, dev, review, previous=old) for lane, (old, dev, review) in lanes.items()
            )
        else:
            jobs = (self.solve(f"d{i + 1}", None, None) for i in range(self.spec.developers))
        # A damaged checkout or missing thread in one task must not abort its peers.
        results = await asyncio.gather(*jobs, return_exceptions=True)
        errors = [e for e in results if isinstance(e, BaseException)]
        if errors:
            raise BaseExceptionGroup("任务异常", errors)

    def error(self, exc):
        if isinstance(exc, BaseExceptionGroup):
            return " / ".join(self.error(x) for x in exc.exceptions)[:1200]
        result = str(exc) or type(exc).__name__
        for service in (self.lab.settings.pool,):
            if not service:
                continue
            try:
                secret = service.key_file.read_text().strip()
                if secret:
                    result = result.replace(secret, "[redacted]")
            except OSError:
                continue
        return result[:1200]

    def read_history(self, dev):
        history = []
        for ref in dev.get("feedback", []):
            record = self.lab.records[ref["run"]]
            review = next((a for a in record["agents"] if a["id"] == ref["review"]), None)
            if not feedback.has_rejection(review) or review["sha"] != ref["sha"]:
                raise ValueError("退回记录已改变")
            evidence = feedback.evidence(self.lab.root / record["id"], review)
            if evidence[0]["files"] != ref["files"]:
                raise ValueError("反例文件已改变")
            history.append(evidence)
        return history

    def prepare_development(self, row, dev, review, previous, *, redesign=None):
        """Restore a private development checkout and its evidence from the same attempt."""
        parent = self.base
        if redesign:
            previous, dev, review = redesign
            row["redesigned_from"] = dict(run=previous["id"], task=dev["id"])
        elif dev and dev.get("redesigned_from"):
            row["redesigned_from"] = dev["redesigned_from"]
        if dev and dev.get("covers"):
            row["covers"] = dev["covers"]
        refs = list(dev.get("feedback", [])) if dev else []
        history = self.history[row["lane"]]
        if dev and not history:
            history.extend(self.read_history(dev))

        def append_rejection(directory, rejection):
            if any(x["run"] == directory.name and x["review"] == rejection["id"] for x in refs):
                return
            evidence = feedback.evidence(directory, rejection)
            history.append(evidence)
            item, _ = evidence
            refs.append(
                dict(run=directory.name, review=rejection["id"], sha=item["sha"], files=item["files"])
            )

        # Pick up the original probes along with the selected patches, including
        # older handoffs that only stored the report in the goal.
        source = dev or row
        inherited = [source.get("samples", [])]
        if source.get("sources") and not dev:
            inherited.extend(
                a.get("samples", []) for a in self.candidates if a["id"] in source["sources"]
            )
        if manifest := samples.combine(*inherited):
            row["samples"] = manifest
        if source.get("sources") and not any(item.get("integrated") for item, _ in history):
            record = (
                self.lab.records[source["sources_run"]]
                if source.get("sources_run")
                else previous or self.data
            )
            before = source.get("started", float("inf"))
            for combined in feedback.joint_rejections(record, source["sources"], before=before):
                append_rejection(self.lab.root / record["id"], combined)
        if dev:
            origin = self.lab.root / previous["id"] if previous else self.directory
            if dev.get("candidate"):
                original = origin / dev["id"] / "work"
                sha = dev["candidate"]["sha"]
                if repo.revision(original) != sha or (review and review.get("sha", sha) != sha):
                    raise ValueError("退回版本与 Git 提交不一致")
            # A passed single task keeps its own Git parent and thread. The joint
            # rejection belongs to the merged SHA, never to its individual parent.
            if review and review.get("verdict") == "pass":
                joined = feedback.rejected_integrations(previous or self.data)
                for merged, rejection in joined.get(dev["id"], []):
                    if merged["candidate"]["sha"] != rejection.get("sha"):
                        raise ValueError("整合反例与提交不匹配")
                    append_rejection(origin, rejection)
            if feedback.has_rejection(review):
                if review.get("sha") != dev["candidate"]["sha"]:
                    raise ValueError("退回记录与候选提交不匹配")
                append_rejection(origin, review)
        # A redesign inherits only evidence. The checkout, workspace and thread are fresh.
        if dev and not redesign:
            if previous:
                row["continued_task"] = dict(run=origin.name, task=dev["id"])
            if dev.get("sources"):
                row["sources_run"] = dev.get("sources_run", origin.name)
            if dev.get("candidate"):
                parent = original
            elif not previous and not feedback.fresh_start(dev):
                parent = self.parents[dev["id"]]
            if feedback.fresh_start(dev):
                row["restarted_from"] = dev["id"]
            elif previous and not previous["settings"].get("persistent_threads"):
                if self.coordinator:
                    raise ValueError("原开发线程没有持久化，不能恢复")
                row.update(recovered_from=dev["thread"], previous_report=dev["answer"])
            else:
                if not dev.get("thread"):
                    raise ValueError("缺少原开发线程")
                archive, prior_usage = feedback.thread_cursor(
                    feedback.rounds(self.data, self.lab.records), dev
                )
                if archive != self.data["id"] and self.project.pod_development:
                    appserver.restore_thread(
                        self.lab.root / archive / "threads", self.directory / "threads", dev["thread"]
                    )
                row.update(resume=dev["thread"], prior_usage=prior_usage)
        self.parents[row["id"]] = parent
        row.update(base=repo.revision(parent), feedback=refs)

    def carry(self, row, previous, dev, target):
        original = self.lab.root / previous["id"] / dev["id"]
        sha = dev["candidate"]["sha"]
        target.mkdir(exist_ok=True)
        candidate, conflicts = self.delivery.transplant(
            original, previous["base"], sha, self.base, target, self.mounts
        )
        row["port"] = dict(original=sha, baseline=self.data["base"], conflicts=conflicts)
        return candidate

    def prepare_port(self, row):
        link = row["continued_task"]
        previous = self.lab.records[link["run"]]
        if previous["base"] == self.data["base"]:
            return
        dev = next(a for a in previous["agents"] if a["id"] == link["task"])
        parent = self.base
        if dev.get("candidate"):
            target = self.directory / row["id"] / "carry"
            if candidate := self.carry(row, previous, dev, target):
                parent = target / "work"
                repo.compact(parent, candidate["sha"], self.base)
        self.parents[row["id"]] = parent
        row["base"] = repo.revision(parent)

    async def import_candidate(self, previous, dev, review):
        """Recheck an inherited change, independently and on the current delivery."""
        lane = dev["lane"]
        self.history[lane] = []
        origin = self.lab.root / previous["id"] / dev["id"]
        target = self.directory / dev["id"]
        target.mkdir()

        def checkout():
            if self.data["base"] != previous["base"]:
                candidate = self.carry(row, previous, dev, target)
                if row["port"]["conflicts"]:
                    raise ValueError("与交付基线有冲突，请用 retry 恢复原线程解决冲突")
                if not candidate:
                    raise ValueError("修改已包含在交付基线中，没有新增改动")
                return candidate
            repo.branch(origin / "work", target / "work")
            if repo.revision(target / "work") != dev["candidate"]["sha"]:
                raise ValueError("复验提交与历史记录不一致")
            candidate = repo.describe(
                target / "work", self.data["base"], dev["candidate"]["sha"], target / "change.patch"
            )
            if (target / "change.patch").read_bytes() != (origin / "change.patch").read_bytes():
                raise ValueError("复验补丁与历史记录不一致")
            return candidate

        row = dict(id=dev["id"], lane=lane)
        try:
            candidate = await asyncio.to_thread(checkout)
            await asyncio.to_thread(repo.compact, target / "work", candidate["sha"], self.base)
            self.prepare_development(row, dev, review, previous)
        except Exception:
            await asyncio.to_thread(shutil.rmtree, target, ignore_errors=True)
            raise
        for key in ("role", "attempt", "goal", "sources", "thread", "answer", "base"):
            if key in dev:
                row[key] = dev[key]
        if row.get("port"):
            row["base"] = self.data["base"]
        row.pop("resume", None)
        row["total_usage"] = row.pop("prior_usage")
        row.update(
            name=f"沿用提交 {dev['id']}",
            reused_candidate=True,
            candidate=candidate,
            commands=[],
            state="completed",
            ended=now(),
        )
        self.candidates.append(row)
        self.data["agents"].append(row)
        return row

    async def solve(
        self,
        lane,
        dev,
        review,
        *,
        goal=None,
        sources=(),
        previous=None,
        direction="",
        redesign=None,
        covers=(),
    ):
        index = int(lane[1:])
        self.history[lane] = []
        attempt = feedback.last_attempt(feedback.rounds(self.data, self.lab.records), lane) if dev else 0
        while not self.draining:
            attempt += 1
            row = self.new("dev", index, attempt=attempt)
            if goal:
                row.update(goal=goal, sources=list(sources))
            if covers:
                row["covers"] = list(covers)
            if direction:
                row["direction"] = direction
            try:
                self.prepare_development(
                    row, dev, review, previous, redesign=redesign if not dev else None
                )
            except (KeyError, OSError, RuntimeError, ValueError) as exc:
                row.update(state="failed", error=self.error(exc), ended=now())
                self.save()
                return
            await self.run_one(row)
            if row["state"] != "completed" or self.draining or not self.spec.reviewers:
                return
            dev, previous, review = row, None, None
            if row.get("candidate"):
                self.candidates.append(row)
                review = self.new("review", index, row["id"], attempt)
                await self.run_one(review)
                if review.get("verdict") != "reject" or review["state"] != "completed":
                    return
                if self.coordinator and attempt >= 2:
                    return  # The lead can request one more version using this exact rejection.
            else:
                # Without a new Git candidate there is nothing to resubmit automatically.
                return

    def update_activity(self):
        self.data["spent"] = {k: round(a.used, 3) for k, a in self.activity.items()}
        if not self.draining and any(a.active for a in self.activity.values()):
            self.data["state"] = "developing" if self.activity["dev"].active else "reviewing"
        self.save()

    async def run_one(self, row):
        activity = self.activity["dev" if row["role"] == "lead" else row["role"]]
        try:
            with activity.track():
                self.update_activity()
                async with AsyncExitStack() as stack:
                    if row["role"] == "review":
                        await stack.enter_async_context(self.reviewers)
                    await stack.enter_async_context(self.lab.agents)
                    if self.draining:
                        row.update(state="skipped")
                        return
                    row.update(started=now(), state="running")
                    self.save()
                    if row["role"] == "lead":
                        await self.coordinator.turn(row)
                    elif row["role"] == "dev":
                        await self.develop(row)
                        if row.get("candidate") and row["base"] != self.data["base"]:
                            path = self.directory / row["id"]
                            (path / "change.patch").rename(path / "step.patch")
                            row["candidate"] = await asyncio.to_thread(
                                repo.describe,
                                path / "work",
                                self.data["base"],
                                row["candidate"]["sha"],
                                path / "change.patch",
                            )
                        work = self.directory / row["id"] / "work"
                        if work.is_dir() and not self.draining:
                            sha = (row.get("candidate") or {}).get("sha", row["base"])
                            row["compacted"] = await asyncio.to_thread(
                                repo.compact, work, sha, self.base
                            )
                    else:
                        await self.review(row)
                    finished = row.get("thread") or row.get("verdict")
                    row.update(state="skipped" if self.draining and not finished else "completed")
        except asyncio.CancelledError:
            if self.timeout.expired():
                row.update(state="timeout", error="整轮总时限已到")
            raise
        except TimeoutError:
            row.update(state="timeout", error="操作超时")
        except (pods.ForwardLost, ConnectionError) as exc:
            row.update(state="interrupted", error=self.error(exc))
            if row["role"] == "dev" and not row.get("candidate"):
                try:
                    if self.project.pod_development or isinstance(exc, pods.ForwardLost):
                        appserver.thread_file(self.directory / "threads", row["thread"])
                    elif not row.get("thread"):
                        raise ValueError("尚未建立线程")
                except (KeyError, OSError, ValueError):
                    if not row.get("resume"):
                        row["redispatchable"] = True
        except Exception as exc:
            row.update(state="failed", error=self.error(exc))
        finally:
            row["ended"] = now()
            self.update_activity()

    def attachments(self, row, history):
        files = feedback.attachments(history)
        if row.get("port", {}).get("conflicts"):
            folder = self.directory / row["id"] / "carry"
            for name in ("previous-candidate.patch", "merge-preview.patch"):
                if (folder / name).is_file():
                    files[name] = (folder / name).read_bytes()
        directory = self.lab.root / row["sources_run"] if row.get("sources_run") else self.source
        for source in row.get("sources", []):
            path = directory / source
            patch = (path / "change.patch").read_bytes()
            if directory != self.source:
                archived = self.lab.records[directory.name]
                candidate = next(a for a in archived["agents"] if a["id"] == source)
                sha = candidate["candidate"]["sha"]
                if patch != repo.git(
                    path / "work",
                    "diff",
                    "--binary",
                    "--no-ext-diff",
                    archived["base"],
                    sha,
                    binary=True,
                ):
                    raise ValueError("历史参考补丁与提交不匹配")
            files[source + ".patch"] = patch
        return files

    def time_hint(self):
        seconds = self.remaining_seconds
        if seconds is None:
            return ""
        return f"\n整轮还剩约 {seconds} 秒，所有任务共享这段时间。"

    async def develop(self, row):
        if row.get("continued_task"):
            await asyncio.to_thread(self.prepare_port, row)
        if self.project.pod_development:
            async with self.lab.pool, self.slots, self.lab.slots:
                if not self.draining:
                    await self.develop_in_pod(row)
        else:
            await self.develop_locally(row)
        if row.get("candidate") and row.get("port", {}).get("conflicts"):
            candidate = row.pop("candidate")
            await asyncio.to_thread(
                delivery.check_resolution, self.directory / row["id"] / "work", row["base"]
            )
            row["candidate"] = candidate

    async def develop_locally(self, row):
        directory = self.directory / row["id"]
        work = directory / "work"
        await asyncio.to_thread(repo.branch, self.parents[row["id"]], work)
        if self.draining:
            return
        if row.get("port", {}).get("conflicts"):
            await asyncio.to_thread(delivery.apply_preview, work, directory / "carry")
        row["answer"] = await self.session(row, work)
        if self.draining and not row["commands"]:
            return
        if not row.get("thread") or not row["commands"]:
            raise RuntimeError("会话没有使用受控工作区")
        row["candidate"] = await asyncio.to_thread(
            repo.freeze,
            work,
            row["base"],
            directory / "change.patch",
            "Kernel Lab · " + self.spec.goal.splitlines()[0][:100],
        )

    def pod_events(self, row, directory, member=None):
        active = {}
        actor = member or row

        def event(key, value):
            if key in ("item/started", "item/completed"):
                item = value
                command = item["command"]
                if item["id"] not in active:
                    meta = dict(
                        id=len(row["commands"]) + 1,
                        kind="pod",
                        command=command[:340],
                        queued=now(),
                        started=now(),
                        state="running",
                        sandbox=actor["executor"]["sandbox"],
                    )
                    if member:
                        meta["peer"] = member["id"]
                    active[item["id"]] = meta
                    row["commands"].append(meta)
                if key == "item/completed":
                    meta = active.pop(item["id"])
                    code = item.get("exitCode")
                    meta.update(ended=now(), exit=code, state="completed" if code == 0 else "failed")
                    output = (item.get("aggregatedOutput") or "")[-sandbox.MAX_OUTPUT :]
                    write(
                        directory / f"cmd-{meta['id']}.json",
                        dict(command=command, output=output, exit=code),
                    )
            else:
                if key == "usage":
                    actor["total_usage"] = value
                    value = {
                        k: max(0, n - actor.get("prior_usage", {}).get(k, 0)) for k, n in value.items()
                    }
                actor[key] = value
                if member and key == "usage":
                    row["usage"] = {
                        k: sum(p.get("usage", {}).get(k, 0) for p in row["peers"]) for k in value
                    }
                if key == "thread":
                    actor.setdefault("thread_started", now())
                if key == "turn":
                    actor["turn_started"] = now()
            self.save()

        return event

    async def develop_in_pod(self, row):
        settings = self.lab.settings
        directory = self.directory / row["id"]
        history = self.history[row["lane"]]
        parent = self.parents[row["id"]]
        delta = None
        if row["base"] != self.data["base"]:
            delta = await asyncio.to_thread(repo.delta, parent, self.data["base"], row["base"])
        token = secrets.token_hex(32)
        event = self.pod_events(row, directory)
        inputs = self.project.inputs
        settings = settings.development_settings(self.project)
        async with (
            self.workspaces.development_inputs(row, self.projection, self.volumes, parent) as (
                volumes,
                workspace,
            ),
            pods.allocate(settings, self.remaining_seconds, volumes, workspace=workspace) as box,
        ):
            self.check_pod(box.info)
            info = row["executor"] = box.info
            if self.projection and self.projection.git_cache:
                row["local_inputs"]["node"] = info["node"]
            info["created"] = now()
            self.save()
            await pods.prepare(
                box,
                info,
                row["base"],
                self.directory / "base.pack",
                token,
                self.projection,
                volumes,
                baseline=self.data["base"],
                delta=delta,
                project=self.project,
            )
            if self.draining:
                return
            async with pods.tunnel(settings.executor, info["pod"]) as (url, forward):
                resume = row.get("resume")
                if row.get("recovered_from"):
                    # Pre-persistence sessions have no rollout. Re-establish context honestly,
                    # verify the pinned checkout, then deliver the rejection as a new turn.
                    recovery = agent.recover(self.project, self.spec, row)
                    (directory / "recovery.txt").write_text(recovery)
                    report = await pods.watch_forward(
                        forward,
                        self.server.develop(row["id"], url, token, self.choice(row), recovery, event),
                    )
                    resume = row["thread"]
                    row["recovery"] = dict(turn=row["turn"], answer=report, ended=now())
                    await pods.run(
                        box,
                        f"""set -eu
test "$(git rev-parse HEAD)" = {row["base"]}
test -z "$(git status --porcelain)" """,
                    )
                    if self.draining:
                        return
                attachments = self.attachments(row, history)
                if row.get("samples"):
                    attachments["prior-samples.json"] = samples.encode(row["samples"])
                if attachments:
                    info["attachment_sha256"] = await pods.install_attachments(box, attachments)
                if "merge-preview.patch" in attachments:
                    await pods.run(
                        box, "git apply --binary --whitespace=nowarn /out/merge-preview.patch"
                    )
                instruction = agent.pod_prompt(self.project, self.spec, row) + feedback.message(
                    history, resumed=bool(row.get("resume")), redesign=bool(row.get("redesigned_from"))
                )
                instruction += self.time_hint()
                await asyncio.to_thread(context.capture, self, row, directory, instruction, parent)
                previous = len(row["commands"])
                row["answer"] = await pods.watch_forward(
                    forward,
                    self.server.develop(
                        row["id"],
                        url,
                        token,
                        self.choice(row),
                        instruction,
                        event,
                        resume=resume,
                        existing=bool(row.get("recovery")),
                    ),
                )
                row["turn_ended"] = now()
            if not any(c.get("exit") == 0 for c in row["commands"][previous:]):
                raise RuntimeError("远程会话未产生成功的命令回执")
            if mounts := self.project.mount_manifest():
                chosen = await verification.execute(
                    settings.executor,
                    info["pod"],
                    samples.command(mounts),
                    120,
                    binary_limit=samples.LIMIT,
                )
                if manifest := samples.combine(row.get("samples", []), json.loads(chosen)):
                    row["samples"] = manifest
            patch, tree = await pods.collect(
                box,
                info,
                row["base"],
                inputs,
                independent_check=bool(self.spec.reviewers and self.project.pod_check),
            )
            if workspace:
                workspace.result = dict(pod=info["pod"], tree=tree, node=info["node"])
        info["released"] = now()
        row["candidate"] = await asyncio.to_thread(
            repo.import_patch,
            parent,
            row["base"],
            directory,
            patch,
            tree,
            "Kernel Lab · " + self.spec.goal.splitlines()[0][:100],
            (info["commit"], info.pop("commit_object")) if info.get("commit") else None,
            self.mounts,
        )

    async def review(self, row):
        if self.project.pod_development and not self.data["replay"]:
            started = time.monotonic()
            if self.projection and self.projection.fixed_dependencies:
                # This path consumes Git objects and the pinned read-only dependency
                # image. No data from the host's mutable submodule or LFS paths is used.
                row["input_check"] = dict(
                    source="oci", image=self.projection.inputs.image_inputs.base, lfs_bytes=0
                )
            else:
                async with self.verification:
                    count = await asyncio.to_thread(repo.verify_inputs, self.base, self.mounts)
                row["input_check"] = dict(source="host", lfs_bytes=count)
            row["input_check"]["seconds"] = time.monotonic() - started
        candidate = next(a["candidate"] for a in self.candidates if a["id"] == row["candidate_of"])
        row["sha"] = candidate["sha"]
        origin = self.source / row["candidate_of"] / "work"
        if repo.revision(origin) != row["sha"] or repo.revision(self.base) != row["base"]:
            raise RuntimeError("源码提交与记录不一致")
        original = self.lab.records[self.data["replay"]["run"]] if self.data["replay"] else self.data
        if (
            not (self.data.get("replay") or {}).get("blind")
            and (source := reviews.single_source(original, row))
            and source.get("feedback")
        ):
            # The integration has its own lane. Restore the exact candidate's
            # verified counterexamples for both the full check and its reviewers.
            self.history[row["lane"]] = await asyncio.to_thread(self.read_history, source)
        work = self.directory / row["id"] / "work"
        await asyncio.to_thread(repo.branch, origin, work)
        try:
            async with AsyncExitStack() as stack:
                await self.verify_candidate(row, work, stack)
                if row.get("verdict") == "reject":
                    row["probe_hashes"] = feedback.evidence(self.directory, row)[0]["files"]
        finally:
            if row.get("executor"):
                row["executor"].setdefault("released", now())
            for command in row["commands"]:
                if command["state"] in PENDING:
                    command.update(state="interrupted", ended=now())
            # Reviewers only ever see this disposable checkout read-only. Evidence lives in /out.
            paths = [work]
            if self.projection:
                paths.insert(0, self.projection.root / row["id"])
            for path in paths:
                try:
                    await asyncio.to_thread(shutil.rmtree, path)
                except FileNotFoundError:
                    if path.exists():
                        row.setdefault("cleanup_errors", []).append(f"{path.name} 清理不完整")
                except OSError as exc:
                    row.setdefault("cleanup_errors", []).append(self.error(exc))

    async def baseline(self, row, name, cmd, kind):
        # An optional suite can choose different probes using LAB_CANDIDATE.
        lane = (
            tuple(row.get("source_lanes") or [row["lane"]])
            if kind == "verify" and self.spec.check_suite in self.project.pod_check.lane_suites
            else None
        )
        key = (kind, name, cmd, lane)
        share = kind != "verify" or self.project.pod_check.reuse_test_results
        cached = self.baselines.get(key) if share else None
        if cached and cached[1].done() and (library := cached[1].result().get("library")):
            path = self.projection.root / library["path"]
            if not await asyncio.to_thread(check_cache.matches, path, library["sha256"]):
                if self.baselines.get(key) is cached:
                    self.baselines.pop(key)
        if share and key in self.baselines:
            origin, result = self.baselines[key]
            row.setdefault("baseline_sources", {})[name] = origin
            self.save()
            return await asyncio.shield(result)

        result = asyncio.get_running_loop().create_future()
        source = {"agent": row["id"], "command": len(row["commands"]) + 1}
        if share:
            self.baselines[key] = source, result
        try:
            for _ in range(2):
                source["command"] = len(row["commands"]) + 1
                value = await self.command(
                    row,
                    self.base,
                    cmd,
                    self.lab.settings.max_command_seconds,
                    kind,
                    label=name + " · base",
                )
                if not value.get("startup_failed") or self.draining:
                    break
            result.set_result(value)
            return value
        finally:
            if not result.done():
                result.set_result({"error": "基线检查中断"})
            # Concurrent waiters share both attempts. Never cache a missing Pod result.
            value = result.result()
            if (
                share
                and kind == "verify"
                and (incomplete_check(value) or value["exit"] != 0 or value.get("timing_error"))
            ):
                self.baselines.pop(key, None)

    async def pod_review(self, row, result, member=None):
        directory = self.directory / row["id"]
        actor = member or row
        output = directory
        if member:
            output = directory / f"p{member['index']}"
            output.mkdir()
        executor = self.lab.settings.executor
        pod = actor["executor"]["pod"]
        flow = result if isinstance(result, review_flow.Flow) else None
        instruction = (
            agent.prepare_review(self.project, self.spec, row, member)
            if flow
            else agent.pod_review_prompt(self.project, self.spec, row, result, member)
        )
        instruction += feedback.message(self.history[row["lane"]], review=True) + self.time_hint()
        await asyncio.to_thread(
            context.capture,
            self,
            row,
            output,
            instruction,
            self.source / row["candidate_of"] / "work",
            actor=actor,
        )
        async with verification.reviewer(executor, pod) as (url, forward, token):

            async def turn(text, *, final):
                resume = actor.get("thread")
                return await pods.watch_forward(
                    forward,
                    self.server.develop(
                        actor["id"],
                        url,
                        token,
                        self.choice(row),
                        text,
                        self.pod_events(row, directory, member),
                        # Keep the model's output format stable. Only the final reply is judged.
                        schema=agent.REVIEW_SCHEMA,
                        **(dict(resume=resume, existing=True) if resume else {}),
                    ),
                )

            report = (
                await flow.judge(actor, output, turn) if flow else await turn(instruction, final=True)
            )
            actor["turn_ended"] = now()
        (output / "answer.txt").write_text(report)
        answer = json.loads(report)
        reproduction = answer.get("reproduction") or ""
        try:
            await verification.collect(executor, pod, output / "out", reproduction)
        except Exception as exc:
            actor["attachment_error"] = self.error(exc)
        actor["archive"] = feedback.archive_receipt(output / "out", reproduction)
        if row.get("samples"):
            # The backing share can change even while a Pod has a read-only mount.
            await verification.checked(executor, pod, samples.command(), seconds=120)
            actor["samples_rechecked"] = now()
        return answer

    def check_pod(self, info):
        for row in self.data["agents"]:
            for actor in (row, *row.get("peers", []), *row.get("auxiliary", [])):
                if actor.get("executor", {}).get("uid") == info["uid"]:
                    raise RuntimeError("多个会话分配到了同一个 Pod")

    async def review_team(self, row, result, team):
        focuses = agent.REVIEW_FOCUS if row.get("integrated") else agent.REVIEW_FOCUS[:2]
        if prior := reviews.reusable(self.data, row):
            row["reused_review"] = prior["id"]
            team.add_coverage(reviews.coverage(prior), self.directory)
            focuses = (agent.SINGLE_SOURCE_FOCUS,)
        peers = row["peers"] = [
            dict(
                id=f"{row['id']}-p{i}",
                index=i,
                focus=focus,
                state="waiting",
                verdict="uncertain",
                requested=row["requested"],
            )
            for i, focus in enumerate(focuses, 1)
        ]

        async def review(member):
            def started(info):
                if isinstance(result, review_flow.Flow):
                    result.register(info)
                else:
                    self.check_pod(info)
                member["executor"] = info
                self.save()

            try:
                async with self.slots, self.lab.slots:
                    if self.draining:
                        member.update(state="skipped", answer="正在排空")
                        return
                    member.update(state="running", started=now())
                    reader = (
                        result.reader(member["index"]) if isinstance(result, review_flow.Flow) else team
                    )
                    async with reader.member(self.remaining_seconds, started):
                        if self.draining:
                            member.update(state="skipped", answer="正在排空")
                            return
                        report = await self.pod_review(row, result, member)
                        verdict = report["verdict"]
                        if verdict not in ("pass", "reject", "uncertain") or not all(
                            isinstance(report.get(k), str) for k in ("summary", "reproduction")
                        ):
                            raise ValueError("验收结论格式不完整")
                        commands = [c for c in row["commands"] if c.get("peer") == member["id"]]
                        if isinstance(result, review_flow.Flow):
                            if verdict == "pass" and not reviews.measured(row, member):
                                verdict = "uncertain"
                                report["summary"] = (
                                    "未取得本人独立探针的成功执行记录。" + report["summary"]
                                )
                            first = member["phases"][1]["first_command"]
                            commands = [c for c in commands if c["id"] >= first]
                        if not commands or (
                            verdict == "pass" and not any(c.get("exit") == 0 for c in commands)
                        ):
                            raise ValueError("缺少该验收人独立执行的命令回执")
                        member.update(
                            state="completed",
                            verdict=verdict,
                            scenarios=[
                                s[:160] for s in report.get("scenarios", [])[:12] if isinstance(s, str)
                            ],
                            answer=report["summary"],
                            reproduction=report["reproduction"],
                        )
            except review_flow.Draining:
                member.update(state="interrupted", answer="正在排空")
            except asyncio.CancelledError:
                member.update(state="interrupted", answer="验收中断")
                raise
            except Exception as exc:
                member.update(state="failed", error=self.error(exc))
                if member["verdict"] != "reject":
                    member.update(verdict="uncertain", answer=member["error"])
            finally:
                member["ended"] = now()
                if member.get("executor"):
                    member["executor"]["released"] = member["ended"]
                self.save()

        async with asyncio.TaskGroup() as group:
            for member in peers:
                group.create_task(review(member))
        return feedback.combine(peers)

    async def review_environment(
        self, row, source, owner, meta, *, report_dir=None, library=None, team=None
    ):
        """Identical read-only inputs for operator checks and autonomous review."""
        check = self.project.pod_check
        is_base = source == self.base

        def on_start(info):
            self.check_pod(info)
            if meta is not row:
                meta["executor"] = info
                meta["sandbox"] = info["sandbox"]
            if not is_base:
                row["executor"] = info
            if "local_inputs" in meta:
                meta["local_inputs"]["node"] = info["node"]
            self.save()

        inputs = {}
        if self.projection:
            volumes = await asyncio.to_thread(self.projection.verification, source, row["id"])
        else:
            volumes = shared_volumes(self.project)
            inputs["snapshot"] = self.project, source, self.base
        volumes = await owner.enter_async_context(
            local_inputs.localize(self.lab.settings.executor, self.projection, volumes, receipt=meta)
        )
        if is_base:
            if (
                self.projection
                and self.projection.ccache
                and repo.revision(self.project.repo, self.project.inputs.ccache_ref) == self.data["base"]
            ):
                inputs["cache_dir"] = self.projection.ccache
        else:
            inputs["changes"] = await asyncio.to_thread(
                repo.changed_lines, source, self.data["base"], row["sha"]
            )
            inputs["patch"] = await asyncio.to_thread(
                repo.git,
                source,
                "diff",
                "--no-renames",
                "--no-ext-diff",
                "--no-textconv",
                "--binary",
                self.data["base"],
                row["sha"],
                "--",
                binary=True,
            )
            inputs["attachments"] = self.attachments(row, self.history[row["lane"]])
            if row.get("samples"):
                inputs["manifest"] = row["samples"]
            if (
                check
                and (team or check.compare_failures or check.compiler_inputs)
                and row["checks"][-1]["base"] == 0
                and not row["checks"][-1].get("baseline_timing_error")
            ):
                inputs["origin"] = dict(review=row["id"], command=meta["id"])
        lanes = row.get("source_lanes") or [row["lane"]]
        numbered = check and self.spec.check_suite in check.lane_suites
        candidate = lanes[0] if not is_base or numbered else "base"
        if check:
            meta["test_lanes"] = lanes if numbered else []
            inputs["steps"] = self.check_steps
            inputs["suite_lanes"] = lanes if numbered else ()
        result = await verification.run(
            self.lab.settings.development_settings(self.project),
            check,
            self.projection,
            volumes,
            candidate,
            revision=self.data["base"] if is_base else row["sha"],
            live=None if is_base else owner,
            team=team,
            workspaces=self.workspaces,
            integrated=bool(row.get("integrated")),
            ttl=self.remaining_seconds,
            baseline=library,
            report_dir=report_dir,
            on_start=on_start,
            **inputs,
        )

        if (
            check
            and check.compare_failures
            and inputs.get("origin")
            and report_dir
            and not self.draining
            and (cases := failure_control.selection(result))
        ):
            # Release the failed builder and any pending reviewers. Reuse the
            # controlled check's existing slot for the diagnostic, never a developer Pod.
            if team:
                await owner.aclose()
            result["executor"]["released"] = now()
            item = dict(id="control-0", role="control", index=0, queued=now(), state="waiting")

            def capture(info):
                self.check_pod(info)
                item.update(state="running", executor=info)
                row.setdefault("auxiliary", []).append(item)
                self.save()

            try:
                await verification.compare_baseline(
                    self.lab.settings.development_settings(self.project),
                    check,
                    self.projection,
                    result,
                    cases,
                    report_dir / "baseline",
                    inputs["origin"],
                    ttl=self.remaining_seconds,
                    on_start=capture,
                    stopped=lambda: self.draining or bool(self.data.get("integration")),
                )
                item["state"] = "failed" if result["failure_control"].get("error") else "completed"
            finally:
                if "executor" in item:
                    item["ended"] = item["executor"]["released"] = now()
                    if item["state"] == "running":
                        item["state"] = "interrupted"
                    self.save()
        return result

    async def verify_candidate(self, row, work, stack):
        row["checks"] = []
        team = None
        tasks = [(name, command, "check") for name, command in self.project.checks.items()]
        if self.project.pod_check:
            tasks = [("Pod · 受控测试", self.project.pod_check.command, "verify")]
            if self.project.pod_check.parallel_review:
                team = verification.ReviewTeam()
                if self.project.pod_check.phased_review and len(row.get("source_lanes", [])) > 1:
                    team.flow = review_flow.Flow(self, row)
        for name, cmd, kind in tasks:
            if self.draining:
                return
            base = await self.baseline(row, name, cmd, kind)
            check = {"name": name, "base": base.get("exit"), "candidate": None}
            if base.get("timing_error"):
                check["baseline_timing_error"] = True
            row["checks"].append(check)
            if self.draining:
                return
            if kind == "verify" and (
                incomplete_check(base)
                or (self.project.pod_check.baseline_library and not base.get("library"))
            ):
                check["incomplete"] = True
                row.update(
                    verdict="uncertain",
                    answer="基线检查未完成，无法验收。"
                    + (base.get("error") or base.get("output", ""))[-1200:],
                )
                return
            result = await self.command(
                row,
                work,
                cmd,
                self.lab.settings.max_command_seconds,
                kind,
                label=name + " · candidate",
                keep=stack,
                team=team,
                library=base.get("library"),
            )
            check["candidate"] = result.get("exit")
            if incomplete_check(base) or incomplete_check(result):
                check["incomplete"] = True
            if self.draining:
                return
            if kind == "verify" and (check.get("incomplete") or result["exit"] != 0):
                detail = result.get("error") or result.get("output", "")
                failed = "候选受控测试"
                if fresh := result.get("live_checks"):
                    name = fresh["stages"][-1]["name"]
                    failed = f"实时测试 {name}"
                    cmd = self.project.pod_check.live_checks[name]
                row.update(
                    verdict="uncertain" if check.get("incomplete") else "reject",
                    controlled_failure=True,
                    answer=f"{failed}未通过，退出码 {check['candidate']}。{failure_control.summary(result)}\n{detail[-2000:]}",
                    reproduction=cmd,
                )
                return
        if self.draining:
            return
        if team and team.flow and "pipeline" in row:
            answer = await team.flow.finish(result, team)
        elif team:
            answer = await self.review_team(row, result, team)
        elif self.project.pod_check:
            answer = await self.pod_review(row, result)
        elif self.project.pod_development:
            await stack.enter_async_context(self.slots)
            await stack.enter_async_context(self.lab.slots)
            if self.draining:
                return
            result = await self.review_environment(row, work, stack, row)
            if self.draining:
                return
            answer = await self.pod_review(row, result)
        else:
            answer = json.loads(await self.session(row, work, row["sha"]))
        if answer.get("verdict") not in ("pass", "reject", "uncertain"):
            raise RuntimeError("验收结论格式不完整")
        row.update(
            answer=answer["summary"], reproduction=answer["reproduction"], assessment=answer["verdict"]
        )
        tested = any(
            c["kind"] not in ("check", "verify") and c.get("exit") == 0 for c in row["commands"]
        )
        incomplete = any(c.get("incomplete") for c in row["checks"])
        regression = any(not c.get("incomplete") and c["candidate"] != 0 for c in row["checks"])
        row["verdict"] = (
            "reject"
            if regression or answer["verdict"] == "reject"
            else "uncertain"
            if not tested or incomplete or self.draining
            else answer["verdict"]
        )

    async def session(self, row, work, sha=None):
        others = [
            a["name"]
            for a in self.data["agents"]
            if a["role"] == "dev" and a["lane"] != row["lane"] and a["state"] in PENDING
        ]
        instruction = agent.prompt(
            self.project, self.spec, row, "同轮开发者有 " + "、".join(others) if others else "", sha
        )
        directory = self.directory / row["id"]
        history = self.history[row["lane"]]
        if row.get("recovered_from"):
            instruction += (
                "\n旧版临时会话已关闭，以下是原任务的开发报告供参考。\n" + row["previous_report"][:6000]
            )
        if history:
            instruction += feedback.message(
                history,
                review=bool(sha),
                resumed=bool(row.get("resume")),
                redesign=bool(row.get("redesigned_from")),
            )
        instruction += self.time_hint()
        if history or row.get("sources") or row.get("port", {}).get("conflicts"):
            out = directory / "out"
            out.mkdir(exist_ok=True)
            files = self.attachments(row, history)
            for name, data in files.items():
                (out / name).write_bytes(data)
            row["attachment_sha256"] = {name: context.sha(data) for name, data in files.items()}
        await asyncio.to_thread(context.capture, self, row, directory, instruction, work)

        def event(key, val):
            row[key] = val
            if key == "thread":
                row["thread_started"] = now()
            self.save()

        async def handle(data):
            if data.get("kind") == "focus" and row["role"] == "dev":
                if data.get("note"):
                    event("focus", str(data["note"])[:240])
                return {
                    "developers": [
                        {k: a.get(k) for k in ("name", "state", "focus")}
                        for a in self.data["agents"]
                        if a["role"] == "dev"
                    ]
                }
            if self.draining:
                return {"error": "本轮正在排空，不再启动作业。请立即总结当前成果。"}
            secs = max(1, min(int(data.get("seconds", 120)), self.lab.settings.max_command_seconds))
            if data.get("kind") == "bash":
                return await self.command(row, work, data["command"], secs, "bash")
            if data.get("kind") != "parallel" or not 1 <= len(data["commands"]) <= 16:
                return {"error": "需要 1 到 16 条并行命令"}
            pool = data.get("pool", False)
            if pool and not self.project.use_pool:
                return {"error": "该项目未授权 OpenSandbox"}
            files = payload_files(work, data.get("files", [])) if pool else None
            tasks = [
                self.command(row, work, c, secs, "pool" if pool else "parallel", files=files)
                for c in data["commands"]
            ]
            return {"results": await asyncio.gather(*tasks)}

        resume = row.get("resume")
        answer = await self.lab.execute(
            self.local_settings(row),
            directory,
            instruction,
            bool(sha),
            handle,
            event,
            **({"resume": resume} if resume else {}),
        )
        if resume:
            if row.get("thread") != resume:
                raise RuntimeError("本地开发没有恢复原线程")
            row["resumed_thread"] = resume
        return answer

    async def command(
        self,
        row,
        source,
        cmd,
        seconds,
        kind,
        files=None,
        label=None,
        *,
        keep=None,
        library=None,
        team=None,
    ):
        if not isinstance(cmd, str) or not 0 < len(cmd) <= 100000:
            return {"error": "命令为空或过长"}
        index = len(row["commands"]) + 1
        meta = dict(id=index, kind=kind, command=cmd[:340], label=label, queued=now(), state="waiting")
        row["commands"].append(meta)
        self.save()
        directory = self.directory / row["id"]
        limits = [self.per_agent[row["id"]]]
        if kind == "pool":
            limits.append(self.lab.pool)
        limits.extend([self.slots, self.lab.slots])
        try:
            async with AsyncExitStack() as stack:
                for gate in limits:
                    await stack.enter_async_context(gate)
                if self.draining:
                    meta.update(state="skipped")
                    return {"error": "正在排空，已跳过"}
                meta.update(started=now(), state="running")
                self.save()
                if kind == "verify":
                    result = await self.review_environment(
                        row,
                        source,
                        keep if team else stack,
                        meta,
                        report_dir=directory / f"cmd-{index}-tests",
                        library=library,
                        team=team,
                    )
                    if result.get("reused_check"):
                        # The original job supplies the ordinary test receipt only.
                        meta["reused_check"] = result["reused_check"]
                        meta["executor"] = result["executor"]
                    if team:
                        if row.get("executor"):
                            row["executor"].setdefault("released", now())
                    elif keep is not None and result["exit"] == 0:
                        await keep.enter_async_context(stack.pop_all())
                    for key in (
                        "ccache_entries",
                        "ccache_error",
                        "library",
                        "artifact",
                        "build_snapshot",
                        "check_key",
                        "review_inputs_changed",
                        "live_checks",
                        "results_sha256",
                        "comparisons",
                        "failure_control",
                        "stages",
                        "scope",
                    ):
                        if key in result:
                            meta[key] = result[key]
                    if fresh := result.get("live_checks"):
                        live = self.project.pod_check.live_checks
                        executed = [(s["name"], live[s["name"]]) for s in fresh["stages"]]
                        if not result.get("reused_check"):
                            executed.insert(0, ("main", cmd))
                        cmd = verification.script(executed)
                elif kind == "pool":

                    def on_start(sid):
                        meta["sandbox"] = sid
                        self.save()

                    result = await sandbox.remote(self.lab.settings.pool, cmd, seconds, on_start, files)
                else:
                    out = directory / ("out" if kind == "bash" else f"out-{index}")
                    review = row["role"] == "review"
                    work = sandbox.Work(
                        source,
                        out,
                        self.mounts,
                        {self.project.target(k): v for k, v in self.project.resources.items()},
                        self.base if review and kind != "check" else None,
                        review or row["role"] == "lead" or kind != "bash",
                    )
                    result = await sandbox.local(self.lab.settings, work, cmd, seconds)
                meta.update(
                    exit=result["exit"],
                    state="completed" if result["exit"] == 0 else "failed",
                    timeout=result.get("timeout", False),
                )
                write(directory / f"cmd-{index}.json", dict(command=cmd, **result))
                return result
        except asyncio.CancelledError:
            meta.update(state="interrupted")
            raise
        except verification.EnvironmentStartError as exc:
            meta.update(state="failed", error=self.error(exc), startup_failed=True)
            return {"error": meta["error"], "startup_failed": True}
        except Exception as exc:
            meta.update(state="failed", error=self.error(exc))
            return {"error": meta["error"]}
        finally:
            meta.update(ended=now())
            self.save()
