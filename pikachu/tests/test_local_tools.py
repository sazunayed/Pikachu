from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from livekit.agents.llm import ToolError, utils

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import local_tools as local_tools_module
from local_tools import LocalTools


@pytest.fixture
def tools(tmp_path: Path) -> LocalTools:
    return LocalTools(allowed_dirs=[tmp_path], desktop_dirs=[tmp_path / "applications"])


def _pending_id(exc_info: pytest.ExceptionInfo[ToolError]) -> str:
    message = str(exc_info.value)
    assert "Confirmation required" in message
    return message.split("Pending request id: ")[1].split(".", 1)[0]


def test_get_tools_exposes_descriptions() -> None:
    tool_list = LocalTools().get_tools()
    ids = {tool.id for tool in tool_list}
    assert ids == {
        "open_local_file",
        "open_application",
        "close_application",
        "run_terminal_command",
        "create_local_file",
        "delete_local_file",
        "confirm_local_action",
    }
    for tool in tool_list:
        schema = utils.build_legacy_openai_schema(tool)
        assert schema["function"]["description"]
        assert schema["function"]["parameters"]["type"] == "object"


async def test_create_local_file_requires_confirmation(
    tools: LocalTools, tmp_path: Path
) -> None:
    target = tmp_path / "notes.txt"
    with pytest.raises(ToolError) as exc_info:
        await tools.create_local_file(None, path=str(target), content="hello")
    pending_id = _pending_id(exc_info)
    assert not target.exists()

    denied = await tools.confirm_local_action(
        None, action="deny", pending_id=pending_id
    )
    assert denied["status"] == "denied"
    with pytest.raises(ToolError, match="unknown or has expired"):
        await tools.confirm_local_action(None, action="approve", pending_id=pending_id)
    assert not target.exists()

    with pytest.raises(ToolError) as exc_info:
        await tools.create_local_file(None, path=str(target), content="hello")
    pending_id = _pending_id(exc_info)
    approved = await tools.confirm_local_action(
        None, action="approve", pending_id=pending_id
    )
    assert approved["status"] == "approved"
    # Approval is bound to the exact content.
    with pytest.raises(ToolError, match="Confirmation required"):
        await tools.create_local_file(None, path=str(target), content="different")
    assert not target.exists()

    created = await tools.create_local_file(None, path=str(target), content="hello")
    assert created == {"status": "created", "path": str(target), "characters": 5}
    assert target.read_text(encoding="utf-8") == "hello"

    # Existing files are never overwritten without a fresh confirmation.
    with pytest.raises(ToolError, match="already exists"):
        await tools.create_local_file(None, path=str(target), content="again")


async def test_create_local_file_and_overwrite(
    tools: LocalTools, tmp_path: Path
) -> None:
    target = tmp_path / "notes.txt"
    with pytest.raises(ToolError) as exc_info:
        await tools.create_local_file(None, path=str(target), content="hello")
    pending_id = _pending_id(exc_info)
    await tools.confirm_local_action(None, action="approve", pending_id=pending_id)
    created = await tools.create_local_file(None, path=str(target), content="hello")
    assert created == {"status": "created", "path": str(target), "characters": 5}

    with pytest.raises(ToolError, match="already exists"):
        await tools.create_local_file(None, path=str(target), content="new")
    assert target.read_text(encoding="utf-8") == "hello"

    with pytest.raises(ToolError) as exc_info:
        await tools.create_local_file(
            None, path=str(target), content="new", overwrite=True
        )
    assert "overwriting the file" in str(exc_info.value)
    pending_id = _pending_id(exc_info)
    await tools.confirm_local_action(None, action="approve", pending_id=pending_id)
    overwritten = await tools.create_local_file(
        None, path=str(target), content="new", overwrite=True
    )
    assert overwritten["status"] == "overwritten"
    assert target.read_text(encoding="utf-8") == "new"

    # Approval is one-shot.
    with pytest.raises(ToolError, match="Confirmation required"):
        await tools.create_local_file(
            None, path=str(target), content="new", overwrite=True
        )


