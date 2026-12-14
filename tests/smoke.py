"""Checks a running ComfyUI that has this extension: python tests/smoke.py http://127.0.0.1:8188 <models folder>
Downloads a 67 MB and a 1.26 GB model. Uses only Python's standard library.
To also check an interrupted download: run "smoke.py plant <models folder>" before ComfyUI starts,
then add the word planted to the command above."""
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE, MODELS, PLANTED = sys.argv[1].rstrip("/"), sys.argv[2], sys.argv[3:] == ["planted"]
LEFT = os.path.join(MODELS, "vae", "interrupted.safetensors")
if BASE == "plant":  # before ComfyUI starts: what an interruption at the last moment leaves behind
    os.makedirs(os.path.dirname(LEFT), exist_ok=True)
    open(LEFT, "wb").close()
    with open(LEFT + ".dlpart", "wb") as f:
        f.write(b"data")
    with open(LEFT + ".dlpart.json", "w", encoding="utf-8") as f:
        json.dump({"id": "planted", "url": "https://huggingface.co/a/b/resolve/main/interrupted.safetensors",
                   "filename": "interrupted.safetensors", "directory": "vae", "total": 4, "etag": None, "sha": "0" * 64,
                   "pieces": [{"start": 0, "end": 3, "done": 4}]}, f)
    sys.exit()
URL = "https://huggingface.co/Comfy-Org/Real-ESRGAN_repackaged/resolve/main/RealESRGAN_x4plus.safetensors"
NAME, SHA = "RealESRGAN_x4plus.safetensors", "37f9a931c215f040aa6d50f711f2cb115f713c46df1d0d6469a8bd7bfe9a60bb"
failed = []


def call(path, data=None, kind="application/json"):
    body = None if data is None else json.dumps(data).encode()
    request = urllib.request.Request(BASE + path, body, {"Content-Type": kind} if body else {})
    try:
        with urllib.request.urlopen(request, timeout=60) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, ""


def check(name, ok, detail=""):
    print("PASS" if ok else "FAIL", name, "" if ok else detail)
    if not ok:
        failed.append(name)


def start(url, filename, directory):
    return json.loads(call("/server_downloads/start", {"url": url, "filename": filename, "directory": directory})[1])


def wait(job, *until):
    for _ in range(600):
        now = next(j for j in json.loads(call("/server_downloads/jobs")[1])["jobs"] if j["id"] == job["id"])
        if now["status"] in until:
            return now
        time.sleep(0.2)
    return now


page = call("/")[1]
check("the page loads the extension before its own scripts", 0 <= page.find("server_downloads/bridge.js") <= page.find("<script") + 40)
if PLANTED:  # never decided by looking for the file: losing it is one of the things to catch
    jobs = json.loads(call("/server_downloads/jobs")[1])["jobs"]
    check("an interrupted download is back as paused", [(j["id"], j["status"]) for j in jobs] == [("planted", "paused")], jobs)
    check("ComfyUI does not list its empty file", "interrupted.safetensors" not in json.loads(call("/models/vae")[1]))
    check("its partial file is kept", os.path.isfile(LEFT + ".dlpart") and os.path.getsize(LEFT + ".dlpart") == 4
          and os.path.isfile(LEFT + ".dlpart.json"))
    call("/server_downloads/control", {"ref": "planted", "action": "cancel"})
check("other sites are refused", "error" in start("https://example.com/a.safetensors", "a.safetensors", "vae"))
check("folders outside the models folder are refused", "error" in start(URL, "../../a.safetensors", "vae"))
check("files that are not models are refused", "error" in start(URL, "a.py", "vae"))
check("unknown folders are refused", "error" in start(URL, NAME, "nowhere"))
check("forms from other websites are refused", call("/server_downloads/start", {}, "text/plain")[0] == 415)

job = start(URL, NAME, "upscale_models")["job"]
done = wait(job, "completed", "error")
path = os.path.join(MODELS, "upscale_models", NAME)
check("a model downloads", done["status"] == "completed", done)
good = False
if os.path.isfile(path):
    with open(path, "rb") as f:
        good = hashlib.file_digest(f, "sha256").hexdigest() == SHA
check("it is in the right folder and undamaged", good, path)
check("no partial files are left", not any(".dlpart" in n for n in os.listdir(os.path.dirname(path))))
check("ComfyUI lists it", NAME in call("/models/upscale_models")[1])
again = start(URL, NAME, "upscale_models")["job"]
check("an existing file is not downloaded again", again["status"] == "completed")

# A big file comes in eight pieces: pause it, check that it stays paused, resume it, compare the checksum.
BIG = "https://huggingface.co/Comfy-Org/Wan_2.1_ComfyUI_repackaged/resolve/main/split_files/clip_vision/clip_vision_h.safetensors"
BIG_NAME, BIG_SHA = "clip_vision_h.safetensors", "64a7ef761bfccbadbaa3da77366aac4185a6c58fa5de5f589b42a65bcc21f161"


def control(job, action):
    return json.loads(call("/server_downloads/control", {"ref": job["id"], "action": action})[1])["ok"]


def state(job):
    return next(j for j in json.loads(call("/server_downloads/jobs")[1])["jobs"] if j["id"] == job["id"])


folder = os.path.join(MODELS, "clip_vision")
path = os.path.join(folder, BIG_NAME)
job = start(BIG, BIG_NAME, "clip_vision")["job"]
for _ in range(1200):
    if state(job)["received"] > 0 or state(job)["status"] in ("completed", "error"):
        break
    time.sleep(0.05)
paused, asked = control(job, "pause"), time.time()
for _ in range(300):  # settled = the progress file on disk and the page agree
    first = state(job)
    try:
        with open(path + ".dlpart.json", encoding="utf-8") as f:
            saved = sum(p["done"] for p in json.load(f)["pieces"])
    except OSError:
        saved = None
    if first["received"] == saved:
        break
    time.sleep(0.2)
settled = time.time() - asked
time.sleep(5)
check("a big download pauses part-way", paused and first["status"] == "paused" and 0 < first["received"] < first["total"]
      and state(job)["received"] == first["received"] == saved, state(job))
print("     paused at", first["received"], "of", first["total"], f"settled after {settled:.1f} s")
control(job, "resume")
done = wait(job, "completed", "error")
check("it resumes and finishes", done["status"] == "completed", done)
good = False
if os.path.isfile(path):
    with open(path, "rb") as f:
        good = hashlib.file_digest(f, "sha256").hexdigest() == BIG_SHA
check("the resumed file is undamaged", good, path)
if os.path.isfile(path):
    os.unlink(path)
job = start(BIG, BIG_NAME, "clip_vision")["job"]
for _ in range(1200):
    if state(job)["received"] > 0 or state(job)["status"] in ("completed", "error"):
        break
    time.sleep(0.05)
control(job, "cancel")
asked = time.time()
wait(job, "cancelled", "completed", "error")
print(f"     cancelled after {time.time() - asked:.1f} s")
check("cancel removes the partial file", state(job)["status"] == "cancelled"
      and not any(n.startswith(BIG_NAME) for n in os.listdir(folder)), state(job))
sys.exit(1 if failed else 0)
