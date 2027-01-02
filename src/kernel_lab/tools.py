"""Small stdio bridge. A private socket determines the only workspace an agent can address."""

import asyncio
import json
import sys
from typing import Literal

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("kernel-lab", log_level="ERROR")


async def call(**request):
    reader, writer = await asyncio.open_unix_connection(sys.argv[1], limit=4 * 1024 * 1024)
    try:
        writer.write(json.dumps(request).encode() + b"\n")
        await writer.drain()
        return json.loads(await reader.readline())
    finally:
        writer.close()
        await writer.wait_closed()


@mcp.tool()
async def bash(command: str, seconds: int = 120) -> dict:
    """Run Bash in your private /work. Persistent /out, fresh /tmp, no network. Git metadata is read-only."""
    return await call(kind="bash", command=command, seconds=seconds)


@mcp.tool()
async def parallel(
    commands: list[str], seconds: int = 120, pool: bool = False, files: list[str] | None = None
) -> dict:
    """Run independent checks concurrently. Local default uses read-only /work and separate /out directories.
    If explicitly enabled, pool=true uses disposable OpenSandbox pods in /tmp with ONLY the specified
    relative regular files from /work (max 64 files, 8 MiB total). No project mounts or persisted writes in remote commands.
    """
    return await call(kind="parallel", commands=commands, seconds=seconds, pool=pool, files=files or [])


@mcp.tool()
async def focus(note: str = "") -> dict:
    """Read other developers' current subjects in this run. Optionally share a brief subject or finding."""
    return await call(kind="focus", note=note)


def lead_tools():
    """Install these capabilities only on the lead's private bridge."""
    mcp.remove_tool("focus")
    mcp.remove_tool("parallel")

    @mcp.tool()
    async def dispatch(
        goal: str,
        sources: list[str] | None = None,
        reviewers: Literal[0, 1] | None = None,
        covers: list[str] | None = None,
    ) -> dict:
        """Start an independent task with optional accepted patches in /out/d1.patch etc.
        Only list exact source IDs in covers if this task must also deliver their full goals.
        One independent reviewer checks the commit. Set reviewers=0 only to defer until verify.
        """
        return await call(
            kind="dispatch",
            goal=goal,
            sources=sources or [],
            reviewers=reviewers,
            covers=covers or [],
        )

    @mcp.tool()
    async def redesign(task: str, reviewers: Literal[0, 1] | None = None) -> dict:
        """Give an exact rejected version's goal and evidence to a fresh developer on this baseline.
        Review options are the same as dispatch. Does not transfer the rejected patch or thread.
        """
        return await call(kind="dispatch", redesign_from=task, reviewers=reviewers)

    @mcp.tool()
    async def retry(task: str, direction: str = "", reviewers: Literal[0, 1] | None = None) -> dict:
        """Resume the original thread for one revision of an exact unfinished or rejected ID.
        Optionally suggest a direction without changing the goal. Same review options as dispatch.
        """
        return await call(kind="retry", task=task, direction=direction, reviewers=reviewers)

    @mcp.tool(name="list")
    async def tasks() -> dict:
        """List current work, unfinished tasks and the last delivery. For each deliverable,
        delivery_coverage shows included task IDs and accepted tasks outside that version.
        integration_candidates compares unshipped passes, prior rejections and wait time.
        shared_paths shows file overlap. combinations reports joint outcomes, with individual
        failures only where the reviewer identified a source. A shared path is not a conflict.
        """
        return await call(kind="list")

    @mcp.tool()
    async def inspect(task: str) -> dict:
        """Read a task's report, checks, counterexamples, repair costs by version and bounded diff."""
        return await call(kind="inspect", task=task)

    @mcp.tool()
    async def integrate(tasks: list[str]) -> dict:
        """Merge selected independently accepted tasks in order in a private checkout."""
        return await call(kind="integrate", tasks=tasks)

    @mcp.tool()
    async def verify(task: str) -> dict:
        """Send a saved commit or integration to one independent reviewer without publishing.
        For an unshipped development commit in list().unfinished, including a prior pass,
        verify its exact ID to reuse the patch and review it on this round's baseline without
        starting development. Only current-round passes can be integrated.
        Can also check missing or uncertain reviews. Never reroll a rejection or a current pass.
        """
        return await call(kind="verify", task=task)

    @mcp.tool()
    async def publish(task: str) -> dict:
        """Deliver one exact approved integration to the private branch and KEEP working.
        Subsequent integrations must include all list().published.sources and pass independent review.
        """
        return await call(kind="publish", task=task)

    @mcp.tool()
    async def finish() -> dict:
        """End with the latest publication, stopping remaining work without publishing again."""
        return await call(kind="finish")

    @mcp.tool()
    async def deliver(task: str, finish: bool = True) -> dict:
        """Publish and end by default. With finish=False this is publish(task), keeping work active."""
        return await call(kind="deliver" if finish else "publish", task=task)


if __name__ == "__main__":
    if sys.argv[2:] == ["lead"]:
        lead_tools()
    mcp.run(transport="stdio")
