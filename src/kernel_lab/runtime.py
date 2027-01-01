"""Run independent sessions, bound resource usage, and retain native receipts."""

import asyncio
import hashlib
import json
import math
from contextlib import AsyncExitStack
from pathlib import Path

from pydantic import TypeAdapter

from . import (
    agent,
    appserver,
    continuation,
    delivery,
    development,
    feedback,
    models,
    pods,
    repo,
    sandbox,
    sources,
    storage,
    verification,
    workspaces,
)
from .acceptance import Acceptance
from .config import Launch, PodCheck, Project, Settings
from .coordinator import Coordinator, account_lead_usage
from .inputs import Projection, shared_volumes
from .records import ACTIVE, DONE, finish_record, now, write


class Catalog:
    """Validate requests and freeze one project and baseline before submitting a run."""

    def __init__(self, settings: Settings, root: Path, *, worker=False):
        self.settings = settings
        self.storage = storage.Browser(settings.executor)
        self.root = root.resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.model_file = self.root / "role-models.json"
        self.preferences = (
            TypeAdapter(dict[str, models.Choices]).validate_json(self.model_file.read_bytes())
            if self.model_file.is_file()
            else {}
        )
        self.records = {}
        for path in self.root.glob("*/record.json"):
            item = json.loads(path.read_text())
            account_lead_usage(item["agents"])
            self.records[item["id"]] = item

        self.deliveries = {
            key: delivery.Delivery(self.root, key, project) for key, project in settings.projects.items()
        }
        if worker:
            return
        for store in self.deliveries.values():
            store.restore(self.records.values())
        for item in self.records.values():
            # Only legacy embedded runs belong to this process. A detached runner
            # owns its receipts through finalization, including a pending publication.
            if "runner" in item:
                continue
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
        # The previous round may contain one-off instructions. Individual task goals
        # remain on their original receipts, available through the continuation.
        if goal is None:
            goal = "接续上一轮未完成的任务。" if old["spec"].get("coordinated") else old["spec"]["goal"]
        params = dict(request_id=request_id, revision=revision, goal=goal)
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
        replay_sources = ()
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
                replay_sources = tuple(available[k] for k in ids)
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
        self.records[key] = record
        self.submit(spec, project, record, source, replay_sources, steps)
        return record

    def submit(self, spec, project, record, source, replay_sources, steps):
        raise NotImplementedError

    def refresh(self):
        """Embedded experiments already use the live records."""

    def busy(self, project):
        return any(
            r["state"] in ACTIVE and r["spec"]["project"] == project for r in self.records.values()
        )

    def remaining(self, record):
        deadline = record.get("runner", {}).get("deadline")
        return max(0, math.ceil(deadline - now())) if deadline else None

    async def close(self):
        await self.storage.close()