async def test_create_local_file_parents_and_allowed_dirs(
    tools: LocalTools, tmp_path: Path
) -> None:
    nested = tmp_path / "a" / "b" / "file.txt"
    with pytest.raises(ToolError, match="Folder does not exist"):
        await tools.create_local_file(None, path=str(nested), content="x")
    assert not nested.exists()

    with pytest.raises(ToolError) as exc_info:
        await tools.create_local_file(
            None, path=str(nested), content="x", create_parents=True
        )
    pending_id = _pending_id(exc_info)
    await tools.confirm_local_action(None, action="approve", pending_id=pending_id)
    created = await tools.create_local_file(
        None, path=str(nested), content="x", create_parents=True
    )
    assert created["status"] == "created"
    assert nested.read_text(encoding="utf-8") == "x"

    with pytest.raises(ToolError, match="Access denied"):
        await tools.create_local_file(
            None, path="/etc/pikachu-should-not-write.txt", content="x"
        )

    folder = tmp_path / "folder"
    folder.mkdir()
    with pytest.raises(ToolError, match="folder, not a file"):
        await tools.create_local_file(None, path=str(folder), content="x")


async def test_create_refuses_symlink(tools: LocalTools, tmp_path: Path) -> None:
    target = tmp_path / "real.txt"
    target.write_text("real", encoding="utf-8")
    link = tmp_path / "link.txt"
    link.symlink_to(target)
    with pytest.raises(ToolError, match="symbolic link"):
        await tools.create_local_file(None, path=str(link), content="x", overwrite=True)
    assert target.read_text(encoding="utf-8") == "real"


async def test_open_local_file(tools: LocalTools, tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "doc.pdf"
    target.write_text("pdf", encoding="utf-8")
    launched: list[list[str]] = []
    monkeypatch.setattr(
        local_tools_module, "_launch", lambda command: launched.append(command)
    )
    monkeypatch.setattr(
        local_tools_module.shutil,
        "which",
        lambda name: "/usr/bin/xdg-open" if name == "xdg-open" else None,
    )
    result = await tools.open_local_file(None, path=str(target))
    assert result == {"status": "opened", "path": str(target)}
    assert launched == [["xdg-open", str(target)]]

    with pytest.raises(ToolError, match="File not found"):
        await tools.open_local_file(None, path=str(tmp_path / "missing.txt"))


async def test_open_application_desktop_entries(tmp_path: Path, monkeypatch) -> None:
    apps = tmp_path / "applications"
    apps.mkdir()
    (apps / "sample.desktop").write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Zqx Sample\n"
        "Exec=/bin/echo %U --flag\n",
        encoding="utf-8",
    )
    (apps / "other.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=Zqx Other\nExec=/bin/echo %F\n",
        encoding="utf-8",
    )
    (apps / "hidden.desktop").write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Zqx Hidden\n"
        "Exec=/bin/echo\n"
        "NoDisplay=true\n",
        encoding="utf-8",
    )
    tools = LocalTools(allowed_dirs=[tmp_path], desktop_dirs=[apps])
    launched: list[list[str]] = []
    monkeypatch.setattr(
        local_tools_module, "_launch", lambda command: launched.append(command)
    )

    result = await tools.open_application(None, name="Zqx Sample")
    assert result == {"status": "opened", "application": "Zqx Sample"}
    assert launched == [["/bin/echo", "--flag"]]

    result = await tools.open_application(None, name="zqx other")
    assert result == {"status": "opened", "application": "Zqx Other"}
    assert launched[-1] == ["/bin/echo"]

    ambiguous = await tools.open_application(None, name="zqx")
    assert ambiguous["status"] == "ambiguous"
    assert set(ambiguous["matches"]) == {"Zqx Sample", "Zqx Other"}

    with pytest.raises(ToolError, match="No application"):
        await tools.open_application(None, name="Zqx Missing")
    with pytest.raises(ToolError, match="No application"):
        await tools.open_application(None, name="Zqx Hidden")


async def test_open_application_path_command(tmp_path: Path, monkeypatch) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = bin_dir / "pikachu-demo-app"
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    tools = LocalTools(allowed_dirs=[tmp_path], desktop_dirs=[])
    launched: list[list[str]] = []
    monkeypatch.setattr(
        local_tools_module, "_launch", lambda command: launched.append(command)
    )

    result = await tools.open_application(None, name="Pikachu Demo App")
    assert result == {"status": "opened", "application": "pikachu-demo-app"}
    assert launched == [[str(executable)]]


