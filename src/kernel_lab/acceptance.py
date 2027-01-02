"""One independent checkout and verdict per submitted revision, with round-local baselines."""

import asyncio
import json
import shutil
import time
from contextlib import AsyncExitStack

from . import (
    agent,
    check_cache,
    context,
    continuation,
    failure_control,
    feedback,
    local_inputs,
    pods,
    repo,
    review_findings,
    review_flow,
    reviews,
    samples,
    sessions,
    task_review,
    verification,
)
from .inputs import shared_volumes
from .records import PENDING, now


def incomplete_check(result):
    return bool(
        result.get("error") or result.get("timeout") or result.get("exit") in (125, 126, 127, None)
    )


class Acceptance:
    def __init__(self, run):
        self.run = run
        self.baselines = {}
        self.verification = asyncio.Lock()

    async def review(self, row):
        reviews.validate_request(row.get("reviewers"))
        async with self.run.workspaces.review(self.run, row):
            await self._review(row)

    def task(self, row):
        if not row.get("integrated"):
            return self.run.workspaces.tasks.get(row["lane"])

    def identify(self, row, info, roles):
        task = self.task(row)
        if task:
            task.identify(info, roles)
        else:
            self.run.check_pod(info)

    async def _review(self, row):
        run = self.run
        if run.project.pod_development and not run.data["replay"]:
            started = time.monotonic()
            if run.projection and run.projection.fixed_dependencies:
                # This path consumes Git objects and the pinned read-only dependency
                # image. No data from the host's mutable submodule or LFS paths is used.
                row["input_check"] = dict(
                    source="oci", image=run.projection.inputs.image_inputs.base, lfs_bytes=0
                )
            else:
                async with self.verification:
                    count = await asyncio.to_thread(repo.verify_inputs, run.base, run.mounts)
                row["input_check"] = dict(source="host", lfs_bytes=count)
            row["input_check"]["seconds"] = time.monotonic() - started
        candidate = run.candidate(row["candidate_of"])["candidate"]
        row["sha"] = candidate["sha"]
        origin = run.source / row["candidate_of"] / "work"
        if repo.revision(origin) != row["sha"] or repo.revision(run.base) != row["base"]:
            raise RuntimeError("源码提交与记录不一致")
        original = run.lab.records[run.data["replay"]["run"]] if run.data["replay"] else run.data
        if (
            not (run.data.get("replay") or {}).get("blind")
            and (source := reviews.single_source(original, row))
            and source.get("feedback")
        ):
            # The integration has its own lane. Restore the exact candidate's
            # verified counterexamples for both the full check and its reviewer.
            run.history[row["lane"]] = await asyncio.to_thread(continuation.read_history, run, source)
        work = run.directory / row["id"] / "work"
        await asyncio.to_thread(repo.branch, origin, work)
        try:
            async with AsyncExitStack() as stack:
                await self.verify_candidate(row, work, stack)
                if row.get("verdict") == "reject":
                    row["probe_hashes"] = feedback.evidence(run.directory, row)[0]["files"]
        finally:
            if row.get("executor"):
                row["executor"].setdefault("released", now())
            for command in row["commands"]:
                if command["state"] in PENDING:
                    command.update(state="interrupted", ended=now())
            # Reviewers only ever see this disposable checkout read-only. Evidence lives in /out.
            paths = [work]
            if run.projection:
                paths.insert(0, run.projection.root / row["id"])
            for path in paths:
                try:
                    await asyncio.to_thread(shutil.rmtree, path)
                except FileNotFoundError:
                    if path.exists():
                        row.setdefault("cleanup_errors", []).append(f"{path.name} 清理不完整")
                except OSError as exc:
                    row.setdefault("cleanup_errors", []).append(run.error(exc))

    async def baseline(self, row, name, cmd, kind):
        run = self.run
        # An optional suite can choose different probes using LAB_CANDIDATE.
        lane = (
            tuple(row.get("source_lanes") or [row["lane"]])
            if kind == "verify" and run.spec.check_suite in run.project.pod_check.lane_suites
            else None
        )
        key = (kind, name, cmd, lane)
        share = kind != "verify" or run.project.pod_check.reuse_test_results
        cached = self.baselines.get(key) if share else None
        if cached and cached[1].done() and (library := cached[1].result().get("library")):
            path = run.projection.root / library["path"]
            if not await asyncio.to_thread(check_cache.matches, path, library["sha256"]):
                if self.baselines.get(key) is cached:
                    self.baselines.pop(key)
        if share and key in self.baselines:
            origin, result = self.baselines[key]
            row.setdefault("baseline_sources", {})[name] = origin
            run.save()
            return await asyncio.shield(result)

        result = asyncio.get_running_loop().create_future()
        source = {"agent": row["id"], "command": len(row["commands"]) + 1}
        if share:
            self.baselines[key] = source, result
        try:
            for _ in range(2):
                source["command"] = len(row["commands"]) + 1
                value = await run.command(
                    row,
                    run.base,
                    cmd,
                    run.lab.settings.max_command_seconds,
                    kind,
                    label=name + " · base",
                )
                if not value.get("startup_failed") or run.draining:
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
        run = self.run
        directory = run.directory / row["id"]
        actor = member or row
        output = directory
        if member:
            output = directory / f"p{member['index']}"
            output.mkdir()
        executor = run.lab.settings.executor
        pod = pods.target(actor["executor"])
        flow = result if isinstance(result, review_flow.Flow) else None
        instruction = (
            agent.prepare_review(run.project, run.spec, row, member)
            if flow
            else agent.pod_review_prompt(run.project, run.spec, row, result, member)
        )
        instruction += feedback.message(run.history[row["lane"]], review=True) + sessions.time_hint(run)
        await asyncio.to_thread(
            context.capture,
            run,
            row,
            output,
            instruction,
            run.source / row["candidate_of"] / "work",
            actor=actor,
        )
        task = self.task(row)
        connection = task.reviewer(actor["executor"]) if task else verification.reviewer(executor, pod)
        async with connection as (url, forward, token):

            async def turn(text, *, final):
                resume = actor.get("thread")
                return await pods.watch_forward(
                    forward,
                    run.server.develop(
                        actor["id"],
                        url,
                        token,
                        run.choice(row),
                        text,
                        sessions.pod_events(run, row, directory, member),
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
            actor["attachment_error"] = run.error(exc)
        actor["archive"] = feedback.archive_receipt(output / "out", reproduction)
        if row.get("samples"):
            # The backing share can change even while a Pod has a read-only mount.
            await verification.checked(executor, pod, samples.command(), seconds=120)
            actor["samples_rechecked"] = now()
        return answer

    async def independent_review(self, row, result, team):
        run = self.run
        focus = agent.INTEGRATION_FOCUS if row.get("integrated") else agent.REVIEW_FOCUS
        if prior := reviews.reusable(run.data, row):
            row["reused_review"] = prior["id"]
            team.add_coverage(reviews.coverage(prior), run.directory)
            focus = agent.SINGLE_SOURCE_FOCUS
        member = dict(
            id=f"{row['id']}-p1",
            index=1,
            focus=focus,
            state="waiting",
            verdict="uncertain",
            requested=row["requested"],
        )
        # Keep the existing receipt and attachment format for replay and continuation.
        row["peers"] = [member]
        await self.run_reviewer(row, result, team, member)
        return dict(
            verdict=member["verdict"],
            summary=member.get("answer", ""),
            reproduction=member.get("reproduction", ""),
        )

    async def run_reviewer(self, row, result, team, member):
        run = self.run

        def started(info):
            if isinstance(result, review_flow.Flow):
                result.register(info)
            else:
                self.identify(row, info, ("reviewer",))
            member["executor"] = info
            run.save()

        try:
            async with run.slots, run.lab.slots:
                if run.draining:
                    member.update(state="skipped", answer="正在排空")
                    return
                member.update(state="running", started=now())
                reader = result.reader() if isinstance(result, review_flow.Flow) else team
                async with reader.member(run.remaining_seconds, started):
                    if run.draining:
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
                            report["summary"] = "未取得本人独立探针的成功执行记录。" + report["summary"]
                        first = member["phases"][1]["first_command"]
                        commands = [c for c in commands if c["id"] >= first]
                    if not commands or (
                        verdict == "pass" and not any(c.get("exit") == 0 for c in commands)
                    ):
                        raise ValueError("缺少该验收人独立执行的命令回执")
                    if cases := review_findings.collect(report, row, run.history.get(row["lane"], ())):
                        member["counterexamples"] = cases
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
            member.update(state="failed", error=run.error(exc))
            if member["verdict"] != "reject":
                member.update(verdict="uncertain", answer=member["error"])
        finally:
            member["ended"] = now()
            if member.get("executor"):
                member["executor"]["released"] = member["ended"]
            run.save()

    async def controlled_command(self, row, source, cmd, meta, stack, keep, library, team):
        """Preserve only the checked Pod for solo review, or release it before independent review."""
        result = await self.review_environment(
            row,
            source,
            keep if team else stack,
            meta,
            report_dir=self.run.directory / row["id"] / f"cmd-{meta['id']}-tests",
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
            "library",
            "artifact",
            "build_workspace",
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
            live = self.run.project.pod_check.live_checks
            executed = [(s["name"], live[s["name"]]) for s in fresh["stages"]]
            if not result.get("reused_check"):
                executed.insert(0, ("main", cmd))
            cmd = verification.script(executed)
        return result, cmd

    async def review_environment(
        self, row, source, owner, meta, *, report_dir=None, library=None, team=None
    ):
        run = self.run
        """Identical read-only inputs for operator checks and autonomous review."""
        check = run.project.pod_check
        is_base = source == run.base

        def on_start(info):
            self.identify(
                row, info, ("builder", "tests") if check and check.parallel_review else ("reviewer",)
            )
            if meta is not row:
                meta["executor"] = info
                meta["sandbox"] = info["sandbox"]
            if not is_base:
                row["executor"] = info
            if "local_inputs" in meta:
                meta["local_inputs"]["node"] = info["node"]
            run.save()

        inputs = {}
        if run.projection:
            volumes = await asyncio.to_thread(run.projection.verification, source, row["id"])
        else:
            volumes = shared_volumes(run.project)
            inputs["snapshot"] = run.project, source, run.base
        task = self.task(row)
        if task:
            volumes = await task_review.select(
                task,
                "baseline" if is_base else row["id"],
                run.data["base"] if is_base else row["sha"],
                meta,
            )
            inputs["task"] = task
        else:
            volumes = await owner.enter_async_context(
                local_inputs.localize(run.lab.settings.executor, run.projection, volumes, receipt=meta)
            )
        if not is_base:
            inputs["changes"] = await asyncio.to_thread(
                repo.changed_lines, source, run.data["base"], row["sha"]
            )
            inputs["patch"] = await asyncio.to_thread(
                repo.git,
                source,
                "diff",
                "--no-renames",
                "--no-ext-diff",
                "--no-textconv",
                "--binary",
                run.data["base"],
                row["sha"],
                "--",
                binary=True,
            )
            inputs["attachments"] = continuation.attachments(run, row, run.history[row["lane"]])
            if row.get("samples"):
                inputs["manifest"] = row["samples"]
            if (
                check
                and (team or check.compare_failures)
                and row["checks"][-1]["base"] == 0
                and not row["checks"][-1].get("baseline_timing_error")
            ):
                inputs["origin"] = dict(review=row["id"], command=meta["id"])
        lanes = row.get("source_lanes") or [row["lane"]]
        numbered = check and run.spec.check_suite in check.lane_suites
        candidate = lanes[0] if not is_base or numbered else "base"
        if check:
            meta["test_lanes"] = lanes if numbered else []
            inputs["steps"] = run.check_steps
            inputs["suite_lanes"] = lanes if numbered else ()
        result = await verification.run(
            run.lab.settings.development_settings(run.project),
            check,
            run.projection,
            volumes,
            candidate,
            revision=run.data["base"] if is_base else row["sha"],
            live=None if is_base else owner,
            team=team,
            workspaces=run.workspaces,
            build_lane=lanes[0] if len(lanes) == 1 else "integration",
            integrated=bool(row.get("integrated")),
            ttl=run.remaining_seconds,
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
            and not run.draining
            and (cases := failure_control.selection(result))
        ):
            # Release the failed builder and pending reviewer. Reuse the
            # controlled check's existing slot for the diagnostic, never a developer Pod.
            if team:
                await owner.aclose()
            result["executor"]["released"] = now()
            item = dict(id="control-0", role="control", index=0, queued=now(), state="waiting")

            def capture(info):
                self.identify(row, info, ("tests",))
                item.update(state="running", executor=info)
                row.setdefault("auxiliary", []).append(item)
                run.save()

            try:
                await verification.compare_baseline(
                    run.lab.settings.development_settings(run.project),
                    check,
                    run.projection,
                    result,
                    cases,
                    report_dir / "baseline",
                    inputs["origin"],
                    ttl=run.remaining_seconds,
                    on_start=capture,
                    task=task,
                    stopped=lambda: run.draining or bool(run.data.get("integration")),
                )
                item["state"] = "failed" if result["failure_control"].get("error") else "completed"
            finally:
                if "executor" in item:
                    item["ended"] = item["executor"]["released"] = now()
                    if item["state"] == "running":
                        item["state"] = "interrupted"
                    run.save()
        return result

    async def verify_candidate(self, row, work, stack):
        run = self.run
        row["checks"] = []
        team = None
        tasks = [(name, command, "check") for name, command in run.project.checks.items()]
        if run.project.pod_check:
            tasks = [("Pod · 受控测试", run.project.pod_check.command, "verify")]
            if run.project.pod_check.parallel_review:
                team = verification.ReviewTeam()
                if run.project.pod_check.phased_review and len(row.get("source_lanes", [])) > 1:
                    team.flow = review_flow.Flow(run, row)
        for name, cmd, kind in tasks:
            if run.draining:
                return
            base = await self.baseline(row, name, cmd, kind)
            check = {"name": name, "base": base.get("exit"), "candidate": None}
            if base.get("timing_error"):
                check["baseline_timing_error"] = True
            row["checks"].append(check)
            if run.draining:
                return
            if kind == "verify" and (
                incomplete_check(base)
                or (run.project.pod_check.baseline_library and not base.get("library"))
            ):
                check["incomplete"] = True
                row.update(
                    verdict="uncertain",
                    answer="基线检查未完成，无法验收。"
                    + (base.get("error") or base.get("output", ""))[-1200:],
                )
                return
            result = await run.command(
                row,
                work,
                cmd,
                run.lab.settings.max_command_seconds,
                kind,
                label=name + " · candidate",
                keep=stack,
                team=team,
                library=base.get("library"),
            )
            check["candidate"] = result.get("exit")
            if incomplete_check(base) or incomplete_check(result):
                check["incomplete"] = True
            if run.draining:
                return
            if kind == "verify" and (check.get("incomplete") or result["exit"] != 0):
                detail = result.get("error") or result.get("output", "")
                failed = "候选受控测试"
                if fresh := result.get("live_checks"):
                    name = fresh["stages"][-1]["name"]
                    failed = f"实时测试 {name}"
                    cmd = run.project.pod_check.live_checks[name]
                row.update(
                    verdict="uncertain" if check.get("incomplete") else "reject",
                    controlled_failure=True,
                    answer=f"{failed}未通过，退出码 {check['candidate']}。{failure_control.summary(result)}\n{detail[-2000:]}",
                    reproduction=cmd,
                )
                return
        if run.draining:
            return
        if team and team.flow and "pipeline" in row:
            answer = await team.flow.finish(result, team)
        elif team:
            answer = await self.independent_review(row, result, team)
        elif run.project.pod_check:
            answer = await self.pod_review(row, result)
        elif run.project.pod_development:
            await stack.enter_async_context(run.slots)
            await stack.enter_async_context(run.lab.slots)
            if run.draining:
                return
            result = await self.review_environment(row, work, stack, row)
            if run.draining:
                return
            answer = await self.pod_review(row, result)
        else:
            answer = json.loads(await sessions.local(run, row, work, row["sha"]))
        if answer.get("verdict") not in ("pass", "reject", "uncertain"):
            raise RuntimeError("验收结论格式不完整")
        if not team and answer.get("counterexamples"):
            row["counterexamples"] = review_findings.collect(
                answer, row, run.history.get(row["lane"], ())
            )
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
            if not tested or incomplete or run.draining
            else answer["verdict"]
        )
