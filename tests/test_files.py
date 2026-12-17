"""Checks for rare file problems; needs no ComfyUI or internet: python tests/test_files.py"""
import asyncio
import importlib
import os
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

from aiohttp import web
from aiohttp.resolver import ThreadedResolver

pause = asyncio.sleep  # the real one, also while worker's is replaced

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
folder_paths = types.ModuleType("folder_paths")  # a small stand-in for ComfyUI's own module
folder_paths.map_legacy = lambda name: {"unet": "diffusion_models", "clip": "text_encoders"}.get(name, name)
folder_paths.get_folder_paths = lambda kind: folder_paths.folder_names_and_paths[kind][0]
sys.modules["folder_paths"] = folder_paths
package = types.ModuleType("ccsd")
package.__path__ = [HERE]
sys.modules["ccsd"] = package
worker = importlib.import_module("ccsd.worker")
manager = importlib.import_module("ccsd.manager")

URL = "https://civitai.com/api/download/models/1"


async def Site_without_size(request, data):
    """The whole file, without saying its size."""
    reply = web.StreamResponse(status=200, headers={"ETag": '"v1"'})
    reply.enable_chunked_encoding()
    await reply.prepare(request)
    await reply.write(data)
    return reply


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.models = os.path.join(os.path.realpath(temp.name), "models")
        self.elsewhere = os.path.join(os.path.realpath(temp.name), "elsewhere")
        folder_paths.models_dir = self.models
        self.paths(checkpoints=["checkpoints"], diffusion_models=["unet", "diffusion_models"])
        self.folder = self.at("checkpoints")
        os.makedirs(self.folder)
        self.final = os.path.join(self.folder, "x.safetensors")

    def at(self, *names):
        return os.path.join(self.models, *names)

    def paths(self, **kinds):
        folder_paths.folder_names_and_paths = {k: ([self.at(*p.split("/")) for p in v], set()) for k, v in kinds.items()}

    def job(self, etag='"v1"', sha=None, **more):
        job = worker.Download({"id": "1", "url": URL, "filename": "x.safetensors", "directory": "checkpoints",
                               "final": self.final, **more}, lambda **_: None)
        job.where = {"at": URL, "total": 4, "ranges": True, "etag": etag, "sha": sha}
        return job

    async def serve(self, **pages):
        """A small site on this computer; returns what to clean up afterwards."""
        app = web.Application()
        for name, answer in pages.items():
            app.router.add_get("/" + name, answer)
        runner = web.AppRunner(app, shutdown_timeout=0)
        await runner.setup()
        place = web.TCPSite(runner, "127.0.0.1", 0)
        await place.start()
        self.address = f"http://127.0.0.1:{place._server.sockets[0].getsockname()[1]}/x"
        return runner

    def download(self, emit=lambda **_: None):
        return worker.Download({"id": "1", "url": self.address, "filename": "x.safetensors",
                                "directory": "checkpoints", "final": self.final}, emit)

    def swap(self, name, value):
        patch = mock.patch.object(worker, name, value)
        patch.start()
        self.addCleanup(patch.stop)

    def allow_local(self):
        for name, value in (("PublicResolver", ThreadedResolver), ("SPLIT_FROM", worker.MIB), ("RESERVE", 0)):
            self.swap(name, value)

    def interrupted(self):
        """What is left when the server stops while a finished file gets its real name."""
        with open(self.final + worker.PART, "wb") as f:
            f.write(b"data")
        job = self.job()
        job.pieces = [{"start": 0, "end": 3, "done": 4}]
        job.save()
        open(self.final, "wb").close()


class ChangedFile(Base):
    def relocate(self, job, **new):
        found = {"at": "new", "total": 4, "ranges": True, "etag": '"v1"', "sha": None, **new}

        async def locate(*_):
            return found
        with mock.patch.object(worker, "locate", locate):
            asyncio.run(job.relocate(None, 0))

    def test_same_file_continues(self):
        job = self.job()
        self.relocate(job)
        self.assertEqual(job.where["at"], "new")

    def test_other_identity_stops_and_drops_the_partial_file(self):
        for etag in ('"v2"', None):
            with self.assertRaises(worker.Stop) as caught:
                self.relocate(self.job(), etag=etag)
            self.assertFalse(caught.exception.keep)

    def test_checksum_decides_when_there_is_one(self):
        self.relocate(self.job(sha="a"), sha="a", etag='"other server"')
        with self.assertRaises(worker.Stop):
            self.relocate(self.job(sha="a"), sha="b")

    def test_piece_from_a_changed_or_unmarked_file_is_refused(self):
        for mark in ({"etag": '"v2"'}, {"etag": 'W/"v1"'}, {}):
            self.refuses_piece(mark)

    def refuses_piece(self, mark):
        class Answer:
            status, headers = 206, {"content-range": "bytes 0-3/4", **mark}
            content_length, content_type = 4, "application/octet-stream"

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False
        session = mock.Mock()
        session.get = lambda *_, **__: Answer()
        with self.assertRaises(worker.Stop) as caught:
            asyncio.run(self.job().fetch_piece(session, {"start": 0, "end": 3, "done": 0}))
        self.assertFalse(caught.exception.keep)