class Lab(Catalog):
    """Local execution environment, also usable directly by CLI experiments and tests."""

    def __init__(self, settings: Settings, root: Path, execute=agent.execute, *, worker=False):
        super().__init__(settings, root, worker=worker)
        self.execute = execute
        self.active = {}
        self.agents = asyncio.Semaphore(settings.max_agents)
        self.slots = asyncio.Semaphore(settings.max_slots)
        self.pool = asyncio.Semaphore(settings.pool.capacity if settings.pool else 1)

    def busy(self, project):
        return any(run.spec.project == project for run in self.active.values()) or super().busy(project)

    def remaining(self, record):
        if job := self.active.get(record["id"]):
            return job.remaining_seconds

    def submit(self, spec, project, record, source, replay_sources, steps):
        key = record["id"]
        run_dir = self.root / key
        run = Run(self, spec, project, record, run_dir, source, replay_sources, steps=steps)
        self.active[key] = run
        run.save()
        run.task = asyncio.create_task(run.run())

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
    def __init__(
        self, lab, spec, project: Project, data, directory, source, replay_sources, *, steps=()
    ):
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
        self.acceptance = Acceptance(self)
        self.replay_sources = replay_sources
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
        if (
            not self.data["drain"]
            and "runner" in self.data
            and (self.directory / "drain.request").exists()
        ):
            self.lab.drain(self.data["id"])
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

    def candidate(self, key):
        """Read the exact revision from the run's receipts or the immutable replay selection."""
        rows = self.replay_sources if self.data["replay"] else self.data["agents"]
        for row in rows:
            if row["id"] == key and row["role"] in ("dev", "integration") and row.get("candidate"):
                return row
        raise ValueError("找不到提交记录")

    def new(self, role, index, of=None, attempt=1, *, reviewers=None):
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
            if reviewers is not None:
                item["reviewers"] = reviewers
            count = sum(a.get("candidate_of") == of for a in self.data["agents"])
            if count:
                key += f"x{count + 1}"
                item.update(id=key, name=f"{item['name']} · 复验 {count}")
            source = self.candidate(of)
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

    def finalize(self, state):
        if current := delivery.latest(self.data):
            self.data["integration"] = current["task"]
        finish_record(self.data, state)

    async def run(self):
        try:
            async with self.timeout:
                await self.work()
            failed = any(a["state"] in {"failed", "timeout", "interrupted"} for a in self.data["agents"])
            if self.coordinator and not self.draining:
                failed = not (self.data.get("integration") or delivery.latest(self.data))
                if failed:
                    self.data["error"] = "本轮未交付通过整体验收的提交，请查看主 Agent 和验收记录"
            self.finalize("failed" if failed else "drained" if self.draining else "completed")
        except Exception as exc:
            if self.timeout.expired():
                self.data.update(error="整轮总时限已到", budget_exhausted=True)
            else:
                self.data["error"] = self.error(exc)
            self.finalize("failed")
        except asyncio.CancelledError:
            self.finalize("interrupted")
            raise
        finally:
            await self.workspaces.close()
            self.save()
            self.lab.active.pop(self.data["id"], None)
            if self.projection:
                await asyncio.to_thread(self.projection.close)

    async def publish(self, task):
        """Publish an exact reviewed descendant. Leave the round and its pinned base alone."""
        current = delivery.latest(self.data)
        if current and current["task"] == task:
            return current
        sha = await asyncio.to_thread(self.delivery.stage, self.data, task)
        candidate = next(a for a in self.data["agents"] if a["id"] == task)
        if not self.delivery.extends_tip(self.data, candidate):
            raise ValueError("新交付必须包含已发布的全部任务并继承其提交，请重新整合并独立验收")
        if self.draining:
            raise ValueError("正在排空，未交付")
        previous = current["sha"] if current else None
        expected = previous or self.data["delivery_base"]
        intent = dict(task=task, sources=candidate["sources"], sha=sha, expected=expected, at=now())
        self.data["publication"] = intent
        self.save()
        try:
            self.delivery.advance(sha, expected, run=self.data["id"], previous=previous)
        except Exception:
            if current:
                self.data["publication"] = current
            else:
                self.data.pop("publication")
            self.save()
            raise
        self.data.setdefault("publications", []).append(intent)
        self.save()
        return intent

    def finish_delivery(self):
        current = delivery.latest(self.data)
        if not current:
            raise ValueError("本轮尚未发布通过整体验收的版本")
        self.data["integration"] = current["task"]
        self.save()
        return current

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
                    for dev in self.replay_sources:
                        lane = dev.get("lane", dev["id"])
                        self.history[lane] = (
                            []
                            if self.data["replay"].get("blind")
                            else continuation.read_history(self, dev)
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

    async def solve(self, lane, dev, review, *, previous=None):
        """Standalone mode has no lead. Only an explicit rejection continues the same task."""
        while not self.draining:
            row = development.prepare(self, lane, dev)
            dev, review = await development.submit(self, row, dev, review, previous=previous)
            if not feedback.has_rejection(review):
                return
            previous = None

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
                        await development.develop(self, row)
                    else:
                        await self.acceptance.review(row)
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

    def check_pod(self, info):
        for row in self.data["agents"]:
            for actor in (row, *row.get("peers", []), *row.get("auxiliary", [])):
                if actor.get("executor", {}).get("uid") == info["uid"]:
                    raise RuntimeError("多个会话分配到了同一个 Pod")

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
                    result, cmd = await self.acceptance.controlled_command(
                        row, source, cmd, meta, stack, keep, library, team
                    )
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
