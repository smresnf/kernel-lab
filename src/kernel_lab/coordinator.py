"""One Codex thread decides what to run. Existing run receipts are the task list."""

import asyncio
import json
import time
from pathlib import Path

from . import context, continuation, delivery, development, feedback, repo, reviews, samples
from .progress import Progress

DELIVERY_SKILL = (Path(__file__).parent / "skills/delivery-decision/SKILL.md").read_text()


def account_lead_usage(rows):
    """Codex exec resume reports cumulative token counts for the same thread."""
    previous = {}
    for row in rows:
        if row.get("role") != "lead" or not row.get("thread") or not row.get("usage"):
            continue
        thread = row["thread"]
        total = row.setdefault("total_usage", row["usage"])
        prior = previous.get(thread, {})
        row["usage"] = {k: max(0, n - prior.get(k, 0)) for k, n in total.items()}
        previous[thread] = total


class Coordinator:
    def __init__(self, run):
        self.lab_run = run
        self.thread = None
        self.finished = []
        self.jobs = {}
        self.deciding = asyncio.Lock()
        self.progress = Progress(run, self.jobs)
        # A continued experiment keeps task numbers unique across the linked rounds.
        prior = list(feedback.rounds(run.prior, run.lab.records))
        self.sequence = max(
            (
                int(a["lane"][1:])
                for old in prior
                for a in old["agents"]
                if a["role"] in ("dev", "integration")
            ),
            default=0,
        )

    async def run(self):
        r = self.lab_run
        turn = 0
        async with asyncio.TaskGroup() as group:
            self.group = group
            while not r.draining and not r.data.get("integration"):
                turn += 1
                row = r.new("lead", turn)
                await r.run_one(row)
                if r.data.get("integration"):
                    break
                if row["state"] != "completed" or r.draining or not self.jobs:
                    break
                # Only the workers use slots during this wait. Resume on a completion,
                # including one that arrived while Codex was still deciding.
                await asyncio.wait(self.jobs.values(), return_when=asyncio.FIRST_COMPLETED)
                self.finished = [lane for lane, job in self.jobs.items() if job.done()]
                for lane in self.finished:
                    del self.jobs[lane]

    def verifying(self):
        for a in self.lab_run.data["agents"]:
            if a.get("integrated") and a["state"] in ("waiting", "running"):
                return self.jobs[a["lane"]]

    def available(self):
        final = self.verifying()
        return self.lab_run.spec.developers - sum(
            not t.done() and t is not final for t in self.jobs.values()
        )

    def accepted(self, tasks):
        selected = [self.progress.lookup(k) for k in tasks]
        if len({a["lane"] for a in selected}) != len(tasks):
            raise ValueError("不能重复选取同一任务")
        for a in selected:
            if not reviews.accepted(self.lab_run.data, a, self.progress.review(a)):
                raise ValueError("只能选择本轮独立验收通过的开发提交")
        return selected

    def repair_source(self, task, *, redesign=False):
        saved, dev, review = self.progress.resolve(task)
        if dev["role"] != "dev":
            raise ValueError("请指定开发版本")
        if saved and not redesign:
            # Includes interrupted work and conflicts when importing an older commit.
            return saved, dev, review
        record = saved or self.lab_run.data
        if (review or {}).get("verdict") == "uncertain":
            raise ValueError("验收未确定，可用 verify(原编号) 复验同一提交")
        if (
            dev["state"] != "completed"
            or not dev.get("goal")
            or not dev.get("candidate")
            or not review
            or review.get("sha") != dev["candidate"]["sha"]
            or not (
                feedback.has_rejection(review)
                or (review.get("verdict") == "pass" and task in feedback.rejected_integrations(record))
            )
        ):
            raise ValueError("请指定最新退回的开发版本，或用 list 查看可接续的 unfinished 编号")
        if not redesign:
            return record, dev, review
        if any(
            a.get("redesigned_from", {}).get("task") == task and not feedback.fresh_start(a)
            for a in self.lab_run.data["agents"]
        ):
            raise ValueError("本轮已有该版本的独立方案，请先查看进展")
        return record, dev, review

    @staticmethod
    def patch_note(ids):
        return (
            "\n已验收改动可在 "
            + "、".join("/out/" + k + ".patch" for k in ids)
            + " 查阅。你从原始基线出发，需交付完整修改。"
        )

    def dispatch(self, goal, sources, redesign_from=None, covers=(), reviewers=None):
        r = self.lab_run
        redesign = None
        if redesign_from is not None:
            if goal or sources or covers or not redesign_from:
                raise ValueError("重新设计沿用原任务，不接受新目标或参考补丁")
            redesign = self.repair_source(redesign_from, redesign=True)
            goal = redesign[1]["goal"]
            if redesign[1].get("sources"):
                goal = goal.removesuffix(self.patch_note(redesign[1]["sources"]))
        if not isinstance(goal, str) or not 1 <= len(goal.strip()) <= 4000:
            raise ValueError("需要明确的子任务，最多 4000 字")
        goal = goal.strip()
        selected = self.accepted(sources)
        if sum(a["candidate"]["patch_bytes"] for a in selected) > 16 * 1024**2:
            raise ValueError("交接补丁超过 16 MiB")
        ids = [a["id"] for a in selected]
        if not isinstance(covers, (list, tuple)) or any(key not in ids for key in covers):
            raise ValueError("纳入验收的目标必须来自已选补丁的精确版本")
        covers = [key for key in ids if key in covers]
        for a in selected:
            if a["id"] in covers:
                scope = a["goal"].removesuffix(self.patch_note(a.get("sources", ())))
                goal += f"\n一并交付并验收 {a['id']} 的目标：{scope}"
        if len(goal) > 4000:
            raise ValueError("合并后的验收目标超过 4000 字，请拆分任务")
        if redesign:
            # Keep the accepted input patches promised in the inherited goal.
            ids = [key for key in redesign[1].get("sources", ()) if key in redesign[1].get("covers", ())]
        if ids:
            goal += self.patch_note(ids)
        if not redesign:
            for key, (_, dev, _) in self.progress.unfinished.items():
                if (
                    feedback.fresh_start(dev)
                    and dev.get("goal") == goal
                    and dev.get("sources", []) == ids
                    and dev.get("covers", []) == covers
                ):
                    restarted = self.retry(key, reviewers=reviewers)
                    return dict(task=restarted["next"], goal=goal)
        if not redesign and any(
            a.get("goal") == goal and not feedback.fresh_start(a) for a in self.lab_run.data["agents"]
        ):
            raise ValueError("该任务已派发，请先查看已有结果")
        self.sequence += 1
        lane = f"d{self.sequence}"
        row = development.prepare(r, lane, goal=goal, sources=ids, covers=covers, reviewers=reviewers)
        if redesign:
            row["redesigned_from"] = dict(run=redesign[0]["id"], task=redesign[1]["id"])
        self.jobs[lane] = self.group.create_task(development.submit(r, row, redesign=redesign))
        return dict(task=lane, goal=goal)

    def retry(self, task, direction="", reviewers=None):
        r = self.lab_run
        if not isinstance(direction, str) or len(direction) > 4000:
            raise ValueError("本次修复建议最多 4000 字")
        old, dev, review = self.repair_source(task)
        lane = dev["lane"]
        row = development.prepare(
            r,
            lane,
            dev,
            goal=dev["goal"],
            sources=dev["sources"],
            direction=direction,
            reviewers=reviewers,
        )
        self.jobs[lane] = self.group.create_task(
            development.submit(r, row, dev, review, previous=old if old is not r.data else None)
        )
        return dict(task=task, sha=(dev.get("candidate") or {}).get("sha", dev["base"]), next=row["id"])

    async def integrate(self, tasks):
        r = self.lab_run
        if not tasks:
            raise ValueError("需要选择已验收的任务")
        selected = self.accepted(tasks)
        ids = [a["id"] for a in selected]
        current = delivery.latest(r.data)
        if current and not delivery.extends(r.data, ids):
            if set(current["sources"]) == set(ids):
                return self.progress.describe(self.progress.lookup(current["task"]))
            raise ValueError("请保留已发布版本的全部来源任务")
        for a in r.data["agents"]:
            if (
                a["role"] == "integration"
                and a.get("sources") == ids
                and a.get("candidate")
                and r.delivery.extends_tip(r.data, a)
            ):
                return self.progress.describe(a)
        # Merge onto the last exact publication BEFORE review. Never re-parent an approved tree.
        inputs = [(r.directory / current["task"] / "work", current["sha"])] if current else []
        inputs.extend(
            (r.directory / a["id"] / "work", a["candidate"]["sha"])
            for a in selected
            if not current or a["id"] not in current["sources"]
        )
        self.sequence += 1
        row = r.new("integration", self.sequence)
        row.update(sources=ids, state="running", started=time.time())
        r.save()
        try:
            if manifest := samples.combine(*(a.get("samples", []) for a in selected)):
                row["samples"] = manifest
            candidate = await asyncio.to_thread(
                repo.integrate,
                r.base,
                r.data["base"],
                inputs,
                r.directory / row["id"],
            )
            row["compacted"] = await asyncio.to_thread(
                repo.compact, r.directory / row["id"] / "work", candidate["sha"], r.base
            )
            row.update(state="completed", candidate=candidate)
            return self.progress.describe(row)
        except Exception as exc:
            row.update(state="failed", error=r.error(exc))
            raise
        finally:
            row["ended"] = time.time()
            r.save()

    def require_slot(self):
        if self.available() < 1:
            raise ValueError("开发并发已满，结束本回合等待已派发任务")

    async def verify(self, task, reviewers=None):
        r = self.lab_run
        old, a, prior = self.progress.resolve(task)
        reviews.team_size(
            r.data, reviewers, integrated=a["role"] == "integration", limit=r.lab.settings.max_agents
        )
        lane = a["lane"]
        if a["role"] == "dev":
            if not a.get("candidate") or a["state"] != "completed":
                raise ValueError("请指定最新的未验完开发提交")
            # Any unshipped historical pass needs an independent check in this round.
            inherited_source = old is not None and old is not r.data
            if feedback.decided(prior) and (prior["verdict"] == "reject" or not inherited_source):
                raise ValueError("已有明确验收结论，不能复验同一版本")
            self.require_slot()
            if inherited_source:
                try:
                    a = await continuation.import_candidate(r, old, a, prior)
                except (KeyError, OSError) as exc:
                    raise ValueError("历史提交或材料不可用") from exc
        else:
            if a["role"] != "integration" or not a.get("candidate"):
                raise ValueError("请指定整合工具返回的提交编号")
            if prior and (prior["state"] in ("waiting", "running") or feedback.decided(prior)):
                return self.progress.describe(a)
            if self.verifying():
                raise ValueError("已有整体验收在进行，可继续协调开发或交付已通过的版本")
            r.history[lane] = []
        review = r.new("review", int(lane[1:]), a["id"], a["attempt"], reviewers=reviewers)
        if prior:
            review["recheck"] = True

        self.jobs[lane] = self.group.create_task(r.run_one(review))
        return dict(task=a["id"], review=review["id"], sha=a["candidate"]["sha"])

    async def handle(self, row, data):
        r = self.lab_run
        if r.draining:
            return {"error": "正在排空，请结束回合"}
        kind = data["kind"]
        if kind == "bash":
            seconds = max(1, min(int(data.get("seconds", 120)), r.lab.settings.max_command_seconds))
            return await r.command(row, r.base, data["command"], seconds, "bash")
        if kind == "list":
            return self.progress.status(self.available())
        if kind == "inspect":
            return self.progress.inspect(data["task"])
        # Checking capacity and registering a recheck must also be atomic
        # when importing a historical commit yields to another tool call.
        async with self.deciding:
            return await self.decide(row, data)

    async def decide(self, row, data):
        r, kind = self.lab_run, data["kind"]
        if r.draining:
            return {"error": "正在排空，请结束回合"}
        if r.data.get("integration"):
            return {"error": "本轮已交付，请结束本回合"}
        try:
            reviewers = data.get("reviewers")
            if kind in ("dispatch", "retry"):
                self.require_slot()
                reviews.team_size(r.data, reviewers, limit=r.lab.settings.max_agents, defer=True)
            if kind == "dispatch":
                result = self.dispatch(
                    data.get("goal"),
                    data.get("sources", []),
                    data.get("redesign_from"),
                    data.get("covers", ()),
                    reviewers,
                )
            elif kind == "retry":
                result = self.retry(data["task"], data.get("direction", ""), reviewers)
            elif kind == "integrate":
                result = await self.integrate(data["tasks"])
            elif kind == "verify":
                result = await self.verify(data["task"], reviewers)
            elif kind in ("publish", "deliver", "finish"):
                if kind != "finish":
                    publication = await r.publish(data["task"])
                if kind != "publish":
                    publication = r.finish_delivery()
                    for job in self.jobs.values():
                        if not job.done():
                            job.cancel()
                result = dict(task=publication["task"], sha=publication["sha"])
            else:
                raise ValueError("主 Agent 工具未授权")
        except (ValueError, RuntimeError) as exc:
            result = {"error": r.error(exc)}
        row["decisions"].append(dict(at=time.time(), request=data, result=result))
        r.save()
        return result

    def instruction(self):
        r = self.lab_run
        if self.thread:
            # A resumed thread already has the goal, project rules and tool descriptions.
            update = self.progress.update(self.finished, self.available())
            return "本轮进展。用 list 查看全局，inspect 按编号查证据。\n" + json.dumps(
                update, ensure_ascii=False
            )

        initial = dict(
            previous_conclusion=self.progress.previous.get("previous_conclusion"),
            delivery_base=r.data.get("delivery_base"),
            remaining_seconds=r.remaining_seconds,
        )
        return f"""你是主 Agent。项目 {r.project.name}，本轮基线 {r.data["base"]}。用 bash 只读探索 /work，自主分工与交付。
总目标
{r.spec.goal}

项目约定（开发 Pod 操作由开发者执行）
{r.project.instructions()}

{DELIVERY_SKILL}
并发上限 {r.spec.developers} 项。每次派工只做一版。默认送验，reviewers=0 可先保存提交，以后用 verify 送验。
工具的 task 和 sources 使用精确版本编号，例如 d1v2。单项和整体默认分别需要 {reviews.minimum(r.data, False)}、{reviews.minimum(r.data, True)} 人。验收不发布。交付工具有两种用法。deliver(task, finish=false) 即 publish(task)，立即发布并继续其他工作，后续整合要包含全部已发布来源。finish() 用最近已发布版本结束。deliver(task) 等同于发布并立即结束。结束会停止剩余工作。
结束回合后有在途任务会在完成时唤醒你，不要轮询。无在途任务则结束本轮。remaining_seconds 为 null 表示不限时。
当前实际进度
{json.dumps(initial, ensure_ascii=False)}"""

    async def turn(self, row):
        r = self.lab_run
        row["decisions"] = []
        instruction = self.instruction()
        directory = r.directory / row["id"]
        await asyncio.to_thread(context.capture, r, row, directory, instruction, r.base)

        def event(key, value):
            row[key] = value
            if key == "usage":
                account_lead_usage(self.lab_run.data["agents"])
            r.save()

        row["answer"] = await r.lab.execute(
            r.local_settings(row),
            directory,
            instruction,
            False,
            lambda data: self.handle(row, data),
            event,
            lead=True,
            resume=self.thread,
        )
        if not row.get("thread") or self.thread and row["thread"] != self.thread:
            raise RuntimeError("主 Agent 线程缺失或不一致")
        if self.thread:
            row["resumed_thread"] = self.thread
        self.thread = row["thread"]
