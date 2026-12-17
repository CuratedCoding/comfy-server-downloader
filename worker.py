"""Downloads ONE model file. Runs as its own process so ComfyUI stays responsive.

Input : first line on stdin = JSON settings (includes the token, so it never shows in a process list).
        A later line "pause", or stdin closing, stops the download and keeps the partial file.
        "cancel" stops it and throws the partial file away.
Output: JSON lines on stdout.
Files : <name>.dlpart (data) and <name>.dlpart.json (how far each piece got).
"""
import asyncio
import collections
import hashlib
import ipaddress
import json
import os
import re
import shutil
import sys
import threading
import time
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver
from aiohttp.resolver import ThreadedResolver

PART = ".dlpart"
META = ".dlpart.json"
MIB = 1024 * 1024
SPLIT_FROM = 64 * MIB
MAX_PIECES = 8
RESERVE = 512 * MIB
MAX_TRIES = 5
IDLE_SECONDS = 60
CHANGED = "The file changed on the site during the download. Start it again."
SOURCES = {"huggingface.co", "civitai.com", "civitai.red"}
HF = "huggingface.co"
COMPRESSED = "The site only sends this file compressed, so it cannot be saved correctly."
WEB_PAGE = ("text/html", "application/xhtml+xml")
ALMOST_FULL = "The drive is almost full. Free up some space, then click Download again."
EXTENSIONS = (".safetensors", ".sft", ".ckpt", ".pth", ".pt")


WINDOWS = os.name == "nt"
flush = getattr(os, "fdatasync", os.fsync)  # macOS and Windows have no fdatasync
_one_writer = threading.Lock()


def write_at(fd, data, at):
    """Write at a position. Windows has no pwrite, so there the pieces take turns."""
    if hasattr(os, "pwrite"):
        return os.pwrite(fd, data, at)
    with _one_writer:
        os.lseek(fd, at, os.SEEK_SET)
        return os.write(fd, data)


def allow_gaps(fd):
    """Windows fills the space before each later piece with zeros unless the file is marked sparse.
    Returns False when the drive cannot do that."""
    if not WINDOWS:
        return True
    import ctypes
    import msvcrt
    from ctypes import wintypes
    control = ctypes.WinDLL("kernel32", use_last_error=True).DeviceIoControl
    control.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                        wintypes.LPVOID, wintypes.DWORD, wintypes.LPDWORD, wintypes.LPVOID]
    control.restype = wintypes.BOOL
    set_sparse, got = 0x900C4, wintypes.DWORD()
    return bool(control(msvcrt.get_osfhandle(fd), set_sparse, None, 0, None, 0, ctypes.byref(got), None))


def set_size(fd, size):
    """Give a new file its full size at once. Python's own way writes the whole file full of zeros on Windows."""
    if not WINDOWS:
        os.ftruncate(fd, size)
        return
    import ctypes
    import msvcrt
    from ctypes import wintypes
    change = ctypes.WinDLL("kernel32", use_last_error=True).SetFileInformationByHandle
    change.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    change.restype = wintypes.BOOL
    end_of_file, value = 6, ctypes.c_longlong(size)
    if not change(msvcrt.get_osfhandle(fd), end_of_file, ctypes.byref(value), ctypes.sizeof(value)):
        raise ctypes.WinError(ctypes.get_last_error())


def on_disk(path):
    """How much of the drive a file really uses: a partial download has gaps that take no space yet."""
    try:
        if not WINDOWS:
            return os.stat(path).st_blocks * 512
        import ctypes
        from ctypes import wintypes
        used = ctypes.WinDLL("kernel32", use_last_error=True).GetCompressedFileSizeW
        used.argtypes, used.restype = [wintypes.LPCWSTR, wintypes.LPDWORD], wintypes.DWORD
        high = wintypes.DWORD()
        ctypes.set_last_error(0)  # 0xFFFFFFFF is also a real size; only a fresh error code means failure
        low = used(path, ctypes.byref(high))
        return 0 if low == 0xFFFFFFFF and ctypes.get_last_error() else (high.value << 32) + low
    except OSError:
        return 0


