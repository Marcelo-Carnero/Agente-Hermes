"""Base class for all Hermes execution environment backends."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
import os
import subprocess
from pathlib import Path
from typing import Any

from hermes_constants import get_hermes_home


def get_sandbox_dir() -> Path:
    """Return the host-side root for all sandbox storage (Docker workspaces,
    Singularity overlays/SIF cache, etc.).

    Configurable via TERMINAL_SANDBOX_DIR. Defaults to {HERMES_HOME}/sandboxes/.
    """
    custom = os.getenv("TERMINAL_SANDBOX_DIR")
    if custom:
        p = Path(custom)
    else:
        p = get_hermes_home() / "sandboxes"
    p.mkdir(parents=True, exist_ok=True)
    return p


@dataclass(frozen=True, kw_only=True)
class _DetachedCommandOutputResult:
    """Private shared fields for detached-command result variants."""

    pid: int | None = None
    output: str | None = None
    output_delta: str | None = None


@dataclass(frozen=True, kw_only=True)
class DetachedCommandSpawnResult(_DetachedCommandOutputResult):
    """Initial result for a detached background command spawn."""

    handle: Any = None


@dataclass(frozen=True, kw_only=True)
class DetachedCommandRunningResult(_DetachedCommandOutputResult):
    """Running-state result for a detached background command."""


@dataclass(frozen=True, kw_only=True)
class _DetachedCommandTerminalResult(_DetachedCommandOutputResult):
    """Private shared fields for terminal detached-command result variants."""

    exit_code: int


@dataclass(frozen=True, kw_only=True)
class DetachedCommandExitedResult(_DetachedCommandTerminalResult):
    """Terminal result for a normally exited detached background command."""


@dataclass(frozen=True, kw_only=True)
class DetachedCommandKilledResult(_DetachedCommandTerminalResult):
    """Terminal result for a killed detached background command."""

    exit_code: int = -15


@dataclass(frozen=True, kw_only=True)
class DetachedCommandErrorResult(_DetachedCommandTerminalResult):
    """Terminal result for a detached background command failure."""

    error: str
    exit_code: int = -1


DetachedCommandResult = (
    DetachedCommandSpawnResult
    | DetachedCommandRunningResult
    | DetachedCommandExitedResult
    | DetachedCommandKilledResult
    | DetachedCommandErrorResult
)


@dataclass(frozen=True)
class BackendBackgroundCheckpoint:
    """Parsed backend-owned background checkpoint shared across backends."""

    backend: str
    command: str

    def to_json(self) -> dict[str, Any]:
        """Serialize the parsed checkpoint back to JSON."""
        return {"backend": self.backend, "command": self.command}


def get_backend_background_checkpoint_backend(payload: Any) -> str | None:
    """Return the backend discriminator for a raw checkpoint payload."""
    if not isinstance(payload, dict):
        return None
    backend = payload.get("backend")
    return backend if isinstance(backend, str) and backend else None


class BaseEnvironment(ABC):
    """Common interface for all Hermes execution backends.

    Subclasses implement execute() and cleanup(). Shared helpers eliminate
    duplicated subprocess boilerplate across backends.
    """

    def __init__(self, cwd: str, timeout: int, env: dict = None):
        self.cwd = cwd
        self.timeout = timeout
        self.env = env or {}

    @abstractmethod
    def execute(self, command: str, cwd: str = "", *,
                timeout: int | None = None,
                stdin_data: str | None = None) -> dict:
        """Execute a command, return {"output": str, "returncode": int}."""
        ...

    @abstractmethod
    def cleanup(self):
        """Release backend resources (container, instance, connection)."""
        ...

    def stop(self):
        """Alias for cleanup (compat with older callers)."""
        self.cleanup()

    def create_background_process_adapter(
        self,
        *,
        command: str,
        session_id: str,
        cwd: str | None,
    ) -> BackgroundProcessAdapter:
        """Build the detached-process adapter for this environment backend."""
        from tools.background_process_adapters import ShellEnvironmentBackgroundAdapter

        return ShellEnvironmentBackgroundAdapter(
            env=self,
            command=command,
            session_id=session_id,
        )

    @classmethod
    def parse_background_checkpoint(cls, payload: Any) -> BackendBackgroundCheckpoint:
        """Parse backend-owned checkpoint JSON into a structured model."""
        raise ValueError(
            f"Background-process checkpoint parsing is not supported for backend {cls.__name__}"
        )

    @classmethod
    def recover_background_session(
        cls,
        checkpoint: BackendBackgroundCheckpoint,
    ) -> tuple[BaseEnvironment, BackgroundProcessAdapter]:
        """Recover a background-process environment/adapter pair from checkpoint metadata."""
        raise ValueError(
            f"Background-process recovery is not supported for backend {cls.__name__}"
        )

    def __del__(self):
        try:
            self.cleanup()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Shared helpers (eliminate duplication across backends)
    # ------------------------------------------------------------------

    def _prepare_command(self, command: str) -> tuple[str, str | None]:
        """Transform sudo commands if SUDO_PASSWORD is available.

        Returns:
            (transformed_command, sudo_stdin) — see _transform_sudo_command
            for the full contract.  Callers that drive a subprocess directly
            should prepend sudo_stdin (when not None) to any stdin_data they
            pass to Popen.  Callers that embed stdin via heredoc (modal,
            daytona) handle sudo_stdin in their own execute() method.
        """
        from tools.terminal_tool import _transform_sudo_command
        return _transform_sudo_command(command)

    def _build_run_kwargs(self, timeout: int | None,
                          stdin_data: str | None = None) -> dict:
        """Build common subprocess.run kwargs for non-interactive execution."""
        kw = {
            "text": True,
            "timeout": timeout or self.timeout,
            "encoding": "utf-8",
            "errors": "replace",
            "stdout": subprocess.PIPE,
            "stderr": subprocess.STDOUT,
        }
        if stdin_data is not None:
            kw["input"] = stdin_data
        else:
            kw["stdin"] = subprocess.DEVNULL
        return kw

    def execute_oneshot(self, command: str, cwd: str = "", *,
                        timeout: int | None = None,
                        stdin_data: str | None = None) -> dict:
        """Execute a command bypassing any persistent shell.

        Safe for concurrent use alongside a long-running execute() call.
        Backends that maintain a persistent shell (SSH, Local) override this
        to route through their oneshot path, avoiding the shell lock.
        Non-persistent backends delegate to execute().
        """
        return self.execute(command, cwd=cwd, timeout=timeout,
                            stdin_data=stdin_data)

    def _timeout_result(self, timeout: int | None) -> dict:
        """Standard return dict when a command times out."""
        return {
            "output": f"Command timed out after {timeout or self.timeout}s",
            "returncode": 124,
        }
