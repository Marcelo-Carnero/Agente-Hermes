"""Background-process adapters for environment-backed detached commands."""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from typing import Any, Optional, Protocol

from tools.environments.base import (
    DetachedCommandErrorResult,
    DetachedCommandExitedResult,
    DetachedCommandKilledResult,
    DetachedCommandResult,
    DetachedCommandRunningResult,
    DetachedCommandSpawnResult,
)


class BackgroundProcessAdapter(Protocol):
    """Common non-local background-process contract for environment backends."""

    def spawn(self, timeout: int) -> DetachedCommandResult:
        """Start the detached process and return initial metadata/output."""

    def poll(self, timeout: int) -> DetachedCommandResult:
        """Refresh status and output without blocking indefinitely."""

    def wait(self, timeout: int) -> DetachedCommandResult:
        """Block for up to timeout seconds and return updated status/output."""

    def kill(self, timeout: int) -> DetachedCommandResult:
        """Terminate the detached process and return final status/output."""


@dataclass
class NativeEnvironmentBackgroundAdapter:
    """Adapter for backends that expose native detached-process hooks."""

    env: Any
    command: str
    cwd: str
    handle: Any = None

    def spawn(self, timeout: int) -> DetachedCommandResult:
        try:
            result = self.env.spawn_background_process(self.command, cwd=self.cwd, timeout=timeout)
            self.handle = result.handle
            if self.handle is None:
                return DetachedCommandErrorResult(
                    error="Native background spawn did not return a handle",
                )
            return result
        except Exception as exc:
            return DetachedCommandErrorResult(error=f"Native background spawn failed: {exc}")

    def poll(self, timeout: int) -> DetachedCommandResult:
        try:
            return self.env.poll_background_process(self.handle, timeout=timeout)
        except Exception as exc:
            return DetachedCommandErrorResult(error=f"Native background poll failed: {exc}")

    def wait(self, timeout: int) -> DetachedCommandResult:
        try:
            return self.env.wait_background_process(self.handle, timeout=timeout)
        except Exception as exc:
            return DetachedCommandErrorResult(error=f"Native background wait failed: {exc}")

    def kill(self, timeout: int) -> DetachedCommandResult:
        try:
            return self.env.kill_background_process(self.handle, timeout=timeout)
        except Exception as exc:
            return DetachedCommandErrorResult(error=f"Native background kill failed: {exc}")

    def checkpoint_data(self) -> dict | None:
        serialize = getattr(self.env, "serialize_background_handle", None)
        if not callable(serialize) or self.handle is None:
            return None
        return serialize(self.handle)


@dataclass
class ShellEnvironmentBackgroundAdapter:
    """Adapter for the existing PID/log-file shell emulation path."""

    env: Any
    command: str
    session_id: str
    pid: Optional[int] = None
    log_path: str = ""
    pid_path: str = ""

    def spawn(self, timeout: int) -> DetachedCommandResult:
        self.log_path = f"/tmp/hermes_bg_{self.session_id}.log"
        self.pid_path = f"/tmp/hermes_bg_{self.session_id}.pid"
        quoted_command = shlex.quote(self.command)
        bg_command = (
            f"nohup bash -c {quoted_command} > {self.log_path} 2>&1 & "
            f"echo $! > {self.pid_path} && cat {self.pid_path}"
        )
        result = self.env.execute(bg_command, timeout=timeout)
        output = result.get("output", "").strip()
        for line in output.splitlines():
            line = line.strip()
            if line.isdigit():
                self.pid = int(line)
                break
        if self.pid is None:
            return DetachedCommandErrorResult(
                error="Shell background spawn did not return a pid",
                output=output,
            )
        return DetachedCommandSpawnResult(pid=self.pid, output="")

    def poll(self, timeout: int) -> DetachedCommandResult:
        result = self.env.execute(f"cat {self.log_path} 2>/dev/null", timeout=max(timeout, 10))
        check = self.env.execute(
            f"kill -0 $(cat {self.pid_path} 2>/dev/null) 2>/dev/null; echo $?",
            timeout=min(timeout, 5) or 5,
        )
        check_output = check.get("output", "").strip()
        running = not check_output or check_output.splitlines()[-1].strip() == "0"
        output = result.get("output", "")

        if running:
            return DetachedCommandRunningResult(pid=self.pid, output=output)

        exit_result = self.env.execute(
            f"wait $(cat {self.pid_path} 2>/dev/null) 2>/dev/null; echo $?",
            timeout=min(timeout, 5) or 5,
        )
        exit_str = exit_result.get("output", "").strip()
        try:
            exit_code = int(exit_str.splitlines()[-1].strip())
        except (ValueError, IndexError):
            exit_code = -1
        if exit_code < 0:
            return DetachedCommandErrorResult(
                error="Shell background exit status could not be determined",
                pid=self.pid,
                output=output,
            )
        return DetachedCommandExitedResult(exit_code=exit_code, pid=self.pid, output=output)

    def wait(self, timeout: int) -> DetachedCommandResult:
        return self.poll(timeout=timeout)

    def kill(self, timeout: int) -> DetachedCommandResult:
        if self.pid is None:
            self.pid = self._read_pid(timeout=timeout)
        if self.pid is None:
            return DetachedCommandErrorResult(
                error="Shell background kill could not resolve pid",
            )
        if self.pid is not None:
            self.env.execute(f"kill {self.pid} 2>/dev/null", timeout=min(timeout, 5) or 5)
        output = self.env.execute(
            f"cat {self.log_path} 2>/dev/null",
            timeout=min(timeout, 5) or 5,
        ).get("output", "")
        return DetachedCommandKilledResult(pid=self.pid, output=output)

    def _read_pid(self, timeout: int) -> Optional[int]:
        result = self.env.execute(
            f"cat {self.pid_path} 2>/dev/null",
            timeout=min(timeout, 5) or 5,
        )
        output = result.get("output", "").strip()
        for line in output.splitlines():
            line = line.strip()
            if line.isdigit():
                return int(line)
        return None


def create_background_process_adapter(
    env: Any,
    command: str,
    session_id: str,
    cwd: Optional[str],
) -> BackgroundProcessAdapter:
    """Build the environment adapter used for detached background sessions."""
    required = (
        "spawn_background_process",
        "poll_background_process",
        "wait_background_process",
        "kill_background_process",
    )
    if all(callable(getattr(env, name, None)) for name in required):
        return NativeEnvironmentBackgroundAdapter(env=env, command=command, cwd=cwd or "")
    return ShellEnvironmentBackgroundAdapter(env=env, command=command, session_id=session_id)


def recover_background_process_adapter(checkpoint: dict) -> NativeEnvironmentBackgroundAdapter:
    """Recover a native background adapter from checkpoint metadata."""
    backend = checkpoint.get("backend")
    if backend == "vercel_sandbox":
        from tools.environments.vercel_sandbox import VercelSandboxEnvironment

        env, handle = VercelSandboxEnvironment.recover_background_handle(checkpoint)
        return NativeEnvironmentBackgroundAdapter(
            env=env,
            command=checkpoint.get("command", "unknown"),
            cwd=checkpoint.get("cwd", ""),
            handle=handle,
        )
    raise ValueError(f"Unsupported native background checkpoint backend: {backend}")
