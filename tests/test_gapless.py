import asyncio
import contextlib
import copy
import sys
import unittest
from unittest.mock import AsyncMock, Mock, patch

from gapless import Lookahead, Prepared, PreparedDecoder, PrefixReader, reap
from routing import ManualSession
from worker import FRAME_BYTES, Worker


def selection(params="predicted"):
    return {"video_id": "Kf5pXDhx5Vc",
            "occurrence": {"playlist": "list", "index": 1},
            "context": {"ctt": "synthetic-token", "params": params}}


def decoder(data=b"", code=0):
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    reader.feed_eof()
    return Mock(stdout=reader, returncode=code, wait=AsyncMock(return_value=code))


class GaplessTests(unittest.IsolatedAsyncioTestCase):
    def fixture(self, *, manual=False, prefix=None):
        worker = Worker(Mock(), {"gapless_next_track": True,
                                 "routing_mode": "manual" if manual else "automatic"})
        worker.router = ManualSession("source") if manual else Mock(
            active=True, suspended=False, finish=AsyncMock(), claim=AsyncMock())
        worker.router.active = True
        worker.streaming.set()
        info = {"resolver": "sender", "duration": 100, "representation": "private-proof"}
        prepared = PreparedDecoder(decoder(b"B" * FRAME_BYTES * 3),
                                   b"B" * FRAME_BYTES if prefix is None else prefix)
        worker.lookahead.ready = Prepared(selection(), info, prepared,
                                          asyncio.get_running_loop().time())
        worker.lookahead.selection = selection()
        worker.handoff = (1, asyncio.Event())
        return worker, prepared

    async def cleanup(self, worker):
        worker.invalidate()
        await worker.stop_decoder()
        await worker.lookahead.close()
        await worker.resolver.close()

    async def test_prefix_pipe_order_and_partial_eof(self):
        reader = PrefixReader(b"abc", decoder(b"defgh").stdout)
        self.assertEqual(await reader.readexactly(2), b"ab")
        self.assertEqual(await reader.readexactly(5), b"cdefg")
        with self.assertRaises(asyncio.IncompleteReadError) as error:
            await reader.readexactly(3)
        self.assertEqual(error.exception.partial, b"h")

    async def test_real_backpressured_pipe_handoff_preserves_every_byte(self):
        data = bytes(range(256)) * 2048
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "import sys; sys.stdout.buffer.write(bytes(range(256))*2048)",
            stdout=asyncio.subprocess.PIPE, limit=1024)
        try:
            prefix = await proc.stdout.readexactly(192000)
            held = PreparedDecoder(proc, prefix)
            actual = bytearray()
            while chunk := await held.stdout.read(4800):
                actual.extend(chunk)
            self.assertEqual(bytes(actual), data)
            self.assertEqual(await proc.wait(), 0)
        finally:
            await reap(proc)

    async def test_selection_authorization_occurrence_expiry_and_health_gates(self):
        for change in ("video", "token", "missing_token", "index", "playlist", "expiry", "health",
                       "missing_representation"):
            with self.subTest(change=change):
                worker, held = self.fixture()
                target = selection("actual")
                if change == "video":
                    target["video_id"] = "enPg09IpUjU"
                elif change == "token":
                    target["context"]["ctt"] = "different"
                elif change == "missing_token":
                    del target["context"]["ctt"]
                elif change in ("index", "playlist"):
                    target["occurrence"][change] = "different"
                elif change == "expiry":
                    worker.lookahead.ready.created -= 121
                elif change == "health":
                    held.process.returncode = 1
                else:
                    del worker.lookahead.ready.info["representation"]
                self.assertIsNone(worker.lookahead.take(target))
                await self.cleanup(worker)

    async def test_promote_does_not_resolve_restart_capture_or_await_old_cache(self):
        for manual in (False, True):
            worker, held = self.fixture(manual=manual)
            worker.resolver.resolve = AsyncMock(side_effect=AssertionError("foreground resolution"))
            cache_closed, release = asyncio.Event(), asyncio.Event()

            async def close_cache():
                cache_closed.set()
                await release.wait()

            worker.media_buffer = Mock(close=AsyncMock(side_effect=close_cache))
            try:
                with patch("worker.emit"):
                    result = await asyncio.wait_for(worker.promote_next(selection(), 1, 0), 0.1)
                    self.assertTrue(result)
                    self.assertIs(worker.decoder, held)
                    self.assertEqual(worker.position, 0)
                    self.assertTrue(worker.streaming.is_set())
                    worker.resolver.resolve.assert_not_awaited()
                    await cache_closed.wait()
                    if not manual:
                        worker.router.claim.assert_not_called()
                        worker.router.finish.assert_not_called()
            finally:
                release.set()
                await self.cleanup(worker)

    async def test_nonzero_position_wrong_handoff_pause_and_takeover_cannot_promote(self):
        for change in ("position", "handoff", "paused", "takeover", "suspended", "capture"):
            with self.subTest(change=change):
                worker, _ = self.fixture()
                if change == "paused":
                    worker.paused = True
                elif change == "takeover":
                    worker.router.active = False
                elif change == "suspended":
                    worker.router.suspended = True
                elif change == "capture":
                    worker.streaming.clear()
                self.assertFalse(await worker.promote_next(
                    selection(), 2 if change == "handoff" else 1,
                    5 if change == "position" else 0))
                await self.cleanup(worker)

    async def test_stop_cancels_pending_handoff_and_discards_preparation(self):
        worker, _ = self.fixture()
        event = worker.handoff[1]
        with patch("worker.emit"):
            await worker.command("finish", {})
        self.assertTrue(event.is_set())
        self.assertIsNone(worker.lookahead.ready)
        self.assertFalse(await worker.promote_next(selection(), 1, 0))
        await self.cleanup(worker)

    async def test_only_matching_automatic_track_stop_preserves_handoff(self):
        worker, _ = self.fixture()
        await worker.command("track_stop", {"handoff_id": 1})
        self.assertIsNotNone(worker.lookahead.ready)
        await worker.command("track_stop", {})
        self.assertIsNone(worker.lookahead.ready)
        self.assertIsNone(worker.handoff)
        await self.cleanup(worker)

    async def test_params_only_validation_is_background_and_updates_fresh_url(self):
        worker, held = self.fixture()
        release, entered = asyncio.Event(), asyncio.Event()

        async def resolve(*_):
            entered.set()
            await release.wait()
            return {"representation": "private-proof", "url": "fresh-private-url"}

        worker.lookahead.resolver.resolve = AsyncMock(side_effect=resolve)
        try:
            with patch("worker.emit") as emit:
                self.assertTrue(await worker.promote_next(selection("actual"), 1, 0))
                await entered.wait()
                self.assertIs(worker.decoder, held)
                self.assertFalse(worker.validation_task.done())
                release.set()
                await worker.validation_task
                self.assertEqual(worker.info["url"], "fresh-private-url")
                self.assertIn("LOOKAHEAD_VALIDATED", [call.args[0] for call in emit.call_args_list])
                self.assertNotIn("synthetic-token", str(emit.call_args_list))
        finally:
            release.set()
            await self.cleanup(worker)

    async def test_background_mismatch_missing_evidence_and_failure_stop_provisional_audio(self):
        for result in ({"representation": "different"}, {}, RuntimeError("private upstream")):
            with self.subTest(result=type(result).__name__):
                worker, _ = self.fixture()
                worker.lookahead.resolver.resolve = (
                    AsyncMock(side_effect=result) if isinstance(result, Exception)
                    else AsyncMock(return_value=result))
                with patch("worker.emit") as emit:
                    self.assertTrue(await worker.promote_next(selection("actual"), 1, 0))
                    await worker.validation_task
                    self.assertIsNone(worker.decoder)
                    worker.router.finish.assert_awaited_once()
                    self.assertIn("PLAYBACK_ERROR", [call.args[0] for call in emit.call_args_list])
                    self.assertNotIn("private upstream", str(emit.call_args_list))
                await self.cleanup(worker)

    async def test_obsolete_background_validation_cannot_finish_new_owner(self):
        worker, _ = self.fixture()
        entered = asyncio.Event()

        async def resolve(*_):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return {"representation": "different"}

        worker.lookahead.resolver.resolve = AsyncMock(side_effect=resolve)
        self.assertTrue(await worker.promote_next(selection("actual"), 1, 0))
        task = worker.validation_task
        await entered.wait()
        worker.invalidate()
        worker.router.active = False
        await task
        worker.router.finish.assert_not_called()
        await self.cleanup(worker)

    async def test_pause_or_seek_cannot_cancel_required_validation_of_same_selection(self):
        worker, _ = self.fixture()
        entered, release = asyncio.Event(), asyncio.Event()

        async def resolve(*_):
            entered.set()
            await release.wait()
            return {"representation": "different"}

        worker.lookahead.resolver.resolve = AsyncMock(side_effect=resolve)
        with patch("worker.emit"):
            self.assertTrue(await worker.promote_next(selection("actual"), 1, 0))
            task = worker.validation_task
            await entered.wait()
            worker.invalidate(keep_selection=True)
            self.assertFalse(task.cancelled())
            release.set()
            await task
            worker.router.finish.assert_awaited_once()
        await self.cleanup(worker)

    async def test_failed_preparation_never_qualifies_and_handoff_timeout_is_bounded(self):
        worker, _ = self.fixture()
        worker.handoff = None
        with patch("worker.emit") as emit:
            result = await asyncio.wait_for(worker.join_next(b"A" * 100), 0.6)
            self.assertIsNone(result)
            self.assertIsNone(worker.handoff)
            self.assertIn("LOOKAHEAD_MISS", [call.args[0] for call in emit.call_args_list])
        await self.cleanup(worker)

        lookahead = Lookahead(AsyncMock(return_value=decoder(b"x" * 9600, code=1)), Mock())
        lookahead.resolver.resolve = AsyncMock(return_value={"resolver": "sender"})
        lookahead.update(selection())
        await lookahead.task
        self.assertIsNone(lookahead.ready)
        await lookahead.close()

    async def test_identical_observation_reuses_preparation_expired_observation_refreshes_it(self):
        lookahead = Lookahead(AsyncMock(side_effect=lambda *_: decoder(b"x" * 9600)), Mock())
        lookahead.resolver.resolve = AsyncMock(return_value={"resolver": "sender"})
        lookahead.update(selection())
        await lookahead.task
        first = lookahead.ready
        lookahead.update(selection())
        self.assertIs(lookahead.ready, first)
        first.created -= 121
        lookahead.update(selection())
        await lookahead.task
        self.assertIsNot(lookahead.ready, first)
        self.assertEqual(lookahead.resolver.resolve.await_count, 2)
        await lookahead.close()

    async def test_stream_joins_partial_frame_without_silence_or_capture_restart(self):
        for nonblocking in (False, True):
            with self.subTest(nonblocking=nonblocking):
                worker, held = self.fixture()
                worker.handoff = None
                worker.nonblocking_pcm = nonblocking
                old_tail = b"A" * 100
                worker.video_id = "enPg09IpUjU"
                worker.decoder = decoder(old_tail)
                worker.duration = 0
                feeds, promotions = [], []
                fed = asyncio.Event()
                capture = Mock(start=AsyncMock(), stop=AsyncMock())

                async def feed(pcm):
                    feeds.append(pcm)
                    if len(feeds) >= (4 if nonblocking else 3):
                        fed.set()

                capture.feed = AsyncMock(side_effect=feed)
                worker.client = Mock(create_source_capture=Mock(return_value=capture))

                def emit(event, **fields):
                    if event == "TRACK_ENDED":
                        promotions.append(asyncio.create_task(
                            worker.promote_next(selection(), fields["handoff_id"], 0)))

                with patch("worker.emit", side_effect=emit):
                    task = worker.capture_task = asyncio.create_task(worker.stream())
                    try:
                        await asyncio.wait_for(fed.wait(), 2)
                        joined = old_tail + b"B" * (FRAME_BYTES - len(old_tail))
                        index = feeds.index(joined)
                        self.assertTrue(all(frame == b"B" * FRAME_BYTES for frame in feeds[index + 1:]))
                        capture.start.assert_awaited_once()
                        capture.stop.assert_not_awaited()
                        self.assertIs(worker.decoder, held)
                    finally:
                        task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await task
                        await asyncio.gather(*promotions)
                        await self.cleanup(worker)

    async def test_preparation_bounds_short_tracks_and_cancellation_reaps_real_process(self):
        proc = None

        async def spawn(*_):
            nonlocal proc
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-c",
                "import os\nwhile True: os.write(1, bytes(4096))",
                stdout=asyncio.subprocess.PIPE, limit=1024)
            return proc

        lookahead = Lookahead(spawn, Mock(), seconds=1)
        lookahead.resolver.resolve = AsyncMock(return_value={"resolver": "sender"})
        try:
            lookahead.update(selection())
            await asyncio.wait_for(lookahead.task, 2)
            self.assertEqual(len(lookahead.ready.decoder.stdout.prefix), 192000)
            lookahead.clear()
            await lookahead.close()
            self.assertIsNotNone(proc.returncode)
        finally:
            if proc:
                await reap(proc)
            await lookahead.close()

        short = Lookahead(AsyncMock(return_value=decoder(b"x" * 9600)), Mock(), seconds=60)
        short.resolver.resolve = AsyncMock(return_value={"resolver": "sender"})
        short.update(selection())
        await short.task
        self.assertEqual(len(short.ready.decoder.stdout.prefix), 9600)
        await short.close()

    async def test_queue_edit_cancels_preparation_and_separates_credentials(self):
        entered, cancelled = asyncio.Event(), asyncio.Event()
        seen = []

        async def resolve(video, context):
            seen.append(copy.deepcopy(context))
            if len(seen) == 1:
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            return {"resolver": "sender"}

        lookahead = Lookahead(AsyncMock(return_value=decoder(b"x" * 9600)), Mock())
        lookahead.resolver.resolve = AsyncMock(side_effect=resolve)
        lookahead.update(selection())
        await entered.wait()
        updated = selection()
        updated["context"]["ctt"] = "another-token"
        lookahead.update(updated)
        await lookahead.task
        self.assertTrue(cancelled.is_set())
        self.assertEqual([c["ctt"] for c in seen], ["synthetic-token", "another-token"])
        self.assertEqual(lookahead.ready.selection, updated)
        await lookahead.close()

    async def test_incomplete_preparation_is_never_waited_on_by_take(self):
        entered = asyncio.Event()

        async def resolve(*_):
            entered.set()
            await asyncio.Event().wait()

        lookahead = Lookahead(Mock(), Mock())
        lookahead.resolver.resolve = AsyncMock(side_effect=resolve)
        lookahead.update(selection())
        await entered.wait()
        self.assertIsNone(lookahead.take(selection()))
        await lookahead.close()

    async def test_configuration_is_opt_in_and_strictly_bounded(self):
        self.assertIsNone(Worker(Mock(), {}).lookahead)
        for config in ({"gapless_next_track": "true"}, {"gapless_buffer_seconds": True},
                       {"gapless_buffer_seconds": 0}, {"gapless_buffer_seconds": 61}):
            with self.assertRaises(ValueError):
                Worker(Mock(), config)

    async def test_cancelling_incomplete_real_decoder_reaps_it(self):
        spawned = asyncio.Event()
        proc = None

        async def spawn(*_):
            nonlocal proc
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-c",
                "import os, signal; os.write(1, bytes(4096)); signal.pause()",
                stdout=asyncio.subprocess.PIPE)
            spawned.set()
            return proc

        lookahead = Lookahead(spawn, Mock())
        lookahead.resolver.resolve = AsyncMock(return_value={"resolver": "sender"})
        try:
            lookahead.update(selection())
            await asyncio.wait_for(spawned.wait(), 2)
            lookahead.clear()
            await asyncio.wait_for(lookahead.close(), 2)
            self.assertIsNone(lookahead.ready)
            self.assertIsNotNone(proc.returncode)
        finally:
            if proc:
                await reap(proc)
            await lookahead.close()

    async def test_interruption_after_promotion_cannot_join_old_track_tail(self):
        worker, _ = self.fixture()
        worker.handoff = None
        tasks = []

        async def promote_then_interrupt(handoff):
            self.assertTrue(await worker.promote_next(selection(), handoff, 0))
            worker.invalidate(keep_selection=True)

        def emit(event, **fields):
            if event == "TRACK_ENDED":
                tasks.append(asyncio.create_task(promote_then_interrupt(fields["handoff_id"])))

        with patch("worker.emit", side_effect=emit):
            self.assertIsNone(await worker.join_next(b"A" * 100))
            await asyncio.gather(*tasks)
        await self.cleanup(worker)

    async def test_live_disable_and_resize_preserve_current_decoder_and_validation(self):
        worker, held = self.fixture()
        entered, release = asyncio.Event(), asyncio.Event()

        async def resolve(*_):
            entered.set()
            await release.wait()
            return {"representation": "private-proof", "url": "fresh"}

        worker.lookahead.resolver.resolve = AsyncMock(side_effect=resolve)
        try:
            with patch("worker.emit"):
                await worker.promote_next(selection("actual"), 1, 0)
                validation = worker.validation_task
                await entered.wait()
                generation = worker.generation
                await worker.command("configure_playback", {
                    "stop_receiver_on_seek": False, "gapless_next_track": False,
                    "gapless_buffer_seconds": 30,
                })
                self.assertFalse(worker.gapless_enabled)
                self.assertIs(worker.decoder, held)
                self.assertEqual(worker.generation, generation)
                self.assertIs(worker.validation_task, validation)
                self.assertFalse(validation.cancelled())
                worker.router.finish.assert_not_awaited()
                release.set()
                await validation
                self.assertEqual(worker.info["url"], "fresh")
        finally:
            release.set()
            await self.cleanup(worker)

    async def test_live_enable_then_resize_discards_only_speculative_preparation(self):
        worker = Worker(Mock(), {})
        worker.router = Mock(active=True, suspended=False)
        current = worker.decoder = decoder(b"C" * FRAME_BYTES)
        worker.position, worker.duration = 20, 100
        with patch("worker.emit"):
            state = await worker.command("configure_playback", {
                "stop_receiver_on_seek": True, "gapless_next_track": True, "gapless_buffer_seconds": 15,
            })
            self.assertTrue(worker.gapless_enabled)
            self.assertEqual(worker.lookahead.seconds, 15)
            self.assertIn("playback_id", state)
            worker.lookahead.ready = Prepared(
                selection(), {}, PreparedDecoder(decoder(), b"B" * FRAME_BYTES),
                asyncio.get_running_loop().time())
            await worker.command("configure_playback", {
                "stop_receiver_on_seek": True, "gapless_next_track": True, "gapless_buffer_seconds": 30,
            })
            self.assertIsNone(worker.lookahead.ready)
            self.assertIs(worker.decoder, current)
            self.assertEqual(worker.position, 20)
            self.assertEqual(worker.lookahead.seconds, 30)
        await self.cleanup(worker)

    async def test_invalid_live_settings_are_atomic(self):
        worker, held = self.fixture()
        for changes in ({"gapless_next_track": "true"}, {"gapless_buffer_seconds": 0},
                        {"gapless_buffer_seconds": True}, {"gapless_buffer_seconds": 61},
                        {"stop_receiver_on_seek": None}):
            with self.assertRaises(ValueError):
                await worker.command("configure_playback", {
                    "stop_receiver_on_seek": True, "gapless_next_track": False,
                    "gapless_buffer_seconds": 30, **changes,
                })
            self.assertTrue(worker.gapless_enabled)
            self.assertIs(worker.lookahead.ready.decoder, held)
        await self.cleanup(worker)
