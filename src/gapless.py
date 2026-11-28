"""One private, bounded, sender-authorized next-track preparation.

No disk cache, queue advancement, anonymous fallback, or foreground resolver use.
"""
import asyncio
import contextlib
from dataclasses import dataclass

from sender_resolver import SenderResolver

PCM_BYTES_PER_SECOND = 192000
MAX_AGE = 120


class PrefixReader:
    """Read a prepared prefix and then the SAME decoder pipe, without seeking."""
    def __init__(self, prefix, reader):
        self.prefix = prefix
        self.offset = 0
        self.reader = reader

    async def read(self, count=-1):
        if self.offset < len(self.prefix):
            end = len(self.prefix) if count < 0 else min(len(self.prefix), self.offset + count)
            data = self.prefix[self.offset:end]
            self.offset = end
            if end == len(self.prefix):
                self.prefix, self.offset = b"", 0
            return data
        return await self.reader.read(count)

    async def readexactly(self, count):
        prefix = await self.read(min(count, len(self.prefix) - self.offset)) if self.prefix else b""
        if len(prefix) == count:
            return prefix
        try:
            return prefix + await self.reader.readexactly(count - len(prefix))
        except asyncio.IncompleteReadError as error:
            raise asyncio.IncompleteReadError(prefix + error.partial, count) from None


class PreparedDecoder:
    def __init__(self, process, prefix):
        self.process = process
        self.stdout = PrefixReader(prefix, process.stdout)

    def __getattr__(self, name):
        return getattr(self.process, name)


async def reap(decoder):
    if decoder is None:
        return
    if decoder.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            decoder.terminate()

    async def drain():
        while await decoder.stdout.read(65536):
            pass
        await decoder.wait()

    try:
        await asyncio.wait_for(drain(), 3)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            decoder.kill()
        await drain()


@dataclass
class Prepared:
    selection: dict
    info: dict
    decoder: PreparedDecoder
    created: float


class Lookahead:
    def __init__(self, spawn, emit, seconds=60, *, verify_ssl=True):
        self.spawn, self.emit, self.seconds = spawn, emit, seconds
        self.resolver = SenderResolver(verify_ssl=verify_ssl)
        self.task = None
        self.selection = None
        self.ready = None
        self.tasks = set()

    def background(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    def clear(self):
        self.selection = None
        task, self.task = self.task, None
        if task and not task.done():
            task.cancel()
        ready, self.ready = self.ready, None
        if ready:
            self.background(reap(ready.decoder))

    def update(self, selection):
        if selection == self.selection:
            if self.task and not self.task.done():
                return
            if self.ready and self.fresh(self.ready):
                return
        self.clear()
        if not selection or not (selection.get("context") or {}).get("ctt"):
            return
        self.selection = selection
        self.task = self.background(self.prepare(selection))

    @staticmethod
    def fresh(entry):
        return asyncio.get_running_loop().time() - entry.created < MAX_AGE

    async def prepare(self, selection):
        decoder = None
        try:
            info = await self.resolver.resolve(selection["video_id"], selection["context"])
            if info.get("resolver") != "sender":
                return
            decoder = await self.spawn(info, 0)
            async with asyncio.timeout(20):
                try:
                    prefix = await decoder.stdout.readexactly(self.seconds * PCM_BYTES_PER_SECOND)
                except asyncio.IncompleteReadError as error:
                    prefix = error.partial
                    if await decoder.wait() != 0:
                        return
            # Promotion must have at least one complete capture frame ready.
            if len(prefix) < 4800 or len(prefix) % 4:
                return
            self.ready = Prepared(selection, info, PreparedDecoder(decoder, prefix),
                                  asyncio.get_running_loop().time())
            decoder = None
            self.emit("LOOKAHEAD_READY", buffered_bytes=len(prefix))
        except asyncio.CancelledError:
            raise
        except Exception:
            self.emit("LOOKAHEAD_UNAVAILABLE", reason="preparation_failed")
        finally:
            await reap(decoder)

    def take(self, selection):
        entry = self.ready
        if not entry or not self.fresh(entry) or entry.decoder.returncode not in (None, 0):
            return None
        old, new = entry.selection, selection
        a, b = old.get("context") or {}, new.get("context") or {}
        if (old["video_id"] != new["video_id"]
                or old.get("occurrence") != new.get("occurrence")
                or not a.get("ctt") or a["ctt"] != b.get("ctt")):
            return None
        # Params-only provisional playback is opt-in with this entire feature.
        # Without representation evidence, retain the ordinary resolution path.
        if a.get("params") != b.get("params") and not entry.info.get("representation"):
            return None
        self.ready = None
        self.selection = None
        return entry

    async def close(self):
        self.clear()
        while self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.resolver.close()
