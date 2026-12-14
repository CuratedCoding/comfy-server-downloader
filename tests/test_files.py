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

    def job(self, etag='"v1"', sha=None):
        job = worker.Download({"id": "1", "url": URL, "filename": "x.safetensors", "directory": "checkpoints",
                               "final": self.final}, lambda **_: None)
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

    def download(self):
        return worker.Download({"id": "1", "url": self.address, "filename": "x.safetensors",
                                "directory": "checkpoints", "final": self.final}, lambda **_: None)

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


class Folders(Base):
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