def drive(path):
    """Which drive a file is on, or will be on."""
    while True:
        try:
            return os.stat(path).st_dev
        except OSError:
            if os.path.dirname(path) == path:
                return None
            path = os.path.dirname(path)


def patiently(action, *args):
    """On Windows a virus scanner can hold a file for a moment; try again for up to two seconds."""
    for left in range(20 if WINDOWS else 0, -1, -1):
        try:
            return action(*args)
        except PermissionError:
            if not left:
                raise
            time.sleep(0.1)


class Stop(Exception):
    """A final failure. keep=False also throws the partial file away."""

    def __init__(self, message, keep=True, repo=None):
        super().__init__(message)
        self.keep, self.repo = keep, repo


class Retry(Exception):
    def __init__(self, message, wait=None):
        super().__init__(message)
        self.wait = wait


class OnlyWhole(Exception):
    """The site still has the same file, but no longer sends parts of it."""

    def __init__(self, where):
        super().__init__("The site no longer sends parts of this file.")
        self.where = where


def _split(url):
    try:
        u = urlsplit(url)
        if u.scheme != "https" or u.username or u.password or u.port not in (None, 443) or not u.hostname:
            return None
        return u
    except ValueError:
        return None


def source_allowed(url):
    u = _split(url)
    return bool(u) and u.hostname.lower() in SOURCES


def hop_allowed(url):
    """Redirect targets: https and a real host name, never a bare address."""
    u = _split(url)
    if not u or "." not in u.hostname:
        return False
    try:
        ipaddress.ip_address(u.hostname)
        return False
    except ValueError:
        return True


class PublicResolver(AbstractResolver):
    """Refuses names that lead to private or internal addresses."""

    def __init__(self):
        self._inner = ThreadedResolver()

    async def resolve(self, host, port=0, family=0):
        found = await self._inner.resolve(host, port, family)
        good = [r for r in found if ipaddress.ip_address(r["host"]).is_global]
        if not good:
            raise OSError(f"{host} does not lead to a public address")
        return good

    async def close(self):
        await self._inner.close()


def new_session():
    return aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(resolver=PublicResolver(), limit=0),
        timeout=aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=IDLE_SECONDS),
        auto_decompress=False,
    )


def headers_for(url, token, extra=None):
    h = {"User-Agent": "comfyui-model-downloader", "Accept-Encoding": "identity", **(extra or {})}
    if token and urlsplit(url).hostname == HF:
        h["Authorization"] = f"Bearer {token}"
    return h


def repo_page(url):
    u = _split(url)
    seg = [s for s in u.path.split("/") if s] if u else []
    if u and u.hostname == HF and len(seg) >= 3 and seg[2] in ("resolve", "blob"):
        return f"https://{HF}/{seg[0]}/{seg[1]}"
    return None


def is_gated(status, headers):
    return status in (401, 403, 451) and headers.get("x-error-code") == "GatedRepo"


def refusal(url, status, headers):
    if is_gated(status, headers):
        return "This model needs your approval on Hugging Face first."
    if urlsplit(url).hostname == HF and status == 401:
        return "Hugging Face refused: the file does not exist, is private, or the access token is not valid."
    if status in (401, 403):
        return f"The site refused the download (HTTP {status}). It may need a sign-in."
    if status == 404:
        return "The file is no longer at this link (HTTP 404)."
    return f"Download failed (HTTP {status})."


def is_text(kind):
    """An error message rather than a model, when the site does not tell how long its answer is."""
    return kind.startswith("text/") or kind.endswith(("json", "xml"))


def is_compressed(headers):
    kinds = headers.get("content-encoding", "").lower().replace(" ", "").split(",")
    return any(k in ("gzip", "x-gzip", "deflate", "compress", "br", "zstd") for k in kinds)


def retry_after(headers):
    v = (headers.get("retry-after") or "").strip()
    return min(int(v), 60) if v.isdigit() else None


