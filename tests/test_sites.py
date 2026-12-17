"""Every way a site can behave, in all combinations; needs no ComfyUI or internet: python tests/test_sites.py

A file is either the one that was asked for (A) or a newer version of the same size (B). Rules:
- A finished file is always completely one version, never a mix and never anything else.
- If the site tells versions apart (checksum or ETag), a version that changes during a download is refused.
- If the file did not change, the download finishes, however the site chooses to send it."""
import asyncio
import gzip
import hashlib
import importlib.util
import itertools
import os
import shutil
import tempfile
import unittest
from unittest import mock

from aiohttp import web
from aiohttp.resolver import ThreadedResolver

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("worker", os.path.join(HERE, "worker.py"))
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)

SIZE = 240_000
DATA = {v: os.urandom(SIZE) for v in "AB"}
SHA = {v: hashlib.sha256(DATA[v]).hexdigest() for v in "AB"}
IDENTITY = ("checksum", "etag", "weak etag", "nothing")
# How a site answers a request for a part: with that part, with the whole file, or with a part only
# when one byte is asked for (which is how the downloader finds out whether parts are possible),
# and then the whole file with or without telling its size.
SENDS = ("parts", "whole", "only one byte", "only one byte, no size")
SWITCH = ("link expires", "connection drops", "pause and resume")
ODD = ("web page", "web page of the same size", "short file", "long file", "wrong part", "busy", "compressed", "empty", "error text", "hangs up")
PIECES = (1, 8)
pause = asyncio.sleep


