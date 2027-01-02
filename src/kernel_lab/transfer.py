"""Retry only read-only Pod transfers. Never run a producer twice to repair a short read."""

import asyncio
import hashlib


class Interrupted(RuntimeError):
    """The transport closed without a remote command exit status."""


class Incomplete(ValueError):
    """A read did not match its producer's manifest."""


async def retry_read(receipt, label, operation, *args):
    async with asyncio.timeout(120):
        for attempt in range(3):
            if attempt:
                receipt.setdefault("transfer_retries", {})[label] = attempt
                await asyncio.sleep(0.25 * attempt)
            try:
                return await operation(*args)
            except (Interrupted, Incomplete, ConnectionError, TimeoutError):
                if attempt == 2:
                    raise


async def verified(files, path, digest, limit, receipt):
    """All attempts must satisfy the original manifest, including on a reconnect."""

    async def fetch():
        data = await files.read_bytes(path, range_header=f"bytes=0-{limit}")
        if len(data) > limit:
            raise ValueError("文件超限 " + path)
        if not data or hashlib.sha256(data).hexdigest() != digest:
            raise Incomplete("文件传输校验失败 " + path)
        return data

    return await retry_read(receipt, path, fetch)
