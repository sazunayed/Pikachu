from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from livekit.agents import RunContext, function_tool
from livekit.agents.llm import ToolError

_CONFIRM_TTL_SECONDS = 120.0
_FIELD_CODE_RE = re.compile(r"%[fFuUdDnNickvm]|%%")
_MAX_COMMAND_OUTPUT_CHARS = 4000


def _resolve_dirs(dirs: list[Path]) -> list[Path]:
    resolved: list[Path] = []
    for directory in dirs:
        try:
            path = Path(directory).expanduser().resolve()
        except OSError:
            continue
        if path not in resolved:
            resolved.append(path)
    return resolved


def _default_allowed_dirs() -> list[Path]:
    roots = [Path.home(), Path(tempfile.gettempdir())]
    for raw in os.getenv("PIKACHU_LOCAL_ALLOWED_DIRS", "").split(os.pathsep):
        if raw.strip():
            roots.append(Path(raw.strip()).expanduser())
    return _resolve_dirs(roots)


def _default_desktop_dirs() -> list[Path]:
    home = Path.home()
    return [
        home / ".local/share/applications",
        Path("/usr/local/share/applications"),
        Path("/usr/share/applications"),
        home / ".local/share/flatpak/exports/share/applications",
        Path("/var/lib/flatpak/exports/share/applications"),
        home / ".local/share/snap/desktop/applications",
        Path("/var/lib/snapd/desktop/applications"),
    ]


def _resolve_user_path(raw: str) -> Path:
    text = (raw or "").strip().strip('"').strip("'")
    if not text:
        raise ToolError("A file path is required.")
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = Path.home() / path
    # Normalize without following a symlink at the final component, so deleting a
    # symlink removes the link itself instead of its target.
    normalized = Path(os.path.abspath(path))
    try:
        parent = normalized.parent.resolve()
    except OSError:
        parent = normalized.parent
    return parent / normalized.name if normalized.name else parent


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _normalize_name(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.casefold())


def _spawn(command: list[str]) -> subprocess.Popen[bytes]:
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "posix":
        kwargs["start_new_session"] = True
    else:
        kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
    try:
        process = subprocess.Popen(command, **kwargs)
    except OSError as exc:
        raise ToolError(f"Failed to launch {command[0]}: {exc}") from exc
    threading.Thread(target=process.wait, daemon=True).start()
    return process


def _launch(command: list[str]) -> None:
    _spawn(command)


def _open_file_command(target: Path) -> list[str]:
    if sys.platform == "darwin":
        return ["open", str(target)]
    for candidate in (
        ["xdg-open", str(target)],
        ["gio", "open", str(target)],
        ["wslview", str(target)],
    ):
        if shutil.which(candidate[0]):
            return candidate
    raise ToolError("No file opener (xdg-open or gio) is available on this system.")


def _terminal_prefix() -> list[str] | None:
    preferred = os.getenv("TERMINAL", "").strip()
    names = [preferred] if preferred else []
    names += [
        "x-terminal-emulator",
        "gnome-terminal",
        "konsole",
        "xfce4-terminal",
        "kitty",
        "alacritty",
        "xterm",
    ]
    for name in names:
        if not name or not shutil.which(name):
            continue
        if name.endswith("gnome-terminal"):
            return [name, "--"]
        return [name, "-e"]
    return None


def _terminal_command(argv: list[str]) -> list[str]:
    prefix = _terminal_prefix()
    if prefix is None:
        raise ToolError(
            "This application needs a terminal, but no terminal emulator was found."
        )
    return [*prefix, *argv]


