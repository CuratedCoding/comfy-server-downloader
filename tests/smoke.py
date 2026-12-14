"""Checks a running ComfyUI that has this plugin: python tests/smoke.py http://127.0.0.1:8188 <models folder>
Downloads one 67 MB model. Uses only Python's standard library."""
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE, MODELS = sys.argv[1].rstrip("/"), sys.argv[2]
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
check("the page loads the plugin before its own scripts", 0 <= page.find("server_downloads/bridge.js") <= page.find("<script") + 40)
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
sys.exit(1 if failed else 0)
