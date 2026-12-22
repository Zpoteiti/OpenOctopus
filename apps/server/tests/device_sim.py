"""A simulated v2 device for integration tests.

Speaks the Device RPC v4 protocol over WebSocket against a local temporary
directory that acts as the device's filesystem:

- ``pair``        — redeem a one-time pairing code, receive ``paired``.
- ``heartbeat``   — keepalive (server refreshes ``last_seen_at``).
- ``rpc.request`` — the server pushes an op; the simulator executes it
  against the virtual FS and answers with ``rpc.response``.

Ops implemented: ``ping``, ``file.list`` (empty path normalizes to ``"."``),
``file.read`` (windowed), ``file.write``, ``file.delete``, ``file.glob``,
``file.grep``, ``exec.run`` (real shell subprocess inside the device root).
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import json
import re
import subprocess
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import websockets
from websockets.asyncio.client import ClientConnection

from ovo_server.protocol.device_rpc import (
    CapabilityFlags,
    PairResponse,
)

_MAX_LIST_ENTRIES = 500
_MAX_FILE_BYTES = 10 * 1024 * 1024


class SimulatedDevice:
    """One connected simulated device backed by a temporary directory."""

    def __init__(self, ws_url: str, root: Path, token: str) -> None:
        self._ws_url = ws_url
        self._root = Path(root)
        self._token = token
        self._ws: ClientConnection | None = None
        self._serve_task: asyncio.Task[None] | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None
        self.paired: PairResponse | None = None
        self._processed_request_ids: set[str] = set()
        # Phase 3 P3-PR0: record every received (op, payload) so tests can
        # prove ``target_device`` was stripped before the device handler.
        self.received_payloads: list[dict[str, Any]] = []
        self._device_name = "sim-device"
        # Virtual browser state (identifies the answering device in tests).
        self._browser_url = ""

    # -- lifecycle ---------------------------------------------------------------

    @property
    def root(self) -> Path:
        return self._root

    def seed(self, relative_path: str, content: str) -> Path:
        """Create a file (and parent dirs) inside the device root."""
        target = self._root / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return target

    async def connect_and_pair(
        self,
        pairing_code: str,
        *,
        device_name: str = "sim-device",
        platform: str = "linux-test",
        capabilities: CapabilityFlags | None = None,
        heartbeat_interval: float | None = None,
    ) -> PairResponse:
        ws_base = self._ws_url.replace("http://", "ws://").replace("https://", "wss://")
        url = f"{ws_base}/api/v2/devices/ws?token={self._token}"
        self._ws = await websockets.connect(url, max_size=None)
        self._device_name = device_name
        pair_frame: dict[str, Any] = {
            "type": "pair",
            "pairing_code": pairing_code,
            "device_name": device_name,
            "platform": platform,
        }
        if capabilities is not None:
            pair_frame["capabilities"] = capabilities.model_dump()
        await self._ws.send(json.dumps(pair_frame))

        first = json.loads(await self._ws.recv())
        if first.get("type") == "pair_failed":
            raise RuntimeError(f"pairing failed: {first}")
        self.paired = PairResponse.model_validate(first)

        self._serve_task = asyncio.create_task(self._serve())
        if heartbeat_interval is not None:
            self._heartbeat_task = asyncio.create_task(
                self._heartbeat_loop(heartbeat_interval)
            )
        return self.paired

    async def _heartbeat_loop(self, interval: float) -> None:
        """Keep ``last_seen_at`` fresh so routing rosters stay online."""
        assert self._ws is not None
        try:
            while True:
                await asyncio.sleep(interval)
                await self._ws.send(json.dumps({"type": "heartbeat"}))
        except (websockets.exceptions.ConnectionClosed, OSError):
            return
        except asyncio.CancelledError:
            raise

    async def heartbeat(self) -> None:
        assert self._ws is not None
        await self._ws.send(json.dumps({"type": "heartbeat"}))

    async def close(self) -> None:
        if self._heartbeat_task is not None:
            self._heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._heartbeat_task
            self._heartbeat_task = None
        if self._ws is not None:
            await self._ws.close()
            self._ws = None
        if self._serve_task is not None:
            self._serve_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._serve_task
            self._serve_task = None

    # -- internal ------------------------------------------------------------------

    async def _serve(self) -> None:
        assert self._ws is not None
        try:
            async for raw in self._ws:
                frame = json.loads(raw)
                kind = frame.get("type")
                if kind == "rpc.request":
                    await self._handle_rpc(frame)
                # pong / other frames: ignore (device side).
        except websockets.exceptions.ConnectionClosed:
            return
        except asyncio.CancelledError:
            raise

    async def _handle_rpc(self, frame: dict[str, Any]) -> None:
        assert self._ws is not None
        request_id = str(frame.get("request_id", ""))
        # Deduplicate: NATS may deliver the same request twice in edge cases.
        if request_id in self._processed_request_ids:
            return
        self._processed_request_ids.add(request_id)

        op = str(frame.get("op", ""))
        payload = frame.get("payload") or {}
        # Phase 3 P3-PR0: record what the device handler actually received —
        # tests assert ``target_device`` never appears here.
        self.received_payloads.append({"op": op, "payload": payload})
        try:
            result = self._dispatch(op, payload)
            response: dict[str, Any] = {
                "type": "rpc.response",
                "request_id": request_id,
                "ok": True,
                "result": result,
            }
        except Exception as exc:  # noqa: BLE001 — device-side failure
            response = {
                "type": "rpc.response",
                "request_id": request_id,
                "ok": False,
                "error": {"code": "device_error", "message": str(exc)},
            }
        await self._ws.send(json.dumps(response))

    def _dispatch(self, op: str, payload: dict[str, Any]) -> dict[str, Any]:
        if op == "ping":
            return {"pong": True, "at": datetime.now(UTC).isoformat()}
        if op == "file.list":
            return self._file_list(str(payload.get("path", "")))
        if op == "file.read":
            return self._file_read(
                str(payload.get("path", "")),
                int(payload.get("offset", 0)),
                int(payload.get("limit", 2000)),
            )
        if op == "file.write":
            return self._file_write(str(payload.get("path", "")), str(payload.get("content", "")))
        if op == "file.delete":
            return self._file_delete(str(payload.get("path", "")))
        if op == "file.glob":
            return self._file_glob(str(payload.get("pattern", "")), payload.get("path"))
        if op == "file.grep":
            return self._file_grep(
                str(payload.get("pattern", "")),
                payload.get("path"),
                payload.get("glob"),
                int(payload.get("max_count", 200)) if payload.get("max_count") else 200,
                bool(payload.get("ignore_case", False)),
            )
        if op == "exec.run":
            return self._exec_run(
                str(payload.get("command", "")),
                int(payload["timeout"]) if payload.get("timeout") else None,
            )
        if op == "web.fetch":
            url = str(payload.get("url", ""))
            return {
                "url": url,
                "status": 200,
                "body": f"fetched:{url}",
                "via": self._device_name,
            }
        if op == "browser.open":
            self._browser_url = str(payload.get("url", ""))
            return {
                "url": self._browser_url,
                "opened": True,
                "browser": self._device_name,
            }
        if op == "browser.navigate":
            self._browser_url = str(payload.get("url", ""))
            return {
                "url": self._browser_url,
                "navigated": True,
                "browser": self._device_name,
            }
        if op == "browser.snapshot":
            return {
                "url": self._browser_url or "about:blank",
                "title": f"{self._device_name}-page",
                "browser": self._device_name,
                "snapshot": f"snapshot-of-{self._device_name}@{self._browser_url or 'about:blank'}",
            }
        if op == "browser.action":
            # Phase 3 P3-PR3: the generic co-browser op (CDP-driven on the
            # real desktop; simulated here with device-identifiable answers).
            action = str(payload.get("action", ""))
            if action in ("open", "navigate"):
                self._browser_url = str(payload.get("url", ""))
                return {
                    "action": action,
                    "url": self._browser_url,
                    "browser": self._device_name,
                    "ok": True,
                }
            if action == "snapshot":
                snapshot = (
                    f"snapshot-of-{self._device_name}@{self._browser_url or 'about:blank'}"
                )
                return {
                    "action": "snapshot",
                    "url": self._browser_url or "about:blank",
                    "title": f"{self._device_name}-page",
                    "browser": self._device_name,
                    "snapshot": snapshot,
                    "ok": True,
                }
            return {
                "action": action,
                "browser": self._device_name,
                "simulated": True,
                "ok": True,
            }
        if op == "device.mcp_call":
            # Phase 3 P3-PR3: tools of MCP servers mounted on the device
            # (generic MCP surface + native desktop-control tools).
            return {
                "tool": payload.get("tool"),
                "arguments": payload.get("arguments") or {},
                "via": self._device_name,
                "ok": True,
            }
        raise KeyError(f"unsupported op: {op}")

    # -- virtual filesystem ----------------------------------------------------------

    def _resolve(self, raw_path: str) -> Path:
        """Normalize ("" -> ".") and resolve inside the device root."""
        cleaned = (raw_path or "").strip().lstrip("/")
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
        if not cleaned:
            return self._root
        candidate = (self._root / cleaned).resolve()
        root_resolved = self._root.resolve()
        if candidate != root_resolved and not candidate.is_relative_to(root_resolved):
            raise ValueError(f"path escapes the device root: {raw_path}")
        return candidate

    def _file_list(self, raw_path: str) -> dict[str, Any]:
        target = self._resolve(raw_path)
        if not target.exists():
            raise FileNotFoundError(raw_path)
        if not target.is_dir():
            raise IsADirectoryError(raw_path)
        entries: list[dict[str, Any]] = []
        for child in sorted(target.iterdir()):
            stat = child.stat()
            entries.append(
                {
                    "path": child.name,
                    "is_dir": child.is_dir(),
                    "size": stat.st_size,
                    "modified_at": datetime.fromtimestamp(
                        stat.st_mtime, tz=UTC
                    ).isoformat(),
                }
            )
            if len(entries) >= _MAX_LIST_ENTRIES:
                break
        return {"entries": entries}

    def _file_read(self, raw_path: str, offset: int, limit: int) -> dict[str, Any]:
        target = self._resolve(raw_path)
        if not target.exists():
            raise FileNotFoundError(raw_path)
        if target.is_dir():
            raise IsADirectoryError(raw_path)
        text = target.read_text(encoding="utf-8", errors="replace")
        lines = text.splitlines()
        total = len(lines)
        if limit == 0:
            return {"file_data": None, "no_lines_requested": True}
        selected = lines[offset : offset + limit]
        if not selected:
            return {"file_data": None}
        return {
            "file_data": {"content": "\n".join(selected), "encoding": "utf-8"},
            "start_line": offset + 1,
            "end_line": offset + len(selected),
            "total_lines": total,
            "next_offset": (
                offset + len(selected) if offset + len(selected) < total else None
            ),
            "no_lines_requested": False,
        }

    def _file_write(self, raw_path: str, content: str) -> dict[str, Any]:
        target = self._resolve(raw_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content[:_MAX_FILE_BYTES], encoding="utf-8")
        return {"path": raw_path, "error": None}

    def _file_delete(self, raw_path: str) -> dict[str, Any]:
        target = self._resolve(raw_path)
        if not target.exists():
            raise FileNotFoundError(raw_path)
        if target.is_dir():
            import shutil

            shutil.rmtree(target)
        else:
            target.unlink()
        return {"path": raw_path, "error": None}

    def _file_glob(self, pattern: str, raw_path: Any) -> dict[str, Any]:
        base = self._resolve(str(raw_path) if raw_path else "")
        matches: list[dict[str, Any]] = []
        for candidate in sorted(base.rglob("*")):
            if not candidate.is_file():
                continue
            relative = str(candidate.relative_to(self._root))
            if fnmatch.fnmatch(relative, pattern) or fnmatch.fnmatch(
                candidate.name, pattern
            ):
                stat = candidate.stat()
                matches.append(
                    {
                        "path": relative,
                        "size": stat.st_size,
                        "modified_at": datetime.fromtimestamp(
                            stat.st_mtime, tz=UTC
                        ).isoformat(),
                    }
                )
        return {"matches": matches, "truncated": False}

    def _file_grep(
        self,
        pattern: str,
        raw_path: Any,
        glob_pattern: Any,
        max_count: int,
        ignore_case: bool,
    ) -> dict[str, Any]:
        regex = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
        base = self._resolve(str(raw_path) if raw_path else "")
        matches: list[dict[str, Any]] = []
        truncated = False
        for candidate in sorted(base.rglob("*")):
            if not candidate.is_file():
                continue
            relative = str(candidate.relative_to(self._root))
            if glob_pattern and not fnmatch.fnmatch(relative, str(glob_pattern)):
                continue
            text = candidate.read_text(encoding="utf-8", errors="replace")
            for line_no, line in enumerate(text.splitlines(), start=1):
                if regex.search(line):
                    matches.append(
                        {"path": relative, "line": line_no, "text": line}
                    )
                    if len(matches) >= max_count:
                        truncated = True
                        break
            if truncated:
                break
        return {"matches": matches, "truncated": truncated}

    def _exec_run(self, command: str, timeout: int | None) -> dict[str, Any]:
        try:
            completed = subprocess.run(  # noqa: S602 — trusted test device
                command,
                shell=True,
                cwd=str(self._root),
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            output = (completed.stdout or "") + (completed.stderr or "")
            exit_code = completed.returncode
        except subprocess.TimeoutExpired:
            output = "command timed out"
            exit_code = 124
        truncated = len(output) > _MAX_FILE_BYTES
        return {
            "output": output[:_MAX_FILE_BYTES],
            "exit_code": exit_code,
            "truncated": truncated,
        }


def new_request_id() -> str:
    """Helper: a fresh v4 request id (for tests that craft envelopes directly)."""
    return str(uuid.uuid4())