def _has_visual_display() -> bool:
    if sys.platform == "darwin" or os.name == "nt":
        return True
    return bool(os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY"))


_ROLE_CATEGORY_ALIASES: dict[str, tuple[str, ...]] = {
    "FileManager": (
        "file manager",
        "filemanager",
        "files",
        "file browser",
        "filebrowser",
    ),
    "WebBrowser": ("web browser", "webbrowser", "browser"),
    "TerminalEmulator": ("terminal", "terminal emulator"),
    "TextEditor": ("text editor", "editor"),
    "EmailClient": ("email client", "email", "mail"),
    "Calendar": ("calendar",),
    "Calculator": ("calculator",),
    "ImageEditor": ("image editor", "photo editor"),
    "MusicPlayer": ("music player", "music"),
    "VideoPlayer": ("video player", "video"),
    "MediaPlayer": ("media player",),
    "InstantMessagingClient": ("instant messaging", "messaging", "chat"),
    "Archiver": ("archive manager", "archiver"),
}


def _desktop_aliases(entry: _DesktopApp) -> list[str]:
    aliases = [
        entry.name,
        entry.desktop_id,
        entry.generic_name,
        *entry.keywords,
    ]
    for category in entry.categories:
        aliases.extend(_ROLE_CATEGORY_ALIASES.get(category, ()))
    return [alias for alias in aliases if alias]


@dataclass(frozen=True)
class _DesktopApp:
    name: str
    desktop_id: str
    argv: tuple[str, ...]
    terminal: bool = False
    generic_name: str = ""
    keywords: tuple[str, ...] = ()
    categories: tuple[str, ...] = ()


@dataclass(frozen=True)
class _AppCandidate:
    name: str
    argv: tuple[str, ...]
    terminal: bool = False
    aliases: tuple[str, ...] = ()


def _parse_desktop_entry(file_path: Path) -> _DesktopApp | None:
    try:
        text = file_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    fields: dict[str, str] = {}
    in_entry = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_entry = line == "[Desktop Entry]"
            continue
        if not in_entry or "=" not in line:
            continue
        key, value = line.split("=", 1)
        fields.setdefault(key.strip(), value.strip())
    if fields.get("Type", "Application") != "Application":
        return None
    if fields.get("NoDisplay", "false").casefold() == "true":
        return None
    if fields.get("Hidden", "false").casefold() == "true":
        return None
    name = fields.get("Name", "").strip()
    exec_line = fields.get("Exec", "").strip()
    if not name or not exec_line:
        return None
    try_exec = fields.get("TryExec", "").strip()
    if try_exec and shutil.which(try_exec) is None:
        return None
    try:
        parts = shlex.split(exec_line)
    except ValueError:
        return None
    argv = tuple(
        _FIELD_CODE_RE.sub(lambda match: "%" if match.group(0) == "%%" else "", part)
        for part in parts
    )
    argv = tuple(part for part in argv if part)
    if not argv:
        return None
    keywords = tuple(
        item.strip() for item in fields.get("Keywords", "").split(";") if item.strip()
    )
    categories = tuple(
        item.strip() for item in fields.get("Categories", "").split(";") if item.strip()
    )
    return _DesktopApp(
        name=name,
        desktop_id=file_path.stem,
        argv=argv,
        terminal=fields.get("Terminal", "false").casefold() == "true",
        generic_name=fields.get("GenericName", "").strip(),
        keywords=keywords,
        categories=categories,
    )


def _path_commands() -> dict[str, str]:
    found: dict[str, str] = {}
    for directory in os.getenv("PATH", "").split(os.pathsep):
        if not directory:
            continue
        try:
            entries = os.scandir(directory)
        except OSError:
            continue
        with entries:
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                try:
                    if not entry.is_file():
                        continue
                except OSError:
                    continue
                found.setdefault(entry.name, entry.path)
    return found


@dataclass(frozen=True)
class _ProcessInfo:
    pid: int
    ppid: int
    comm: str
    exec_name: str


def _list_processes() -> list[_ProcessInfo]:
    if os.name != "posix":
        raise ToolError(
            "Listing or closing applications is only supported on Linux and macOS."
        )
    try:
        result = subprocess.run(
            ["ps", "-eo", "pid=,ppid=,stat=,comm=,args="],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ToolError(f"Could not list running processes: {exc}") from exc
    if result.returncode != 0:
        raise ToolError("Could not list running processes.")
    processes: list[_ProcessInfo] = []
    for line in result.stdout.splitlines():
        parts = line.strip().split(None, 4)
        if len(parts) < 4:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        state = parts[2]
        if state.startswith(("Z", "X")):
            continue
        comm = parts[3]
        args = parts[4] if len(parts) > 4 else ""
        exec_name = comm
        if args:
            try:
                tokens = shlex.split(args)
            except ValueError:
                tokens = args.split()
            if tokens:
                exec_name = Path(tokens[0]).name or comm
        processes.append(
            _ProcessInfo(pid=pid, ppid=ppid, comm=comm, exec_name=exec_name)
        )
    return processes


def _pid_alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        stat = ""
    if stat:
        try:
            if stat.rsplit(")", 1)[1].split()[0] == "Z":
                return False
        except (IndexError, ValueError):
            pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _schedule_close_processes(pids: list[int], delay: float = 3.0) -> None:
    if not pids:
        return
    targets = " ".join(str(int(pid)) for pid in pids)
    script = (
        f"sleep {delay:g}; "
        f'for pid in {targets}; do kill -TERM "$pid" 2>/dev/null; done; '
        "sleep 1; "
        f'for pid in {targets}; do kill -KILL "$pid" 2>/dev/null; done'
    )
    _spawn(["/bin/sh", "-c", script])


async def _run_shell_command(command: str, cwd: Path, timeout: int) -> dict[str, Any]:
    if os.name == "nt":
        argv = [os.environ.get("COMSPEC", "cmd.exe"), "/c", command]
    else:
        shell = "/bin/bash" if Path("/bin/bash").exists() else "/bin/sh"
        argv = [shell, "-lc", command]
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdin": asyncio.subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
    }
    if os.name == "posix":
        kwargs["start_new_session"] = True
    try:
        process = await asyncio.create_subprocess_exec(*argv, **kwargs)
    except OSError as exc:
        raise ToolError(f"Could not start command: {exc}") from exc
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            process.communicate(), timeout=timeout
        )
    except asyncio.TimeoutError as exc:
        if os.name == "posix":
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
        else:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                process.kill()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(process.wait(), timeout=2)
        raise ToolError(
            f"Command timed out after {timeout} seconds and was stopped."
        ) from exc
    stdout = stdout_bytes.decode("utf-8", errors="replace")
    stderr = stderr_bytes.decode("utf-8", errors="replace")
    stdout_truncated = len(stdout) > _MAX_COMMAND_OUTPUT_CHARS
    stderr_truncated = len(stderr) > _MAX_COMMAND_OUTPUT_CHARS
    return {
        "status": "completed",
        "command": command,
        "cwd": str(cwd),
        "returncode": process.returncode,
        "stdout": stdout[:_MAX_COMMAND_OUTPUT_CHARS],
        "stderr": stderr[:_MAX_COMMAND_OUTPUT_CHARS],
        "truncated": stdout_truncated or stderr_truncated,
        "shown_in_terminal": False,
    }