class Site:
    """Sends two thirds of the first real answer as version A; what comes after that is up to the case."""

    def __init__(self, identity, before, after, changed=False, switch="connection drops", odd=None, times=1):
        self.identity, self.before, self.after, self.switch = identity, before, after, switch
        self.new, self.switched, self.reached, self.answers = "B" if changed else "A", False, asyncio.Event(), 0
        self.odd, self.times, self.switching = odd, times, 0  # first answers being sent

    async def __aenter__(self):
        app = web.Application()
        app.router.add_get("/x", self.link)
        app.router.add_get("/file", self.file)
        self.runner = web.AppRunner(app, shutdown_timeout=0)
        await self.runner.setup()
        place = web.TCPSite(self.runner, "127.0.0.1", 0)
        await place.start()
        self.url = f"http://127.0.0.1:{place._server.sockets[0].getsockname()[1]}/x"
        return self

    async def __aexit__(self, *_):
        await self.runner.cleanup()

    async def link(self, _request):
        while self.switching and not self.switched:  # never hand out a link in the moment it expires
            await pause(0.01)
        headers = {"Location": f"/file?new={int(self.switched)}"}
        if self.identity == "checksum":
            headers["x-linked-etag"] = f'"{SHA[self.new if self.switched else "A"]}"'
        return web.Response(status=302, headers=headers)

    async def file(self, request):
        switched, wanted = self.switched, request.headers.get("Range")
        if switched and request.query["new"] == "0" and self.switch == "link expires":
            return web.Response(status=403)
        version, sends = (self.new, self.after) if switched else ("A", self.before)
        self.answers += 1
        headers = {"checksum": {"ETag": f'"server {self.answers}"'}, "etag": {"ETag": f'"{version}"'},
                   "weak etag": {"ETag": f'W/"{version}"'}, "nothing": {}}[self.identity]
        body, status = DATA[version], 200
        probe = wanted == "bytes=0-0"
        if wanted and (sends == "parts" or (sends.startswith("only one byte") and probe)):
            first, last = map(int, wanted[6:].split("-"))
            body, status = body[first:last + 1], 206
            headers["Content-Range"] = f"bytes {first}-{last}/{SIZE}"
        if probe:
            return web.Response(status=status, body=body, headers=headers)
        if switched:
            if self.odd and self.times > 0:
                self.times -= 1
                return await self.odd_answer(request, body, status, headers)
            if sends.endswith("no size"):
                return await self.without_size(request, body, headers)
            return web.Response(status=status, body=body, headers=headers)
        if not sends.endswith("no size"):
            headers["Content-Length"] = str(len(body))
        answer = web.StreamResponse(status=status, headers=headers)
        self.switching += 1
        try:
            await answer.prepare(request)
            await answer.write(body[:len(body) * 2 // 3])
            await pause(0.04)
            self.reached.set()
            if self.switch == "pause and resume":
                await pause(1)
            self.switched = True
        finally:
            self.switching -= 1
        if request.transport:
            request.transport.close()
        return answer

    async def without_size(self, request, body, headers):
        answer = web.StreamResponse(headers=headers)
        answer.enable_chunked_encoding()
        await answer.prepare(request)
        await answer.write(body)
        return answer

    async def odd_answer(self, request, body, status, headers):
        if self.odd == "error text":
            return await self.without_size(request, b'{"error": "try again"}', {"Content-Type": "application/json"})
        if self.odd == "web page":
            return web.Response(text="<html>Please sign in</html>", content_type="text/html")
        if self.odd == "web page of the same size":
            return web.Response(text="x" * SIZE, content_type="text/html")
        if self.odd == "short file":
            return web.Response(body=body[:-1], status=status, headers=headers)
        if self.odd == "long file":
            return web.Response(body=body + b"x", status=status, headers=headers)
        if self.odd == "wrong part":
            return web.Response(body=body, status=206, headers={**headers, "Content-Range": f"bytes 1-{len(body)}/{SIZE}"})
        if self.odd == "busy":
            return web.Response(status=503)
        if self.odd == "compressed":
            return web.Response(body=gzip.compress(body, 0)[:len(body)], status=status, headers={**headers, "Content-Encoding": "gzip"})
        if self.odd == "empty":
            return web.Response(status=200, headers=headers)
        request.transport.close()
        return web.Response()


class Sites(unittest.TestCase):
    def setUp(self):
        async def soon(seconds, *_):
            await pause(min(seconds, 0.01))
        for target, name, value in ((worker, "PublicResolver", ThreadedResolver), (worker, "hop_allowed", lambda url: True),
                                    (worker, "RESERVE", 0), (worker, "MIB", 4096), (worker, "HF", "127.0.0.1"),
                                    (worker.asyncio, "sleep", soon)):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    async def outcome(self, site):
        folder = tempfile.mkdtemp()
        final = os.path.join(folder, "a.safetensors")

        def new():
            return worker.Download({"id": "1", "url": site.url, "filename": "a", "directory": "d", "final": final}, lambda **_: None)
        job = new()
        try:
            if site.switch == "pause and resume":
                work = asyncio.create_task(job.run())
                await asyncio.wait_for(site.reached.wait(), 20)
                job.stopping = True
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
                job.close(keep=True)
                site.switched = True
                job = new()
            await asyncio.wait_for(job.run(), 60)
            with open(final, "rb") as f:
                data = f.read()
            result = next((v for v in "AB" if DATA[v] == data), "neither version")
            if os.listdir(folder) != ["a.safetensors"]:
                result += ", with leftovers"
            return result
        except worker.Stop as e:
            job.close(e.keep)
            if os.path.exists(final):
                return "stopped, but there is a file"
            return f"stopped: {e}"
        finally:
            if job.fd is not None:
                job.close(keep=False)
            shutil.rmtree(folder, ignore_errors=True)

    def check(self, cases, expected):
        async def one(case, some):
            async with some, Site(*case[:-1]) as site:
                got = await self.outcome(site)
            if not expected(got, *case[:-1]):
                wrong.append(f"{case}: {got}")

        async def go(pieces):
            some = asyncio.Semaphore(8)  # at the same time
            await asyncio.gather(*(one(case, some) for case in cases if case[-1] == pieces))
        cases, wrong = list(cases), []
        for pieces in PIECES:
            worker.SPLIT_FROM = 1 if pieces == 8 else SIZE + 1
            asyncio.run(go(pieces))
        self.assertEqual(wrong, [], f"{len(wrong)} of {len(cases)} combinations went wrong")
        print(f"{len(cases)} combinations", end=" ", flush=True)

    def test_every_way_of_sending(self):
        def expected(got, identity, _before, _after, changed, switch):
            if not changed:
                return got == "A"
            if switch == "pause and resume" or identity in ("weak etag", "nothing"):
                return got == "B"  # fetched again from the start
            return got.startswith("stopped: ") and ("changed" in got or "damaged" in got)
        self.check(itertools.product(IDENTITY, SENDS, SENDS, (False, True), SWITCH, PIECES), expected)

    def test_one_odd_answer_is_survived(self):
        self.check(((i, b, a, False, "connection drops", odd, 1, p)
                    for i, b, a, odd, p in itertools.product(IDENTITY, SENDS, SENDS, ODD, PIECES)),
                   lambda got, *_: got == "A")

    def test_a_site_that_keeps_giving_odd_answers_never_gives_a_file(self):
        self.check(((i, b, a, False, "connection drops", odd, 10 ** 6, p)
                    for i, b, a, odd, p in itertools.product(("checksum", "etag", "nothing"), SENDS, SENDS, ODD, PIECES)),
                   lambda got, *_: got.startswith("stopped: "))

    def test_a_site_that_always_compresses_is_refused(self):
        packed = gzip.compress(DATA["A"], 0)

        async def file(_request):
            return web.Response(body=packed, headers={"Content-Encoding": "gzip", "ETag": '"A"'})

        async def go():
            with mock.patch.object(Site, "file", lambda _self, request: file(request)):
                async with Site("etag", "whole", "whole") as site:
                    return await self.outcome(site)
        self.assertEqual(asyncio.run(go()), "stopped: " + worker.COMPRESSED)

    def test_an_odd_answer_does_not_cost_progress(self):
        """With a site that keeps sending parts, nothing that was already saved is downloaded again."""
        async def go():
            for identity, odd in itertools.product(("checksum", "etag"), ODD):
                async with Site(identity, "parts", "parts", False, "connection drops", odd) as site:
                    plans, real = [], worker.plan
                    with mock.patch.object(worker, "plan", lambda *args: plans.append(args) or real(*args)):
                        self.assertEqual(await self.outcome(site), "A", (identity, odd))
                    self.assertEqual(len(plans), 1, (identity, odd))
        for size in (1, SIZE + 1):
            worker.SPLIT_FROM = size
            asyncio.run(go())


if __name__ == "__main__":
    unittest.main(verbosity=2)