async def test_open_application_terminal_entry(tmp_path: Path, monkeypatch) -> None:
    apps = tmp_path / "applications"
    apps.mkdir()
    (apps / "htop.desktop").write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Zqx Terminal Tool\n"
        "Exec=/usr/bin/htop\n"
        "Terminal=true\n",
        encoding="utf-8",
    )
    tools = LocalTools(allowed_dirs=[tmp_path], desktop_dirs=[apps])
    launched: list[list[str]] = []
    monkeypatch.setattr(
        local_tools_module, "_launch", lambda command: launched.append(command)
    )
    monkeypatch.setattr(
        local_tools_module.shutil,
        "which",
        lambda name: "/usr/bin/xterm" if name == "xterm" else None,
    )
    monkeypatch.delenv("TERMINAL", raising=False)

    result = await tools.open_application(None, name="Zqx Terminal Tool")
    assert result == {"status": "opened", "application": "Zqx Terminal Tool"}
    assert launched == [["xterm", "-e", "/usr/bin/htop"]]


async def test_run_terminal_command_requires_confirmation(
    tools: LocalTools, tmp_path: Path
) -> None:
    with pytest.raises(ToolError) as exc_info:
        await tools.run_terminal_command(
            None, command="printf hello", cwd=str(tmp_path), show_in_terminal=False
        )
    pending_id = _pending_id(exc_info)
    denied = await tools.confirm_local_action(
        None, action="deny", pending_id=pending_id
    )
    assert denied["status"] == "denied"

    with pytest.raises(ToolError) as exc_info:
        await tools.run_terminal_command(
            None, command="printf hello", cwd=str(tmp_path), show_in_terminal=False
        )
    pending_id = _pending_id(exc_info)
    await tools.confirm_local_action(None, action="approve", pending_id=pending_id)
    result = await tools.run_terminal_command(
        None, command="printf hello", cwd=str(tmp_path), show_in_terminal=False
    )
    assert result["status"] == "completed"
    assert result["returncode"] == 0
    assert result["stdout"] == "hello"
    assert result["stderr"] == ""
    assert result["cwd"] == str(tmp_path)
    assert result["shown_in_terminal"] is False

    with pytest.raises(ToolError, match="Confirmation required"):
        await tools.run_terminal_command(
            None, command="printf bye", cwd=str(tmp_path), show_in_terminal=False
        )
    with pytest.raises(ToolError, match="Folder not found"):
        await tools.run_terminal_command(
            None,
            command="printf hello",
            cwd=str(tmp_path / "missing"),
            show_in_terminal=False,
        )