async def _run_visible_command(command: str, cwd: Path, timeout: int) -> dict[str, Any]:
    terminal_prefix = _terminal_prefix() if _has_visual_display() else None
    if terminal_prefix is None:
        return await _run_shell_command(command, cwd, timeout)
    run_dir = Path(tempfile.mkdtemp(prefix="pikachu-terminal-"))
    output_file = run_dir / "output.txt"
    status_file = run_dir / "status"
    script_file = run_dir / "run.sh"
    command_header = shlex.quote("$ " + command)
    script = (
        "#!/usr/bin/env bash\n"
        f"run_dir={shlex.quote(str(run_dir))}\n"
        "trap 'rm -rf \"$run_dir\"' EXIT\n"
        f"cd -- {shlex.quote(str(cwd))} || {{\n"
        '  echo "Could not open folder." >&2\n'
        '  printf "1\\n" > "$run_dir/status"\n'
        "  read -r _\n"
        "  exit 1\n"
        "}\n"
        f"printf '%s\\n' {command_header}\n"
        "(\n"
        f"{command}\n"
        ') 2>&1 | tee "$run_dir/output.txt"\n'
        "exit_code=${PIPESTATUS[0]}\n"
        'printf "%s\\n" "$exit_code" > "$run_dir/status"\n'
        "echo\n"
        'if [ "$exit_code" -eq 0 ]; then\n'
        '  echo "-- Command finished. Press Enter to close this window --"\n'
        "else\n"
        '  echo "-- Command finished with exit code $exit_code. Press Enter to close this window --"\n'
        "fi\n"
        "read -r _\n"
    )
    try:
        script_file.write_text(script, encoding="utf-8")
        script_file.chmod(0o700)
    except OSError as exc:
        shutil.rmtree(run_dir, ignore_errors=True)
        raise ToolError(f"Could not prepare the terminal window: {exc}") from exc
    try:
        process = _spawn([*terminal_prefix, str(script_file)])
    except ToolError:
        shutil.rmtree(run_dir, ignore_errors=True)
        raise
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            if status_file.is_file():
                break
            if process.poll() not in (None, 0) and not status_file.is_file():
                await asyncio.sleep(0.3)
                if not status_file.is_file():
                    raise ToolError(
                        "The terminal window failed to run the command "
                        f"(exit code {process.returncode})."
                    )
            await asyncio.sleep(0.1)
        if not status_file.is_file():
            if os.name == "posix":
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(process.pid, signal.SIGTERM)
            else:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    process.terminate()
            raise ToolError(
                f"Command timed out after {timeout} seconds. "
                "Check or close the terminal window."
            )
        status_text = status_file.read_text(encoding="utf-8", errors="replace").strip()
        try:
            returncode = int(status_text.splitlines()[-1]) if status_text else 1
        except ValueError:
            returncode = 1
        output = ""
        if output_file.is_file():
            output = output_file.read_text(encoding="utf-8", errors="replace")
        truncated = len(output) > _MAX_COMMAND_OUTPUT_CHARS
        return {
            "status": "completed",
            "command": command,
            "cwd": str(cwd),
            "returncode": returncode,
            "stdout": output[:_MAX_COMMAND_OUTPUT_CHARS],
            "stderr": "",
            "truncated": truncated,
            "shown_in_terminal": True,
        }
    except ToolError:
        if process.poll() is not None and not status_file.is_file():
            shutil.rmtree(run_dir, ignore_errors=True)
        raise


