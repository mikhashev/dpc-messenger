"""A stand-in for ComfyUI's `main.py`, copied into a test's install folder as `main.py` and run as a
child process by the ComfyUI supervisor tests: `--listen` and `--port` as ComfyUI takes them, any
other argument kept, `GET /system_stats`, `GET /queue`, `POST /free`. No GPU, no model.

`FAKE_COMFYUI_ARGV`, when set, is a file the command line is written to as JSON at start.
`FAKE_COMFYUI_QUEUE`, when set, is a file whose JSON `/queue` answers (else an empty queue).
`FAKE_COMFYUI_MODE=exit_at_start` exits with code 3 before listening. SIGTERM (POSIX) or SIGBREAK
(Windows) stops it with exit code 0, after `FAKE_COMFYUI_STOP_DELAY_S` seconds of still answering
when that is set (a slow stop, for the race of a start with a stop).
`FAKE_COMFYUI_BOOT_DELAY_S` sleeps that long before listening (a slow boot), with the platform's
default signal handling, so a stop during the boot ends it at once.
"""

import argparse
import asyncio
import json
import os
import signal
import sys

from aiohttp import web


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8188)
    args, _rest = ap.parse_known_args()
    record = os.environ.get("FAKE_COMFYUI_ARGV")
    if record:
        with open(record, "w", encoding="utf-8") as f:
            json.dump(sys.argv, f)
    if os.environ.get("FAKE_COMFYUI_MODE") == "exit_at_start":
        sys.exit(3)
    boot = float(os.environ.get("FAKE_COMFYUI_BOOT_DELAY_S") or 0)
    if boot:
        import time
        time.sleep(boot)

    async def system_stats(_req):
        return web.json_response({"system": {"comfyui_version": "0.0.0-fake"}, "devices": []})

    async def queue(_req):
        path = os.environ.get("FAKE_COMFYUI_QUEUE")
        if path and os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                return web.json_response(json.load(f))
        return web.json_response({"queue_running": [], "queue_pending": []})

    async def free(_req):
        return web.json_response({})

    async def run():
        app = web.Application()
        app.add_routes([web.get("/system_stats", system_stats), web.get("/queue", queue),
                        web.post("/free", free)])
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, args.listen, args.port).start()
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()

        delay = float(os.environ.get("FAKE_COMFYUI_STOP_DELAY_S") or 0)

        def on_signal(*_):
            loop.call_soon_threadsafe(loop.call_later, delay, stop.set)
        for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), on_signal)
        await stop.wait()
        await runner.cleanup()

    asyncio.run(run())
    sys.exit(0)


if __name__ == "__main__":
    main()
