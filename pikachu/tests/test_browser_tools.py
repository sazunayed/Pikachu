from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from livekit.agents.llm import ToolError, utils

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import tools as tools_module
from browser import BrowserManager
from browser_locators import LocatorSpec
from browser_policy import (
    BrowserConfig,
    BrowserError,
    ConfirmationRequired,
    SafetyPolicy,
)
from tools import PlaywrightTools

INDEX_HTML = """<!doctype html>
<html>
<head><title>Pikachu Test Home</title></head>
<body>
  <h1 id="heading">Pikachu Test Home</h1>
  <p id="intro">Hello browser world</p>
  <button id="click-btn" onclick="setOut('clicked')">Click Me</button>
  <button id="delete-btn" onclick="setOut('deleted')">Delete Account</button>
  <button id="alert-btn" onclick="alert('hello alert')">Alert</button>
  <button id="confirm-btn" onclick="setOut(confirm('sure?') ? 'confirmed' : 'dismissed')">Confirm Dialog</button>
  <button id="prompt-btn" onclick="setOut(prompt('your name?', 'default') || 'empty')">Prompt Dialog</button>
  <button id="late-btn-trigger" onclick="setTimeout(() => { const b = document.createElement('button'); b.id = 'late-btn'; b.textContent = 'Late Button'; document.body.appendChild(b); }, 250)">Show Late</button>
  <button id="fetch-btn" onclick="fetch('/api/data').then(r => r.text()).then(t => setOut(t))">Fetch Data</button>
  <a id="page2-link" href="/page2">Go Page 2</a>
  <a id="popup-link" href="/page2" target="_blank">Open Popup</a>
  <a id="download-link" href="/download" download="sample.txt">Download Sample</a>
  <a id="frames-link" href="/frames">Frames</a>
  <form id="main-form" onsubmit="event.preventDefault(); setOut('form:' + document.getElementById('name').value + ':' + document.getElementById('color').value);">
    <label for="name">Your name</label>
    <input id="name" name="name" autocomplete="name" />
    <label for="password">Password</label>
    <input id="password" name="password" type="password" />
    <label for="email">Email</label>
    <input id="email" name="email" type="email" />
    <label for="color">Color</label>
    <select id="color" name="color">
      <option value="red">Red</option>
      <option value="blue">Blue</option>
    </select>
    <label><input id="agree" type="checkbox" /> Agree</label>
    <textarea id="bio" aria-label="Bio"></textarea>
    <input id="file" type="file" onchange="setOut('file:' + this.files[0].name)" />
    <button id="submit-btn" type="submit">Submit Form</button>
  </form>
  <div id="drag-source" draggable="true" ondragstart="event.dataTransfer.setData('text/plain', 'dragged')">Drag me</div>
  <div id="drop-target" ondragover="event.preventDefault()" ondrop="event.preventDefault(); setOut(event.dataTransfer.getData('text/plain'))">Drop here</div>
  <div id="out"></div>
  <script>
    function setOut(v) { document.getElementById('out').textContent = v; }
  </script>
</body>
</html>
"""

PAGE2_HTML = """<!doctype html>
<html>
<head><title>Page 2</title></head>
<body>
  <h1>Second Page</h1>
  <p id="page2-text">This is page two</p>
  <button id="back-btn" onclick="history.back()">Back</button>
  <a href="/">Home</a>
</body>
</html>
"""

FRAMES_HTML = """<!doctype html>
<html>
<head><title>Frames Page</title></head>
<body>
  <h1>Frames Page</h1>
  <iframe id="inner" name="innerframe" src="/frame.html"></iframe>
</body>
</html>
"""

