"""Vercel Sandbox execution environment.

Uses Vercel's sync sandbox client as a Hermes terminal backend. Commands run
through ``sh -lc`` so file tools keep working through shell semantics. The
backend also exposes native detached-process hooks for ``process_registry``.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hermes_constants import get_hermes_home
from tools.credential_files import get_credential_file_mounts, iter_skills_files
from tools.environments.base import BaseEnvironment
from tools.interrupt import is_interrupted

logger = logging.getLogger(__name__)

_SNAPSHOT_STORE = get_hermes_home() / "vercel_sandbox_snapshots.json"
_DEFAULT_SHARED_CONTAINER_DISK_MB = 51200
_DEFAULT_GENERIC_CONTAINER_MEMORY_MB = 5120
_VERCEL_MEMORY_PER_VCPU_MB = 2048


def _load_snapshots() -> dict[str, str]:
    if not _SNAPSHOT_STORE.exists():
        return {}
    try:
        data = json.loads(_SNAPSHOT_STORE.read_text())
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _save_snapshots(data: dict[str, str]) -> None:
    _SNAPSHOT_STORE.parent.mkdir(parents=True, exist_ok=True)
    _SNAPSHOT_STORE.write_text(json.dumps(data, indent=2))


def _snapshot_key(task_id: str) -> str:
    return f"vercel_sandbox:{task_id}"


def _get_snapshot_restore_candidate(task_id: str) -> str | None:
    snapshot_id = _load_snapshots().get(_snapshot_key(task_id))
    return snapshot_id if isinstance(snapshot_id, str) and snapshot_id else None


def _store_snapshot(task_id: str, snapshot_id: str) -> None:
    snapshots = _load_snapshots()
    snapshots[_snapshot_key(task_id)] = snapshot_id
    _save_snapshots(snapshots)


def _delete_snapshot(task_id: str, snapshot_id: str | None = None) -> None:
    snapshots = _load_snapshots()
    key = _snapshot_key(task_id)
    value = snapshots.get(key)
    if value is None:
        return
    if snapshot_id is None or value == snapshot_id:
        snapshots.pop(key, None)
        _save_snapshots(snapshots)


def _normalize_vcpus(value: float | int | None) -> int | None:
    if value in (None, 0):
        return None
    if value < 0:
        raise ValueError("Vercel Sandbox cpu must be a positive whole number of vCPUs")
    if int(value) != value:
        raise ValueError("Vercel Sandbox cpu must be a whole number of vCPUs")
    vcpus = int(value)
    if vcpus <= 0:
        raise ValueError("Vercel Sandbox cpu must be greater than zero")
    return vcpus


def _build_vercel_resources(resource_config: dict[str, Any]) -> dict[str, int] | None:
    resources: dict[str, int] = {}

    vcpus = _normalize_vcpus(resource_config.get("cpu"))
    effective_vcpus = vcpus or 1
    resources["vcpus"] = effective_vcpus

    memory = resource_config.get("memory")
    if memory:
        memory_mb = int(memory)
        if memory_mb <= 0:
            raise ValueError("Vercel Sandbox memory must be a positive integer in MB")
        required_memory_mb = effective_vcpus * _VERCEL_MEMORY_PER_VCPU_MB
        if memory_mb == _DEFAULT_GENERIC_CONTAINER_MEMORY_MB:
            memory_mb = required_memory_mb
        elif memory_mb != required_memory_mb:
            raise ValueError(
                "Vercel Sandbox memory must equal cpu * 2048 MB; "
                f"requested cpu={effective_vcpus}, memory={memory_mb} MB, "
                f"expected {required_memory_mb} MB."
            )
        resources["memory"] = memory_mb
    else:
        resources["memory"] = effective_vcpus * _VERCEL_MEMORY_PER_VCPU_MB

    disk = resource_config.get("disk")
    if disk not in (None, 0):
        disk_mb = int(disk)
        if disk_mb <= 0:
            raise ValueError("Vercel Sandbox disk must be a positive integer in MB")
        if disk_mb != _DEFAULT_SHARED_CONTAINER_DISK_MB:
            raise ValueError(
                "Vercel Sandbox does not support configurable container_disk; "
                "remove TERMINAL_CONTAINER_DISK or reset it to the shared default (51200 MB)."
            )

    return resources


@dataclass
class VercelBackgroundHandle:
    """Native detached command handle tracked by ProcessRegistry."""

    command: Any
    sandbox_id: str = ""
    command_id: str = ""


@dataclass
class _VercelExecHandle:
    """Foreground execution state tracked by the main Hermes poll loop."""

    thread: threading.Thread
    result_holder: dict[str, Any]
    command_holder: dict[str, Any]


class VercelSandboxEnvironment(BaseEnvironment):
    """Hermes terminal backend backed by a Vercel sandbox."""

    _status_poll_seconds = 0.25
    _sandbox_timeout_floor_seconds = 900
    _sandbox_timeout_grace_seconds = 60

    def __init__(
        self,
        runtime: str | None = None,
        cwd: str = "/",
        timeout: int = 60,
        cpu: float = 1,
        memory: int = _VERCEL_MEMORY_PER_VCPU_MB,
        disk: int = _DEFAULT_SHARED_CONTAINER_DISK_MB,
        persistent_filesystem: bool = True,
        task_id: str = "default",
    ):
        super().__init__(cwd=cwd, timeout=timeout)
        self._runtime = runtime or None
        self._requested_cwd = cwd
        self._persistent = persistent_filesystem
        self._task_id = task_id
        self._resource_config = {
            "cpu": cpu,
            "memory": memory,
            "disk": disk,
        }
        self._lock = threading.Lock()
        self._sandbox = None
        self._remote_home = "/root"
        self._synced_files: dict[str, tuple[float, int]] = {}
        self._closed = False

        from vercel.sandbox import (
            Sandbox,
            SandboxAuthError,
            SandboxPermissionError,
            SandboxRateLimitError,
            SandboxServerError,
        )

        self._Sandbox = Sandbox
        self._auth_errors = (
            SandboxAuthError,
            SandboxPermissionError,
            SandboxRateLimitError,
            SandboxServerError,
        )

        self._create_sandbox()

    def execute(
        self,
        command: str,
        cwd: str = "",
        *,
        timeout: int | None = None,
        stdin_data: str | None = None,
    ) -> dict:
        effective_timeout = timeout or self.timeout

        try:
            prepared = self._prepare_shell_command(command, stdin_data=stdin_data)
            result = self._exec_in_thread(
                prepared,
                cwd=self._resolve_cwd(cwd),
                timeout=effective_timeout,
            )
            if "error" in result:
                raise result["error"]
            return result
        except self._auth_errors as exc:
            return {"output": self._format_sdk_error(exc), "returncode": 1}
        except Exception as exc:
            return {"output": f"Vercel Sandbox execution error: {exc}", "returncode": 1}

    def spawn_background_process(
        self,
        command: str,
        *,
        cwd: str = "",
        timeout: int = 10,
    ) -> dict:
        prepared = self._prepare_shell_command(command)
        with self._lock:
            self._ensure_sandbox_ready()
            self._sync_skills_and_credentials()
            self._ensure_timeout_budget(max(timeout, self.timeout))
            handle = self._run_detached_command_with_retry(
                prepared,
                cwd=self._resolve_cwd(cwd),
                timeout=max(timeout, self.timeout),
            )
        return {
            "handle": VercelBackgroundHandle(
                command=handle,
                sandbox_id=getattr(self._sandbox, "sandbox_id", "") or getattr(getattr(self._sandbox, "sandbox", None), "id", ""),
                command_id=getattr(handle, "cmd_id", ""),
            ),
            "status": "running",
            "output": "",
        }

    def poll_background_process(self, handle: VercelBackgroundHandle, *, timeout: int = 5) -> dict:
        del timeout
        current = self._sandbox.get_command(handle.command.cmd_id)
        exit_code = current.cmd.exit_code
        output = current.output()
        if exit_code is None:
            return {"status": "running", "output": output}
        return {
            "status": "exited",
            "exited": True,
            "exit_code": exit_code,
            "output": output,
        }

    def wait_background_process(self, handle: VercelBackgroundHandle, *, timeout: int = 5) -> dict:
        deadline = time.monotonic() + max(timeout, 1)
        while True:
            result = self.poll_background_process(handle, timeout=timeout)
            if result.get("exited"):
                return result
            if time.monotonic() >= deadline:
                return result
            time.sleep(self._status_poll_seconds)

    def kill_background_process(self, handle: VercelBackgroundHandle, *, timeout: int = 5) -> dict:
        del timeout
        try:
            handle.command.kill()
        except Exception:
            pass
        try:
            output = handle.command.output()
        except Exception:
            output = ""
        return {
            "status": "killed",
            "exited": True,
            "exit_code": -15,
            "output": output,
        }

    def serialize_background_handle(self, handle: VercelBackgroundHandle) -> dict[str, Any]:
        sandbox_id = handle.sandbox_id or getattr(self._sandbox, "sandbox_id", "") or getattr(getattr(self._sandbox, "sandbox", None), "id", "")
        command_id = handle.command_id or getattr(handle.command, "cmd_id", "")
        if not sandbox_id or not command_id:
            raise ValueError("Vercel background checkpoint requires sandbox and command identifiers")
        return {
            "backend": "vercel_sandbox",
            "sandbox_id": sandbox_id,
            "command_id": command_id,
            "runtime": self._runtime,
            "cwd": self.cwd,
            "timeout": self.timeout,
            "task_id": self._task_id,
            "persistent_filesystem": self._persistent,
            "resource_config": dict(self._resource_config),
        }

    @classmethod
    def recover_background_handle(
        cls,
        checkpoint: dict[str, Any],
    ) -> tuple["VercelSandboxEnvironment", VercelBackgroundHandle]:
        from vercel.sandbox import (
            Sandbox,
            SandboxAuthError,
            SandboxPermissionError,
            SandboxRateLimitError,
            SandboxServerError,
        )

        sandbox_id = checkpoint.get("sandbox_id")
        command_id = checkpoint.get("command_id")
        if not sandbox_id or not command_id:
            raise ValueError("Vercel background checkpoint is missing sandbox_id or command_id")

        sandbox = Sandbox.get(sandbox_id=sandbox_id)

        env = cls.__new__(cls)
        BaseEnvironment.__init__(
            env,
            cwd=checkpoint.get("cwd") or "/",
            timeout=int(checkpoint.get("timeout") or 60),
        )
        env._runtime = checkpoint.get("runtime") or None
        env._requested_cwd = checkpoint.get("cwd") or "/"
        env._persistent = bool(checkpoint.get("persistent_filesystem", True))
        env._task_id = checkpoint.get("task_id") or "default"
        env._resource_config = dict(checkpoint.get("resource_config") or {})
        env._lock = threading.Lock()
        env._sandbox = sandbox
        env._remote_home = "/root"
        env._synced_files = {}
        env._closed = False
        env._Sandbox = Sandbox
        env._auth_errors = (
            SandboxAuthError,
            SandboxPermissionError,
            SandboxRateLimitError,
            SandboxServerError,
        )
        env._wait_for_running()
        env._remote_home = env._detect_remote_home()
        env.cwd = checkpoint.get("cwd") or sandbox.sandbox.cwd or env._remote_home or "/"

        command = sandbox.get_command(command_id)
        return env, VercelBackgroundHandle(
            command=command,
            sandbox_id=sandbox_id,
            command_id=command_id,
        )

    def cleanup(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            sandbox = self._sandbox
            self._sandbox = None

        if sandbox is None:
            return

        if self._persistent:
            snapshot_id = self._snapshot_sandbox(sandbox)
            if snapshot_id:
                _store_snapshot(self._task_id, snapshot_id)
                logger.info(
                    "Vercel sandbox snapshot %s saved for task %s",
                    snapshot_id[:20],
                    self._task_id,
                )
            else:
                _delete_snapshot(self._task_id)
        else:
            _delete_snapshot(self._task_id)

        try:
            sandbox.stop(blocking=True, timeout=15.0, poll_interval=0.5)
        except Exception as exc:
            logger.debug("Vercel sandbox stop failed for task %s: %s", self._task_id, exc)
        finally:
            try:
                sandbox.client.close()
            except Exception:
                pass

    def _create_sandbox(self) -> None:
        sandbox_timeout_seconds = max(self.timeout, self._sandbox_timeout_floor_seconds)
        sandbox_timeout_ms = int((sandbox_timeout_seconds + self._sandbox_timeout_grace_seconds) * 1000)
        create_kwargs = {
            "timeout": sandbox_timeout_ms,
            "runtime": self._runtime,
            "resources": _build_vercel_resources(self._resource_config),
        }
        restore_snapshot = _get_snapshot_restore_candidate(self._task_id) if self._persistent else None
        if restore_snapshot:
            create_kwargs["source"] = {
                "type": "snapshot",
                "snapshot_id": restore_snapshot,
            }

        try:
            sandbox = self._Sandbox.create(**create_kwargs)
        except Exception:
            if not restore_snapshot:
                raise
            logger.warning(
                "Vercel sandbox restore from snapshot %s failed for task %s; retrying fresh sandbox",
                restore_snapshot[:20],
                self._task_id,
            )
            _delete_snapshot(self._task_id, restore_snapshot)
            create_kwargs.pop("source", None)
            sandbox = self._Sandbox.create(**create_kwargs)

        self._sandbox = sandbox
        self._closed = False
        self._synced_files = {}
        self._wait_for_running()
        self._remote_home = self._detect_remote_home()

        default_cwds = {"", "/", "/root", "~"}
        if self._requested_cwd in default_cwds:
            self.cwd = sandbox.sandbox.cwd or self._remote_home or "/"
        else:
            self.cwd = self._requested_cwd

    def _ensure_sandbox_ready(self) -> None:
        if self._sandbox is None:
            self._create_sandbox()
            return

        try:
            self._sandbox.refresh()
        except Exception as exc:
            logger.warning("Vercel sandbox refresh failed for task %s: %s; recreating", self._task_id, exc)
            try:
                self._sandbox.client.close()
            except Exception:
                pass
            self._create_sandbox()
            return

        status = str(getattr(self._sandbox, "status", "")).lower()
        if status in {"stopped", "failed", "aborted"}:
            try:
                self._sandbox.client.close()
            except Exception:
                pass
            self._create_sandbox()
            return

        self._wait_for_running()

    def _wait_for_running(self, timeout_seconds: int = 30) -> None:
        deadline = time.monotonic() + max(timeout_seconds, 1)
        while True:
            status = str(getattr(self._sandbox, "status", "")).lower()
            if not status or status == "running":
                return
            if status in {"stopped", "failed", "aborted"}:
                raise RuntimeError(f"Sandbox entered terminal state: {status}")
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Sandbox did not reach running state (last status: {status})")
            time.sleep(self._status_poll_seconds)
            self._sandbox.refresh()

    def _detect_remote_home(self) -> str:
        try:
            result = self._sandbox.run_command("sh", ["-lc", "printf %s \"$HOME\""], cwd=self._sandbox.sandbox.cwd)
            output = result.output().strip()
            if output:
                return output
        except Exception as exc:
            logger.debug("Vercel sandbox home detection failed for task %s: %s", self._task_id, exc)
        return "/root"

    def _ensure_timeout_budget(self, timeout_seconds: int) -> None:
        desired_ms = int((timeout_seconds + self._sandbox_timeout_grace_seconds) * 1000)
        current_ms = int(getattr(self._sandbox, "timeout", 0) or 0)
        if desired_ms <= current_ms:
            return
        self._sandbox.extend_timeout(desired_ms - current_ms)

    def _resolve_cwd(self, cwd: str) -> str:
        effective_cwd = cwd or self.cwd or self._sandbox.sandbox.cwd
        if effective_cwd == "~":
            return self._remote_home
        return effective_cwd

    def _prepare_shell_command(self, command: str, *, stdin_data: str | None = None) -> str:
        exec_command = command
        if stdin_data is not None:
            marker = f"HERMES_EOF_{uuid.uuid4().hex[:8]}"
            while marker in stdin_data:
                marker = f"HERMES_EOF_{uuid.uuid4().hex[:8]}"
            exec_command = f"{exec_command} << '{marker}'\n{stdin_data}\n{marker}"

        exec_command, sudo_stdin = self._prepare_command(exec_command)
        if sudo_stdin is not None:
            exec_command = f"printf '%s\\n' {shlex.quote(sudo_stdin.rstrip())} | {exec_command}"
        return exec_command

    def _build_command_env(self) -> dict[str, str]:
        from tools.environments.local import _sanitize_subprocess_env

        return _sanitize_subprocess_env(os.environ, self.env)

    def _exec_in_thread(self, command: str, *, cwd: str, timeout: int) -> dict[str, Any]:
        """Run a foreground command off-thread so Hermes keeps timeout control."""
        result_holder: dict[str, Any] = {"value": None, "error": None}
        command_holder: dict[str, Any] = {"handle": None}

        def _run() -> None:
            try:
                with self._lock:
                    self._ensure_sandbox_ready()
                    self._sync_skills_and_credentials()
                    self._ensure_timeout_budget(timeout)
                    handle = self._run_detached_command_with_retry(
                        command,
                        cwd=cwd,
                        timeout=timeout,
                    )
                    command_holder["handle"] = handle

                finished = handle.wait()
                exit_code = getattr(finished, "exit_code", None)
                if exit_code is None:
                    exit_code = getattr(getattr(finished, "cmd", None), "exit_code", None)
                result_holder["value"] = {
                    "output": finished.output(),
                    "returncode": exit_code if exit_code is not None else 1,
                }
            except Exception as exc:
                result_holder["error"] = exc

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()

        deadline = time.monotonic() + timeout
        while thread.is_alive():
            if is_interrupted():
                handle = command_holder.get("handle")
                if handle is not None:
                    try:
                        handle.kill()
                    except Exception:
                        pass
                return {"output": "[Command interrupted]", "returncode": 130}

            if time.monotonic() >= deadline:
                handle = command_holder.get("handle")
                if handle is not None:
                    try:
                        handle.kill()
                    except Exception:
                        pass
                return self._timeout_result(timeout)

            thread.join(timeout=self._status_poll_seconds)

        if result_holder["error"] is not None:
            return {"error": result_holder["error"]}
        return result_holder["value"]

    def _run_detached_command(self, command: str, *, cwd: str):
        return self._sandbox.run_command_detached(
            "sh",
            ["-lc", command],
            cwd=cwd,
            env=self._build_command_env(),
        )

    def _run_detached_command_with_retry(self, command: str, *, cwd: str, timeout: int):
        try:
            return self._run_detached_command(command, cwd=cwd)
        except self._auth_errors:
            raise
        except Exception as exc:
            logger.warning(
                "Vercel detached command startup failed for task %s: %s; retrying once after refresh",
                self._task_id,
                exc,
            )
            self._sandbox.refresh()
            self._wait_for_running()
            self._ensure_timeout_budget(timeout)
            return self._run_detached_command(command, cwd=cwd)

    def _sync_skills_and_credentials(self) -> None:
        container_base = f"{self._remote_home.rstrip('/')}/.hermes"
        pending_files: list[dict[str, Any]] = []
        entries = list(get_credential_file_mounts()) + list(iter_skills_files(container_base=container_base))

        for entry in entries:
            host_path = Path(entry["host_path"])
            try:
                stat = host_path.stat()
            except OSError:
                continue

            remote_path = entry["container_path"]
            fingerprint = (stat.st_mtime, stat.st_size)
            if self._synced_files.get(remote_path) == fingerprint:
                continue

            try:
                content = host_path.read_bytes()
            except OSError:
                continue

            pending_files.append({"path": remote_path, "content": content})
            self._synced_files[remote_path] = fingerprint

        if pending_files:
            self._sandbox.write_files(pending_files)

    @staticmethod
    def _format_sdk_error(exc: Exception) -> str:
        return f"Vercel Sandbox error: {exc}"

    @staticmethod
    def _extract_snapshot_id(snapshot: Any) -> str | None:
        if isinstance(snapshot, str) and snapshot:
            return snapshot
        for attr in ("id", "snapshot_id", "object_id"):
            value = getattr(snapshot, attr, None)
            if isinstance(value, str) and value:
                return value
        nested = getattr(snapshot, "snapshot", None)
        if nested is not None:
            return VercelSandboxEnvironment._extract_snapshot_id(nested)
        return None

    def _snapshot_sandbox(self, sandbox: Any) -> str | None:
        try:
            snapshot = sandbox.snapshot()
        except Exception as exc:
            logger.warning("Vercel sandbox snapshot failed for task %s: %s", self._task_id, exc)
            return None
        return self._extract_snapshot_id(snapshot)
