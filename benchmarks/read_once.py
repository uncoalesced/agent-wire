"""One cold agent-wire read in its own process. Prints {"ms", "text", "version"} as JSON.

Usage: python read_once.py URL [QUESTION MAX_TOKENS]. WIRE_HOME must be a fresh folder.
"""

import asyncio
import json
import sys
import time

import trafilatura  # noqa: F401 - loaded once per server, like the token table

from agent_wire import __version__
from agent_wire.compression.bm25_slicer import count_tokens
from agent_wire.server import Wire


async def main() -> None:
    url, question, budget = (*sys.argv[1:], None, None)[:3]
    count_tokens("x")  # the token table is loaded once per server, not once per page
    wire = Wire()
    extra = {"query": question, "max_tokens": int(budget)} if question else {}
    start = time.perf_counter()
    text = await wire.read(url, **extra)
    ms = (time.perf_counter() - start) * 1000
    await wire.close()
    sys.stdout.buffer.write(
        json.dumps({"ms": round(ms), "text": text, "version": __version__}).encode()
    )


asyncio.run(main())