FRAME_HTML = """<!doctype html>
<html>
<head><title>Frame Child</title></head>
<body>
  <input id="frame-input" aria-label="Frame Input" />
  <button id="frame-btn" onclick="document.getElementById('frame-out').textContent = 'frame clicked'">Frame Button</button>
  <div id="frame-out"></div>
</body>
</html>
"""


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args: Any) -> None:
        return

    def _send(
        self,
        body: bytes,
        *,
        content_type: str = "text/html; charset=utf-8",
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/":
            self._send(INDEX_HTML.encode())
        elif path == "/page2":
            self._send(PAGE2_HTML.encode())
        elif path == "/frames":
            self._send(FRAMES_HTML.encode())
        elif path == "/frame.html":
            self._send(FRAME_HTML.encode())
        elif path == "/download":
            self._send(
                b"hello download",
                content_type="text/plain",
                headers={"Content-Disposition": 'attachment; filename="sample.txt"'},
            )
        elif path == "/api/data":
            self._send(
                json.dumps({"message": "hello", "items": [1, 2, 3]}).encode(),
                content_type="application/json",
                headers={"X-Test": "yes"},
            )
        elif path == "/api/slow":
            time.sleep(0.25)
            self._send(
                json.dumps({"slow": True}).encode(),
                content_type="application/json",
            )
        elif path == "/api/headers":
            payload = {
                "x-custom": self.headers.get("X-Custom"),
                "authorization": self.headers.get("Authorization"),
            }
            self._send(json.dumps(payload).encode(), content_type="application/json")
        elif path == "/auth":
            if self.headers.get("Authorization") != "Basic dXNlcjpwYXNz":
                self._send(
                    b"auth required",
                    status=401,
                    content_type="text/plain",
                    headers={"WWW-Authenticate": 'Basic realm="test"'},
                )
            else:
                self._send(b'{"ok": true}', content_type="application/json")
        else:
            self._send(b"not found", status=404, content_type="text/plain")


@pytest.fixture(scope="module")
def base_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    try:
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
async def make_browser(tmp_path: Path, base_url: str):
    managers: list[BrowserManager] = []

    async def _make(**overrides: Any) -> BrowserManager:
        defaults: dict[str, Any] = {
            "headless": True,
            "allow_private_networks": True,
            "require_confirmation": False,
            "timeout_ms": 4_000,
            "max_wait_ms": 4_000,
            "artifacts_dir": tmp_path / "artifacts",
            "upload_dir": tmp_path / "uploads",
        }
        defaults.update(overrides)
        config = BrowserConfig(**defaults)
        if config.upload_dir is not None:
            config.upload_dir.mkdir(parents=True, exist_ok=True)
        manager = BrowserManager(config=config)
        managers.append(manager)
        return manager

    try:
        yield _make
    finally:
        for manager in reversed(managers):
            await manager.close()


def _spec(selector: str) -> LocatorSpec:
    return LocatorSpec(selector=selector)


async def test_policy_urls_paths_and_tool_schemas(tmp_path: Path) -> None:
    policy = SafetyPolicy(BrowserConfig())
    with pytest.raises(BrowserError):
        await policy.validate_url("file:///etc/passwd")
    with pytest.raises(BrowserError):
        await policy.validate_url("javascript:alert(1)")
    with pytest.raises(BrowserError):
        await policy.validate_url("https://user:pass@example.com/")
    with pytest.raises(BrowserError):
        await policy.validate_url("http://localhost:8000/")
    with pytest.raises(BrowserError):
        await policy.validate_url("http://127.0.0.1:8000/")
    assert (
        await policy.validate_url("https://example.com/path?q=1")
        == "https://example.com/path?q=1"
    )

    private_policy = SafetyPolicy(BrowserConfig(allow_private_networks=True))
    assert await private_policy.validate_url("http://127.0.0.1:9/")

    artifacts = tmp_path / "artifacts"
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    upload = uploads / "hello.txt"
    upload.write_text("hello")
    confined = SafetyPolicy(
        BrowserConfig(
            artifacts_dir=artifacts,
            upload_dir=uploads,
            max_upload_bytes=4,
        )
    )
    with pytest.raises(BrowserError):
        confined.resolve_artifact_path("../escape.png", default_stem="x", suffix=".png")
    assert (
        confined.resolve_artifact_path("nested/ok.png", default_stem="x", suffix=".png")
        == artifacts / "nested" / "ok.png"
    )
    with pytest.raises(BrowserError):
        confined.validate_upload_path("../hello.txt")
    with pytest.raises(BrowserError, match="too large"):
        confined.validate_upload_path("hello.txt")
    confined.config.max_upload_bytes = 10
    assert confined.validate_upload_path("hello.txt") == upload.resolve()

    with pytest.raises(BrowserError):
        SafetyPolicy(BrowserConfig(upload_dir=None)).validate_upload_path("hello.txt")

    manager = BrowserManager(
        config=BrowserConfig(
            headless=True,
            artifacts_dir=tmp_path / "tools-artifacts",
            upload_dir=uploads,
        )
    )
    try:
        tools = PlaywrightTools(manager).get_tools()
        assert len(tools) == 18
        ids = {tool.id for tool in tools}
        assert {
            "browser_navigate",
            "browser_snapshot",
            "browser_confirm",
            "browser_session",
            "search_the_web",
        } <= ids
        for tool in tools:
            schema = utils.build_legacy_openai_schema(tool)
            assert schema["function"]["description"]
            assert schema["function"]["parameters"]["type"] == "object"
        wrapper = PlaywrightTools(manager)
        with pytest.raises(ToolError):
            await wrapper.browser_network(
                None, action="requests_list", headers_json="{bad"
            )
    finally:
        await manager.close()


async def test_navigation_snapshot_query_and_legacy_wrappers(
    make_browser, base_url: str
) -> None:
    browser = await make_browser()
    result = await browser.navigate("goto", url=base_url + "/")
    assert result["status"] == 200
    assert result["title"] == "Pikachu Test Home"

    snapshot = await browser.snapshot("interactive")
    assert snapshot["title"] == "Pikachu Test Home"
    assert "Hello browser world" in snapshot["text"]
    elements = snapshot["elements"]
    assert any(item["name"] == "Click Me" for item in elements)
    assert {item["ref"][0] for item in elements} == {"e"}

    aria = await browser.snapshot("aria")
    assert "button" in aria["aria"].lower()

    assert (await browser.query("title"))["title"] == "Pikachu Test Home"
    assert (await browser.query("url"))["url"] == base_url + "/"
    assert "<h1" in (await browser.query("content"))["html"]
    assert len((await browser.query("frames"))["frames"]) == 1

    click_me = next(item for item in elements if item["name"] == "Click Me")
    await browser.click("click", spec=LocatorSpec(ref=click_me["ref"]))
    assert (await browser.query("text", spec=_spec("#out")))["value"] == "clicked"
    assert (await browser.query("count", spec=LocatorSpec(text="Click Me")))[
        "count"
    ] == 1
    assert (await browser.query("attribute", spec=_spec("#click-btn"), attribute="id"))[
        "value"
    ] == "click-btn"
    assert (await browser.query("is_visible", spec=_spec("#click-btn")))["value"]
    assert (await browser.query("is_enabled", spec=_spec("#click-btn")))[
        "value"
    ] is True
    box = (await browser.query("box", spec=_spec("#click-btn")))["value"]
    assert box["width"] > 0 and box["height"] > 0
    assert (await browser.query("outer_html", spec=_spec("#out")))["value"].startswith(
        "<div"
    )
    assert (await browser.query("text_content", spec=_spec("#out")))[
        "value"
    ] == "clicked"

    await browser.navigate("goto", url=base_url + "/page2")
    assert (await browser.snapshot("summary"))["title"] == "Page 2"
    await browser.navigate("back")
    assert (await browser.snapshot("summary"))["title"] == "Pikachu Test Home"
    await browser.navigate("forward")
    assert (await browser.snapshot("summary"))["title"] == "Page 2"
    await browser.navigate("reload")
    assert (await browser.snapshot("summary"))["title"] == "Page 2"

    # Legacy compatibility wrappers still work.
    legacy = await browser.open_url(base_url + "/")
    assert legacy["title"] == "Pikachu Test Home"
    page = await browser.read_page()
    assert "Pikachu Test Home" in page["text"]
    inspected = await browser.inspect_page()
    assert inspected["elements"]
    await browser.click_legacy("Click Me")
    assert (await browser.query("text", spec=_spec("#out")))["value"] == "clicked"
    await browser.type_text("Your name", "Alice")
    assert (await browser.query("input_value", spec=_spec("#name")))["value"] == "Alice"
    await browser.press_key("Tab")
    await browser.scroll("down")
    screenshot = await browser.take_screenshot()
    assert Path(screenshot["path"]).exists()


async def test_forms_keyboard_mouse_and_confirmation(
    make_browser, base_url: str
) -> None:
    browser = await make_browser()
    await browser.navigate("goto", url=base_url + "/")

    await browser.form("fill", spec=LocatorSpec(label="Your name"), value="Alice")
    assert (await browser.query("input_value", spec=_spec("#name")))["value"] == "Alice"
    await browser.form("clear", spec=_spec("#name"))
    assert (await browser.query("input_value", spec=_spec("#name")))["value"] == ""
    await browser.form("type", spec=_spec("#name"), value="Bob", delay=1)
    assert (await browser.query("input_value", spec=_spec("#name")))["value"] == "Bob"
    await browser.form("press_sequentially", spec=_spec("#name"), value="!")
    assert (await browser.query("input_value", spec=_spec("#name")))["value"] == "Bob!"

    selected = await browser.form(
        "select_option", spec=_spec("#color"), option_label="Blue"
    )
    assert selected["selected"] == ["blue"]
    selected = await browser.form("select_option", spec=_spec("#color"), option_index=0)
    assert selected["selected"] == ["red"]
    selected = await browser.form("select_option", spec=_spec("#color"), value="blue")
    assert selected["selected"] == ["blue"]

    await browser.click("check", spec=_spec("#agree"))
    assert (await browser.query("is_checked", spec=_spec("#agree")))["value"] is True
    await browser.click("uncheck", spec=_spec("#agree"))
    assert (await browser.query("is_checked", spec=_spec("#agree")))["value"] is False
    await browser.click("focus", spec=_spec("#name"))
    await browser.click("blur", spec=_spec("#name"))

    upload = browser.config.upload_dir / "upload.txt"  # type: ignore[operator]
    upload.write_text("upload me")
    uploaded = await browser.form(
        "upload_file", spec=_spec("#file"), paths=[str(upload)]
    )
    assert uploaded["files"] == ["upload.txt"]
    assert (await browser.query("text", spec=_spec("#out")))[
        "value"
    ] == "file:upload.txt"
    with pytest.raises(BrowserError, match="upload directory"):
        await browser.form(
            "upload_file",
            spec=_spec("#file"),
            paths=["/etc/hosts"],
        )

    await browser.click("click", spec=_spec("#name"))
    await browser.keyboard("press", key="Control+A")
    await browser.keyboard("insert_text", text="Carol")
    assert (await browser.query("input_value", spec=_spec("#name")))["value"] == "Carol"
    await browser.keyboard("key_down", key="Shift")
    await browser.keyboard("key_up", key="Shift")

    await browser.mouse("scroll", direction="down", amount=100)
    await browser.mouse("scroll_into_view", spec=_spec("#click-btn"))
    await browser.mouse("move", x=10, y=10)
    await browser.mouse("wheel", delta_x=0, delta_y=50)
    await browser.mouse("down")
    await browser.mouse("up")
    await browser.mouse(
        "drag_and_drop", spec=_spec("#drag-source"), target_spec=_spec("#drop-target")
    )
    assert (await browser.query("text", spec=_spec("#out")))["value"] == "dragged"

    await browser.click("double_click", spec=_spec("#click-btn"))
    await browser.click("right_click", spec=_spec("#click-btn"))
    await browser.click("hover", spec=_spec("#click-btn"))
    assert (await browser.query("is_visible", spec=_spec("#click-btn")))[
        "value"
    ] is True

    # Multiple matches must fail with guidance, and nth/first/last narrows them.
    with pytest.raises(BrowserError, match="matched"):
        await browser.click("click", spec=LocatorSpec(selector="button"))
    await browser.click("click", spec=LocatorSpec(selector="button", nth="first"))
    assert (await browser.query("text", spec=_spec("#out")))["value"] == "clicked"

    # Confirmation broker: password fill is gated.
    browser.config.require_confirmation = True
    with pytest.raises(ConfirmationRequired) as exc_info:
        await browser.form("fill", spec=_spec("#password"), value="secret")
    pending_id = exc_info.value.pending_id
    denied = await browser.confirm(pending_id, approve=False)
    assert denied["status"] == "denied"
    with pytest.raises(BrowserError):
        await browser.confirm(pending_id, approve=True)

    with pytest.raises(ConfirmationRequired) as exc_info:
        await browser.form("fill", spec=_spec("#password"), value="secret")
    pending_id = exc_info.value.pending_id
    approved = await browser.confirm(pending_id, approve=True)
    assert approved["status"] == "approved"
    await browser.form("fill", spec=_spec("#password"), value="secret")
    assert (await browser.query("input_value", spec=_spec("#password")))[
        "value"
    ] == "secret"
    # Approval was one-shot.
    with pytest.raises(ConfirmationRequired):
        await browser.form("fill", spec=_spec("#password"), value="again")

    # Consequential clicks are gated; approval is bound to the exact action.
    with pytest.raises(ConfirmationRequired) as exc_info:
        await browser.click("click", spec=_spec("#delete-btn"))
    pending_id = exc_info.value.pending_id
    await browser.navigate("reload")
    with pytest.raises(BrowserError):
        await browser.confirm(pending_id, approve=True)
    with pytest.raises(ConfirmationRequired) as exc_info:
        await browser.click("click", spec=_spec("#delete-btn"))
    await browser.confirm(exc_info.value.pending_id, approve=True)
    await browser.click("click", spec=_spec("#delete-btn"))
    assert (await browser.query("text", spec=_spec("#out")))["value"] == "deleted"


async def test_tool_wrapper_json_and_confirmation_errors(
    make_browser, base_url: str
) -> None:
    browser = await make_browser(require_confirmation=True)
    tools = PlaywrightTools(browser)
    await browser.navigate("goto", url=base_url + "/")

    with pytest.raises(ToolError) as exc_info:
        await tools.browser_evaluate(None, action="evaluate", expression="1 + 1")
    message = str(exc_info.value)
    assert "Confirmation required" in message
    pending_id = message.split("Pending request id: ")[1].split(".", 1)[0]
    confirm = await tools.browser_confirm(None, action="approve", pending_id=pending_id)
    assert confirm["status"] == "approved"
    evaluated = await tools.browser_evaluate(
        None, action="evaluate", expression="1 + 1"
    )
    assert evaluated["result"] == "2"
    browser.config.require_confirmation = False
    evaluated = await tools.browser_evaluate(
        None, action="evaluate", expression="({sum: 1 + 2, ok: true})"
    )
    assert json.loads(evaluated["result"]) == {"sum": 3, "ok": True}

    with pytest.raises(ToolError, match="valid JSON"):
        await tools.browser_wait(
            None, action="function", expression="() => true", arg_json="{bad"
        )
    with pytest.raises(ToolError, match="pending_id"):
        await tools.browser_confirm(None, action="approve", pending_id="")
    with pytest.raises(ToolError, match="unknown or has expired"):
        await tools.browser_confirm(None, action="approve", pending_id="missing")


async def test_tabs_popups_frames_and_locator_filters(
    make_browser, base_url: str
) -> None:
    browser = await make_browser()
    await browser.navigate("goto", url=base_url + "/")

    listing = await browser.tabs("list")
    assert len(listing["tabs"]) == 1

    new_tab = await browser.tabs("new", url=base_url + "/page2")
    assert new_tab["title"] == "Page 2"
    assert new_tab["index"] == 1
    assert len((await browser.tabs("list"))["tabs"]) == 2

    await browser.tabs("switch", index=0)
    assert (await browser.snapshot("summary"))["title"] == "Pikachu Test Home"
    await browser.tabs("switch", index=1)
    assert (await browser.snapshot("summary"))["title"] == "Page 2"

    # Popup target=_blank is captured as a new tab.
    await browser.tabs("switch", index=0)
    await browser.click("click", spec=_spec("#popup-link"))
    await asyncio.sleep(0.15)
    tabs = await browser.tabs("list")
    assert len(tabs["tabs"]) >= 3
    assert any(tab["url"].endswith("/page2") for tab in tabs["tabs"])
    popup_index = next(
        idx for idx, tab in enumerate(tabs["tabs"]) if tab["url"].endswith("/page2")
    )
    await browser.tabs("switch", index=popup_index)
    assert (await browser.snapshot("summary"))["title"] == "Page 2"

    await browser.tabs("switch", index=0)
    closed = await browser.tabs("close_all_except", index=0)
    assert closed["open_tabs"] == 1
    await browser.tabs("new", url=base_url + "/page2")
    await browser.tabs("switch", index=0)
    closed = await browser.tabs("close", index=1)
    assert closed["open_tabs"] == 1

    # Frames and locator filters.
    await browser.tabs("new", url=base_url + "/frames")
    frames = (await browser.query("frames"))["frames"]
    assert len(frames) >= 2
    assert any(frame["name"] == "innerframe" for frame in frames)
    frame_input = LocatorSpec(selector="#frame-input", frame="innerframe")
    await browser.form("fill", spec=frame_input, value="inside frame")
    assert (await browser.query("input_value", spec=frame_input))[
        "value"
    ] == "inside frame"
    await browser.click(
        "click",
        spec=LocatorSpec(role="button", name="Frame Button", frame="innerframe"),
    )
    assert (
        await browser.query(
            "text", spec=LocatorSpec(selector="#frame-out", frame="innerframe")
        )
    )["value"] == "frame clicked"
    with pytest.raises(BrowserError):
        await browser.query("text", spec=LocatorSpec(selector="#nope"))

    # close_all leaves a working fresh tab on next action.
    await browser.tabs("close_all")
    assert (await browser.tabs("list"))["tabs"] == []
    await browser.navigate("goto", url=base_url + "/")
    assert (await browser.snapshot("summary"))["title"] == "Pikachu Test Home"


async def test_wait_expect_and_dialogs(make_browser, base_url: str) -> None:
    browser = await make_browser()
    await browser.navigate("goto", url=base_url + "/")

    await browser.click("click", spec=_spec("#late-btn-trigger"))
    await browser.wait(
        "selector", spec=_spec("#late-btn"), state="visible", timeout_ms=2000
    )
    assert (await browser.query("text", spec=_spec("#late-btn")))[
        "value"
    ] == "Late Button"
    await browser.wait("timeout", timeout_ms=10)
    await browser.wait("load_state", state="domcontentloaded")
    await browser.wait("url", url=base_url + "/", timeout_ms=1000)
    await browser.wait(
        "function",
        expression="() => document.querySelector('#late-btn') !== null",
        timeout_ms=1000,
    )
    await browser.wait(
        "expect", spec=_spec("#late-btn"), expectation="visible", expected_value=None
    )
    await browser.wait(
        "expect",
        spec=_spec("#late-btn"),
        expectation="text",
        expected_value="Late Button",
    )
    await browser.wait(
        "expect",
        spec=_spec("#late-btn"),
        expectation="contain_text",
        expected_value="Late",
    )
    await browser.wait(
        "expect",
        spec=_spec("#click-btn"),
        expectation="attribute",
        expected_value="click-btn",
        attribute_name="id",
    )
    await browser.wait(
        "expect",
        spec=_spec("#late-btn"),
        expectation="count",
        expected_value=1,
    )

    # Dialogs return early with pending details rather than hanging.
    clicked = await browser.click("click", spec=_spec("#alert-btn"))
    assert clicked["completed"] is False
    assert clicked["pending_dialogs"][0]["type"] == "alert"
    with pytest.raises(BrowserError, match="dialog is pending"):
        await browser.click("click", spec=_spec("#click-btn"))
    dialogs = await browser.dialog("list")
    assert dialogs["dialogs"][0]["message"] == "hello alert"
    browser.config.require_confirmation = True
    with pytest.raises(ConfirmationRequired) as exc_info:
        await browser.dialog("accept")
    browser.policy.confirm(exc_info.value.pending_id, approve=True)
    accepted = await browser.dialog("accept")
    assert accepted["action"] == "accept"
    assert (await browser.dialog("list"))["dialogs"] == []
    browser.config.require_confirmation = False
    assert (await browser.query("is_visible", spec=_spec("#click-btn")))[
        "value"
    ] is True

    clicked = await browser.click("click", spec=_spec("#confirm-btn"))
    assert clicked["completed"] is False
    await browser.dialog("dismiss")
    assert (await browser.query("text", spec=_spec("#out")))["value"] == "dismissed"

    clicked = await browser.click("click", spec=_spec("#prompt-btn"))
    assert clicked["completed"] is False
    browser.config.require_confirmation = True
    with pytest.raises(ConfirmationRequired) as exc_info:
        await browser.dialog("accept", prompt_text="Alice")
    browser.policy.confirm(exc_info.value.pending_id, approve=True)
    accepted = await browser.dialog("accept", prompt_text="Alice")
    assert accepted["type"] == "prompt"
    browser.config.require_confirmation = False
    assert (await browser.query("text", spec=_spec("#out")))["value"] == "Alice"


async def test_network_controls(make_browser, base_url: str) -> None:
    browser = await make_browser()
    await browser.navigate("goto", url=base_url + "/")
    await browser.click("click", spec=_spec("#fetch-btn"))
    await asyncio.sleep(0.1)

    listed = await browser.network("requests_list", url_pattern="/api/data")
    assert listed["requests"]
    assert listed["requests"][-1]["status"] == 200
    entry_id = listed["requests"][-1]["id"]
    body = await browser.network("response_body", index=entry_id)
    assert json.loads(body["body"])["message"] == "hello"

    # Route fulfill intercepts a fetch triggered by click.
    await browser.network(
        "route_fulfill",
        url_pattern="**/api/data",
        status=200,
        body='{"intercepted": true}',
        content_type="application/json",
    )
    await browser.click("click", spec=_spec("#fetch-btn"))
    await browser.wait("timeout", timeout_ms=50)
    assert (await browser.query("text", spec=_spec("#out")))[
        "value"
    ] == '{"intercepted": true}'
    removed = await browser.network("unroute", url_pattern="**/api/data")
    assert removed["removed"] == 1

    await browser.network("route_abort", url_pattern="**/api/data")
    await browser.click("click", spec=_spec("#fetch-btn"))
    await browser.wait("timeout", timeout_ms=100)
    removed = await browser.network("unroute", url_pattern="**/api/data")
    assert removed["removed"] == 1

    await browser.network("set_headers", headers={"X-Custom": "abc"})
    await browser.network(
        "set_auth", credentials={"username": "user", "password": "pass"}
    )
    page = await browser.navigate("goto", url=base_url + "/api/headers")
    assert page["status"] == 200
    body_text = (await browser.query("text", spec=_spec("body")))["value"]
    payload = json.loads(body_text)
    assert payload["x-custom"] == "abc"
    auth = await browser.navigate("goto", url=base_url + "/auth")
    assert auth["status"] == 200

    await browser.network("set_headers", headers={})
    await browser.network("set_auth", credentials={})
    await browser.network("set_offline", offline=True)
    with pytest.raises(BrowserError):
        await browser.navigate("goto", url=base_url + "/")
    await browser.network("set_offline", offline=False)
    await browser.navigate("goto", url=base_url + "/")

    # request/response waits with a delayed fetch.
    await browser.evaluate(
        "evaluate",
        expression="() => { setTimeout(() => fetch('/api/slow'), 100); return true; }",
    )
    request = await browser.wait("request", url="**/api/slow", timeout_ms=2000)
    assert request["url"].endswith("/api/slow")
    await browser.evaluate(
        "evaluate",
        expression="() => { setTimeout(() => fetch('/api/slow?again=1'), 100); return true; }",
    )
    response = await browser.wait(
        "response", url="**/api/slow?again=1", timeout_ms=2000
    )
    assert response["status"] == 200
    assert json.loads(response["body"])["slow"] is True

    with pytest.raises(BrowserError, match="does not exist"):
        await browser.network("route_from_har", har_path="missing.har")


async def test_storage_and_state(make_browser, base_url: str) -> None:
    browser = await make_browser()
    await browser.navigate("goto", url=base_url + "/")

    await browser.storage(
        "cookies_set",
        cookies=[{"name": "sessionid", "value": "abc", "url": base_url}],
    )
    cookies = await browser.storage("cookies_get", urls=[base_url])
    assert cookies["cookies"][0]["name"] == "sessionid"
    assert cookies["cookies"][0]["value"] == "abc"

    await browser.storage("local_set", key="theme", value="dark")
    assert (await browser.storage("local_get", key="theme"))["value"] == "dark"
    assert (await browser.storage("local_get"))["entries"]["theme"] == "dark"
    await browser.storage("session_set", key="temp", value="yes")
    assert (await browser.storage("session_get", key="temp"))["value"] == "yes"

    saved = await browser.storage("state_save", path="state.json")
    assert Path(saved["path"]).exists()
    await browser.storage("local_clear")
    assert (await browser.storage("local_get"))["entries"] == {}
    await browser.storage("cookies_clear")
    assert (await browser.storage("cookies_get"))["cookies"] == []

    loaded = await browser.storage("state_load", path="state.json")
    assert loaded["path"].endswith("state.json")
    await browser.navigate("goto", url=base_url + "/")
    assert (await browser.storage("local_get", key="theme"))["value"] == "dark"
    assert (await browser.storage("cookies_get"))["cookies"][0]["name"] == "sessionid"

    await browser.storage("session_clear")
    assert (await browser.storage("session_get"))["entries"] == {}
    await browser.storage("clear_all")
    assert (await browser.storage("local_get"))["entries"] == {}
    assert (await browser.storage("cookies_get"))["cookies"] == []


async def test_emulation_artifacts_trace_and_session(
    make_browser, base_url: str
) -> None:
    browser = await make_browser()
    await browser.navigate("goto", url=base_url + "/")

    viewport = await browser.emulate("viewport", width=800, height=600)
    assert viewport["width"] == 800
    width = await browser.evaluate("evaluate", expression="() => window.innerWidth")
    assert width["result"] == "800"

    media = await browser.emulate("media", color_scheme="dark", reduced_motion="reduce")
    assert media["color_scheme"] == "dark"
    scheme = await browser.evaluate(
        "evaluate",
        expression="() => matchMedia('(prefers-color-scheme: dark)').matches",
    )
    assert scheme["result"] == "true"

    await browser.emulate("permissions_grant", permissions=["geolocation"])
    await browser.emulate("geolocation", latitude=37.7, longitude=-122.4, accuracy=10)
    location = await browser.evaluate(
        "evaluate",
        expression=(
            "() => new Promise(resolve => navigator.geolocation.getCurrentPosition("
            "p => resolve({lat: p.coords.latitude, lon: p.coords.longitude}), "
            "e => resolve({error: e.message})))"
        ),
    )
    assert "37.7" in location["result"]
    await browser.emulate("permissions_revoke")

    await browser.emulate("clock_install", fixed_time="2024-01-01T00:00:00Z")
    now = await browser.evaluate("evaluate", expression="() => Date.now()")
    assert 1704067200000 <= int(now["result"]) < 1704067300000
    await browser.emulate("clock_fast_forward", tick_ms=1000)

    device = await browser.emulate("device", device_name="iPhone 13")
    assert device["device"] == "iPhone 13"
    locale = await browser.emulate("locale", locale="fr-FR")
    assert locale["locale"] == "fr-FR"

    # Fresh context for artifact tests.
    await browser.navigate("goto", url=base_url + "/")
    shot = await browser.artifact("screenshot", path="page.png", full_page=True)
    assert Path(shot["path"]).name == "page.png"
    assert Path(shot["path"]).stat().st_size > 0
    element_shot = await browser.artifact(
        "screenshot", spec=_spec("#heading"), path="heading.png"
    )
    assert Path(element_shot["path"]).exists()
    pdf = await browser.artifact("pdf", path="page.pdf", landscape=True)
    assert Path(pdf["path"]).exists()

    trace_start = await browser.session("trace_start")
    assert trace_start["started"] is True
    await browser.navigate("reload")
    trace_stop = await browser.session("trace_stop", path="trace.zip")
    assert Path(trace_stop["path"]).exists()
    assert Path(trace_stop["path"]).stat().st_size > 0

    status = await browser.session("status")
    assert status["running"] is True
    assert status["tabs"] >= 1
    contexts = await browser.session("list_contexts")
    assert contexts["contexts"]
    new_context = await browser.session(
        "new_context", options={"viewport": {"width": 640, "height": 480}}
    )
    assert new_context["action"] == "new_context"
    contexts = await browser.session("list_contexts")
    assert len(contexts["contexts"]) >= 2
    closed = await browser.session("close_context", index=0)
    assert closed["closed"] is True
    new_page = await browser.session("new_page", url=base_url + "/page2")
    assert new_page["title"] == "Page 2"

    with pytest.raises(BrowserError, match="CDP access is disabled"):
        await browser.session("cdp_send", method="Runtime.evaluate")

    restarted = await browser.session("restart")
    assert restarted["running"] is True
    stopped = await browser.session("close")
    assert stopped["running"] is False
    await browser.session("start")
    assert (await browser.snapshot("summary"))["url"] == "about:blank"


async def test_downloads_upload_policy_and_temp_cleanup(
    make_browser, base_url: str
) -> None:
    browser = await make_browser()
    await browser.navigate("goto", url=base_url + "/")

    with pytest.raises(BrowserError, match="artifacts directory"):
        await browser.artifact("screenshot", path="../escape.png")
    with pytest.raises(BrowserError, match="upload directory"):
        await browser.form("upload_file", spec=_spec("#file"), paths=["/etc/hosts"])

    clicked = await browser.click("click", spec=_spec("#download-link"))
    assert clicked["downloads"][0]["suggested_filename"] == "sample.txt"
    waited = await browser.artifact("download_wait", timeout_ms=1000)
    assert waited["download"]["suggested_filename"] == "sample.txt"
    saved = await browser.artifact("download_save", path="saved.txt")
    assert Path(saved["path"]).read_text() == "hello download"
    assert saved["failure"] is None
    listed = await browser.artifact("downloads_list")
    assert listed["downloads"][0]["saved_path"] == saved["path"]

    # A manager that owns a default temporary artifacts directory removes it.
    owned = BrowserManager(
        config=BrowserConfig(
            headless=True,
            allow_private_networks=True,
            require_confirmation=False,
            timeout_ms=4_000,
        )
    )
    artifacts = owned.policy.artifacts_dir()
    assert artifacts.exists()
    try:
        await owned.navigate("goto", url=base_url + "/")
        shot = await owned.artifact("screenshot")
        assert Path(shot["path"]).exists()
    finally:
        await owned.close()
    assert not artifacts.exists()


async def test_policy_expiry_and_locator_validation(tmp_path: Path) -> None:
    policy = SafetyPolicy(BrowserConfig(require_confirmation=True))
    with pytest.raises(ConfirmationRequired) as exc_info:
        policy.guard("evaluate", "evaluate", "abc", "running JavaScript")
    pending_id = exc_info.value.pending_id
    pending = policy._pending[pending_id]
    pending.expires_at = 0
    with pytest.raises(BrowserError, match="unknown or has expired"):
        policy.confirm(pending_id, approve=True)

    with pytest.raises(ConfirmationRequired) as exc_info:
        policy.guard("evaluate", "evaluate", "abc", "running JavaScript")
    policy.confirm(exc_info.value.pending_id, approve=True)
    policy.guard("evaluate", "evaluate", "abc", "running JavaScript")
    with pytest.raises(ConfirmationRequired):
        policy.guard("evaluate", "evaluate", "abc", "running JavaScript")

    policy.invalidate()
    with pytest.raises(ConfirmationRequired):
        policy.guard("evaluate", "evaluate", "abc", "running JavaScript")


async def test_search_the_web_returns_ddg_results(monkeypatch) -> None:
    calls: list[tuple[str, int, str]] = []

    class FakeDDGS:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def text(self, query: str, max_results: int = 5, backend: str = "auto"):
            calls.append((query, max_results, backend))
            if backend == "duckduckgo":
                raise RuntimeError("rate limited")
            return [
                {
                    "title": "Paris - Wikipedia",
                    "href": "https://en.wikipedia.org/wiki/Paris",
                    "body": "Paris is the capital of France.",
                }
            ]

    monkeypatch.setattr(tools_module, "DDGS", FakeDDGS)
    wrapper = PlaywrightTools(None)  # type: ignore[arg-type]
    result = await wrapper.search_the_web(
        None, query="  capital of France  ", max_results=99
    )
    assert calls == [
        ("capital of France", 8, "duckduckgo"),
        ("capital of France", 8, "bing"),
    ]
    assert result == {
        "query": "capital of France",
        "results": [
            {
                "title": "Paris - Wikipedia",
                "url": "https://en.wikipedia.org/wiki/Paris",
                "snippet": "Paris is the capital of France.",
            }
        ],
    }
    with pytest.raises(ToolError, match="cannot be empty"):
        await wrapper.search_the_web(None, query="   ")

    class FailingDDGS(FakeDDGS):
        def text(self, query: str, max_results: int = 5, backend: str = "auto"):
            raise RuntimeError("search offline")

    monkeypatch.setattr(tools_module, "DDGS", FailingDDGS)
    with pytest.raises(ToolError, match="Web search failed"):
        await wrapper.search_the_web(None, query="paris")
