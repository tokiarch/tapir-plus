"""One real server over stdio, shared by all tests of a file because starting it takes seconds."""

import asyncio
import sys
import threading

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


class SharedServer:
    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.ready = threading.Event()
        self.stop = asyncio.Event()
        self.running = asyncio.run_coroutine_threadsafe(self._serve(), self.loop)
        while not self.ready.wait(0.2):
            if self.running.done():
                self.running.result()

    async def _serve(self) -> None:
        arguments = ["-m", "tapir_plus.server", "--async-threshold-seconds", "1"]
        parameters = StdioServerParameters(command=sys.executable, args=arguments)
        async with stdio_client(parameters) as streams, ClientSession(*streams) as self.session:
            self.started = await self.session.initialize()
            self.ready.set()
            await self.stop.wait()

    def run(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(120)

    def close(self) -> None:
        self.loop.call_soon_threadsafe(self.stop.set)
        self.running.result(30)

    def call(self, *requests):
        """Call tools one after another and return their results, waiting for jobs."""
        return [self.run(self._finish(name, arguments)) for name, arguments in requests]

    def call_together(self, *requests):
        async def together():
            return await asyncio.gather(*(self._finish(name, arguments) for name, arguments in requests))

        return self.run(together())

    async def _finish(self, name, arguments):
        answer = await self.session.call_tool(name, arguments)
        while name != "archicad_get_job" and (answer.structured_content or {}).get("status") == "running":
            job = await self.session.call_tool("archicad_get_job", {"job_handle": answer.structured_content["jobHandle"]})
            if job.structured_content["status"] != "running":
                job.structured_content = job.structured_content.get("result")
                return job
        return answer
