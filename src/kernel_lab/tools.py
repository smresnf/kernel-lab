"""Small stdio bridge. A private socket determines the only workspace an agent can address."""

import asyncio
import json
import sys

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
        reason: str = "",
        stop_when: str = "",
        covers: list[str] | None = None,
    ) -> dict:
        """Start an independent task with optional accepted patches in /out/d1.patch etc.
        Only list exact source IDs in covers if this task must also deliver their full goals.
        Supplying the same source versions in any order includes their joint rejection reports and files.
        """
        return await call(
            kind="dispatch",
            goal=goal,
            sources=sources or [],
            reason=reason,
            stop_when=stop_when,
            covers=covers or [],
        )

    @mcp.tool()
    async def redesign(task: str, reason: str, stop_when: str) -> dict:
        """Give an exact rejected version's goal and counterexamples to a fresh developer.
        Starts from the round baseline without the old patch or thread. Record why and when to stop.
        """
        return await call(kind="dispatch", redesign_from=task, reason=reason, stop_when=stop_when)

    @mcp.tool()
    async def retry(task: str, direction: str = "", reason: str = "", stop_when: str = "") -> dict:
        """Resume the original thread for one revision and review. Use an exact unfinished or rejected ID.
        Optionally suggest a direction to the developer without changing the acceptance goal.
        """
        return await call(
            kind="retry", task=task, direction=direction, reason=reason, stop_when=stop_when
        )

    @mcp.tool(name="list")
    async def tasks() -> dict:
        """List current work, unfinished previous tasks and the previous delivery, if any."""
        return await call(kind="list")

    @mcp.tool()
    async def inspect(task: str) -> dict:
        """Read a current or inherited task's report, review, checks and bounded diff, e.g. d1v2."""
        return await call(kind="inspect", task=task)

    @mcp.tool()
    async def integrate(tasks: list[str]) -> dict:
        """Merge selected independently accepted tasks in order in a private checkout."""
        return await call(kind="integrate", tasks=tasks)

    @mcp.tool()
    async def verify(task: str) -> dict:
        """Check an integration in the background without publishing, or recheck a dev commit
        with missing or uncertain review, or an accepted historical source of a rejected integration.
        Never reroll a rejected development version or a pass from this round.
        """
        return await call(kind="verify", task=task)

    @mcp.tool()
    async def deliver(task: str) -> dict:
        """Publish one exact integration ID from list().deliverable and end the round.
        Only this call advances the private delivery branch. It stops any remaining work.
        """
        return await call(kind="deliver", task=task)


if __name__ == "__main__":
    if sys.argv[2:] == ["lead"]:
        lead_tools()
    mcp.run(transport="stdio")
