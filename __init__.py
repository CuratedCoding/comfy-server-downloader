"""Curated's Comfy Server Downloader (CCSD): makes ComfyUI's own Download buttons save models on the computer that runs ComfyUI."""
import logging
import os
import sys

NODE_CLASS_MAPPINGS = {}

if os.name == "nt":
    logging.warning("[server-downloads] Windows is not supported yet; downloads go to the browser as before")
elif sys.version_info < (3, 11):
    logging.warning("[server-downloads] needs Python 3.11 or newer; downloads go to the browser as before")
else:
    try:
        from server import PromptServer

        from .manager import register

        register(PromptServer.instance)
    except Exception:  # noqa: BLE001 - never stop ComfyUI from starting
        logging.exception("[server-downloads] could not start; downloads go to the browser as before")
