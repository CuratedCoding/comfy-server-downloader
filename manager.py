"""Keeps the list of downloads and answers the ComfyUI page."""
import asyncio
import json
import logging
import os
import re
import sys
import uuid

import folder_paths
from aiohttp import web

from . import worker

log = logging.getLogger("server-downloads")
HERE = os.path.dirname(os.path.abspath(__file__))
WINDOWS_NAMES = re.compile(r'[<>:"|?*]|[. ]$|^(con|prn|aux|nul|com\d|lpt\d)(\.|$)', re.I)
NOT_MODELS = {"custom_nodes", "datasets", "configs"}
ACTIVE = ("pending", "downloading", "verifying")
NO_WINDOW = {"creationflags": 0x08000000} if os.name == "nt" else {}  # no black box popping up
HELD = ACTIVE + ("paused",)
PUBLIC = ("id", "url", "filename", "directory", "status", "received", "total", "speed", "error", "repo", "seq")
KEEP_FINISHED = 50


def token():
    """Your Hugging Face token, looked up fresh each time: HF_TOKEN, then the file that
    `hf auth login` writes, then a Docker secret. None of them is needed for open models."""
    if os.environ.get("HF_TOKEN", "").strip():
        return os.environ["HF_TOKEN"].strip()
    cache = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    home = os.environ.get("HF_HOME") or os.path.join(cache, "huggingface")
    for path in (os.environ.get("HF_TOKEN_PATH"), os.path.join(home, "token"), "/run/secrets/hf_token"):
        try:
            with open(os.path.expanduser(path or ""), encoding="utf-8") as f:
                found = f.read().strip()
            if found:
                return found
        except OSError:
            pass
    return None


def home_folder(kind):
    """Where new files of this kind go: ComfyUI's first folder for it, which is the one that
    extra_model_paths.yaml names as the default (is_default), if any. ComfyUI itself still lists the
    old "unet" folder before "diffusion_models"; new files go in the new one."""
    main = os.path.realpath(folder_paths.models_dir)
    first = os.path.realpath(folder_paths.get_folder_paths(kind)[0])
    old = kind == "diffusion_models" and first == os.path.realpath(os.path.join(main, "unet"))
    return os.path.join(main, kind) if old else first


def destination(directory, filename):
    """(final path, path of an existing copy or None). Raises ValueError with a plain message."""
    kind = folder_paths.map_legacy(directory)
    if kind not in folder_paths.folder_names_and_paths or kind in NOT_MODELS:
        raise ValueError(f"ComfyUI has no model folder called '{directory}'.")
    parts = filename.replace("\\", "/").split("/")
    if any(p in ("", ".", "..") or p.startswith(".") or any(ord(c) < 32 for c in p) for p in parts):
        raise ValueError("The file name is not allowed.")
    if os.name == "nt" and any(WINDOWS_NAMES.search(p) for p in parts):
        raise ValueError("Windows does not allow this file name.")
    if not filename.lower().endswith(worker.EXTENSIONS):
        raise ValueError("Only model files can be downloaded (" + ", ".join(worker.EXTENSIONS) + ").")
    if not folder_paths.get_folder_paths(kind):
        raise ValueError(f"ComfyUI has no folder set up for '{directory}'.")
    root = os.path.realpath(home_folder(kind))
    final = os.path.realpath(os.path.join(root, *parts))
    if os.path.commonpath([root, final]) != root or final == root:
        raise ValueError("The file would land outside the model folder.")
    for base in [root, *folder_paths.get_folder_paths(kind)]:
        there = os.path.join(base, *parts)
        if os.path.isfile(there) and not worker.left_empty(there):
            return final, there
    return final, None


