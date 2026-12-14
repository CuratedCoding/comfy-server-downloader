"""Checks for rare file problems; needs no ComfyUI or internet: python tests/test_files.py"""
import asyncio
import importlib
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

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

    def test_piece_from_a_changed_file_is_refused(self):
        class Answer:
            status, headers = 206, {"content-range": "bytes 0-3/4", "etag": '"v2"'}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return False
        session = mock.Mock()
        session.get = lambda *_, **__: Answer()
        with self.assertRaises(worker.Stop):
            asyncio.run(self.job().fetch_piece(session, {"start": 0, "end": 3, "done": 0}))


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
