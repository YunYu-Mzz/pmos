"""Test-only subprocess harness for ``test_collect_triggered_process.py``.

Imports ``pmos.cli`` and ``pmos.triggered``, replaces only ``cli._browser``
(and optionally adjusts test-only timing parameters / records release order),
then runs ``cli.main(argv)`` verbatim. Never imported by production code.
"""
from __future__ import annotations

import asyncio
import dataclasses
import fcntl
import io
import json
import os
import sys
import time
import zipfile
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
PMOS_ROOT = TESTS_DIR.parent
for entry in (str(PMOS_ROOT), str(TESTS_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from pmos import cli, triggered  # noqa: E402
from pmos.engine import Engine  # noqa: E402
from pmos.province import Province  # noqa: E402
from pmos.validate import Response  # noqa: E402


def _xlsx_bytes(marker: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as book:
        book.writestr("[Content_Types].xml", b"types")
        book.writestr("xl/workbook.xml", b"<workbook/>" + marker)
    return buf.getvalue()


def _probe_lock_held(lock_path: Path) -> bool:
    if not lock_path.exists():
        return False
    fd = os.open(lock_path, os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _touch_atomic(path_str: str | None, text: str = "ready\n") -> None:
    if not path_str:
        return
    target = Path(path_str)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, target)


def main() -> int:
    cfg_path = Path(sys.argv[1])
    argv = sys.argv[2:]
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    events_path = Path(cfg["events_file"])

    def record(event: str, **extra) -> None:
        line = json.dumps({"at": time.monotonic(), "event": event, **extra}, ensure_ascii=False)
        with events_path.open("a", encoding="utf-8") as stream:
            stream.write(line + "\n")
            stream.flush()

    if cfg.get("grace_seconds") is not None:
        triggered.TERM_INFLIGHT_GRACE_SECONDS = float(cfg["grace_seconds"])

    if cfg.get("response_interval_seconds") is not None:
        interval = float(cfg["response_interval_seconds"])
        orig_load = Province.load

        @classmethod
        def patched_load(cls, province_id: str, *args, **kwargs):
            prov = orig_load(province_id, *args, **kwargs)
            prov.policy = dataclasses.replace(
                prov.policy,
                response_interval_seconds=interval,
                lane_intervals={k: interval for k in prov.policy.lane_intervals},
            )
            return prov

        Province.load = patched_load

    send_delay = float(cfg.get("send_delay_seconds", 0.05))
    inflight_ready = cfg.get("inflight_ready_file")
    spacing_ready = cfg.get("spacing_ready_file")

    class FakeAsyncTransport:
        def __init__(self) -> None:
            self.count = 0

        def ready(self, _request: dict) -> bool:
            return True

        async def send(self, request: dict) -> Response:
            self.count += 1
            idx = self.count
            record("send_start", index=idx)
            if idx == 1:
                _touch_atomic(inflight_ready, f"inflight:{idx}\n")
            if send_delay > 0:
                await asyncio.sleep(send_delay)
            record("send_done", index=idx)
            return Response(200, "application/vnd.ms-excel", _xlsx_bytes(f"item-{idx}".encode("ascii")))

    class FakePlaywright:
        def __init__(self, lock_path: Path) -> None:
            self._lock_path = lock_path

        async def stop(self) -> None:
            held = _probe_lock_held(self._lock_path)
            record("playwright.stop", lock_held=held)

    async def fake_browser(province: Province, *, record: bool = False):
        _ = record
        lock_path = province.instance() / "state" / ".worker.lock"
        held = _probe_lock_held(lock_path)
        events_record_attach(lock_held=held)
        return FakePlaywright(lock_path), FakeAsyncTransport(), None, None

    def events_record_attach(**extra) -> None:
        record("browser.attach", **extra)

    class TrackedEngine(Engine):
        def spacing_wait(self, kind: str, lane: str | None = None) -> float:
            wait = super().spacing_wait(kind, lane)
            if kind == "collect" and wait > 0:
                record("spacing_wait", wait=round(wait, 3))
                _touch_atomic(spacing_ready, f"wait:{wait}\n")
            return wait

        def release(self) -> None:
            lock_path = self.instance / "state" / ".worker.lock"
            super().release()
            held = _probe_lock_held(lock_path)
            record("release_lock", lock_held=held)

    cli._browser = fake_browser
    cli.Engine = TrackedEngine
    return cli.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