def finished_copy(existing, part):
    """True when the file under the real name is this download, finished: the same file (or the partial one
    is gone, renamed into place), or an exact copy of it. Anything less certain leaves the download alone.
    Only a file of exactly the same size is read, and then all of it: equal ends do not make the same model."""
    if not os.path.exists(part) or os.path.samefile(existing, part):
        return True
    if os.path.getsize(existing) != os.path.getsize(part):
        return False
    with open(existing, "rb") as a, open(part, "rb") as b:
        while True:
            x, y = a.read(8 * worker.MIB), b.read(8 * worker.MIB)
            if x != y:
                return False
            if not x:
                return True


class Manager:
    def __init__(self):
        self.jobs, self.seq, self.boot = {}, 0, uuid.uuid4().hex
        self.session = None
        self.restore()

    # ---- list -----------------------------------------------------------
    def touch(self, job, **kw):
        job.update(kw)
        self.seq += 1
        job["seq"] = self.seq

    def add(self, **kw):
        job = {"id": uuid.uuid4().hex, "status": "pending", "received": 0, "total": None, "speed": None,
               "error": None, "repo": None, "proc": None, "task": None, "want": None, **kw}
        self.jobs[job["id"]] = job
        self.touch(job)
        done = [j for j in self.jobs.values() if j["status"] not in HELD]
        for old in sorted(done, key=lambda j: j["seq"])[:-KEEP_FINISHED]:
            del self.jobs[old["id"]]
        return job

    def public(self, job):
        return {k: job[k] for k in PUBLIC}

    def restore(self):
        """Unfinished downloads from before a restart come back as paused."""
        roots = {os.path.realpath(home_folder(k)) for k in folder_paths.folder_names_and_paths
                 if k not in NOT_MODELS and folder_paths.get_folder_paths(k)}
        found = {os.path.join(folder, name[: -len(worker.META)]) for root in roots
                 for folder, _, files in os.walk(root) for name in files if name.endswith(worker.META)}
        for final in sorted(found):
            meta = worker.read_meta(final)
            try:
                expected, existing = destination(meta["directory"], meta["filename"])
                if expected != os.path.realpath(final) or not worker.source_allowed(meta["url"]):
                    continue
                if not worker.usable(meta["pieces"], meta["total"]):
                    worker.remove_parts(final)  # its progress cannot be read, so it can only take space
                    continue
                if existing and os.path.realpath(existing) == expected and finished_copy(existing, final + worker.PART):
                    worker.remove_parts(final)  # the finished file is there, so this can never be used again
                    continue  # (someone else's file there leaves the download paused, to finish once it is moved)
                self.add(id=meta["id"], url=meta["url"], filename=meta["filename"], directory=meta["directory"],
                         final=final, status="paused", total=meta["total"],
                         received=sum(p["done"] for p in meta["pieces"]))
                # ComfyUI would list an empty file as a model, so it goes now; the download itself stays.
                if worker.left_empty(final) and os.path.getsize(final + worker.PART) == meta["total"]:
                    worker.patiently(os.unlink, final)
            except OSError as e:
                log.warning("[server-downloads] could not tidy up %s: %s", final, e.strerror)
            except Exception:  # noqa: BLE001 - one odd file must never stop the rest
                log.warning("[server-downloads] ignoring unreadable partial download: %s", final)

    # ---- actions --------------------------------------------------------
    async def net(self):
        if self.session is None or self.session.closed:
            self.session = worker.new_session()
        return self.session

    async def access(self, url):
        if worker.repo_page(url) is None:
            return {"gated": False, "repo": None, "size": None}
        try:
            async with asyncio.timeout(15):
                return await worker.check_access(await self.net(), url, token())
        except Exception as e:  # noqa: BLE001 - the download itself will give the real error
            log.info("[server-downloads] access check failed: %s", type(e).__name__)
            return {"gated": False, "repo": None, "size": None}

    async def start(self, url, filename, directory):
        filename = filename.split("?")[0]
        if not worker.source_allowed(url):
            raise ValueError("Downloads are only allowed from Hugging Face and Civitai.")
        final, existing = destination(directory, filename)
        fields = {"url": url, "filename": filename, "directory": directory, "final": final}
        if existing:
            size = os.path.getsize(existing)
            return self.add(**fields, status="completed", received=size, total=size)
        busy = self.at(final)
        if busy:
            return self.join(busy, url)
        seen = await self.access(url)
        if seen["gated"]:
            return self.add(**fields, status="approval", repo=seen["repo"],
                            error="This model needs your approval on Hugging Face first.")
        busy = self.at(final)  # another click may have won while we were asking
        if busy:
            return self.join(busy, url)
        job = self.add(**fields, total=seen["size"])
        self.launch(job)
        return job

    def at(self, final):
        return next((j for j in self.jobs.values() if j.get("final") == final and j["status"] in HELD), None)

    def join(self, job, url):
        if job["url"] != url:
            raise ValueError("This file is already being downloaded from a different link.")
        if job["status"] == "paused":
            self.resume(job)
        return job

    def launch(self, job):
        job["want"] = None
        job["others"] = [{"final": j["final"], "total": j["total"]} for j in self.jobs.values()
                         if j is not job and j["status"] in ACTIVE and j["total"]]
        self.touch(job, status="pending", error=None, repo=None, speed=None)
        job["task"] = asyncio.create_task(self.run(job))

    async def run(self, job):
        end = None
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-u", os.path.join(HERE, "worker.py"),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, **NO_WINDOW)
            job["proc"] = proc
            cfg = {k: job[k] for k in ("id", "url", "filename", "directory", "final", "others")}
            proc.stdin.write((json.dumps({**cfg, "token": token()}) + "\n").encode())
            if job["want"]:  # asked while this process was starting
                proc.stdin.write(b"cancel\n" if job["want"] == "cancel" else b"pause\n")
            await proc.stdin.drain()
            async for line in proc.stdout:
                msg = json.loads(line)
                if msg["t"] == "end":
                    end = msg
                elif job["want"] is None:
                    self.touch(job, status="verifying" if msg["t"] == "verify" else "downloading",
                               received=msg["received"], total=msg["total"], speed=msg.get("speed"))
            await proc.wait()
        except Exception as e:  # noqa: BLE001
            log.exception("[server-downloads] download process failed")
            end = end or {"outcome": "error", "error": f"The downloader stopped: {type(e).__name__}"}
        job["proc"] = job["task"] = None
        end = end or {"outcome": "error", "error": "The downloader stopped unexpectedly."}
        got = {"received": end["received"]} if end.get("received") else {}
        want, job["want"] = job["want"], None
        if end["outcome"] == "completed":
            self.touch(job, status="completed", received=job["total"] or 0, speed=None)
            log.info("[server-downloads] saved %s/%s", job["directory"], job["filename"])
        elif want == "cancel":
            self.discard(job)
        elif want == "resume":
            self.launch(job)
        elif end["outcome"] == "paused":
            self.touch(job, status="paused", speed=None, **got)
        else:
            self.touch(job, status="approval" if end.get("repo") else "error", error=end["error"],
                       repo=end.get("repo"), speed=None, **got)
            log.warning("[server-downloads] %s/%s: %s", job["directory"], job["filename"], end["error"])

    def ask_stop(self, job, want):
        job["want"] = want
        proc = job["proc"]
        if proc and proc.returncode is None:
            try:
                proc.stdin.write(b"cancel\n" if want == "cancel" else b"pause\n")
            except (ConnectionError, RuntimeError):
                pass

    def discard(self, job):
        try:
            worker.remove_partial(job["final"])
            self.touch(job, status="cancelled", received=0, speed=None)
        except OSError as e:
            self.touch(job, status="error", error=f"The partial file could not be removed: {e.strerror}", speed=None)

    def pause(self, job):
        if job["want"] != "cancel" and job["status"] in ("pending", "downloading"):
            self.ask_stop(job, "pause")
            self.touch(job, status="paused", speed=None)
        return job["status"] == "paused"

    def resume(self, job):
        if job["status"] != "paused":
            return job["status"] in ACTIVE
        if job["task"]:          # still winding down from the pause
            job["want"] = "resume"
            self.touch(job, status="pending")
        else:
            self.launch(job)
        return True

    def cancel(self, job):
        if job["status"] not in HELD:
            return False
        if job["task"]:
            self.ask_stop(job, "cancel")
        else:
            self.discard(job)
        return True


