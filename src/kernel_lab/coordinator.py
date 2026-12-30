"""One Codex thread decides what to run. Existing run receipts are the task list."""

import asyncio
import json
import time
from pathlib import Path

from . import context, feedback, repo, samples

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
        self.previous = feedback.previous_status(run.prior, run.lab.records)
        self.thread = None
        self.jobs = {}
        self.deciding = asyncio.Lock()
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
        self.delivery = next(
            (
                old
                for old in prior
                if old.get("integration")
                and any(
                    a["id"] == old["integration"] and a["candidate"]["sha"] == run.data["base"]
                    for a in old["agents"]
                )
            ),
            None,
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
                self.jobs = {k: t for k, t in self.jobs.items() if not t.done()}

    def verifying(self):
        for a in self.rows():
            if a.get("integrated") and a["state"] in ("waiting", "running"):
                return self.jobs[a["lane"]]

    def rows(self):
        return self.lab_run.data["agents"]

    @property
    def unfinished(self):
        return self.history_view()[0]

    def history_view(self):
        """Also expose the last saved version when the next turn lost its Pod."""
        r = self.lab_run
        saved, related = feedback.carryover(feedback.rounds(r.data, r.lab.records))
        current = {a["lane"]: a for a in self.rows() if a["role"] == "dev"}

        def resumable(dev):
            last = current.get(dev["lane"])
            if not last or last["state"] in ("failed", "timeout", "interrupted"):
                return True
            # A completed turn without a patch advances the conversation, not the revision.
            return last["state"] == "completed" and not last.get("candidate") and last is not dev

        active = {lane for lane, job in self.jobs.items() if not job.done()}
        return {
            key: (record, dev, review)
            for key, (record, dev, review) in saved.items()
            if dev["lane"] not in active and resumable(dev)
        }, related

    def lookup(self, task):
        for a in reversed(self.rows()):
            if a["role"] in ("dev", "integration") and task in (a["id"], a["lane"]):
                return a
        raise ValueError("未找到本轮任务")

    def review(self, a, record=None):
        rows = record["agents"] if record else self.rows()
        return next((v for v in reversed(rows) if v.get("candidate_of") == a["id"]), None)

    def describe(self, a, details=False, record=None):
        v = self.review(a, record)
        data = {
            k: a[k]
            for k in (
                "id",
                "role",
                "state",
                "sources",
                "covers",
                "goal",
                "error",
                "redispatchable",
                "redesigned_from",
            )
            if k in a
        }
        if feedback.fresh_start(a):
            data["redispatchable"] = True
        data["running"] = not record and a["lane"] in self.jobs and not self.jobs[a["lane"]].done()
        if record:
            data["run"] = record["id"]
            if not details and "goal" in data:
                data["goal"] = data["goal"][:200]
        if a["role"] == "dev":
            data["attempt"] = a["attempt"]
            r = self.lab_run

            def measure(origin, dev):
                path = r.lab.root / origin["id"] / dev["id"] / "work"
                return context.change_scope(path, origin["base"], dev["candidate"]["sha"])

            if plan := feedback.last_plan(record or r.data, a):
                data["last_decision"] = plan
            if a.get("candidate"):
                data["changes"] = measure(record or r.data, a)
            if history := feedback.repair_history(
                feedback.rounds(r.data, r.lab.records), a["lane"], details=details, measure=measure
            ):
                data["repair_history"] = history
            if a.get("port"):
                data["port"] = a["port"]
        if v:
            data["review"] = {k: v.get(k) for k in ("state", "verdict", "sha", "error")}
            if v.get("controlled_failure"):
                data["review"]["summary"] = v.get("answer", "")[:500]
            elif v.get("peers"):
                data["review"]["peers"] = feedback.peer_reports(v, details=details)
            elif v.get("verdict") in ("reject", "uncertain"):
                data["review"]["summary"] = v.get("answer", "")[:500]
        if c := a.get("candidate"):
            data.update(sha=c["sha"], stat=c["stat"], files=c["files"][:20])
        if v and v.get("verdict") == "pass" and a["role"] == "dev":
            if v.get("ended") and not record:
                data["ready_seconds"] = max(0, int(time.time() - v["ended"]))
            joint = feedback.rejected_integrations(record or self.lab_run.data).get(a["id"], [])
            if joint:
                data["integration_rejections"] = [
                    dict(
                        integration=item["id"],
                        sources=item["sources"],
                        review=report["id"],
                        sha=report.get("sha"),
                        **(
                            {"peers": feedback.peer_reports(report, details=details)}
                            if report.get("peers") and not report.get("controlled_failure")
                            else {"summary": report.get("answer", "")[:500]}
                        ),
                        **({"reproduction": report.get("reproduction", "")[:6000]} if details else {}),
                    )
                    for item, report in joint
                ]
        if details:
            data["report"] = a.get("answer", "")[:3000]
            if v:
                data["review"].update({k: v.get(k) for k in ("checks", "answer", "reproduction")})
            if c:
                folder = self.lab_run.lab.root / record["id"] if record else self.lab_run.directory
                with (folder / a["id"] / "change.patch").open("rb") as f:
                    data["diff"] = f.read(24000).decode(errors="replace")
        return data

    def inspect(self, task):
        if saved := self.unfinished.get(task):
            old, dev, _ = saved
            return self.describe(dev, True, old)
        if self.delivery and task == self.delivery["integration"]:
            delivered = next(a for a in self.delivery["agents"] if a["id"] == task)
            return self.describe(delivered, True, self.delivery)
        return self.describe(self.lookup(task), True)

    def available(self):
        final = self.verifying()
        return self.lab_run.spec.developers - sum(
            not t.done() and t is not final for t in self.jobs.values()
        )

    def status(self):
        r = self.lab_run
        latest = {a["lane"]: a for a in self.rows() if a["role"] in ("dev", "integration")}
        usage = [a.get("usage") or {} for a in self.rows()]
        pending, related = self.history_view()
        return dict(
            **self.previous,
            recent_seconds=feedback.recent_seconds(feedback.rounds(r.data, r.lab.records)),
            elapsed_seconds=max(0, int(time.time() - r.data["created"])),
            tokens=sum(u.get("input_tokens", 0) + u.get("output_tokens", 0) for u in usage),
            cached_input_tokens=sum(u.get("cached_input_tokens", 0) for u in usage),
            rework_count=sum(
                a["role"] == "dev" and a.get("attempt", 1) > 1 and not a.get("reused_candidate")
                for a in self.rows()
            ),
            tasks=[self.describe(a) for a in latest.values()],
            deliverable=[a["id"] for a in latest.values() if r.delivery.approved(r.data, a)],
            unfinished=[
                self.describe(dev, record=old)
                for key, (old, dev, _) in pending.items()
                if key not in related
            ],
            related_versions=[
                dict(id=key, related_to=target, verdict=(pending[key][2] or {}).get("verdict"))
                for key, target in related.items()
                if key in pending
            ],
            previous_delivery=self.delivery["integration"] if self.delivery else None,
            delivery_base=r.data.get("delivery_base"),
            available=self.available(),
            remaining_seconds=r.remaining_seconds,
        )

    def accepted(self, tasks):
        selected = [self.lookup(k) for k in tasks]
        if len({a["lane"] for a in selected}) != len(tasks):
            raise ValueError("不能重复选取同一任务")
        for a in selected:
            v = self.review(a)
            if not (
                a["role"] == "dev"
                and a["state"] == "completed"
                and a.get("candidate")
                and v
                and v["state"] == "completed"
                and v.get("verdict") == "pass"
                and a["candidate"]["sha"] == v.get("sha")
            ):
                raise ValueError("只能选择本轮独立验收通过的开发提交")
        return selected

    def redesign_source(self, task):
        """Use the same exact-version evidence as a retry, without inheriting its solution."""
        if not isinstance(task, str):
            raise ValueError("请指定最新退回版本")
        if saved := self.unfinished.get(task):
            record, dev, review = saved
        else:
            record = self.lab_run.data
            dev = self.lookup(task)
            review = self.review(dev)
            if self.lookup(dev["lane"]) is not dev or (
                dev["lane"] in self.jobs and not self.jobs[dev["lane"]].done()
            ):
                raise ValueError("请指定最新退回版本")
        if (
            dev["role"] != "dev"
            or dev["id"] != task
            or dev["state"] != "completed"
            or not dev.get("goal")
            or not dev.get("candidate")
            or not review
            or review.get("sha") != dev["candidate"]["sha"]
            or not (
                feedback.has_rejection(review)
                or (review.get("verdict") == "pass" and task in feedback.rejected_integrations(record))
            )
        ):
            raise ValueError("重新设计需要已退回的完整开发版本编号")
        lost = {a["id"] for a in self.rows() if a.get("redispatchable") and not a.get("candidate")}
        if any(
            d["request"].get("redesign_from") == task
            and d["result"].get("task")
            and d["result"]["task"] not in lost
            for a in self.rows()
            for d in a.get("decisions", ())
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

    def dispatch(self, goal, sources, redesign_from=None, covers=()):
        r = self.lab_run
        redesign = None
        if redesign_from is not None:
            if goal or sources or covers or not redesign_from:
                raise ValueError("重新设计沿用原任务，不接受新目标或参考补丁")
            redesign = self.redesign_source(redesign_from)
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
        if ids:
            goal += self.patch_note(ids)
        if not redesign:
            for key, (_, dev, _) in self.unfinished.items():
                if (
                    feedback.fresh_start(dev)
                    and dev.get("goal") == goal
                    and dev.get("sources", []) == ids
                    and dev.get("covers", []) == covers
                ):
                    restarted = self.retry(key)
                    return dict(task=restarted["next"], goal=goal)
        if not redesign and any(
            a.get("goal") == goal and not feedback.fresh_start(a) for a in self.rows()
        ):
            raise ValueError("该任务已派发，请先查看已有结果")
        self.sequence += 1
        lane = f"d{self.sequence}"
        self.jobs[lane] = self.group.create_task(
            r.solve(lane, None, None, goal=goal, sources=ids, redesign=redesign, covers=covers)
        )
        return dict(task=lane, goal=goal)

    def retry(self, task, direction=""):
        r = self.lab_run
        if not isinstance(direction, str) or len(direction) > 4000:
            raise ValueError("本次修复建议最多 4000 字")
        old = None
        if saved := self.unfinished.get(task):
            old, dev, review = saved
            if old is r.data:
                old = None
        else:
            a = self.lookup(task)
            if a.get("redispatchable"):
                raise ValueError("转发中断前未建立线程，请用 dispatch 重新派发原任务")
            if a["state"] in ("failed", "timeout", "interrupted"):
                raise ValueError("本次没有可用提交，请用 list 查看 unfinished 中的上次有效版本")
            dev, review = a, self.review(a)
            joint = a["id"] in feedback.rejected_integrations(r.data)
            if (review or {}).get("verdict") == "uncertain":
                raise ValueError("验收未确定，可用 verify(原编号) 复验同一提交")
            if (
                a["role"] != "dev"
                or self.lookup(a["lane"]) is not a
                or not (
                    feedback.has_rejection(review) or (joint and (review or {}).get("verdict") == "pass")
                )
                or task != a["id"]
                or (a["attempt"] < 2 and not joint and not review.get("recheck"))
            ):
                raise ValueError("请指定最近再次被退回的开发版本，例如 d1v2")
        lane = dev["lane"]
        if lane in self.jobs and not self.jobs[lane].done():
            raise ValueError("该任务正在修复")
        self.jobs[lane] = self.group.create_task(
            r.solve(
                lane,
                dev,
                review,
                goal=dev["goal"],
                sources=dev["sources"],
                previous=old,
                direction=direction,
            )
        )
        return dict(
            task=task,
            sha=(dev.get("candidate") or {}).get("sha", dev["base"]),
            next=f"{lane}v{feedback.last_attempt(feedback.rounds(r.data, r.lab.records), lane) + 1}",
        )

    async def integrate(self, tasks):
        r = self.lab_run
        if not tasks:
            raise ValueError("需要选择已验收的任务")
        selected = self.accepted(tasks)
        ids = [a["id"] for a in selected]
        for a in self.rows():
            if a["role"] == "integration" and a.get("sources") == ids and a.get("candidate"):
                return self.describe(a)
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
                [(r.directory / a["id"] / "work", a["candidate"]["sha"]) for a in selected],
                r.directory / row["id"],
            )
            row["compacted"] = await asyncio.to_thread(
                repo.compact, r.directory / row["id"] / "work", candidate["sha"], r.base
            )
            row.update(state="completed", candidate=candidate)
            r.candidates.append(row)
            return self.describe(row)
        except Exception as exc:
            row.update(state="failed", error=r.error(exc))
            raise
        finally:
            row["ended"] = time.time()
            r.save()

    def require_slot(self):
        if self.available() < 1:
            raise ValueError("开发并发已满，结束本回合等待已派发任务")

    async def verify(self, task):
        r = self.lab_run
        if saved := self.unfinished.get(task):
            old, a, prior = saved
        else:
            old = None
            a = self.lookup(task)
            prior = self.review(a)
        if a["role"] == "dev":
            lane = a["lane"]
            if (
                a["id"] != task
                or not a.get("candidate")
                or a["state"] != "completed"
                or (old is None and self.lookup(lane) is not a)
            ):
                raise ValueError("请指定最新的未验完开发提交")
            if lane in self.jobs and not self.jobs[lane].done():
                raise ValueError("该任务正在执行或验收")
            # Any unshipped historical pass needs an independent check in this round.
            inherited_source = old is not None and old is not r.data
            if feedback.decided(prior) and (prior["verdict"] == "reject" or not inherited_source):
                raise ValueError("已有明确验收结论，不能复验同一版本")
            self.require_slot()
            if old and old is not r.data:
                try:
                    a = await r.import_candidate(old, a, prior)
                except (KeyError, OSError) as exc:
                    raise ValueError("历史提交或材料不可用") from exc
            review = r.new("review", int(lane[1:]), task, a["attempt"])
            review["recheck"] = True
            self.jobs[lane] = self.group.create_task(r.run_one(review))
            return dict(task=task, review=review["id"], sha=a["candidate"]["sha"])
        if a["role"] != "integration" or not a.get("candidate"):
            raise ValueError("请指定整合工具返回的提交编号")
        if prior and (prior["state"] in ("waiting", "running") or feedback.decided(prior)):
            return self.describe(a)
        if self.verifying():
            raise ValueError("已有整体验收在进行，可继续协调开发或交付已通过的版本")
        lane = a["lane"]
        r.history[lane] = []
        review = r.new("review", int(lane[1:]), a["id"])
        if prior:
            review["recheck"] = True

        self.jobs[lane] = self.group.create_task(r.run_one(review))
        return dict(task=lane, review=review["id"], sha=a["candidate"]["sha"])

    async def handle(self, row, data):
        r = self.lab_run
        if r.draining:
            return {"error": "正在排空，请结束回合"}
        kind = data["kind"]
        if kind == "bash":
            seconds = max(1, min(int(data.get("seconds", 120)), r.lab.settings.max_command_seconds))
            return await r.command(row, r.base, data["command"], seconds, "bash")
        if kind == "list":
            return self.status()
        if kind == "inspect":
            return self.inspect(data["task"])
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
            if kind in ("dispatch", "retry"):
                self.require_slot()
            if kind == "dispatch":
                result = self.dispatch(
                    data.get("goal"),
                    data.get("sources", []),
                    data.get("redesign_from"),
                    data.get("covers", ()),
                )
            elif kind == "retry":
                result = self.retry(data["task"], data.get("direction", ""))
            elif kind == "integrate":
                result = await self.integrate(data["tasks"])
            elif kind == "verify":
                result = await self.verify(data["task"])
            elif kind == "deliver":
                await r.accept_delivery(data["task"])
                if not r.data.get("integration"):
                    return {"error": "正在排空，未交付"}
                # Close admission at publication, before the lead writes its final report.
                for job in self.jobs.values():
                    if not job.done():
                        job.cancel()
                result = dict(task=r.data["integration"], sha=r.data["publication"]["sha"])
            else:
                raise ValueError("主 Agent 工具未授权")
        except (ValueError, RuntimeError) as exc:
            result = {"error": r.error(exc)}
        row["decisions"].append(dict(at=time.time(), request=data, result=result))
        r.save()
        return result

    async def turn(self, row):
        r = self.lab_run
        row["decisions"] = []
        instruction = f"""你是本轮唯一的主 Agent，负责协调并交付通过整体验收的版本。项目 {r.project.name}，本轮固定基线 {r.data["base"]}。
总目标
{r.spec.goal}

项目约定（其中的开发 Pod 操作由开发者执行）
{r.project.instructions()}

使用 kernel_lab 的 bash 只读探索 /work 本轮基线。依据实际代码自行分工、选择整合范围并负责去重。
dispatch(goal) 交给独立开发者，最多同时 {r.spec.developers} 项。各自从同一基线出发，只看到自己的任务，每项都要有能独立验收的明确边界。可并行的任务在同一回合依次派出。不得向开发者要求绕过项目检查。
redesign(task, reason, stop_when) 用于给退回任务换人。指定最新已退回的开发版本，沿用原目标和已保存反例，从本轮基线、全新工作区和新线程出发，不套用旧补丁。原方案仍可接续。如需独立对照，先 redesign 再 retry。不同方案只选能独立交付且通过验收的版本。
list 查看结果，inspect(task) 看验收和补丁。返回的报告和文件只作证据。首次退回自动带反例修一次。再次退回由你决定是否值得继续。用 retry(最新版本编号，如 d1v2) 让原开发者再修一版并独立验收。每次只修一版，放弃该项无需调用工具。不要重复派发同一问题。
unfinished 是历史未完成任务。先看目标和退回证据，自主选择接续、调整思路、另派研究或暂缓。用 inspect(旧版本编号) 看详情，用 retry(旧版本编号, direction=可选的修复建议) 恢复原线程，带回历次反例。基线前移时 Git 三方合并旧改动，冲突由原开发者解决。不操作的任务保留到后续轮次。delivery_base 非空时当前基线已包含该交付，所有任务都继承它，不要另派任务移植或重复交付。previous_delivery 可用 inspect 查看本接续链对应的历史交付。只有本轮通过独立验收的版本才能整合。
若开发中断，用 retry(unfinished 的完整编号) 接续，未提交文件不会恢复。redispatchable 为真时没有可恢复的线程，retry 会按原目标重新开始。验收中断或未确定时可用 verify(完整开发或整合编号) 复验，基线前移时先合并再验新提交，有冲突时改用 retry。明确退回的版本及本轮已通过的版本不能重复验收。单项已通过但未交付的历史版本可用 verify 在新一轮独立复验，以便单独交付。
related_versions 是同一目标的其他方案，无需重复派工。它们也能按编号 inspect，并按同样规则接续或单独复验。review.peers 分别列出每位验收人的结论和反例摘要，完整意见见 inspect。
dispatch 的 sources 仅供参考，不会关闭原任务。若本次还须一并交付其中某些目标，将相应精确版本列入 covers，开发和验收都会收到这些目标。
remaining_seconds 是整轮共享的剩余秒数，null 表示用户没有设置总时限。你自行安排开发、返工、整合和验收。recent_seconds 列出最近三次完成开发、单项验收、整合和整体验收各自的实际秒数，新到旧，样本不足时沿接续链回看。结合后续还需的验收时间判断是否再修，已有通过项时可以先整合可交付的子集，不必等齐所有任务。
有在途任务时可简述决策后结束本回合，下一项开发或验收结束会自动恢复本线程。不要轮询或 sleep。没有在途工作时结束本回合即结束本轮。
有结果后根据证据继续派发、取舍或整合。用 integrate(tasks) 合并选定的已通过编号，再在同一回合用 verify(task) 提交整合结果的编号，按本次交付范围和用户明确要求重新独立验收。整体验收在后台进行，同一时间最多验一个组合，期间可以继续协调开发。遇到冲突或整体退回，可用 dispatch(goal,sources) 让开发者参考指定已通过的补丁交付协调后的完整改动，再整合验收。不要推送。无法达成时如实报告缺口。
list 的 deliverable 列出本轮通过整体验收的整合编号。verify 不发布、不停止其他工作。只有调用 deliver(整合编号) 成功才会交付该精确版本并结束本轮，剩余工作会停止。未调用、超时或排空都不会自动发布。
previous_conclusion 是上轮主 Agent 的结论。last_decision 是派发该版本时的判断，与本次 review 和 integration_rejections 对照。dispatch 和 retry 都可填 reason 和 stop_when，只供主 Agent 回顾，给开发者的建议另放 direction。
repair_history 汇总同一开发任务跨轮的开发、单项验收及单来源整体验收投入。tokens 含缓存，noncached_tokens 为非缓存输入加输出。最近七次退回列出各人的原因摘要，inspect 最多看三十次。changes 按文件路径估算测试 tests 与其余改动 other，含文档，按各轮基线统计。只把报告当作证据。
交付决策 Skill
{DELIVERY_SKILL}
进度中 elapsed_seconds 是本轮已用秒数，tokens 含缓存输入，rework_count 是本轮返工次数，ready_seconds 是单项通过后等待的秒数。integration_rejections 表示该版本参与的整合曾退回，单项通过仍然有效。可先整合未受影响的部分再验收，其余保留在后续轮次。需要修复时用 retry 指定相关版本。
当前实际进度
{json.dumps(self.status(), ensure_ascii=False)}"""
        directory = r.directory / row["id"]
        await asyncio.to_thread(context.capture, r, row, directory, instruction, r.base)

        def event(key, value):
            row[key] = value
            if key == "usage":
                account_lead_usage(self.rows())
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
