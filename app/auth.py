"""Viewer identity.

Hosted copies ask the official Cursor helper. A machine you run yourself, with no
platform app id, is the single local operator. Forged identity headers never
fall through to that operator.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading

from app.settings import hosted, identity_bridge_script

logger = logging.getLogger("strata.auth")

_LOCAL = {
    "verified": True,
    "simulated": False,
    "sub": "local",
    "kind": "person",
    "name": "Local operator",
    "stage": "production",
    "appVisibility": "private",
}
def local_operator() -> dict:
    return dict(_LOCAL)


class IdentityBridge:
    def __init__(self) -> None:
        self._proc: subprocess.Popen[str] | None = None
        self._lock = threading.Lock()

    def available(self) -> bool:
        return shutil.which("node") is not None and identity_bridge_script().is_file()

    def check(self, headers: dict[str, str]) -> dict:
        with self._lock:
            self._ensure()
            assert self._proc and self._proc.stdin and self._proc.stdout
            self._proc.stdin.write(json.dumps(headers) + "\n")
            self._proc.stdin.flush()
            line = self._readline(self._proc.stdout, 8)
            if not line:
                self._stop()
                return {"verified": False, "reason": "checker_unavailable"}
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                self._stop()
                return {"verified": False, "reason": "checker_unavailable"}
            if not isinstance(data, dict):
                return {"verified": False, "reason": "checker_unavailable"}
            return data

    def shutdown(self) -> None:
        with self._lock:
            self._stop()

    def _ensure(self) -> None:
        if self._proc and self._proc.poll() is None:
            return
        script = identity_bridge_script()
        self._proc = subprocess.Popen(
            ["node", str(script)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            cwd=str(script.parent),
            bufsize=1,
        )

    def _readline(self, stdout, timeout: float) -> str:
        box: list[str] = []

        def read() -> None:
            try:
                box.append(stdout.readline())
            except Exception:
                box.append("")

        thread = threading.Thread(target=read, daemon=True)
        thread.start()
        thread.join(timeout)
        if thread.is_alive():
            self._stop()
            return ""
        return box[0] if box else ""

    def _stop(self) -> None:
        proc = self._proc
        self._proc = None
        if not proc:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        if proc.poll() is None:
            proc.kill()


bridge = IdentityBridge()


def header_map(headers) -> dict[str, str]:
    """Copy only the identity headers. Nothing else is sent to the checker."""
    out: dict[str, str] = {}
    for key in ("x-cursor-identity-v2", "x-cursor-identity"):
        value = headers.get(key) if hasattr(headers, "get") else None
        if isinstance(value, str) and value.strip():
            out[key] = value
    return out


def identify(headers: dict[str, str]) -> dict:
    """Self-host is one local operator. A presented identity header must verify."""
    if headers or hosted():
        if not bridge.available():
            return {"verified": False, "reason": "checker_unavailable"}
        try:
            return bridge.check(headers)
        except Exception:
            logger.exception("identity checker failed")
            return {"verified": False, "reason": "checker_unavailable"}
    return local_operator()


def owner_key(identity: dict) -> str:
    stage = identity.get("stage")
    if stage not in {"production", "preview"}:
        stage = "production"
    sub = str(identity.get("sub") or "")
    return f"{stage}:{sub}"


def public_viewer(identity: dict) -> dict:
    kind = identity.get("kind") or "person"
    name = str(identity.get("name") or "").strip() or "Signed-in viewer"
    label = name if kind == "person" else f"{name} key"
    return {
        "name": name if kind == "person" else label,
        "kind": kind,
        "label": label,
        "simulated": bool(identity.get("simulated")),
        "app_visibility": identity.get("appVisibility") or "",
    }


def shutdown() -> None:
    bridge.shutdown()


def node_on_path() -> bool:
    return os.environ.get("PATH", "") != "" and shutil.which("node") is not None