# ---- web side -----------------------------------------------------------
def register(server):
    manager, routes, base = Manager(), server.routes, "/server_downloads"

    async def body(request):
        # JSON only: another website cannot send this without the browser asking us first.
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        try:
            data = await request.json()
        except ValueError:
            raise web.HTTPBadRequest()
        if not isinstance(data, dict):
            raise web.HTTPBadRequest()
        return data

    def texts(data, *names):
        values = [data.get(n) for n in names]
        if not all(isinstance(v, str) and 0 < len(v) < 4096 for v in values):
            raise web.HTTPBadRequest()
        return values

    @routes.get(base + "/jobs")
    async def jobs(_request):
        return web.json_response({"boot": manager.boot, "jobs": [manager.public(j) for j in manager.jobs.values()]},
                                 headers={"Cache-Control": "no-store"})

    @routes.post(base + "/start")
    async def start(request):
        values = texts(await body(request), "url", "filename", "directory")
        try:
            return web.json_response({"job": manager.public(await manager.start(*values))})
        except ValueError as e:
            return web.json_response({"error": str(e)})

    @routes.post(base + "/control")
    async def control(request):
        ref, action = texts(await body(request), "ref", "action")
        job = manager.jobs.get(ref) or next(
            (j for j in manager.jobs.values() if j["url"] == ref and j["status"] in HELD), None)
        if not job or action not in ("pause", "resume", "cancel"):
            return web.json_response({"ok": False})
        return web.json_response({"ok": getattr(manager, action)(job)})

    @routes.post(base + "/size")
    async def size(request):
        """Size of an approval-only model, so the page offers its normal Download button."""
        (url,) = texts(await body(request), "url")
        if not worker.source_allowed(url) or worker.repo_page(url) is None:
            return web.json_response({"ok": False})
        seen = await manager.access(url)
        if seen["size"] is None and seen["gated"]:
            try:
                async with asyncio.timeout(15):
                    seen["size"] = await worker.listed_size(await manager.net(), url, token())
            except Exception:  # noqa: BLE001 - the size is only for show
                pass
        return web.json_response({"ok": seen["gated"] or seen["size"] is not None, "size": seen["size"]})

    script = os.path.join(HERE, "bridge.js")

    @routes.get(base + "/bridge.js")
    async def bridge(_request):
        return web.FileResponse(script, headers={"Cache-Control": "no-store", "Content-Type": "text/javascript"})

    @web.middleware
    async def add_bridge(request, handler):
        """The page looks for a downloader before add-ons load, so ours goes in first."""
        response = await handler(request)
        if request.path != "/" or request.method != "GET" or response.status != 200:
            return response
        try:
            with open(os.path.join(server.web_root, "index.html"), encoding="utf-8") as f:
                html = f.read()
        except OSError:
            return response
        at = html.find("<script")
        if at < 0:
            log.warning("[server-downloads] page layout changed; downloads go to the browser again")
            return response
        tag = f'<script src="./server_downloads/bridge.js?v={int(os.path.getmtime(script))}"></script>'
        return web.Response(text=html[:at] + tag + html[at:], content_type="text/html",
                            headers={"Cache-Control": "no-store, must-revalidate"})

    server.app.middlewares.append(add_bridge)
    log.info("[server-downloads] ready, Hugging Face token %s", "found" if token() else "NOT found")
    return manager