class NoIdentity(Base):
    """A site that sends neither a checksum nor a usable ETag, with a file that changes between requests."""

    SIZE = 3 * worker.MIB

    async def site(self, first, weak=False):
        """The first real request is answered as `first` says (drop or hang); all later ones get the new file."""
        self.asked, self.reached = [], asyncio.Event()
        mark = {"ETag": 'W/"x"'} if weak else {}

        async def file(request):
            wanted = request.headers.get("Range")
            if wanted == "bytes=0-0":
                return web.Response(status=206, body=b"?", headers={"Content-Range": f"bytes 0-0/{self.SIZE}", **mark})
            self.asked.append(wanted)
            if wanted:
                a, b = map(int, wanted[6:].split("-"))
                return web.Response(status=206, body=b"1" * (b - a + 1),
                                    headers={"Content-Range": f"bytes {a}-{b}/{self.SIZE}", **mark})
            if len(self.asked) > 1:
                return web.Response(body=b"2" * self.SIZE, headers=mark)
            answer = web.StreamResponse(headers={"Content-Length": str(self.SIZE), **mark})
            await answer.prepare(request)
            await answer.write(b"1" * (2 * worker.MIB + 1000))
            self.reached.set()
            if first == "hang":
                await asyncio.sleep(3)
            await asyncio.sleep(0.3)
            if request.transport:
                request.transport.close()
            return answer

        return await self.serve(x=file)

    def finished_from_scratch(self):
        self.assertEqual(self.asked, [None, None])  # two whole transfers, never a part of one
        with open(self.final, "rb") as f:
            self.assertEqual(f.read(), b"2" * self.SIZE)
        self.assertEqual(os.listdir(self.folder), ["x.safetensors"])

    def test_lost_connection_starts_over(self):
        self.allow_local()

        async def go():
            runner = await self.site("drop")
            job = self.download()
            await job.run()
            self.assertEqual(len(job.pieces), 1)
            await runner.cleanup()
        asyncio.run(go())
        self.finished_from_scratch()

    def test_pause_then_resume_starts_over(self):
        self.allow_local()

        async def go():
            runner = await self.site("hang", weak=True)
            job = self.download()
            work = asyncio.create_task(job.run())
            await asyncio.wait_for(self.reached.wait(), 10)
            while not job.received():
                await asyncio.sleep(0.02)
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            job.close(keep=True)
            self.assertTrue(os.path.exists(self.final + worker.PART))
            await self.download().run()
            await runner.cleanup()
        asyncio.run(go())
        self.finished_from_scratch()

    def test_new_link_never_turns_on_continuing(self):
        job = self.job(etag=None)
        job.where["ranges"] = False

        async def locate(*_):
            return {"at": "new", "total": 4, "ranges": True, "etag": '"v2"', "sha": None}
        with mock.patch.object(worker, "locate", locate):
            asyncio.run(job.relocate(None, 0))
        self.assertFalse(job.where["ranges"])