async def check_access(session, url, token):
    """Quick look without downloading: {'gated': bool, 'repo': page, 'size': bytes or None}."""
    repo, here = repo_page(url), url
    for _ in range(6):
        async with session.head(here, headers=headers_for(here, token), allow_redirects=False) as r:
            if is_gated(r.status, r.headers):
                return {"gated": True, "repo": repo, "size": None}
            size = r.headers.get("x-linked-size") or (r.headers.get("content-length") if r.status == 200 else None)
            if size and size.isdigit():
                return {"gated": False, "repo": repo, "size": int(size)}
            nxt = urljoin(here, r.headers.get("location", "")) if r.status in (301, 302, 303, 307, 308) else None
        if not nxt or not source_allowed(nxt):
            break
        here = nxt
    return {"gated": False, "repo": repo, "size": None}


async def listed_size(session, url, token):
    """Size from the public file list; works before a model is approved."""
    seg = [s for s in urlsplit(url).path.split("/") if s]
    if len(seg) < 5 or seg[2] != "resolve":
        return None
    folder = "/".join(seg[4:-1])
    api = f"https://{HF}/api/models/{seg[0]}/{seg[1]}/tree/{seg[3]}" + (f"/{folder}" if folder else "")
    async with session.get(api, headers=headers_for(api, token)) as r:
        if r.status != 200:
            return None
        for f in json.loads(await r.read()):
            if f.get("path") == "/".join(seg[4:]):
                return f.get("size")
    return None


async def locate(session, url, token):
    """Follow redirects one by one, checking each; learn size, identity and checksum."""
    here, sha = url, None
    for _ in range(10):
        async with session.get(here, headers=headers_for(here, token, {"Range": "bytes=0-0"}), allow_redirects=False) as r:
            m = re.fullmatch(r'(?:W/)?"?([0-9a-f]{64})"?', r.headers.get("x-linked-etag", ""))
            if m and urlsplit(here).hostname == HF:
                sha = m.group(1)
            if r.status in (301, 302, 303, 307, 308):
                nxt = urljoin(here, r.headers.get("location", ""))
                if not hop_allowed(nxt):
                    raise Stop("The site redirected to an address that is not allowed.")
                here = nxt
                continue
            if r.status in (429, 500, 502, 503, 504):
                raise Retry(f"The site is busy (HTTP {r.status}).", retry_after(r.headers))
            if r.status not in (200, 206):
                raise Stop(refusal(here, r.status, r.headers), repo=repo_page(url) if is_gated(r.status, r.headers) else None)
            if r.content_type in WEB_PAGE:
                raise Stop("The site sent a web page instead of the model. It may need a sign-in.")
            if is_compressed(r.headers):
                raise Stop(COMPRESSED)
            if is_text(r.content_type):  # a model is never sent as text, JSON or XML, whatever its length
                raise Stop("The site sent an error message instead of the model. Try again later.")
            etag = r.headers.get("etag")
            etag = None if not etag or etag.startswith("W/") else etag
            if r.status == 206:
                m = re.fullmatch(r"bytes 0-0/(\d+)", r.headers.get("content-range", ""))
                if not m:
                    raise Stop("The site gave an unreadable answer about the file size.")
                # With no checksum and no ETag nothing shows that two parts belong to the same file,
                # so such a file is fetched in one go and always starts over.
                return {"at": here, "total": int(m.group(1)), "ranges": bool(sha or etag), "etag": etag, "sha": sha}
            size = r.headers.get("content-length", "")
            if not size.isdigit() or int(size) <= 0:
                raise Stop("The site did not say how big the file is, so it cannot be checked.")
            return {"at": here, "total": int(size), "ranges": False, "etag": etag, "sha": sha}
    raise Stop("The site redirected too many times.")


def read_meta(final):
    try:
        with open(final + META, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def write_meta(final, meta):
    tmp = final + META + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f)
        f.flush()
        os.fsync(f.fileno())
    patiently(os.replace, tmp, final + META)


def left_empty(final):
    """True when the server stopped while put_in_place was naming a finished file: an empty file
    has the real name and our partial download is still beside it."""
    try:
        return os.path.getsize(final) == 0 and os.path.isfile(final + PART) and os.path.isfile(final + META)
    except OSError:
        return False


def remove_partial(final):
    if left_empty(final):
        patiently(os.unlink, final)
    remove_parts(final)


def remove_parts(final):
    """Only our own files; whatever has the real name is left alone."""
    for suffix in (PART, META, META + ".tmp"):
        try:
            patiently(os.unlink, final + suffix)
        except FileNotFoundError:
            pass