@dataclass
class _PendingAction:
    id: str
    key: str
    description: str
    expires_at: float


class LocalTools:
    """Local file and application tools exposed to the voice agent."""

    def __init__(
        self,
        *,
        allowed_dirs: list[Path] | None = None,
        desktop_dirs: list[Path] | None = None,
    ) -> None:
        self._allowed_dirs = (
            _resolve_dirs(allowed_dirs)
            if allowed_dirs is not None
            else _default_allowed_dirs()
        )
        self._desktop_dirs = (
            [Path(directory).expanduser() for directory in desktop_dirs]
            if desktop_dirs is not None
            else _default_desktop_dirs()
        )
        self._pending: dict[str, _PendingAction] = {}
        self._approved: dict[str, float] = {}

    def get_tools(self) -> list[Any]:
        from livekit.agents.llm.tool_context import find_function_tools

        return list(find_function_tools(self))

    # -- confirmation broker ---------------------------------------------
    def _prune(self, now: float) -> None:
        expired_pending = [
            key for key, pending in self._pending.items() if pending.expires_at <= now
        ]
        for key in expired_pending:
            self._pending.pop(key, None)
        expired_approved = [
            key for key, expiry in self._approved.items() if expiry <= now
        ]
        for key in expired_approved:
            self._approved.pop(key, None)

    @staticmethod
    def _confirmation_message(pending_id: str, description: str) -> str:
        return (
            f"Confirmation required before {description}. "
            f"Pending request id: {pending_id}. Explain the action to the user, "
            "wait for explicit confirmation, then call confirm_local_action with "
            f"action='approve' and pending_id='{pending_id}', and retry the exact "
            "same action."
        )

    def _guard_action(self, key: str, description: str) -> None:
        now = time.monotonic()
        self._prune(now)
        expires = self._approved.get(key)
        if expires is not None and expires > now:
            self._approved.pop(key, None)
            return
        for pending in self._pending.values():
            if pending.key == key:
                raise ToolError(
                    self._confirmation_message(pending.id, pending.description)
                )
        pending_id = f"c{uuid.uuid4().hex[:6]}"
        self._pending[pending_id] = _PendingAction(
            id=pending_id,
            key=key,
            description=description,
            expires_at=now + _CONFIRM_TTL_SECONDS,
        )
        raise ToolError(self._confirmation_message(pending_id, description))

    def _ensure_allowed(self, target: Path) -> None:
        if any(_is_within(target, root) for root in self._allowed_dirs):
            return
        roots = ", ".join(str(root) for root in self._allowed_dirs)
        raise ToolError(
            f"Access denied: {target} is outside the allowed folders ({roots})."
        )

    def _catalog(self) -> list[_AppCandidate]:
        apps: list[_AppCandidate] = []
        desktop_normalized_names: set[str] = set()
        seen: set[tuple[str, tuple[str, ...]]] = set()
        for directory in self._desktop_dirs:
            if not directory.is_dir():
                continue
            try:
                files = sorted(directory.glob("*.desktop"))
            except OSError:
                continue
            for file_path in files:
                parsed = _parse_desktop_entry(file_path)
                if parsed is None:
                    continue
                desktop_normalized_names.add(_normalize_name(parsed.name))
                desktop_normalized_names.add(_normalize_name(parsed.desktop_id))
                key = (parsed.name.casefold(), parsed.argv)
                if key in seen:
                    continue
                seen.add(key)
                apps.append(
                    _AppCandidate(
                        name=parsed.name,
                        argv=parsed.argv,
                        terminal=parsed.terminal,
                        aliases=tuple(_desktop_aliases(parsed)),
                    )
                )
        for command_name, command_path in _path_commands().items():
            if _normalize_name(command_name) in desktop_normalized_names:
                continue
            apps.append(_AppCandidate(name=command_name, argv=(command_path,)))
        return apps

    # -- tools -----------------------------------------------------------
    @function_tool()
    async def open_local_file(
        self,
        context: RunContext,
        path: str,
    ) -> dict[str, Any]:
        """Open an existing local file or folder with the system's default application (for example a PDF, image, document, video, or folder). Paths may start with ~; relative paths are resolved inside the user's home folder."""
        target = _resolve_user_path(path)
        if not target.exists():
            raise ToolError(f"File not found: {target}")
        if not (target.is_file() or target.is_dir()):
            raise ToolError(f"Only regular files and folders can be opened: {target}")
        if sys.platform == "win32":
            try:
                os.startfile(str(target))  # type: ignore[attr-defined]
            except OSError as exc:
                raise ToolError(f"Failed to open {target}: {exc}") from exc
        else:
            _launch(_open_file_command(target))
        return {"status": "opened", "path": str(target)}

    @function_tool()
    async def open_application(
        self,
        context: RunContext,
        name: str,
    ) -> dict[str, Any]:
        """Launch an installed desktop application on this computer by name (for example Firefox, VS Code, Terminal, Files, GIMP, Calculator, Spotify). Use this for any request to open an app. If the result status is ambiguous, ask the user which matching application they meant and call again with the exact name."""
        query = (name or "").strip()
        if not query:
            raise ToolError("An application name is required.")
        normalized = _normalize_name(query)
        if not normalized:
            raise ToolError("An application name is required.")
        catalog = self._catalog()
        exact = [app for app in catalog if _normalize_name(app.name) == normalized]
        matches = exact or [
            app for app in catalog if normalized in _normalize_name(app.name)
        ]
        if not matches:
            matches = [
                app
                for app in catalog
                if any(normalized in _normalize_name(alias) for alias in app.aliases)
            ]
        if not matches:
            raise ToolError(f"No application named '{query}' was found on this system.")
        unique: list[_AppCandidate] = []
        seen_names: set[str] = set()
        for app in matches:
            name_key = app.name.casefold()
            if name_key in seen_names:
                continue
            seen_names.add(name_key)
            unique.append(app)
        if len(unique) > 1:
            return {
                "status": "ambiguous",
                "query": query,
                "matches": [app.name for app in unique[:10]],
                "message": (
                    "Multiple applications match. Ask the user which one they meant, "
                    "then call open_application again with the exact name."
                ),
            }
        app = unique[0]
        command = list(app.argv)
        if app.terminal:
            command = _terminal_command(command)
        _launch(command)
        return {"status": "opened", "application": app.name}

    @function_tool()
    async def run_terminal_command(
        self,
        context: RunContext,
        command: str,
        cwd: str | None = None,
        timeout_seconds: int = 30,
        show_in_terminal: bool = True,
    ) -> dict[str, Any]:
        """Run a terminal shell command on this computer and return its output. By default the command is shown and run in a visible terminal window when a desktop display is available, and the window stays open showing the output until the user presses Enter. In headless or cloud environments it runs hidden. Set show_in_terminal=false to always run hidden. Requires explicit user confirmation: the first call returns a pending request. Explain the exact command to the user, wait for their explicit yes, then call confirm_local_action with action approve and the pending id, and retry this exact same call. Never run a command without that approval. Optionally set cwd to a folder path to run inside it; defaults to the user's home folder."""
        cmd = (command or "").strip()
        if not cmd:
            raise ToolError("A command is required.")
        workdir = (
            _resolve_user_path(cwd) if cwd and cwd.strip() else Path.home().resolve()
        )
        if not workdir.is_dir():
            raise ToolError(f"Folder not found: {workdir}")
        try:
            timeout = max(1, min(int(timeout_seconds or 30), 120))
        except (TypeError, ValueError):
            timeout = 30
        self._guard_action(
            f"run:{workdir}:{cmd}", f"running the terminal command: {cmd}"
        )
        if not show_in_terminal:
            return await _run_shell_command(cmd, workdir, timeout)
        return await _run_visible_command(cmd, workdir, timeout)

    @function_tool()
    async def close_application(
        self,
        context: RunContext,
        name: str,
    ) -> dict[str, Any]:
        """Close or quit a running application on this computer by name (for example Firefox, VS Code, Terminal, File Manager, Files, Alacritty, Cosmic Terminal). Requires explicit user confirmation: the first call returns a pending request. Explain which application will be closed and wait for the user's explicit yes, then call confirm_local_action with action approve and the pending id, and retry this exact same call. If the result status is ambiguous, ask the user which matching application they meant and call again with the exact name. If the matched app is the terminal that is running this agent, the confirmation description says the session will end too; tell the user that before asking for approval."""
        query = (name or "").strip()
        if not query:
            raise ToolError("An application name is required.")
        normalized = _normalize_name(query)
        if not normalized:
            raise ToolError("An application name is required.")
        processes = await asyncio.to_thread(_list_processes)

        alias_targets: dict[str, set[str]] = {}
        for directory in self._desktop_dirs:
            if not directory.is_dir():
                continue
            try:
                files = sorted(directory.glob("*.desktop"))
            except OSError:
                continue
            for file_path in files:
                entry = _parse_desktop_entry(file_path)
                if entry is None:
                    continue
                target_norm = _normalize_name(Path(entry.argv[0]).name)
                if not target_norm:
                    continue
                for alias in _desktop_aliases(entry):
                    alias_norm = _normalize_name(alias)
                    if alias_norm:
                        alias_targets.setdefault(alias_norm, set()).add(target_norm)

        def process_keys(proc: _ProcessInfo) -> set[str]:
            return {
                key
                for key in (_normalize_name(proc.comm), _normalize_name(proc.exec_name))
                if key
            }

        exact_targets = {normalized}
        exact_targets.update(alias_targets.get(normalized, set()))
        matched = [proc for proc in processes if process_keys(proc) & exact_targets]
        if not matched:
            substring_targets: set[str] = set()
            for alias_norm, targets in alias_targets.items():
                if normalized in alias_norm:
                    substring_targets.update(targets)
            matched = [
                proc
                for proc in processes
                if any(normalized in key for key in process_keys(proc))
                or (process_keys(proc) & substring_targets)
            ]
        if not matched:
            raise ToolError(f"No running application named '{query}' was found.")

        by_pid = {proc.pid: proc for proc in processes}
        own_pid = os.getpid()
        ancestors: set[int] = set()
        pid = own_pid
        while pid and pid not in ancestors:
            ancestors.add(pid)
            info = by_pid.get(pid)
            pid = info.ppid if info else 0
        children: dict[int, list[int]] = {}
        for proc in processes:
            children.setdefault(proc.ppid, []).append(proc.pid)
        descendants: set[int] = set()
        stack = list(children.get(own_pid, []))
        while stack:
            child = stack.pop()
            if child in descendants:
                continue
            descendants.add(child)
            stack.extend(children.get(child, []))

        groups: dict[str, list[_ProcessInfo]] = {}
        for proc in matched:
            display = proc.comm or proc.exec_name
            key = _normalize_name(display) or display.casefold()
            groups.setdefault(key, []).append(proc)
        if len(groups) > 1:
            preferred = [
                group
                for group in groups.values()
                if any(proc.pid in descendants for proc in group)
            ]
            if len(preferred) == 1:
                group = preferred[0]
            else:
                names = sorted(
                    {
                        proc.comm or proc.exec_name
                        for group in groups.values()
                        for proc in group
                    }
                )
                return {
                    "status": "ambiguous",
                    "query": query,
                    "matches": names[:10],
                    "message": (
                        "Multiple running applications match. Ask the user which one "
                        "they meant, then call close_application again with the exact "
                        "name."
                    ),
                }
        else:
            group = next(iter(groups.values()))
        display_name = group[0].comm or group[0].exec_name
        targets = [proc for proc in group if proc.pid not in {1, own_pid}]
        if not targets:
            raise ToolError(
                f"Refusing to close {display_name} because it is running the agent itself."
            )
        immediate = [proc for proc in targets if proc.pid not in ancestors]
        delayed = [proc for proc in targets if proc.pid in ancestors]
        description = f"closing the application {display_name}"
        if delayed:
            description += (
                " (it is running this agent, so closing it will also stop this session)"
            )
        self._guard_action(f"close:{_normalize_name(display_name)}", description)
        signaled: list[int] = []
        for proc in immediate:
            try:
                os.kill(proc.pid, signal.SIGTERM)
                signaled.append(proc.pid)
            except (ProcessLookupError, PermissionError):
                continue
        if immediate and not signaled:
            raise ToolError(
                f"Could not close {display_name}: permission denied or already exited."
            )
        remaining = set(signaled)
        deadline = time.monotonic() + 2.0
        while remaining and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
            for target_pid in list(remaining):
                if not _pid_alive(target_pid):
                    remaining.discard(target_pid)
        for target_pid in remaining:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(target_pid, signal.SIGKILL)
        if delayed:
            _schedule_close_processes([proc.pid for proc in delayed])
        return {
            "status": "closed",
            "application": display_name,
            "pids": [proc.pid for proc in targets],
            "delayed": bool(delayed),
        }

    @function_tool()
    async def create_local_file(
        self,
        context: RunContext,
        path: str,
        content: str = "",
        overwrite: bool = False,
        create_parents: bool = False,
    ) -> dict[str, Any]:
        """Create a new text file with the given content (or an empty file). Requires explicit user confirmation: the first call returns a pending request. Explain to the user exactly what file will be created or overwritten, wait for their explicit yes, then call confirm_local_action with action approve and the pending id, and retry this exact same call. Never create or overwrite a file without that approval. Paths may start with ~; relative paths are resolved inside the user's home folder. If the file already exists this fails unless overwrite is true; ask the user for permission before overwriting. Set create_parents to true to create missing folders."""
        target = _resolve_user_path(path)
        self._ensure_allowed(target)
        if target.is_symlink():
            raise ToolError(f"Refusing to write through a symbolic link: {target}")
        if target.exists():
            if target.is_dir():
                raise ToolError(f"That path is a folder, not a file: {target}")
            if not overwrite:
                raise ToolError(
                    f"File already exists: {target}. Ask the user whether to overwrite "
                    "it, then call create_local_file again with overwrite=true."
                )
            status = "overwritten"
        else:
            status = "created"
        parent = target.parent
        if not parent.exists() and not create_parents:
            raise ToolError(
                f"Folder does not exist: {parent}. Ask the user, or call again "
                "with create_parents=true."
            )
        content_digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        action = "overwriting" if status == "overwritten" else "creating"
        self._guard_action(
            f"create:{target}:{int(overwrite)}:{content_digest}",
            f"{action} the file {target}",
        )
        if not parent.exists():
            try:
                parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise ToolError(f"Could not create folder {parent}: {exc}") from exc
        try:
            target.write_text(content, encoding="utf-8")
        except OSError as exc:
            raise ToolError(f"Could not write {target}: {exc}") from exc
        return {
            "status": status,
            "path": str(target),
            "characters": len(content),
        }

    @function_tool()
    async def delete_local_file(
        self,
        context: RunContext,
        path: str,
    ) -> dict[str, Any]:
        """Delete a single local file. Requires explicit user confirmation: the first call returns a pending request. Explain to the user which file will be deleted and wait for their explicit yes, then call confirm_local_action with action approve and the pending id, and retry this exact same call. Never delete folders."""
        target = _resolve_user_path(path)
        self._ensure_allowed(target)
        if any(target == root for root in self._allowed_dirs):
            raise ToolError(f"Refusing to delete a protected folder: {target}")
        if not target.exists() and not target.is_symlink():
            raise ToolError(f"File not found: {target}")
        if not (target.is_symlink() or target.is_file()):
            if target.is_dir():
                raise ToolError("Only files can be deleted; folders are not supported.")
            raise ToolError(f"Not a regular file: {target}")
        self._guard_action(f"delete:{target}", f"deleting the file {target}")
        try:
            target.unlink()
        except OSError as exc:
            raise ToolError(f"Could not delete {target}: {exc}") from exc
        return {"status": "deleted", "path": str(target)}

    @function_tool()
    async def confirm_local_action(
        self,
        context: RunContext,
        action: Literal["approve", "deny"] = "approve",
        pending_id: str = "",
    ) -> dict[str, Any]:
        """Approve or deny a pending local action (creating, overwriting, or deleting a file, running a terminal command, or closing an application). Never call immediately after a confirmation-required error: first ask the user in a spoken sentence and wait for their reply. Call approve only after the user explicitly confirms, then retry the exact same tool call."""
        pending_key = (pending_id or "").strip()
        if not pending_key:
            raise ToolError("pending_id is required.")
        now = time.monotonic()
        self._prune(now)
        pending = self._pending.pop(pending_key, None)
        if pending is None:
            raise ToolError(
                "That confirmation request is unknown or has expired. "
                "Ask the user again and retry the action to get a new request."
            )
        if action == "deny":
            return {"status": "denied", "message": f"Denied {pending.description}."}
        if action != "approve":
            raise ToolError("action must be approve or deny.")
        self._approved[pending.key] = now + _CONFIRM_TTL_SECONDS
        return {
            "status": "approved",
            "message": f"Approved {pending.description}. Retry the exact same action now.",
        }
