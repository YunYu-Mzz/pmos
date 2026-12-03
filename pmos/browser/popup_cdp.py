"""Loopback-only access to Chromium's flattened popup CDP session."""
import asyncio
import json
from itertools import count
from pathlib import Path
import re
from urllib.parse import urlsplit

from .attach import _browser_socket, cdp_endpoint


def request_frame(request):
    try:
        return request.frame
    except Exception:
        # Playwright has already sent the Frame channel for the route, but
        # request.frame raises until the popup's Page is published. Read only
        # that channel so the browser can still verify its CDP target ID.
        from playwright._impl._async_base import mapping

        frame_channel = request._impl_obj._initializer.get("frame")
        return mapping.from_impl(frame_channel._object) if frame_channel is not None else None


class PopupCDP:
    def __init__(self, callback, timeout):
        self.callback, self.timeout = callback, timeout
        self.ids = count(1)
        self.pending = {}
        self.process = self.reader = None
        self.live = False

    async def open(self, browser):
        from playwright._impl._driver import compute_driver_executable

        async def endpoint():
            address = await asyncio.to_thread(cdp_endpoint, browser)
            parsed = urlsplit(address)
            if parsed.scheme == "http":
                address = await asyncio.to_thread(_browser_socket, parsed.port)
            if not isinstance(address, str) or not re.fullmatch(
                    rf"ws://127\.0\.0\.1:{parsed.port}/devtools/browser/[A-Za-z0-9-]+", address):
                raise ValueError("popup_cdp_endpoint_invalid")
            return address

        async with asyncio.timeout(self.timeout):
            address = await endpoint()
            node, _ = compute_driver_executable()
            self.process = await asyncio.create_subprocess_exec(
                node, "--experimental-websocket", str(Path(__file__).with_suffix(".mjs")),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=96 * 1024 * 1024)
            self.process.stdin.write(json.dumps(address).encode() + b"\n")
            await self.process.stdin.drain()
            if json.loads(await self.process.stdout.readline()) != {"ready": True}:
                raise ValueError("popup_cdp_not_ready")
            self.live = True
            self.reader = asyncio.create_task(self._read())

    async def _read(self):
        try:
            while line := await self.process.stdout.readline():
                message = json.loads(line)
                if "id" not in message:
                    self.callback(message)
                elif (future := self.pending.get(message["id"])) is not None and not future.done():
                    if "error" in message:
                        future.set_exception(ValueError("popup_cdp_command_failed"))
                    else:
                        future.set_result(message.get("result", {}))
        finally:
            self.live = False
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(ValueError("popup_cdp_disconnected"))

    async def send(self, method, params=None, *, session_id=None):
        if not self.live:
            raise ValueError("popup_cdp_disconnected")
        ident = next(self.ids)
        message = {"id": ident, "method": method, "params": params or {}}
        if session_id is not None:
            message["sessionId"] = session_id
        self.pending[ident] = future = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(self.timeout):
                self.process.stdin.write(json.dumps(message).encode() + b"\n")
                await self.process.stdin.drain()
                return await future
        finally:
            self.pending.pop(ident, None)

    async def close(self):
        if self.process is None:
            return
        self.process.stdin.close()
        try:
            await asyncio.wait_for(self.process.wait(), 2)
        except TimeoutError:
            try:
                self.process.kill()
            except ProcessLookupError:
                pass
            await self.process.wait()
        finally:
            if self.reader is not None:
                await asyncio.gather(self.reader, return_exceptions=True)