def put_in_place(part, final):
    """Give the finished file its real name without ever replacing a file that is already there."""
    try:
        os.link(part, final)
    except FileExistsError:
        raise
    except OSError:  # this drive has no hard links (exFAT, some network drives)
        if WINDOWS:  # there a rename never replaces a file
            patiently(os.rename, part, final)
            return
        os.close(os.open(final, os.O_CREAT | os.O_EXCL))  # claims the name, or fails if it is taken
        try:
            patiently(os.replace, part, final)
        except OSError:
            os.unlink(final)
            raise


def plan(total, ranges):
    n = 1 if not ranges or total < SPLIT_FROM else MAX_PIECES
    step = total // n
    return [{"start": i * step, "end": total - 1 if i == n - 1 else (i + 1) * step - 1, "done": 0} for i in range(n)]


def usable(pieces, total):
    """True when saved pieces describe a file of this size from begin to end."""
    try:
        at = 0
        for p in pieces:
            if any(type(p[k]) is not int for k in ("start", "end", "done")) or p["start"] != at:
                return False
            at = p["end"] + 1
            if not 0 <= p["done"] <= at - p["start"]:
                return False
        return at == total > 0
    except (TypeError, KeyError):
        return False


class Download:
    def __init__(self, cfg, emit):
        self.url, self.final, self.token = cfg["url"], cfg["final"], cfg.get("token")
        self.base = {k: cfg.get(k) for k in ("id", "url", "filename", "directory")}
        self.others = cfg.get("others") or []  # downloads that were already going: their files and sizes
        self.emit = emit
        self.pieces, self.fd, self.where, self.stamp = [], None, None, 0
        self.relocating = asyncio.Lock()
        self.reporting = asyncio.Event()  # set = stop reporting
        self.finished = self.stopping = False
        self.trouble = None  # why writing has to stop
        self.whole_at = None  # the stamp of the fresh look taken after the site sent the whole file instead of a part
        self.saving = asyncio.Lock()  # one progress save at a time, so an older snapshot never lands last

    def received(self):
        return sum(p["done"] for p in self.pieces)

    async def save_progress(self):
        """Save the progress in a thread, one save at a time, the count taken once it is this save's turn.
        The turn is only given up once the disk write has ended, also when this is canceled: a write still
        going on could otherwise land after a newer one."""
        async with self.saving:
            snap = [dict(p) for p in self.pieces]

            def checkpoint():
                self.sync(flush)  # the data first, so the saved count never runs ahead of it
                write_meta(self.final, {**self.base, "total": self.where["total"], "etag": self.where["etag"],
                                        "sha": self.where["sha"], "pieces": snap})
            writing = asyncio.ensure_future(asyncio.to_thread(checkpoint))
            canceled = False
            while not writing.done():
                try:
                    await asyncio.shield(writing)
                except asyncio.CancelledError:
                    canceled = True  # wait on, then pass the cancel along
                except Exception:  # noqa: BLE001 - its own error is raised below
                    pass
            if canceled:
                raise asyncio.CancelledError
            writing.result()

    def save(self):
        write_meta(self.final, {**self.base, "total": self.where["total"], "etag": self.where["etag"],
                                "sha": self.where["sha"], "pieces": [dict(p) for p in self.pieces]})

    def open_partial(self):
        part, w, old = self.final + PART, self.where, read_meta(self.final)
        same = (old and w["ranges"] and old.get("url") == self.url and old.get("total") == w["total"]
                and ((w["sha"] and old.get("sha") == w["sha"]) or (w["etag"] and old.get("etag") == w["etag"]))
                and usable(old.get("pieces"), w["total"]) and os.path.exists(part) and os.path.getsize(part) == w["total"])
        if not same:
            remove_partial(self.final)  # of no use any more
        elif left_empty(self.final):
            patiently(os.unlink, self.final)
        here = drive(self.final)
        others = sum(max(0, o["total"] - on_disk(o["final"] + PART)) for o in self.others
                     if drive(o["final"]) == here and not os.path.exists(o["final"]))
        self.others = []  # only true at the start; by the time a file starts over they may be gone
        short = max(0, w["total"] - on_disk(part)) + others + RESERVE - self.free()
        if short > 0:
            raise Stop(f"Not enough disk space{' for this and the other downloads' if others else ''}: "
                       f"free up {short / 1e9:.1f} GB, then try again.")
        try:  # a drive can refuse to write even with space shown free (a full or damaged file system)
            self.fd = os.open(part, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0) | (0 if same else os.O_TRUNC), 0o644)
            if same:
                self.pieces = old["pieces"]
            else:
                self.pieces = plan(w["total"], w["ranges"] and allow_gaps(self.fd))
                set_size(self.fd, w["total"])
            self.save()
        except OSError as e:
            raise Stop(f"Could not write the file: {e.strerror or e}")

    def free(self):
        return shutil.disk_usage(os.path.dirname(self.final)).free

    def sync(self, how):
        """Make sure the data is on the drive. A drive reports lost data only once, so remember it."""
        try:
            how(self.fd)
        except OSError as e:
            self.trouble = Stop(f"Could not write the file: {e.strerror or e}")
            raise self.trouble

    def changed(self, etag):
        """Without a checksum, the site's own mark for a file (ETag) tells whether it is still the same one."""
        return not self.where["sha"] and self.where["etag"] is not None and etag != self.where["etag"]

    async def relocate(self, session, seen):
        """Site links expire; ask for a fresh one, once for all pieces."""
        async with self.relocating:
            if self.stamp != seen:
                return
            try:
                new = await locate(session, self.url, self.token)
            except Stop as e:  # progress is kept anyway; the usual number of tries applies
                if not e.keep:
                    raise
                raise Retry(str(e)) from None
            if (new["total"] != self.where["total"] or (self.where["sha"] and new["sha"] != self.where["sha"])
                    or self.changed(new["etag"])):
                raise Stop(CHANGED, keep=False)
            new = {**new, "sha": self.where["sha"], "ranges": self.where["ranges"] and new["ranges"]}
            if self.where["ranges"] and not new["ranges"]:
                raise OnlyWhole(new)
            self.where = new
            self.stamp += 1

    async def fetch_piece(self, session, p):
        seen, first, last = self.stamp, p["start"] + p["done"], p["end"]
        extra = {"Range": f"bytes={first}-{last}"} if self.where["ranges"] else {}
        async with session.get(self.where["at"], headers=headers_for(self.where["at"], self.token, extra), allow_redirects=False) as r:
            if r.status in (429, 500, 502, 503, 504):
                raise Retry(f"The site is busy (HTTP {r.status}).", retry_after(r.headers))
            if r.status in (301, 302, 303, 307, 308, 401, 403, 404, 410):
                await self.relocate(session, seen)
                raise Retry(f"The download link expired (HTTP {r.status}).")
            # Every answer passes these same checks before any of it is used: it is the part we asked for
            # or the whole file, it is not compressed, and it is still the same file.
            total, ranges = self.where["total"], self.where["ranges"]
            size_fits = r.content_length == total or (r.content_length is None and not is_text(r.content_type))
            text = is_text(r.content_type) or r.content_type in WEB_PAGE  # an error message, whatever its length
            whole = r.status == 200 and size_fits and not text
            part = ranges and r.status == 206 and r.headers.get("content-range") == f"bytes {first}-{last}/{total}" and not text
            if not whole and not part:
                raise Retry(f"The site sent something other than the file (HTTP {r.status}).")
            if is_compressed(r.headers):
                raise Retry(COMPRESSED)
            if self.changed(r.headers.get("etag")):  # also when the mark is missing
                raise Stop(CHANGED, keep=False)
            if ranges and whole:  # one odd answer must not cost the saved progress
                if self.whole_at is not None and seen >= self.whole_at:  # again, on a link checked after the last one
                    raise OnlyWhole({**self.where, "ranges": False})
                # A fresh look now (unless another piece takes one meanwhile); an earlier one does not count.
                # It also starts over in one go if the site now says it sends no parts.
                await self.relocate(session, self.stamp)
                self.whole_at = self.stamp
                raise Retry("The site sent the whole file instead of the part asked for.")
            if part:
                self.whole_at = None  # parts work again: a later odd answer gets its own second chance
            buf, began = bytearray(), p["done"]
            async for chunk in r.content.iter_any():
                buf += chunk
                if p["start"] + p["done"] + len(buf) > last + 1:
                    if p["done"] != began:  # nothing of a wrong answer counts, also what was already written
                        p["done"] = began
                        try:  # a save from meanwhile may hold the wrong count: replace it now
                            await self.save_progress()
                        except OSError:
                            pass  # the next regular save tries again
                    raise Retry("The site sent more data than expected.")
                # The block that completes the part waits until the answer has ended cleanly: an answer that
                # breaks off at the very end (or a pause right then) must not leave the part counted as done.
                if len(buf) >= 2 * MIB and p["start"] + p["done"] + len(buf) <= last:
                    await self.put(p, bytes(buf))
                    buf.clear()
            if buf:  # the answer ended cleanly
                await self.put(p, bytes(buf))
        if p["start"] + p["done"] != last + 1:
            raise Retry("The connection closed early.")

    async def put(self, p, data):
        if self.trouble:
            raise self.trouble
        at = p["start"] + p["done"]

        def write():
            view, off = memoryview(data), 0
            while off < len(data):
                off += write_at(self.fd, view[off:], at + off)
        writing = asyncio.create_task(asyncio.to_thread(write))
        try:
            await asyncio.shield(writing)
        except asyncio.CancelledError:
            await asyncio.wait({writing})  # a late write must never end up in a file that is started over
            raise
        p["done"] += len(data)

    async def run_piece(self, session, p):
        fails = 0
        while p["start"] + p["done"] <= p["end"]:
            if self.trouble:  # a drive problem found meanwhile ends this before another request
                raise self.trouble
            before = p["done"]
            try:
                await self.fetch_piece(session, p)
                continue
            except (Retry, aiohttp.ClientError, asyncio.TimeoutError) as e:
                error = e
            except OSError as e:
                raise Stop(f"Could not write the file: {e.strerror or e}")
            if self.trouble:  # found while this request was going: it, not the site's answer, is the reason to stop
                raise self.trouble
            if self.where["ranges"] and p["done"] > before:
                fails = 0
            fails += 1
            if not self.where["ranges"]:
                p["done"] = 0  # this site cannot continue a file, only start again
            if fails >= MAX_TRIES:
                raise Stop(str(error) or "The connection stalled.")
            await asyncio.sleep(getattr(error, "wait", None) or 2 ** (fails - 1))

    async def report(self):
        seen, saved = collections.deque(), time.monotonic()
        while not self.reporting.is_set():
            now, got = time.monotonic(), self.received()
            seen.append((now, got))
            while now - seen[0][0] > 6:
                seen.popleft()
            span = now - seen[0][0]
            self.emit(t="progress", received=got, total=self.where["total"],
                      speed=max(0, (got - seen[0][1]) / span) if span >= 1 else None)
            if now - saved >= 5:
                saved = now
                try:
                    await self.save_progress()
                except OSError:
                    pass  # busy for a moment; the next round tries again
                try:  # also when the progress could not be saved: on a full drive it never can
                    if await asyncio.to_thread(self.free) < RESERVE // 2 and self.received() < self.where["total"]:
                        self.trouble = Stop(ALMOST_FULL)
                except OSError:
                    pass
            try:
                await asyncio.wait_for(self.reporting.wait(), 0.5)
            except asyncio.TimeoutError:
                pass

    async def run(self):
        os.makedirs(os.path.dirname(self.final), exist_ok=True)
        async with new_session() as session:
            for attempt in range(MAX_TRIES):
                try:
                    self.where = await locate(session, self.url, self.token)
                    break
                except (Retry, aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                    if attempt == MAX_TRIES - 1:
                        raise Stop(f"Could not reach the site: {e or 'no answer'}")
                    await asyncio.sleep(getattr(e, "wait", None) or 2 ** attempt)
            whole = await self.fetch_all(session)
            if whole:  # at most once: after this, parts are never asked for again
                os.close(self.fd)
                self.fd, self.where = None, whole
                await self.fetch_all(session)
        await asyncio.to_thread(self.finish)

    async def fetch_all(self, session):
        """Fetch every piece. Returns the new place when the file has to be fetched again in one go."""
        self.open_partial()
        self.reporting.clear()
        reporter = asyncio.create_task(self.report())
        try:
            async with asyncio.TaskGroup() as group:
                for p in self.pieces:
                    group.create_task(self.run_piece(session, p))
        except BaseExceptionGroup as many:
            if self.stopping:  # a pause or cancel came in at the same moment
                raise asyncio.CancelledError from None
            useless = [e for e in many.exceptions if isinstance(e, Stop) and not e.keep]  # e.g. the file changed
            if self.trouble and not useless:  # a drive problem is the real reason, whichever piece stopped first
                raise self.trouble from None
            for e in many.exceptions:
                if not isinstance(e, OnlyWhole):
                    raise e from None
            return many.exceptions[0].where
        finally:
            self.reporting.set()  # let it end by itself, so no late save follows the final one
            await asyncio.gather(reporter, return_exceptions=True)

    def finish(self):
        part, total = self.final + PART, self.where["total"]
        # A low-space warning that came in while the last bytes were being written does not matter any more.
        if self.trouble and not (str(self.trouble) == ALMOST_FULL and self.received() == total):
            raise self.trouble
        self.sync(os.fsync)
        try:
            self.save()
        except OSError as e:  # the drive filled up after the last check; the data itself is safe
            raise Stop(f"Could not write the file: {e.strerror or e}")
        self.emit(t="verify", received=total, total=total)
        if os.path.getsize(part) != total:
            raise Stop("The finished file has the wrong size.", keep=False)
        if self.where["sha"]:
            with open(part, "rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != self.where["sha"]:
                    raise Stop("The finished file is damaged (checksum does not match). Try again.", keep=False)
        os.close(self.fd)  # Windows cannot move or remove an open file
        self.fd = None
        try:
            put_in_place(part, self.final)
        except FileExistsError:  # whatever it is, it stays; so does the finished download, in case it is only a placeholder
            raise Stop("A file with this name appeared meanwhile and was left alone. The download is kept: "
                       "move or delete that file, then click Download again.")
        self.finished = True
        remove_partial(self.final)

    def close(self, keep):
        if self.fd is not None:
            if keep and self.where and not self.trouble and os.path.exists(self.final + PART):
                try:
                    self.sync(flush)
                    self.save()
                except (OSError, Stop):
                    pass  # the last saved progress still holds
            os.close(self.fd)
            self.fd = None
        if not keep:
            remove_partial(self.final)


async def main():
    def emit(**kw):
        print(json.dumps(kw), flush=True)

    loop = asyncio.get_running_loop()
    job = Download(json.loads(sys.stdin.buffer.readline()), emit)
    work = asyncio.create_task(job.run())
    asked, said = asyncio.Event(), []

    def listen():  # a thread, because Windows cannot wait for this input any other way
        said.append(sys.stdin.buffer.readline().strip())  # empty when ComfyUI goes away
        loop.call_soon_threadsafe(asked.set)

    threading.Thread(target=listen, daemon=True).start()
    stop = asyncio.create_task(asked.wait())
    await asyncio.wait({work, stop}, return_when=asyncio.FIRST_COMPLETED)
    keep, end = True, {"outcome": "paused"}
    if not work.done():
        job.stopping = True
        work.cancel()
        keep = said != [b"cancel"]
    try:
        await work
        end = {"outcome": "completed"}
    except asyncio.CancelledError:
        pass
    except Stop as e:
        keep, end = e.keep, {"outcome": "error", "error": str(e), "repo": e.repo}
    except Exception as e:  # noqa: BLE001 - report anything unexpected instead of vanishing
        end = {"outcome": "error", "error": f"{type(e).__name__}: {e}", "repo": None}
    await loop.shutdown_default_executor()  # let the last disk writes finish
    if job.finished:  # it was saved just as a stop came in
        end = {"outcome": "completed"}
    else:
        try:
            job.close(keep)
        except OSError:
            pass  # the partial file could not be removed; the outcome still has to be told
    emit(t="end", received=job.received(), **end)
    os._exit(0)  # stdin may still be open


if __name__ == "__main__":
    asyncio.run(main())