class OnlyWhole(Base):
    """A site that first sends parts of a file and later only the whole file. The parts hold other bytes
    here, so anything left of them shows up in the finished file."""

    SIZE = 24 * worker.MIB

    def setUp(self):
        super().setUp()
        self.allow_local()
        self.swap("hop_allowed", lambda url: True)
        self.whole, self.asked, self.order = False, [], []

    async def site(self, expires=True):
        mark = {"ETag": '"same"'}

        async def link(request):
            return web.Response(status=302, headers={"Location": "/whole" if self.whole else "/parts"})

        async def parts(request):
            if "Range" not in request.headers:
                return await whole(request)
            a, b = map(int, request.headers["Range"][6:].split("-"))
            head = {"Content-Range": f"bytes {a}-{b}/{self.SIZE}", **mark}
            if b == 0:
                return web.Response(status=206, body=b"1", headers=head)
            if self.whole:
                return web.Response(status=403) if expires else await whole(request)
            answer = web.StreamResponse(status=206, headers={"Content-Length": str(b - a + 1), **head})
            await answer.prepare(request)
            await answer.write(b"1" * ((b - a + 1) * 2 // 3))
            await asyncio.sleep(0.3)
            self.whole = True
            if request.transport:
                request.transport.close()
            return answer

        async def whole(request):
            self.asked.append(request.headers.get("Range"))
            return web.Response(body=b"2" * self.SIZE, headers=mark)
        return await self.serve(x=link, parts=parts, whole=whole)

    def finishes(self, pieces, order=None, **kind):
        if pieces == 1:
            self.swap("SPLIT_FROM", self.SIZE + 1)

        async def go():
            runner = await self.site(**kind)
            job, really = self.download(), worker.plan

            def plan(*args):
                self.order.append(f"{len(really(*args))} pieces")
                return really(*args)
            with mock.patch.object(worker, "plan", plan):
                await job.run()
            await runner.cleanup()
        asyncio.run(go())
        self.assertEqual(self.order, order or [f"{pieces} pieces", "1 pieces"])
        self.assertEqual(self.asked.count(None), 1)  # one whole transfer
        with open(self.final, "rb") as f:
            self.assertTrue(f.read() == b"2" * self.SIZE, "the file is mixed")
        self.assertEqual(os.listdir(self.folder), ["x.safetensors"])

    def test_new_link_one_piece(self):
        self.finishes(1)

    def test_new_link_eight_pieces(self):
        self.finishes(8)

    def test_same_link_stops_sending_parts(self):
        self.finishes(8, expires=False)

    def test_late_writes_do_not_reach_the_new_file(self):
        write = worker.write_at

        def slow(fd, data, at):
            late = data[0] == ord("1") and at == self.SIZE // 8  # the second piece is still being written
            if late:
                time.sleep(2.5)  # while the first one finds out that the file has to start over
            count = write(fd, data, at)
            if late:
                self.order.append("late write")
            return count
        self.swap("write_at", slow)
        self.finishes(8, ["8 pieces", "late write", "1 pieces"])

    def test_pause_at_that_moment_still_pauses(self):
        async def go():
            runner = await self.site()
            job = self.download()
            relocate = job.relocate

            async def pause_then(*args):
                try:
                    await relocate(*args)
                except worker.OnlyWhole:
                    job.stopping = True  # as main() does
                    work.cancel()
                    raise
            job.relocate = pause_then
            work = asyncio.create_task(job.run())
            with self.assertRaises(asyncio.CancelledError):
                await work
            job.close(keep=True)
            await runner.cleanup()
        asyncio.run(go())
        self.assertNotIn(None, self.asked)
        self.assertGreater(sum(p["done"] for p in worker.read_meta(self.final)["pieces"]), 0)


class Interrupted(Base):
    def test_empty_leftover_does_not_count_as_installed(self):
        self.interrupted()
        self.assertEqual(manager.destination("checkpoints", "x.safetensors"), (self.final, None))

    def test_download_comes_back_and_finishes(self):
        self.interrupted()
        job = self.job()
        job.open_partial()
        self.assertEqual(job.received(), 4)
        job.finish()
        with open(self.final, "rb") as f:
            self.assertEqual(f.read(), b"data")
        self.assertEqual(os.listdir(self.folder), ["x.safetensors"])

    def test_startup_removes_the_empty_file_and_keeps_the_download(self):
        self.interrupted()
        jobs = list(manager.Manager().jobs.values())
        self.assertEqual([(j["status"], j["received"]) for j in jobs], [("paused", 4)])
        self.assertEqual(sorted(os.listdir(self.folder)), ["x.safetensors" + worker.PART, "x.safetensors" + worker.META])
        job = self.job()
        job.open_partial()
        self.assertEqual(job.received(), 4)  # nothing has to be downloaded again
        job.finish()
        self.assertEqual(os.listdir(self.folder), ["x.safetensors"])

    def test_startup_leaves_the_empty_file_when_the_download_is_not_for_it(self):
        def other_name(meta):
            meta["filename"] = "y.safetensors"

        def other_folder(meta):
            meta["directory"] = "diffusion_models"

        def other_size(meta):
            meta["total"] = 5

        def no_pieces(meta):
            meta["pieces"] = None
        for spoil in (other_name, other_folder, other_size, no_pieces):
            self.interrupted()
            meta = worker.read_meta(self.final)
            spoil(meta)
            worker.write_meta(self.final, meta)
            manager.Manager()
            self.assertTrue(os.path.exists(self.final), spoil.__name__)

    def test_cancel_also_removes_the_empty_file(self):
        self.interrupted()
        worker.remove_partial(self.final)
        self.assertEqual(os.listdir(self.folder), [])

    def test_other_files_are_left_alone(self):
        open(self.final, "wb").close()  # empty, but no download of ours beside it
        self.assertEqual(manager.destination("checkpoints", "x.safetensors")[1], self.final)
        worker.remove_partial(self.final)
        self.assertTrue(os.path.exists(self.final))
        self.interrupted()
        with open(self.final, "wb") as f:
            f.write(b"someone's model")
        self.assertEqual(manager.destination("checkpoints", "x.safetensors")[1], self.final)
        worker.remove_partial(self.final)
        self.assertTrue(os.path.exists(self.final))

    def test_drive_without_hard_links(self):
        part = self.final + worker.PART
        with mock.patch.object(worker.os, "link", side_effect=OSError("no hard links")):
            for name in (part, self.final):
                with open(name, "wb") as f:
                    f.write(b"old" if name == self.final else b"data")
            with self.assertRaises(FileExistsError):
                worker.put_in_place(part, self.final)
            with open(self.final, "rb") as f:
                self.assertEqual(f.read(), b"old")
            os.unlink(self.final)
            worker.put_in_place(part, self.final)
        with open(self.final, "rb") as f:
            self.assertEqual(f.read(), b"data")


class Drive(Base):
    """Problems with the drive itself."""

    def fetch(self, seconds):
        """Download 1 MB that takes this long; returns how it ended and what the panel was told."""
        self.allow_local()
        size, told = worker.MIB, []
        self.data = os.urandom(size)

        async def file(request):
            a, b = map(int, request.headers["Range"][6:].split("-"))
            answer = web.StreamResponse(status=206, headers={
                "Content-Range": f"bytes {a}-{b}/{size}", "Content-Length": str(b - a + 1), "ETag": '"v1"'})
            await answer.prepare(request)
            await answer.write(self.data[a:(a + b + 1) // 2])
            if b:
                await asyncio.sleep(seconds)
            await answer.write(self.data[(a + b + 1) // 2:b + 1])
            return answer

        async def go():
            runner = await self.serve(x=file)
            job = self.download(lambda **message: told.append(message))
            try:
                await job.run()
                return job, None, told
            except worker.Stop as e:
                job.close(e.keep)
                return job, e, told
            finally:
                await runner.cleanup()
        return asyncio.run(go())

    def test_write_error_is_never_forgotten(self):
        """A drive reports lost data once. After that the same call succeeds, but the data is still gone."""
        for name, owner, seconds in (("flush", worker, 8), ("fsync", worker.os, 0)):
            real, calls = getattr(owner, name), []

            def once(fd):
                calls.append(fd)
                if len(calls) == (1 if name == "flush" else self.before + 1):
                    raise OSError(5, "Input/output error")
                return real(fd)
            self.before = 1  # fsync: the first call is for the progress file
            with mock.patch.object(owner, name, once):
                _, stop, _ = self.fetch(seconds)
            self.assertIsNotNone(stop, name)
            self.assertIn("Could not write the file", str(stop))
            self.assertFalse(os.path.exists(self.final))
            self.assertLess(sum(p["done"] for p in worker.read_meta(self.final)["pieces"]), worker.MIB, name)

    def test_busy_progress_file_does_not_freeze_the_panel(self):
        real, calls = worker.write_meta, []

        def once(*args):
            calls.append(args)
            if len(calls) == 2:
                raise PermissionError(13, "in use")
            return real(*args)
        with mock.patch.object(worker, "write_meta", once):
            _, stop, told = self.fetch(8)
        self.assertIsNone(stop)
        self.assertGreater(len([m for m in told if m["t"] == "progress"]), 12)

    def test_stops_before_the_drive_is_full(self):
        real = worker.shutil.disk_usage
        self.allow_local()
        low = []

        def usage(path):
            return types.SimpleNamespace(free=100 if low else real(path).free)

        def save(*args):
            low.append(1)  # the first save is at the start; from then on the drive is nearly full
            return write(*args)
        write = worker.write_meta
        with mock.patch.object(worker.shutil, "disk_usage", usage), mock.patch.object(worker, "write_meta", save):
            self.allow_local = lambda: self.swap("RESERVE", 1000)
            _, stop, _ = self.fetch(8)
        self.assertIn("almost full", str(stop))
        self.assertTrue(stop.keep)
        self.assertTrue(os.path.exists(self.final + worker.PART))

    def test_stops_on_a_full_drive_even_when_progress_cannot_be_saved(self):
        real = worker.shutil.disk_usage
        self.allow_local()
        saves = []

        def usage(path):
            return types.SimpleNamespace(free=0 if saves[1:] else real(path).free)

        def save(*args):
            saves.append(1)  # the first save is at the start; from then on the drive is full
            if len(saves) > 1:
                raise OSError(28, "No space left on device")
            return write(*args)
        write = worker.write_meta
        with mock.patch.object(worker.shutil, "disk_usage", usage), mock.patch.object(worker, "write_meta", save):
            self.allow_local = lambda: self.swap("RESERVE", 1000)
            _, stop, _ = self.fetch(8)
        self.assertIn("almost full", str(stop))
        self.assertTrue(stop.keep)
        self.assertTrue(os.path.exists(self.final + worker.PART))
        self.assertFalse(os.path.exists(self.final))

    def test_drive_full_at_the_very_end(self):
        """The last progress note cannot be saved: a clear message, and the download is kept to try again."""
        real, saves = worker.write_meta, []

        def save(*args):
            saves.append(1)
            if len(saves) > 1:
                raise OSError(28, "No space left on device")
            return real(*args)
        with mock.patch.object(worker, "write_meta", save):
            _, stop, _ = self.fetch(0)
        self.assertIsNotNone(stop)
        self.assertEqual(str(stop), "Could not write the file: No space left on device")
        self.assertTrue(stop.keep)
        self.assertTrue(os.path.exists(self.final + worker.PART))
        self.assertFalse(os.path.exists(self.final))

    def test_drive_refuses_the_very_first_write(self):
        """Space shown free, yet the first progress note cannot be written: a clear message, no raw error."""
        def save(*args):
            raise OSError(28, "No space left on device")
        with mock.patch.object(worker, "write_meta", save):
            _, stop, _ = self.fetch(0)
        self.assertIsNotNone(stop)
        self.assertEqual(str(stop), "Could not write the file: No space left on device")
        self.assertFalse(os.path.exists(self.final))

    def test_a_low_space_warning_after_the_last_byte_does_not_fail_a_finished_file(self):
        self.interrupted()
        os.unlink(self.final)
        job = self.job()
        job.open_partial()
        job.trouble = worker.Stop(worker.ALMOST_FULL)  # came in while the last write was going
        job.finish()
        with open(self.final, "rb") as f:
            self.assertEqual(f.read(), b"data")
        job = self.job()  # but not when bytes are still missing
        job.pieces = [{"start": 0, "end": 3, "done": 2}]
        job.trouble = worker.Stop(worker.ALMOST_FULL)
        with self.assertRaises(worker.Stop):
            job.finish()

    def test_space_is_shared_with_the_other_downloads(self):
        mib = worker.MIB
        other = os.path.join(self.folder, "other.safetensors")
        with mock.patch.object(worker.shutil, "disk_usage", lambda _: types.SimpleNamespace(free=worker.RESERVE + 10 * mib)):
            def fits(size, *others):
                job = self.job(others=list(others))
                job.where["total"] = size
                try:
                    job.open_partial()
                    return True
                except worker.Stop as e:
                    self.assertIn("Not enough disk space", str(e))
                    return False
                finally:
                    job.close(keep=False)
            self.assertTrue(fits(6 * mib))
            self.assertFalse(fits(11 * mib))
            self.assertFalse(fits(6 * mib, {"final": other, "total": 6 * mib}))
            with open(other + worker.PART, "wb") as f:  # most of the other one is already there
                f.write(os.urandom(5 * mib))
                f.flush()
                os.fsync(f.fileno())
            self.assertTrue(fits(6 * mib, {"final": other, "total": 6 * mib}))
            job = self.job(others=[{"final": other, "total": 6 * mib}])
            job.open_partial()
            worker.os.close(job.fd)
            os.unlink(other + worker.PART)  # cancelled since then, so it no longer counts when this one starts over
            job.where["total"] = 9 * mib
            job.open_partial()
            job.close(keep=False)
            with open(other + worker.PART, "wb"):
                pass
            os.rename(other + worker.PART, other)  # and now it is finished
            self.assertTrue(fits(6 * mib, {"final": other, "total": 20 * mib}))

    def test_gaps_do_not_count_as_used_space(self):
        path = self.at("checkpoints", "gaps")
        with open(path, "wb") as f:
            if not worker.allow_gaps(f.fileno()):
                self.skipTest("this drive cannot leave gaps")
            began = time.monotonic()
            worker.set_size(f.fileno(), 3000 * worker.MIB)
            self.assertLess(time.monotonic() - began, 1)  # also: no waiting while it fills up with zeros
            if worker.on_disk(path) >= 3000 * worker.MIB:
                self.skipTest("this drive gives a file all its space at once (exFAT)")
            f.write(os.urandom(worker.MIB))
            f.flush()
            os.fsync(f.fileno())
        self.assertEqual(os.path.getsize(path), 3000 * worker.MIB)
        self.assertGreaterEqual(worker.on_disk(path), worker.MIB)
        self.assertLess(worker.on_disk(path), 50 * worker.MIB)
        self.assertEqual(worker.on_disk(path + "x"), 0)

    def test_later_downloads_know_about_earlier_ones(self):
        async def go():
            m = manager.Manager()

            async def run(_job):
                return None
            m.run = run
            jobs = [m.add(url=URL, filename=n, directory="checkpoints", final=self.at("checkpoints", n), total=5) for n in "abc"]
            jobs[1]["status"] = "paused"
            for job in (jobs[0], jobs[2]):
                m.launch(job)
            await asyncio.sleep(0)
            return [[os.path.basename(o["final"]) for o in j["others"]] for j in (jobs[0], jobs[2])], m.public(jobs[2])
        others, shown = asyncio.run(go())
        self.assertIn("a", others[1])
        self.assertNotIn("b", others[1])
        self.assertNotIn("c", others[1])
        self.assertNotIn("others", shown)

    def test_name_taken_meanwhile(self):
        """The other file is left alone and the finished download is kept, also over a restart, until that file is moved."""
        for content in (b"someone's model", b"same", b""):  # also one of the same size, and a placeholder
            self.interrupted()
            os.unlink(self.final)
            job = self.job()
            job.open_partial()
            with open(self.final, "wb") as f:
                f.write(content)
            with self.assertRaises(worker.Stop) as caught:
                job.finish()
            self.assertIn("The download is kept", str(caught.exception))
            job.close(caught.exception.keep)
            with open(self.final, "rb") as f:
                self.assertEqual(f.read(), content)
            self.assertEqual(sorted(os.listdir(self.folder)), ["x.safetensors", "x.safetensors.dlpart", "x.safetensors.dlpart.json"])
            self.assertEqual([j["status"] for j in manager.Manager().jobs.values()], ["paused"], content)
            if os.path.exists(self.final):  # a placeholder of 0 bytes is taken for our own unfinished naming and goes
                os.unlink(self.final)
            job = self.job()
            job.open_partial()
            job.finish()
            with open(self.final, "rb") as f:
                self.assertEqual(f.read(), b"data")
            self.assertEqual(os.listdir(self.folder), ["x.safetensors"])
            os.unlink(self.final)

    def test_our_own_finished_file_is_tidied_after_a_restart(self):
        """Stopped between naming the finished file and removing the partial one: nothing is restored."""
        self.interrupted()
        os.unlink(self.final)
        os.link(self.final + worker.PART, self.final)  # the same file under both names
        self.assertEqual(manager.Manager().jobs, {})
        self.assertEqual(os.listdir(self.folder), ["x.safetensors"])
        os.unlink(self.final + worker.META) if os.path.exists(self.final + worker.META) else None
        self.interrupted()
        os.replace(self.final + worker.PART, self.final)  # a drive without hard links: renamed into place
        self.assertEqual(manager.Manager().jobs, {})
        self.assertEqual(os.listdir(self.folder), ["x.safetensors"])


    def test_another_model_with_the_same_size_and_ends_is_left_alone(self):
        """Equal size, first and last MiB, but different inside: not this download, so it stays paused."""
        ends = os.urandom(worker.MIB)
        with open(self.final + worker.PART, "wb") as f:
            f.write(ends + b"ours" + ends)
        job = self.job()
        job.where["total"] = 2 * worker.MIB + 4
        job.pieces = [{"start": 0, "end": 2 * worker.MIB + 3, "done": 2 * worker.MIB + 4}]
        job.save()
        with open(self.final, "wb") as f:
            f.write(ends + b"them" + ends)
        self.assertEqual([j["status"] for j in manager.Manager().jobs.values()], ["paused"])
        self.assertTrue(os.path.exists(self.final + worker.PART))
        with open(self.final, "wb") as f:  # and an exact copy is still tidied
            f.write(ends + b"ours" + ends)
        self.assertEqual(manager.Manager().jobs, {})
        self.assertEqual(os.listdir(self.folder), ["x.safetensors"])

    def test_a_canceled_save_keeps_its_turn_until_the_write_has_ended(self):
        """A save canceled while its disk write goes on must not let a newer save land first."""
        import threading
        with open(self.final + worker.PART, "wb") as f:
            f.write(b"data")
        job = self.job()
        job.fd = os.open(self.final + worker.PART, os.O_RDWR)
        self.addCleanup(os.close, job.fd)
        job.pieces = [{"start": 0, "end": 3, "done": 1}]
        started, release, real = threading.Event(), threading.Event(), worker.write_meta

        def slow(final, meta):
            if meta["pieces"][0]["done"] == 1:  # the older save takes its time
                started.set()
                release.wait(5)
            real(final, meta)

        async def go():
            older = asyncio.create_task(job.save_progress())
            await asyncio.to_thread(started.wait, 5)
            older.cancel()
            await pause(0.05)
            job.pieces[0]["done"] = 2
            newer = asyncio.create_task(job.save_progress())
            await pause(0.1)
            release.set()
            await asyncio.gather(older, newer, return_exceptions=True)
            return older.cancelled()
        with mock.patch.object(worker, "write_meta", slow):
            self.assertTrue(asyncio.run(go()))
        self.assertEqual(worker.read_meta(self.final)["pieces"][0]["done"], 2)


class WrongAnswers(Base):
    """Answers that look right at first. Nothing here gives a checksum, as on Civitai."""

    def setUp(self):
        super().setUp()
        self.allow_local()
        self.data, self.asked = os.urandom(2 * worker.MIB), []  # exactly one write
        self.swap("SPLIT_FROM", len(self.data) + 1)  # one part, so one answer holds all of it

        async def soon(seconds, *_):
            await pause(min(seconds, 0.01))
        self.swap_sleep = mock.patch.object(worker.asyncio, "sleep", soon)

    def outcome(self, answer, trouble=None):
        async def go():
            runner = await self.serve(x=answer)
            job = self.download()
            if trouble:  # what the disk check finds once the download has begun
                start = job.open_partial

                def begun():
                    start()
                    job.trouble = worker.Stop(trouble)
                job.open_partial = begun
            try:
                await job.run()
                with open(self.final, "rb") as f:
                    return "saved " + ("the file" if f.read() == self.data else "something else")
            except worker.Stop as e:
                job.close(e.keep)
                return str(e)
            finally:
                await runner.cleanup()
        with self.swap_sleep:
            return asyncio.run(go())

    def probe_or(self, request):
        """The answer to the one-byte question, or None for a real request."""
        self.asked.append(request.headers.get("Range"))
        if request.headers.get("Range") == "bytes=0-0":
            return web.Response(status=206, body=self.data[:1], headers={
                "ETag": '"v1"', "Content-Range": f"bytes 0-0/{len(self.data)}"})
        return None

    def test_an_error_message_with_a_length_is_never_saved(self):
        for kind in ("application/json", "text/plain", "application/xml", "text/html"):
            async def error(request):
                self.asked.append(request.headers.get("Range"))
                return web.Response(body=b'{"error": "try again later"}', content_type=kind)
            self.asked.clear()
            got = self.outcome(error)
            self.assertIn("web page" if kind == "text/html" else "error message", got, kind)
            self.assertEqual(len(self.asked), 1, kind)  # known from the first answer: no download is tried
            self.assertFalse(os.path.exists(self.final), kind)

    def test_an_error_message_instead_of_the_file_is_never_saved(self):
        """The first answer is right; later ones are error messages exactly as long as a part or the file."""
        for status in (206, 200):
            async def answer(request):
                head = {"ETag": '"v1"'}
                if status == 206:
                    head["Content-Range"] = f"bytes 0-{len(self.data) - 1}/{len(self.data)}"
                return self.probe_or(request) or web.Response(
                    status=status, body=b"x" * len(self.data), content_type="application/json", headers=head)
            self.assertNotIn("saved", self.outcome(answer), status)
            self.assertFalse(os.path.exists(self.final), status)

    def test_a_part_that_turns_out_too_long_never_counts(self):
        """The wrong bytes are all written before the extra ones arrive."""
        async def answer(request):
            if probe := self.probe_or(request):
                return probe
            a, b = map(int, request.headers["Range"][6:].split("-"))
            reply = web.StreamResponse(status=206, headers={"ETag": '"v1"', "Content-Range": f"bytes {a}-{b}/{len(self.data)}"})
            reply.enable_chunked_encoding()
            await reply.prepare(request)
            await reply.write(os.urandom(b - a + 1))
            await pause(0.05)
            await reply.write(b"extra")
            return reply
        self.assertEqual(self.outcome(answer), "The site sent more data than expected.")
        self.assertFalse(os.path.exists(self.final))
        self.assertEqual(len(self.asked), 1 + worker.MAX_TRIES)

    def resume_half(self, script):
        """Half of 4 MiB is saved; then the site answers each real request as `script` says, and parts after that."""
        data, half, real = os.urandom(4 * worker.MIB), 2 * worker.MIB, iter(script)
        self.swap("SPLIT_FROM", len(data) + 1)

        async def answer(request):
            r = request.headers.get("Range")
            self.asked.append(r)
            if r == "bytes=0-0":
                return web.Response(status=206, body=data[:1], headers={"ETag": '"v1"', "Content-Range": f"bytes 0-0/{len(data)}"})
            how = next(real, "part") if r else "whole"  # a request for the whole file gets it
            if how == "whole":  # the whole file, without a length
                reply = web.StreamResponse(status=200, headers={"ETag": '"v1"'})
                reply.enable_chunked_encoding()
                await reply.prepare(request)
                await reply.write(data)
                return reply
            if how == "expired":
                return web.Response(status=403)
            a, b = map(int, r[6:].split("-"))
            head = {"ETag": '"v1"', "Content-Range": f"bytes {a}-{b}/{len(data)}"}
            if how == "part":
                return web.Response(status=206, body=data[a:b + 1], headers=head)
            reply = web.StreamResponse(status=206, headers={**head, "Content-Length": str(b - a + 1)})  # "half a part"
            await reply.prepare(request)
            await reply.write(data[a:a + worker.MIB])
            await pause(0.05)
            request.transport.close()
            return reply

        async def go():
            runner = await self.serve(x=answer)
            with open(self.final + worker.PART, "wb") as f:
                f.write(data[:half] + bytes(len(data) - half))
            worker.write_meta(self.final, {"id": "1", "url": self.address, "filename": "x.safetensors", "directory": "checkpoints",
                                           "total": len(data), "etag": '"v1"', "sha": None,
                                           "pieces": [{"start": 0, "end": len(data) - 1, "done": half}]})
            try:
                await self.download().run()
            finally:
                await runner.cleanup()
        with self.swap_sleep:
            asyncio.run(go())
        with open(self.final, "rb") as f:
            self.assertEqual(f.read(), data)
        self.assertNotIn(None, self.asked)  # never started over with the whole file
        return half, len(data)

    def test_one_whole_file_answer_keeps_the_saved_progress(self):
        """The site once sends the whole file instead of the rest: the rest is asked for again."""
        half, total = self.resume_half(["whole"])
        rest = f"bytes={half}-{total - 1}"
        self.assertEqual(self.asked, ["bytes=0-0", rest, "bytes=0-0", rest])

    def test_a_later_odd_answer_gets_its_own_second_chance(self):
        """Parts worked in between (and the link was renewed): another odd answer is not taken as 'no parts any more'."""
        self.resume_half(["whole", "half a part", "expired", "whole"])
        self.assertEqual(self.asked.count("bytes=0-0"), 4)  # the start, and a fresh look after each odd answer

    def ends_badly(self, data, times, hang=False):
        """A site that sends every byte asked for, then breaks the answer off (`times` times) or never ends it."""
        async def answer(request):
            if probe := self.probe_or(request):
                return probe
            a, b = map(int, request.headers["Range"][6:].split("-"))
            reply = web.StreamResponse(status=206, headers={"ETag": '"v1"', "Content-Range": f"bytes {a}-{b}/{len(data)}"})
            reply.enable_chunked_encoding()  # so the end of the answer is a mark of its own
            await reply.prepare(request)
            await reply.write(data[a:b + 1])
            if hang:
                await pause(30)
            if times[0] > 0:
                times[0] -= 1
                await pause(0.05)
                request.transport.close()  # every byte is there, but the answer never ended properly
            return reply
        return answer

    def test_an_answer_that_breaks_off_at_the_very_end_is_asked_again(self):
        """2 MiB: the block that completes the part is written the moment its last byte arrives."""
        self.assertEqual(self.outcome(self.ends_badly(self.data, [1])), "saved the file")
        self.assertEqual(len(self.asked), 3)  # the check, the broken answer, and the end asked for again
        self.asked.clear()
        os.unlink(self.final)
        got = self.outcome(self.ends_badly(self.data, [99]))
        self.assertNotIn("saved", got)
        self.assertFalse(os.path.exists(self.final))

    def test_a_pause_while_the_answer_has_not_ended_does_not_count_it_done(self):
        data = self.data

        async def go():
            runner = await self.serve(x=self.ends_badly(data, [0], hang=True))
            job = self.download()
            work = asyncio.create_task(job.run())
            await pause(1.5)  # every byte has arrived; the answer is still open
            job.stopping = True
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            job.close(keep=True)
            await runner.cleanup()
        asyncio.run(go())
        meta = worker.read_meta(self.final)
        self.assertLess(sum(p["done"] for p in meta["pieces"]), len(data))  # Resume asks for the end again

    def test_a_drive_problem_found_during_the_last_try_is_the_message(self):
        holder = []

        async def answer(request):
            if probe := self.probe_or(request):
                return probe
            if len(self.asked) == 1 + worker.MAX_TRIES:  # the last try: the disk check finds the problem meanwhile
                holder[0].trouble = worker.Stop("The drive is almost full. Free up some space, then click Download again.")
            return web.Response(status=503)

        async def go():
            runner = await self.serve(x=answer)
            holder.append(self.download())
            try:
                await holder[0].run()
                return "saved"
            except worker.Stop as e:
                holder[0].close(e.keep)
                return str(e)
            finally:
                await runner.cleanup()
        with self.swap_sleep:
            got = asyncio.run(go())
        self.assertEqual(got, "The drive is almost full. Free up some space, then click Download again.")
        self.assertEqual(len(self.asked), 1 + worker.MAX_TRIES)

    def test_a_changed_file_is_removed_even_on_a_full_drive(self):
        """Keeping a part of a file that changed only takes space; the drive problem does not save it."""
        holder = []

        async def answer(request):
            if probe := self.probe_or(request):
                return probe
            holder[0].trouble = worker.Stop("The drive is almost full. Free up some space, then click Download again.")
            a, b = map(int, request.headers["Range"][6:].split("-"))
            return web.Response(status=206, body=self.data[a:b + 1],
                                headers={"ETag": '"v2"', "Content-Range": f"bytes {a}-{b}/{len(self.data)}"})

        async def go():
            runner = await self.serve(x=answer)
            holder.append(self.download())
            try:
                await holder[0].run()
                return "saved"
            except worker.Stop as e:
                holder[0].close(e.keep)
                return str(e)
            finally:
                await runner.cleanup()
        with self.swap_sleep:
            self.assertEqual(asyncio.run(go()), worker.CHANGED)
        self.assertEqual(os.listdir(self.folder), [])

    def test_two_whole_file_answers_count_only_with_a_fresh_look_between(self):
        """Another piece renewed the link just before the first odd answer: that earlier look does not count."""
        data, mid, log, held = os.urandom(4 * worker.MIB), 2 * worker.MIB, [], asyncio.Event()
        self.swap("SPLIT_FROM", 1)
        self.swap("MAX_PIECES", 2)
        odd = [2]

        async def answer(request):
            r = request.headers.get("Range")
            if r == "bytes=0-0":
                log.append("look")
                if log.count("look") == 2:  # the renewal after the expired link
                    held.set()
                return web.Response(status=206, body=data[:1], headers={"ETag": '"v1"', "Content-Range": f"bytes 0-0/{len(data)}"})
            if r is None:
                log.append("whole file")
                return web.Response(body=data, headers={"ETag": '"v1"'})
            a, b = map(int, r[6:].split("-"))
            if a == 0 and "expired" not in log:
                log.append("expired")
                return web.Response(status=403)
            if a >= mid and odd[0] > 0:
                await held.wait()  # answered only after that renewal
                odd[0] -= 1
                log.append("odd")
                reply = web.StreamResponse(status=200, headers={"ETag": '"v1"'})
                reply.enable_chunked_encoding()
                await reply.prepare(request)
                await reply.write(data)
                return reply
            log.append("part")
            return web.Response(status=206, body=data[a:b + 1], headers={"ETag": '"v1"', "Content-Range": f"bytes {a}-{b}/{len(data)}"})

        async def go():
            runner = await self.serve(x=answer)
            try:
                await self.download().run()
            finally:
                await runner.cleanup()
        with self.swap_sleep:
            asyncio.run(go())
        with open(self.final, "rb") as f:
            self.assertEqual(f.read(), data)
        first, second = [i for i, what in enumerate(log) if what == "odd"]
        self.assertIn("look", log[first:second], log)  # a fresh look between the two odd answers

    def test_a_wrong_count_never_stays_in_the_progress_file(self):
        """A save while a too-long answer was coming in holds bytes that turn out not to count."""
        self.data = data = os.urandom(4 * worker.MIB)  # what the one-byte check reports, too
        holder, seen = [], []
        self.swap("SPLIT_FROM", len(data) + 1)

        async def answer(request):
            if probe := self.probe_or(request):
                return probe
            if len(self.asked) > 2:  # the try after the wrong answer: what does the progress file say now?
                seen.append(sum(p["done"] for p in worker.read_meta(self.final)["pieces"]))
                return web.Response(status=503)
            a, b = map(int, request.headers["Range"][6:].split("-"))
            reply = web.StreamResponse(status=206, headers={"ETag": '"v1"', "Content-Range": f"bytes {a}-{b}/{len(data)}"})
            reply.enable_chunked_encoding()
            await reply.prepare(request)
            await reply.write(os.urandom(3 * worker.MIB))
            await pause(0.3)
            holder[0].save()  # the regular save, while the answer is still coming in
            await reply.write(os.urandom(2 * worker.MIB))  # and then too much
            return reply

        async def go():
            runner = await self.serve(x=answer)
            holder.append(self.download())
            try:
                await holder[0].run()
            except worker.Stop as e:
                holder[0].close(e.keep)
            finally:
                await runner.cleanup()
        with self.swap_sleep:
            asyncio.run(go())
        self.assertEqual(seen[0], 0)  # not the 2 MiB or more of the wrong answer

    def test_an_odd_answer_to_the_fresh_look_is_tried_again(self):
        """The fresh look after an odd answer gets one without a size: try again, keep the progress."""
        looks = []
        data, half = os.urandom(4 * worker.MIB), 2 * worker.MIB
        self.swap("SPLIT_FROM", len(data) + 1)
        real = iter(["whole"])

        async def answer(request):
            r = request.headers.get("Range")
            self.asked.append(r)
            if r == "bytes=0-0":
                looks.append(1)
                if len(looks) == 2:  # no size: "the site did not say how big the file is"
                    return await Site_without_size(request, data)
                return web.Response(status=206, body=data[:1], headers={"ETag": '"v1"', "Content-Range": f"bytes 0-0/{len(data)}"})
            a, b = map(int, r[6:].split("-"))
            if next(real, "part") == "whole":
                return await Site_without_size(request, data)
            return web.Response(status=206, body=data[a:b + 1], headers={"ETag": '"v1"', "Content-Range": f"bytes {a}-{b}/{len(data)}"})

        async def go():
            runner = await self.serve(x=answer)
            with open(self.final + worker.PART, "wb") as f:
                f.write(data[:half] + bytes(len(data) - half))
            worker.write_meta(self.final, {"id": "1", "url": self.address, "filename": "x.safetensors", "directory": "checkpoints",
                                           "total": len(data), "etag": '"v1"', "sha": None,
                                           "pieces": [{"start": 0, "end": len(data) - 1, "done": half}]})
            try:
                await self.download().run()
            finally:
                await runner.cleanup()
        with self.swap_sleep:
            asyncio.run(go())
        with open(self.final, "rb") as f:
            self.assertEqual(f.read(), data)
        self.assertNotIn(None, self.asked)  # never started over

    def test_a_drive_problem_is_not_hidden_by_a_busy_site(self):
        async def answer(request):
            return self.probe_or(request) or web.Response(status=503)
        full = "The drive is almost full. Free up some space, then click Download again."
        self.assertEqual(self.outcome(answer, trouble=full), full)
        self.assertEqual(self.asked, ["bytes=0-0"])  # no request after the problem was found


class Leftovers(Base):
    """What restarting ComfyUI does with partial files."""

    def test_partial_file_beside_the_real_one_is_removed(self):
        self.interrupted()
        with open(self.final, "wb") as f:
            f.write(b"data")
        self.assertEqual(manager.Manager().jobs, {})
        self.assertEqual(os.listdir(self.folder), ["x.safetensors"])

    def test_model_in_another_folder_leaves_the_choice_to_you(self):
        self.paths(checkpoints=["checkpoints", "more"])
        self.interrupted()
        os.unlink(self.final)
        os.makedirs(self.at("more"))
        with open(self.at("more", "x.safetensors"), "wb") as f:
            f.write(b"data")
        self.assertEqual([j["status"] for j in manager.Manager().jobs.values()], ["paused"])

    def test_odd_progress_files_never_stop_the_extension(self):
        self.interrupted()
        good = worker.read_meta(self.final)
        odd = [5, [], {}, {**good, "url": 5}, {**good, "filename": 5}, {**good, "directory": ["x"]}, {**good, "total": "4"}]
        odd += [{**good, "pieces": p} for p in (None, 5, [], [5], [{}], [{"start": 0, "end": 3}], [{"start": 0, "end": 3, "done": 9}],
                                                [{"start": 0, "end": 1, "done": 0}], [{"start": 1, "end": 3, "done": 0}])]
        for n, meta in enumerate(odd):
            worker.write_meta(self.at("checkpoints", f"odd{n}.safetensors"), meta)
        self.assertEqual([j["filename"] for j in manager.Manager().jobs.values()], ["x.safetensors"])
        for meta in odd[6:]:  # and clicking Download simply starts over
            worker.write_meta(self.final, meta)
            with open(self.final + worker.PART, "wb") as f:
                f.write(b"data")
            job = self.job()
            job.where["total"] = 4
            job.open_partial()
            self.assertEqual(job.received(), 0, meta)
            job.close(keep=False)


    def test_a_partial_download_with_unreadable_progress_is_removed(self):
        """It could never be resumed or cancelled, and would only take space."""
        self.interrupted()
        os.unlink(self.final)
        meta = worker.read_meta(self.final)
        worker.write_meta(self.final, {**meta, "pieces": [{"start": 0, "end": 3, "done": 9}]})
        self.assertEqual(manager.Manager().jobs, {})
        self.assertEqual(os.listdir(self.folder), [])


class Folders(Base):
    def test_kind_without_a_folder(self):
        self.paths(checkpoints=["checkpoints"], empty=[])
        with self.assertRaisesRegex(ValueError, "no folder set up"):
            manager.destination("empty", "x.safetensors")

    def test_standard_folders(self):
        self.assertEqual(manager.home_folder("checkpoints"), self.at("checkpoints"))
        self.assertEqual(manager.home_folder("diffusion_models"), self.at("diffusion_models"))

    def test_chosen_default_is_used_wherever_it_is(self):
        for chosen in ("curated/checkpoints", "mine", os.path.join(self.elsewhere, "ckpt")):
            self.paths(checkpoints=[chosen, "checkpoints"])
            folder_paths.folder_names_and_paths["checkpoints"][0][0] = os.path.join(self.models, chosen)
            expected = os.path.normpath(os.path.join(self.models, chosen))
            self.assertEqual(manager.home_folder("checkpoints"), expected)
            self.assertEqual(manager.destination("checkpoints", "x.safetensors")[0], os.path.join(expected, "x.safetensors"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
