# Curated's Comfy Server Downloader (CCSD)

Unlike the Comfy Desktop app, when you run Comfy Server and use ComfyUI in a web browser, models download to your local
computer and not to the server where they run.

Curated's Comfy Server Downloader is a ComfyUI extension that solves this problem by automatically downloading models to your server's model
folder.

> [!WARNING]
> I curated and tested this extension. Claude Code wrote it. It works on my system, but please review it yourself before
> using it on yours. Use at your own risk.

## How it works

Install the extension, then use ComfyUI in your web browser just like you do in the desktop app.

1. Open a template that has missing models and click **Download** or **Download all**. They download to your server's
   model directory.

   ![ComfyUI listing the missing models](docs/1-missing-models.png)

2. View your downloads in the downloads panel, where you can easily pause, resume or cancel them.

   ![The downloads panel](docs/2-downloading.png)

3. Close the panel with **x** when your downloads finish, or minimize it at any time. Press **J** to hide or reveal it.

   <img src="docs/3-minimized.png" alt="The panel minimized" width="504">

4. If a model needs approval, your browser opens its Hugging Face model card, where you can approve it. Then go back to
   ComfyUI and click **Download** again.

   <img src="docs/4-approval.png" alt="A model that needs approval" width="504">

Models that need approval also need a Hugging Face token on your server. The easiest way to add one is to sign in with
the Hugging Face CLI: `hf auth login`. Other models don't need a token.

## Install

It works with Comfy Server on Linux, Mac and Windows, and needs Python 3.11 or newer. You don't need this extension if you
use the Comfy Desktop app on its own.

Go to your `ComfyUI/custom_nodes` folder and run:

```bash
git clone https://github.com/CuratedCoding/comfy-server-downloader
```

Restart Comfy Server and refresh your browser. That's it. It already knows where your models go.

To update, run `git pull` in the `comfy-server-downloader` folder and restart Comfy Server. To remove it, delete
the folder and restart.

**Using Docker?** To download models that need approval, give the container your token. Add this line under `volumes:`
in your compose file, with your own user name:

```yaml
- /home/YOUR-NAME/.cache/huggingface/token:/run/secrets/hf_token:ro
```

## Security

Please follow best practices to secure your network. Anyone who can open ComfyUI on your server can start downloads
using your Hugging Face token.

## What I've tested

I run it on a DGX Spark, in Docker, with ComfyUI 0.48.0. I've used it from Edge and Safari on a Mac, and it was also
tested in Firefox on Linux.

GitHub's automatic tests install it on Linux (Intel/AMD and ARM), Mac and Windows servers, then download, pause, resume
and cancel real models.

Civitai downloads and Chrome haven't been tried yet.

A ComfyUI update could break this extension. If that happens, remove it and models will download to your local computer
again, as they did before.

## License

[GPL-3.0](LICENSE). This is an independent project, not affiliated with Comfy Org or Hugging Face.