async def test_run_terminal_command_visible_window(
    tools: LocalTools, tmp_path: Path, monkeypatch
) -> None:
    launched: list[list[str]] = []
    processes: list[subprocess.Popen[bytes]] = []

    def fake_spawn(command: list[str]) -> subprocess.Popen[bytes]:
        launched.append(command)
        proc = subprocess.Popen(
            ["bash", command[-1]],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        processes.append(proc)
        return proc

    monkeypatch.setattr(local_tools_module, "_has_visual_display", lambda: True)
    monkeypatch.setattr(
        local_tools_module, "_terminal_prefix", lambda: ["fake-terminal", "-e"]
    )
    monkeypatch.setattr(local_tools_module, "_spawn", fake_spawn)

    with pytest.raises(ToolError) as exc_info:
        await tools.run_terminal_command(
            None, command="printf hello-visible", cwd=str(tmp_path)
        )
    pending_id = _pending_id(exc_info)
    await tools.confirm_local_action(None, action="approve", pending_id=pending_id)
    try:
        result = await tools.run_terminal_command(
            None, command="printf hello-visible", cwd=str(tmp_path)
        )
        assert result["status"] == "completed"
        assert result["returncode"] == 0
        assert "hello-visible" in result["stdout"]
        assert result["shown_in_terminal"] is True
        assert launched[0][:2] == ["fake-terminal", "-e"]
        assert launched[0][2].endswith("run.sh")
        script_path = Path(launched[0][2])
        assert script_path.parent.name.startswith("pikachu-terminal-")
        content = script_path.read_text(encoding="utf-8")
        assert "printf hello-visible" in content
        assert "tee" in content
    finally:
        for proc in processes:
            if proc.stdin:
                proc.stdin.close()
            proc.wait(timeout=5)
    assert not script_path.parent.exists()


async def test_run_terminal_command_timeout(tools: LocalTools, tmp_path: Path) -> None:
    with pytest.raises(ToolError) as exc_info:
        await tools.run_terminal_command(
            None,
            command="sleep 5",
            cwd=str(tmp_path),
            timeout_seconds=1,
            show_in_terminal=False,
        )
    pending_id = _pending_id(exc_info)
    await tools.confirm_local_action(None, action="approve", pending_id=pending_id)
    with pytest.raises(ToolError, match="timed out"):
        await tools.run_terminal_command(
            None,
            command="sleep 5",
            cwd=str(tmp_path),
            timeout_seconds=1,
            show_in_terminal=False,
        )


async def test_close_application_requires_confirmation(
    tools: LocalTools, tmp_path: Path
) -> None:
    sleep_path = shutil.which("sleep")
    assert sleep_path is not None
    dummy = tmp_path / "zqxdummy"
    shutil.copy2(sleep_path, dummy)
    dummy.chmod(0o755)
    proc = subprocess.Popen(
        [str(dummy), "30"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        with pytest.raises(ToolError) as exc_info:
            await tools.close_application(None, name="zqxdummy")
        pending_id = _pending_id(exc_info)
        assert proc.poll() is None
        denied = await tools.confirm_local_action(
            None, action="deny", pending_id=pending_id
        )
        assert denied["status"] == "denied"
        assert proc.poll() is None

        with pytest.raises(ToolError) as exc_info:
            await tools.close_application(None, name="zqxdummy")
        pending_id = _pending_id(exc_info)
        await tools.confirm_local_action(None, action="approve", pending_id=pending_id)
        closed = await tools.close_application(None, name="zqxdummy")
        assert closed["status"] == "closed"
        assert closed["application"] == "zqxdummy"
        assert closed["pids"] == [proc.pid]
        proc.wait(timeout=3)
        assert proc.poll() is not None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    with pytest.raises(ToolError, match="No running application"):
        await tools.close_application(None, name="zqxdummy")


async def test_close_application_matches_terminal_generic_alias(
    tools: LocalTools, tmp_path: Path
) -> None:
    applications = tmp_path / "applications"
    applications.mkdir(exist_ok=True)
    sleep_path = shutil.which("sleep")
    assert sleep_path is not None
    dummy = tmp_path / "zqxt"
    shutil.copy2(sleep_path, dummy)
    dummy.chmod(0o755)
    (applications / "ZqxTool.desktop").write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Zqx Tool\n"
        "GenericName=Terminal\n"
        f"Exec={dummy}\n",
        encoding="utf-8",
    )
    proc = subprocess.Popen(
        [str(dummy), "30"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        with pytest.raises(ToolError) as exc_info:
            await tools.close_application(None, name="terminal")
        pending_id = _pending_id(exc_info)
        await tools.confirm_local_action(None, action="approve", pending_id=pending_id)
        closed = await tools.close_application(None, name="terminal")
        assert closed["status"] == "closed"
        assert closed["application"] == "zqxt"
        assert closed["pids"] == [proc.pid]
        assert closed["delayed"] is False
        proc.wait(timeout=3)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


async def test_close_application_matches_file_manager_category_alias(
    tools: LocalTools, tmp_path: Path
) -> None:
    applications = tmp_path / "applications"
    applications.mkdir(exist_ok=True)
    sleep_path = shutil.which("sleep")
    assert sleep_path is not None
    dummy = tmp_path / "zqfm"
    shutil.copy2(sleep_path, dummy)
    dummy.chmod(0o755)
    (applications / "CosmicFiles.desktop").write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=COSMIC Files\n"
        "Categories=COSMIC;Utility;FileManager;\n"
        f"Exec={dummy} %U\n",
        encoding="utf-8",
    )
    proc = subprocess.Popen(
        [str(dummy), "30"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        with pytest.raises(ToolError) as exc_info:
            await tools.close_application(None, name="files")
        files_pending_id = _pending_id(exc_info)
        denied = await tools.confirm_local_action(
            None, action="deny", pending_id=files_pending_id
        )
        assert denied["status"] == "denied"

        with pytest.raises(ToolError) as exc_info:
            await tools.close_application(None, name="file manager")
        pending_id = _pending_id(exc_info)
        await tools.confirm_local_action(None, action="approve", pending_id=pending_id)
        closed = await tools.close_application(None, name="file manager")
        assert closed["status"] == "closed"
        assert closed["application"] == "zqfm"
        assert closed["pids"] == [proc.pid]
        proc.wait(timeout=3)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


async def test_close_application_delays_closing_ancestor_terminal(
    tools: LocalTools, tmp_path: Path, monkeypatch
) -> None:
    applications = tmp_path / "applications"
    applications.mkdir(exist_ok=True)
    (applications / "CosmicTerm.desktop").write_text(
        "[Desktop Entry]\nType=Application\nName=COSMIC Terminal\nExec=cosmic-term\n",
        encoding="utf-8",
    )
    own_pid = os.getpid()
    shell_pid = own_pid + 100000
    terminal_pid = own_pid + 100001
    processes = [
        local_tools_module._ProcessInfo(
            own_pid, shell_pid, "python3", "/usr/bin/python3"
        ),
        local_tools_module._ProcessInfo(shell_pid, terminal_pid, "zsh", "/usr/bin/zsh"),
        local_tools_module._ProcessInfo(
            terminal_pid, 1, "cosmic-term", "/usr/bin/cosmic-term"
        ),
    ]
    scheduled: list[list[int]] = []

    def fake_schedule(pids: list[int], delay: float = 3.0) -> None:
        scheduled.append(list(pids))

    monkeypatch.setattr(local_tools_module, "_list_processes", lambda: processes)
    monkeypatch.setattr(local_tools_module, "_schedule_close_processes", fake_schedule)

    with pytest.raises(ToolError) as exc_info:
        await tools.close_application(None, name="terminal")
    assert "running this agent" in str(exc_info.value)
    pending_id = _pending_id(exc_info)
    await tools.confirm_local_action(None, action="approve", pending_id=pending_id)
    result = await tools.close_application(None, name="terminal")
    assert result["status"] == "closed"
    assert result["application"] == "cosmic-term"
    assert result["pids"] == [terminal_pid]
    assert result["delayed"] is True
    assert scheduled == [[terminal_pid]]


async def test_delete_requires_confirmation(tools: LocalTools, tmp_path: Path) -> None:
    target = tmp_path / "secret.txt"
    target.write_text("bye", encoding="utf-8")

    with pytest.raises(ToolError) as exc_info:
        await tools.delete_local_file(None, path=str(target))
    pending_id = _pending_id(exc_info)
    assert target.exists()

    denied = await tools.confirm_local_action(
        None, action="deny", pending_id=pending_id
    )
    assert denied["status"] == "denied"
    with pytest.raises(ToolError, match="unknown or has expired"):
        await tools.confirm_local_action(None, action="approve", pending_id=pending_id)

    with pytest.raises(ToolError) as exc_info:
        await tools.delete_local_file(None, path=str(target))
    pending_id = _pending_id(exc_info)
    approved = await tools.confirm_local_action(
        None, action="approve", pending_id=pending_id
    )
    assert approved["status"] == "approved"

    other = tmp_path / "other.txt"
    other.write_text("x", encoding="utf-8")
    with pytest.raises(ToolError, match="Confirmation required"):
        await tools.delete_local_file(None, path=str(other))

    deleted = await tools.delete_local_file(None, path=str(target))
    assert deleted == {"status": "deleted", "path": str(target)}
    assert not target.exists()

    # Approval is one-shot.
    target.write_text("again", encoding="utf-8")
    with pytest.raises(ToolError, match="Confirmation required"):
        await tools.delete_local_file(None, path=str(target))


async def test_delete_rejects_folders_and_outside_paths(
    tools: LocalTools, tmp_path: Path
) -> None:
    folder = tmp_path / "folder"
    folder.mkdir()
    with pytest.raises(ToolError, match="Only files"):
        await tools.delete_local_file(None, path=str(folder))
    with pytest.raises(ToolError, match="Access denied"):
        await tools.delete_local_file(None, path="/etc/hosts")
    with pytest.raises(ToolError, match="File not found"):
        await tools.delete_local_file(None, path=str(tmp_path / "missing.txt"))
    with pytest.raises(ToolError, match="protected folder"):
        await tools.delete_local_file(None, path=str(tmp_path))
    with pytest.raises(ToolError, match="pending_id"):
        await tools.confirm_local_action(None, action="approve", pending_id="")


async def test_delete_symlink_only_removes_link(
    tools: LocalTools, tmp_path: Path
) -> None:
    target = tmp_path / "real.txt"
    target.write_text("real", encoding="utf-8")
    link = tmp_path / "link.txt"
    link.symlink_to(target)

    with pytest.raises(ToolError) as exc_info:
        await tools.delete_local_file(None, path=str(link))
    pending_id = _pending_id(exc_info)
    await tools.confirm_local_action(None, action="approve", pending_id=pending_id)
    deleted = await tools.delete_local_file(None, path=str(link))
    assert deleted["status"] == "deleted"
    assert not link.is_symlink()
    assert target.read_text(encoding="utf-8") == "real"
