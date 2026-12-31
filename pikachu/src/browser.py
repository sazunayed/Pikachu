from __future__ import annotations

import asyncio
import contextlib
import json
import re
import shutil
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlencode

from playwright.async_api import (
    Browser,
    BrowserContext,
    Dialog,
    Download,
    Locator,
    Page,
    async_playwright,
)
from playwright.async_api import (
    TimeoutError as PlaywrightTimeoutError,
)
from playwright.async_api import expect as pw_expect

from browser_locators import (
    ElementRegistry,
    LocatorSpec,
    build_locator,
)
from browser_policy import (
    BrowserConfig,
    BrowserError,
    ConfirmationRequired,
    SafetyPolicy,
    fingerprint,
    is_consequential_target,
    is_password_target,
)

__all__ = [
    "BrowserConfig",
    "BrowserError",
    "BrowserManager",
    "ConfirmationRequired",
    "duckduckgo_search_url",
    "is_consequential_target",
]

_MAX_CONSOLE_MESSAGES = 200
_MAX_DIALOGS = 50


def duckduckgo_search_url(query: str) -> str:
    query = query.strip()
    if not query:
        raise ValueError("The search query cannot be empty.")
    return f"https://duckduckgo.com/?{urlencode({'q': query})}"


def _focus_window_with_title(title: str, *, timeout_seconds: float = 2.0) -> bool:
    if sys.platform != "win32":
        return False

    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    enum_windows_proc = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HWND,
        wintypes.LPARAM,
    )

    user32.EnumWindows.argtypes = [enum_windows_proc, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.c_void_p]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.AttachThreadInput.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD

    def find_window() -> int | None:
        matches: list[int] = []

        @enum_windows_proc
        def collect_window(hwnd: int, _: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length == 0:
                return True
            buffer = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buffer, length + 1)
            if title in buffer.value:
                matches.append(hwnd)
                return False
            return True

        user32.EnumWindows(collect_window, 0)
        return matches[0] if matches else None

    deadline = time.monotonic() + timeout_seconds
    hwnd = find_window()
    while hwnd is None and time.monotonic() < deadline:
        time.sleep(0.05)
        hwnd = find_window()
    if hwnd is None:
        return False

    foreground = user32.GetForegroundWindow()
    current_thread = kernel32.GetCurrentThreadId()
    foreground_thread = user32.GetWindowThreadProcessId(foreground, None)
    attached = bool(
        foreground_thread
        and foreground_thread != current_thread
        and user32.AttachThreadInput(current_thread, foreground_thread, True)
    )
    try:
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.SetWindowPos(
            hwnd,
            0,
            0,
            0,
            0,
            0,
            0,
            0x0001 | 0x0002 | 0x0040,  # NOSIZE | NOMOVE | SHOWWINDOW
        )
        return bool(user32.SetForegroundWindow(hwnd))
    finally:
        if attached:
            user32.AttachThreadInput(current_thread, foreground_thread, False)


async def _bring_page_window_to_front(page: Page) -> None:
    marker = f"Pikachu Browser {uuid.uuid4().hex}"
    original_title = ""
    title_changed = False
    try:
        original_title = await page.title()
        await page.evaluate("title => { document.title = title; }", marker)
        title_changed = True
        await page.bring_to_front()
        await asyncio.to_thread(_focus_window_with_title, marker)
    except Exception:
        # Foreground activation is best-effort and must not prevent browser use.
        return
    finally:
        if title_changed:
            with contextlib.suppress(Exception):
                await page.evaluate(
                    "title => { document.title = title; }",
                    original_title,
                )


class BrowserManager:
    """Own one isolated Playwright browser session for a LiveKit room."""

    def __init__(
        self,
        *,
        headless: bool | None = None,
        timeout_ms: int | None = None,
        config: BrowserConfig | None = None,
        policy: SafetyPolicy | None = None,
    ) -> None:
        self.config = config or BrowserConfig.from_env()
        if headless is not None:
            self.config.headless = headless
        if timeout_ms is not None:
            self.config.timeout_ms = timeout_ms
        self.policy = policy or SafetyPolicy(self.config)
        self._own_artifacts = self.config.artifacts_dir is None
        self._artifacts_dir = self.policy.artifacts_dir()

        self._playwright = None
        self._browser: Browser | None = None
        self._contexts: list[BrowserContext] = []
        self._context: BrowserContext | None = None
        self._pages: list[Page] = []
        self._page: Page | None = None
        self._attached_pages: set[int] = set()
        self._lock = asyncio.Lock()

        self._registry = ElementRegistry()
        self._console: dict[int, list[dict[str, Any]]] = {}
        self._page_errors: dict[int, list[str]] = {}
        self._request_entries: dict[int, dict[str, Any]] = {}
        self._request_by_request_id: dict[int, int] = {}
        self._request_counter = 0
        self._dialogs: list[dict[str, Any]] = []
        self._dialog_event = asyncio.Event()
        self._dialog_counter = 0
        self._downloads: list[dict[str, Any]] = []
        self._download_event = asyncio.Event()
        self._routes: list[dict[str, Any]] = []
        self._cdp_sessions: dict[int, Any] = {}
        self._tracing = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def start(self) -> None:
        async with self._lock:
            await self._ensure_started_locked()

    async def close(self) -> None:
        async with self._lock:
            await self._shutdown_locked()
        if self._own_artifacts:
            with contextlib.suppress(OSError):
                shutil.rmtree(self._artifacts_dir, ignore_errors=True)

    async def _ensure_started_locked(self) -> Page:
        if self._page is not None and not self._page.is_closed():
            return self._page
        if self._browser is not None and self._browser.is_connected():
            if self._context is None:
                self._context = next(
                    (ctx for ctx in self._contexts if ctx.pages),
                    self._contexts[-1] if self._contexts else None,
                )
                if self._context is None:
                    await self._create_context_locked()
            if self._page is None or self._page.is_closed():
                pages = self._context_pages_locked()
                if pages:
                    self._page = pages[-1]
                else:
                    assert self._context is not None
                    try:
                        page = await self._context.new_page()
                        self._handle_new_page(self._context, page)
                    except Exception as exc:
                        raise BrowserError(
                            f"I could not open a browser tab: {exc}"
                        ) from exc
            assert self._page is not None
            return self._page
        await self._start_browser_locked()
        assert self._page is not None
        return self._page

    async def _start_browser_locked(self) -> None:
        if self._playwright is None:
            self._playwright = await async_playwright().start()
        browser_type = getattr(self._playwright, self.config.browser_type, None)
        if browser_type is None:
            raise BrowserError(
                f"Unknown browser type {self.config.browser_type!r}. "
                "Use chromium, firefox, or webkit."
            )
        try:
            launch_kwargs: dict[str, Any] = {"headless": self.config.headless}
            if self.config.browser_type == "chromium":
                launch_kwargs["args"] = [
                    "--disable-blink-features=AutomationControlled"
                ]
            self._browser = await browser_type.launch(**launch_kwargs)
        except Exception as exc:
            raise BrowserError(
                f"I could not launch {self.config.browser_type}: {exc}"
            ) from exc
        await self._create_context_locked()

    async def _create_context_locked(
        self, options: dict[str, Any] | None = None
    ) -> Page:
        if self._browser is None:
            await self._start_browser_locked()
        assert self._browser is not None
        opts = dict(options or {})
        opts.setdefault("accept_downloads", True)
        try:
            context = await self._browser.new_context(**opts)
        except Exception as exc:
            raise BrowserError(f"I could not create a browser context: {exc}") from exc
        context.set_default_timeout(self.config.timeout_ms)
        await context.add_init_script(
            "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        )
        self._contexts.append(context)
        self._context = context
        context.on("page", lambda page, ctx=context: self._handle_new_page(ctx, page))
        page = await context.new_page()
        self._handle_new_page(context, page)
        if not self.config.headless:
            await _bring_page_window_to_front(page)
        return page

    async def _shutdown_locked(self) -> None:
        for context in list(self._contexts):
            with contextlib.suppress(Exception):
                await context.close()
        self._contexts.clear()
        self._context = None
        if self._browser is not None:
            with contextlib.suppress(Exception):
                await self._browser.close()
        self._browser = None
        if self._playwright is not None:
            with contextlib.suppress(Exception):
                await self._playwright.stop()
        self._playwright = None
        self._pages.clear()
        self._page = None
        self._attached_pages.clear()
        self._registry.clear()
        self._console.clear()
        self._page_errors.clear()
        self._request_entries.clear()
        self._request_by_request_id.clear()
        self._dialogs.clear()
        self._dialog_event.clear()
        self._downloads.clear()
        self._download_event.clear()
        self._routes.clear()
        self._cdp_sessions.clear()
        self._tracing = False

    def _context_pages_locked(self) -> list[Page]:
        if self._context is None:
            return []
        return [
            page
            for page in self._pages
            if page.context is self._context and not page.is_closed()
        ]

    async def _active_page_locked(self) -> Page:
        page = await self._ensure_started_locked()
        if page.is_closed():
            page = await self._ensure_started_locked()
        self._page = page
        return page

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------
    def _handle_new_page(self, context: BrowserContext, page: Page) -> None:
        page_id = id(page)
        if page_id not in self._attached_pages:
            self._attached_pages.add(page_id)
            self._console[page_id] = []
            self._page_errors[page_id] = []
            with contextlib.suppress(Exception):
                page.set_default_timeout(self.config.timeout_ms)
            page.on("console", lambda msg, p=page: self._on_console(p, msg))
            page.on("pageerror", lambda error, p=page: self._on_page_error(p, error))
            page.on("request", lambda req, p=page: self._on_request(p, req))
            page.on("response", lambda res, p=page: self._on_response(p, res))
            page.on(
                "requestfailed",
                lambda req, p=page: self._on_request_failed(p, req),
            )
            page.on("dialog", lambda dialog, p=page: self._on_dialog(p, dialog))
            page.on("download", lambda dl, p=page: self._on_download(p, dl))
            page.on(
                "framenavigated",
                lambda frame, p=page: self._on_frame_navigated(p, frame),
            )
            page.on("close", lambda p=page: self._on_page_close(p))
        if page not in self._pages:
            self._pages.append(page)
        if context is self._context:
            self._page = page

    def _on_page_close(self, page: Page) -> None:
        self._registry.invalidate_page(page)
        if page in self._pages:
            self._pages.remove(page)
        if self._page is page:
            pages = self._context_pages_locked()
            self._page = pages[-1] if pages else None
        page_id = id(page)
        self._attached_pages.discard(page_id)
        self._console.pop(page_id, None)
        self._page_errors.pop(page_id, None)
        self._cdp_sessions.pop(page_id, None)
        self._dialogs = [item for item in self._dialogs if item["page"] is not page]
        if not self._dialogs:
            self._dialog_event.clear()

    def _on_frame_navigated(self, page: Page, frame: Any) -> None:
        if frame is page.main_frame:
            self._registry.invalidate_page(page)
            self._dialogs = [item for item in self._dialogs if item["page"] is not page]
            if not self._dialogs:
                self._dialog_event.clear()
            self.policy.invalidate()

    def _on_console(self, page: Page, msg: Any) -> None:
        entries = self._console.setdefault(id(page), [])
        entries.append(
            {
                "type": getattr(msg, "type", ""),
                "text": str(getattr(msg, "text", ""))[:1000],
            }
        )
        if len(entries) > _MAX_CONSOLE_MESSAGES:
            del entries[: len(entries) - _MAX_CONSOLE_MESSAGES]

    def _on_page_error(self, page: Page, error: Any) -> None:
        entries = self._page_errors.setdefault(id(page), [])
        entries.append(str(error)[:1000])
        if len(entries) > 100:
            del entries[: len(entries) - 100]

    def _on_request(self, page: Page, request: Any) -> None:
        self._request_counter += 1
        entry_id = self._request_counter
        entry = {
            "id": entry_id,
            "page": page,
            "request": request,
            "response": None,
            "method": request.method,
            "url": request.url,
            "resource_type": request.resource_type,
            "status": None,
            "failure": None,
            "created_at": time.time(),
        }
        self._request_entries[entry_id] = entry
        self._request_by_request_id[id(request)] = entry_id
        while len(self._request_entries) > self.config.max_request_log:
            oldest = next(iter(self._request_entries))
            self._request_entries.pop(oldest, None)
            self._request_by_request_id = {
                key: value
                for key, value in self._request_by_request_id.items()
                if value != oldest
            }

    def _on_response(self, page: Page, response: Any) -> None:
        entry_id = self._request_by_request_id.get(id(response.request))
        if entry_id is None:
            return
        entry = self._request_entries.get(entry_id)
        if entry is not None:
            entry["response"] = response
            entry["status"] = response.status

    def _on_request_failed(self, page: Page, request: Any) -> None:
        entry_id = self._request_by_request_id.get(id(request))
        if entry_id is None:
            return
        entry = self._request_entries.get(entry_id)
        if entry is not None:
            with contextlib.suppress(Exception):
                entry["failure"] = request.failure

    def _on_dialog(self, page: Page, dialog: Dialog) -> None:
        self._dialog_counter += 1
        self._dialogs.append(
            {
                "id": f"d{self._dialog_counter}",
                "page": page,
                "dialog": dialog,
                "type": dialog.type,
                "message": dialog.message,
                "default_value": dialog.default_value,
                "created_at": time.time(),
            }
        )
        if len(self._dialogs) > _MAX_DIALOGS:
            del self._dialogs[: len(self._dialogs) - _MAX_DIALOGS]
        self._dialog_event.set()

    def _on_download(self, page: Page, download: Download) -> None:
        self._downloads.append(
            {
                "id": f"dl{len(self._downloads) + 1}",
                "page": page,
                "download": download,
                "suggested_filename": download.suggested_filename,
                "url": download.url,
                "saved_path": None,
                "failure": None,
                "created_at": time.time(),
            }
        )
        self._download_event.set()

    # ------------------------------------------------------------------
    # Shared helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _jsonable(value: Any) -> Any:
        if value is None or isinstance(value, (bool, int, float, str)):
            return value
        if isinstance(value, (list, tuple)):
            return [BrowserManager._jsonable(item) for item in value]
        if isinstance(value, dict):
            return {
                str(key): BrowserManager._jsonable(val) for key, val in value.items()
            }
        return str(value)

    def _cap_text(
        self, value: Any, *, max_chars: int | None = None
    ) -> tuple[Any, bool]:
        limit = max_chars or self.config.max_text_chars
        if not isinstance(value, str):
            try:
                value = json.dumps(
                    self._jsonable(value), ensure_ascii=False, default=str
                )
            except Exception:
                value = str(value)
        if len(value) > limit:
            return value[:limit], True
        return value, False

    @staticmethod
    async def _page_summary(page: Page) -> dict[str, Any]:
        summary: dict[str, Any] = {"url": page.url}
        with contextlib.suppress(Exception):
            summary["title"] = await page.title()
        return summary

    def _fmt_locator(self, spec: LocatorSpec) -> str:
        if spec.ref:
            return f"ref {spec.ref!r}"
        parts = []
        for name in (
            "role",
            "name",
            "text",
            "label",
            "placeholder",
            "test_id",
            "alt_text",
            "title",
            "selector",
        ):
            value = getattr(spec, name)
            if value is not None:
                parts.append(f"{name}={value!r}")
        if spec.frame:
            parts.append(f"frame={spec.frame!r}")
        if spec.nth:
            parts.append(f"nth={spec.nth!r}")
        return ", ".join(parts) or "the requested element"

    async def _resolve_locator_locked(self, spec: LocatorSpec) -> tuple[Page, Locator]:
        self._raise_pending_dialog()
        page = await self._active_page_locked()
        ref_page, locator = build_locator(page, spec, self._registry)
        if ref_page.is_closed():
            raise BrowserError(
                "The referenced tab is closed. Switch to an open tab and take a "
                "new snapshot."
            )
        return ref_page, locator

    async def _require_single(self, locator: Locator, description: str) -> Locator:
        try:
            count = await locator.count()
        except Exception as exc:
            raise BrowserError(f"I could not check {description}: {exc}") from exc
        if count == 0:
            raise BrowserError(
                f"No element matched {description}. Take a new snapshot and use a "
                "returned ref or check the locator."
            )
        if count > 1:
            raise BrowserError(
                f"{description} matched {count} elements. Narrow it with nth, or "
                "use a ref from the snapshot."
            )
        return locator

    async def _target_info(self, locator: Locator) -> dict[str, Any]:
        try:
            info = await locator.evaluate(
                """el => ({
                    tag: el.tagName.toLowerCase(),
                    type: (el.getAttribute('type') || '').toLowerCase(),
                    role: el.getAttribute('role') || '',
                    text: (el.innerText || el.value || el.textContent || '')
                        .trim().replace(/\\s+/g, ' ').slice(0, 200),
                    name: el.getAttribute('name') || '',
                    id: el.getAttribute('id') || '',
                    aria_label: el.getAttribute('aria-label') || '',
                    title: el.getAttribute('title') || '',
                    value: (el.value || '').toString().slice(0, 200),
                    placeholder: el.getAttribute('placeholder') || '',
                    autocomplete: el.getAttribute('autocomplete') || '',
                })"""
            )
        except Exception as exc:
            raise BrowserError(
                f"I could not inspect the target element: {exc}"
            ) from exc
        return dict(info)

    @staticmethod
    def _target_fingerprint(info: dict[str, Any]) -> str:
        return fingerprint(
            tag=info.get("tag"),
            type=info.get("type"),
            name=info.get("name"),
            id=info.get("id"),
            text=info.get("text"),
            aria_label=info.get("aria_label"),
            title=info.get("title"),
            value=info.get("value"),
            placeholder=info.get("placeholder"),
        )

    async def _validate_url(self, url: str | None) -> str:
        if url is None:
            raise BrowserError("A URL is required.")
        return await self.policy.validate_url(url)

    def _raise_pending_dialog(self) -> None:
        if not self._dialogs:
            return
        details = "; ".join(
            f"{item['id']} ({item['type']}): {item['message'][:120]}"
            for item in self._dialogs
        )
        raise BrowserError(
            "A page dialog is pending and blocks the page. Call browser_dialog "
            "with action list, then accept or dismiss it first. Pending: "
            f"{details}"
        )

    async def _run_with_dialog_race(self, action_coro: Any) -> tuple[bool, Any]:
        """Run an action, returning early if it opens a blocking page dialog."""
        self._raise_pending_dialog()
        self._dialog_event.clear()
        task = asyncio.create_task(action_coro)
        dialog_task = asyncio.create_task(self._dialog_event.wait())
        try:
            done, _ = await asyncio.wait(
                {task, dialog_task}, return_when=asyncio.FIRST_COMPLETED
            )
            if task in done:
                return True, task.result()
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
            return False, None
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
            raise
        finally:
            if not dialog_task.done():
                dialog_task.cancel()
                with contextlib.suppress(BaseException):
                    await dialog_task

    @staticmethod
    def _parse_arg(arg: Any) -> Any:
        return arg

    # ------------------------------------------------------------------
    # Confirmation
    # ------------------------------------------------------------------
    async def confirm(self, pending_id: str, *, approve: bool = True) -> dict[str, str]:
        message = self.policy.confirm(pending_id, approve)
        return {"status": "approved" if approve else "denied", "message": message}

    # ------------------------------------------------------------------
    # Navigation and tabs
    # ------------------------------------------------------------------
    async def navigate(
        self,
        action: str = "goto",
        *,
        url: str | None = None,
        wait_until: str | None = None,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        if action == "goto":
            target = await self._validate_url(url)
        elif action in {"back", "forward", "reload", "wait_for_load_state"}:
            target = None
        else:
            raise BrowserError(
                "Unknown navigation action. Use goto, back, forward, reload, or "
                "wait_for_load_state."
            )
        wait_state = wait_until or "domcontentloaded"
        timeout = timeout_ms or self.config.timeout_ms
        async with self._lock:
            self._raise_pending_dialog()
            page = await self._active_page_locked()
            try:
                if action == "goto":
                    response = await page.goto(
                        target, wait_until=wait_state, timeout=timeout
                    )
                    result = await self._page_summary(page)
                    if response is not None:
                        result["status"] = response.status
                    return result
                if action == "back":
                    response = await page.go_back(
                        wait_until=wait_state, timeout=timeout
                    )
                elif action == "forward":
                    response = await page.go_forward(
                        wait_until=wait_state, timeout=timeout
                    )
                elif action == "reload":
                    response = await page.reload(wait_until=wait_state, timeout=timeout)
                else:
                    await page.wait_for_load_state(state=wait_state, timeout=timeout)
                    return await self._page_summary(page)
                result = await self._page_summary(page)
                if response is not None:
                    result["status"] = response.status
                return result
            except PlaywrightTimeoutError as exc:
                raise BrowserError("The page took too long to load.") from exc
            except BrowserError:
                raise
            except Exception as exc:
                raise BrowserError(f"I could not navigate: {exc}") from exc

    async def tabs(
        self,
        action: str = "list",
        *,
        index: int | None = None,
        url: str | None = None,
        wait_until: str | None = None,
    ) -> dict[str, Any]:
        target = await self._validate_url(url) if action == "new" and url else None
        async with self._lock:
            if action == "list":
                pages = self._context_pages_locked()
                items = []
                for idx, page in enumerate(pages):
                    summary = {
                        "index": idx,
                        "active": page is self._page,
                        "url": page.url,
                    }
                    if not any(item["page"] is page for item in self._dialogs):
                        with contextlib.suppress(Exception):
                            summary["title"] = await page.title()
                    items.append(summary)
                return {"tabs": items, "active_index": self._active_tab_index_locked()}

            if action == "new":
                page = await self._active_page_locked()
                context = page.context
                new_page = await context.new_page()
                self._handle_new_page(context, new_page)
                self._page = new_page
                self.policy.invalidate()
                if not self.config.headless:
                    await _bring_page_window_to_front(new_page)
                if target:
                    try:
                        await new_page.goto(
                            target,
                            wait_until=wait_until or "domcontentloaded",
                            timeout=self.config.timeout_ms,
                        )
                    except Exception as exc:
                        raise BrowserError(
                            f"I could not open the new tab: {exc}"
                        ) from exc
                result = await self._page_summary(new_page)
                result["index"] = self._active_tab_index_locked()
                return result

            pages = self._context_pages_locked()
            if action == "switch":
                if index is None or not (0 <= index < len(pages)):
                    raise BrowserError(
                        f"Tab index must be between 0 and {max(len(pages) - 1, 0)}."
                    )
                self._page = pages[index]
                self.policy.invalidate()
                with contextlib.suppress(Exception):
                    await self._page.bring_to_front()
                result = await self._page_summary(self._page)
                result["index"] = index
                return result

            if action == "close":
                if not pages:
                    raise BrowserError("There are no open tabs to close.")
                if index is None:
                    target_page = self._page or pages[-1]
                elif 0 <= index < len(pages):
                    target_page = pages[index]
                else:
                    raise BrowserError(
                        f"Tab index must be between 0 and {len(pages) - 1}."
                    )
                active_index = self._active_tab_index_locked()
                was_active = target_page is self._page
                await target_page.close()
                self.policy.invalidate()
                remaining = self._context_pages_locked()
                if remaining and was_active:
                    next_index = min(
                        active_index if active_index is not None else 0,
                        len(remaining) - 1,
                    )
                    self._page = remaining[next_index]
                elif not remaining:
                    self._page = None
                return {"closed": True, "open_tabs": len(remaining)}

            if action in {"close_all", "close_all_except"}:
                if action == "close_all_except":
                    if index is None:
                        keep = self._page
                    elif 0 <= index < len(pages):
                        keep = pages[index]
                    else:
                        raise BrowserError(
                            f"Tab index must be between 0 and {len(pages) - 1}."
                        )
                    targets = [page for page in pages if page is not keep]
                else:
                    keep = None
                    targets = list(pages)
                for target_page in targets:
                    with contextlib.suppress(Exception):
                        await target_page.close()
                self.policy.invalidate()
                remaining = self._context_pages_locked()
                self._page = (
                    keep
                    if keep in remaining
                    else (remaining[-1] if remaining else None)
                )
                return {"closed": len(targets), "open_tabs": len(remaining)}

            if action == "bring_to_front":
                page = await self._active_page_locked()
                await page.bring_to_front()
                return {"brought_to_front": True, **(await self._page_summary(page))}

            raise BrowserError(
                "Unknown tabs action. Use list, new, switch, close, close_all, "
                "close_all_except, or bring_to_front."
            )

    def _active_tab_index_locked(self) -> int | None:
        pages = self._context_pages_locked()
        if self._page in pages:
            return pages.index(self._page)
        return None

    # ------------------------------------------------------------------
    # Snapshot and queries
    # ------------------------------------------------------------------
    async def snapshot(
        self,
        mode: str = "summary",
        *,
        max_chars: int | None = None,
        max_elements: int | None = None,
        include_text: bool = True,
    ) -> dict[str, Any]:
        if mode not in {"summary", "interactive", "aria"}:
            raise BrowserError("Snapshot mode must be summary, interactive, or aria.")
        limit = max_chars or self.config.max_text_chars
        element_limit = max_elements or self.config.max_elements
        async with self._lock:
            self._raise_pending_dialog()
            page = await self._active_page_locked()
            result: dict[str, Any] = await self._page_summary(page)
            if mode == "aria":
                try:
                    aria = await page.locator("body").aria_snapshot(
                        timeout=self.config.timeout_ms
                    )
                except Exception as exc:
                    raise BrowserError(
                        f"I could not build the ARIA snapshot: {exc}"
                    ) from exc
                text, truncated = self._cap_text(aria, max_chars=limit)
                result.update({"aria": text, "truncated": truncated})
                return result

            try:
                raw_text = await page.locator("body").inner_text(
                    timeout=self.config.timeout_ms
                )
            except PlaywrightTimeoutError as exc:
                raise BrowserError(
                    "The page content was not available in time."
                ) from exc
            except Exception:
                raw_text = ""
            text = re.sub(r"\s+", " ", raw_text).strip()
            text_out, truncated = self._cap_text(text, max_chars=limit)
            if include_text:
                result["text"] = text_out
                result["truncated"] = truncated

            if mode == "interactive":
                elements = await self._snapshot_elements(page, element_limit)
                result["elements"] = elements
            dialogs = self._dialogs_for_page(page)
            if dialogs:
                result["pending_dialogs"] = dialogs
            return result

    async def _snapshot_elements(
        self, page: Page, max_elements: int
    ) -> list[dict[str, Any]]:
        token = f"lk{uuid.uuid4().hex[:8]}"
        script = """({token, maxElements}) => {
            document
              .querySelectorAll('[data-lk-browser-ref]')
              .forEach(el => el.removeAttribute('data-lk-browser-ref'));
            const selector =
              'a, button, input, textarea, select, [role], [onclick], ' +
              '[tabindex], [contenteditable="true"]';
            const all = Array.from(document.querySelectorAll(selector));
            const results = [];
            for (const el of all) {
                if (results.length >= maxElements) break;
                const style = window.getComputedStyle(el);
                if (
                    style.display === 'none' ||
                    style.visibility === 'hidden' ||
                    style.opacity === '0' ||
                    el.getClientRects().length === 0
                ) continue;
                const attr = `${token}-${results.length + 1}`;
                el.setAttribute('data-lk-browser-ref', attr);
                const name = (
                    el.getAttribute('aria-label') ||
                    el.getAttribute('title') ||
                    (el.labels && el.labels[0] && el.labels[0].innerText) ||
                    el.getAttribute('placeholder') ||
                    el.innerText ||
                    el.value ||
                    ''
                ).trim().replace(/\\s+/g, ' ').slice(0, 120);
                results.push({
                    attr,
                    tag: el.tagName.toLowerCase(),
                    role: el.getAttribute('role') || '',
                    name,
                    type: (el.getAttribute('type') || '').toLowerCase(),
                });
            }
            return results;
        }"""
        try:
            raw = await page.evaluate(
                script, {"token": token, "maxElements": max_elements}
            )
        except Exception as exc:
            raise BrowserError(f"I could not inspect the page controls: {exc}") from exc
        self._registry.invalidate_page(page)
        elements: list[dict[str, Any]] = []
        for item in raw or []:
            ref = self._registry.next_ref()
            selector = f'[data-lk-browser-ref="{item["attr"]}"]'
            self._registry.register(page, ref, selector)
            elements.append(
                {
                    "ref": ref,
                    "tag": item.get("tag", ""),
                    "role": item.get("role", ""),
                    "name": item.get("name", ""),
                    "type": item.get("type", ""),
                }
            )
        return elements

    async def query(
        self,
        action: str,
        *,
        spec: LocatorSpec | None = None,
        attribute: str | None = None,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        timeout = timeout_ms or self.config.timeout_ms
        if action in {"title", "url", "content", "frames"}:
            async with self._lock:
                self._raise_pending_dialog()
                page = await self._active_page_locked()
                if action == "title":
                    return {"title": await page.title()}
                if action == "url":
                    return {"url": page.url}
                if action == "content":
                    html = await page.content()
                    text, truncated = self._cap_text(html)
                    return {"url": page.url, "html": text, "truncated": truncated}
                frames = []
                for index, frame in enumerate(page.frames):
                    frames.append(
                        {
                            "index": index,
                            "name": frame.name,
                            "url": frame.url,
                            "is_main": frame is page.main_frame,
                        }
                    )
                return {"frames": frames}
        if spec is None:
            raise BrowserError("A locator is required for this query action.")
        async with self._lock:
            _, locator = await self._resolve_locator_locked(spec)
            desc = self._fmt_locator(spec)
            try:
                if action == "count":
                    count = await locator.count()
                    return {"count": count, "target": desc}
                locator = await self._require_single(locator, desc)
                if action in {"text", "text_content", "html", "outer_html", "box"}:
                    if action == "text":
                        value: Any = await locator.inner_text(timeout=timeout)
                    elif action == "text_content":
                        value = await locator.text_content(timeout=timeout)
                    elif action == "html":
                        value = await locator.inner_html(timeout=timeout)
                    elif action == "outer_html":
                        value = await locator.evaluate("el => el.outerHTML")
                    else:
                        value = await locator.bounding_box(timeout=timeout)
                        return {"value": value, "target": desc}
                    result: dict[str, Any] = self._query_result(value)
                    result["target"] = desc
                    return result
                if action == "attribute":
                    if not attribute:
                        raise BrowserError("The attribute name is required.")
                    value = await locator.get_attribute(attribute, timeout=timeout)
                    return {"attribute": attribute, "value": value, "target": desc}
                if action == "input_value":
                    value = await locator.input_value(timeout=timeout)
                    result = self._query_result(value)
                    result["target"] = desc
                    return result
                if action in {"is_visible", "is_enabled", "is_checked", "is_editable"}:
                    method = getattr(locator, action)
                    value = await method(timeout=timeout)
                    return {"value": value, "target": desc}
            except BrowserError:
                raise
            except PlaywrightTimeoutError as exc:
                raise BrowserError(f"The query for {desc} timed out.") from exc
            except Exception as exc:
                raise BrowserError(f"I could not query {desc}: {exc}") from exc
        raise BrowserError(
            "Unknown query action. Use count, text, text_content, html, outer_html, "
            "attribute, input_value, box, is_visible, is_enabled, is_checked, "
            "is_editable, title, url, content, or frames."
        )

    def _query_result(self, value: Any) -> dict[str, Any]:
        capped, truncated = self._cap_text(value)
        return {"value": capped, "truncated": truncated}

    # ------------------------------------------------------------------
    # Clicking and form interactions
    # ------------------------------------------------------------------
    async def click(
        self,
        action: str = "click",
        *,
        spec: LocatorSpec | None = None,
        modifiers: list[str] | None = None,
        button: str | None = None,
        click_count: int | None = None,
        position: dict[str, float] | None = None,
        force: bool = False,
        timeout_ms: int | None = None,
        event_name: str | None = None,
        event_init: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if spec is None:
            raise BrowserError("A locator is required.")
        allowed = {
            "click",
            "double_click",
            "right_click",
            "tap",
            "hover",
            "check",
            "uncheck",
            "focus",
            "blur",
            "dispatch_event",
        }
        if action not in allowed:
            raise BrowserError(
                "Unknown click action. Use click, double_click, right_click, tap, "
                "hover, check, uncheck, focus, blur, or dispatch_event."
            )
        timeout = timeout_ms or self.config.timeout_ms
        async with self._lock:
            page, locator = await self._resolve_locator_locked(spec)
            desc = self._fmt_locator(spec)
            locator = await self._require_single(locator, desc)
            target = await self._target_info(locator)
            target_fp = self._target_fingerprint(target)

            if action in {"click", "double_click", "right_click", "tap"}:
                if is_consequential_target(target):
                    self.policy.guard_key(
                        f"click.{action}:{target_fp}",
                        f"clicking {self._describe_target(target)}",
                    )
            elif action in {"check", "uncheck"} and is_consequential_target(target):
                self.policy.guard_key(
                    f"click.{action}:{target_fp}",
                    f"{action}ing {self._describe_target(target)}",
                )
            elif action == "dispatch_event":
                self.policy.guard(
                    "click",
                    "dispatch_event",
                    target_fp,
                    f"dispatching {event_name!r} on {self._describe_target(target)}",
                )

            click_options: dict[str, Any] = {}
            if modifiers:
                click_options["modifiers"] = modifiers
            if button:
                click_options["button"] = button
            if click_count:
                click_options["click_count"] = click_count
            if position:
                click_options["position"] = position
            if force:
                click_options["force"] = True
            if timeout:
                click_options["timeout"] = timeout
            download_count_before = len(self._downloads)

            async def invoke() -> None:
                if action == "click":
                    await locator.click(**click_options)
                elif action == "double_click":
                    await locator.dblclick(**click_options)
                elif action == "right_click":
                    click_options["button"] = "right"
                    await locator.click(**click_options)
                elif action == "tap":
                    await locator.tap(**click_options)
                elif action == "hover":
                    await locator.hover(**click_options)
                elif action == "check":
                    await locator.check(**click_options)
                elif action == "uncheck":
                    await locator.uncheck(**click_options)
                elif action == "focus":
                    await locator.focus(**click_options)
                elif action == "blur":
                    await locator.blur(**click_options)
                else:
                    if not event_name:
                        raise BrowserError(
                            "An event_name is required for dispatch_event."
                        )
                    await locator.dispatch_event(
                        event_name, event_init, timeout=timeout
                    )

            try:
                completed, _ = await self._run_with_dialog_race(invoke())
            except BrowserError:
                raise
            except PlaywrightTimeoutError as exc:
                raise BrowserError(
                    f"The element {desc} did not become actionable in time."
                ) from exc
            except Exception as exc:
                raise BrowserError(f"I could not {action} {desc}: {exc}") from exc

            if completed and action in {
                "click",
                "double_click",
                "right_click",
                "tap",
            }:
                with contextlib.suppress(PlaywrightTimeoutError):
                    await page.wait_for_load_state(
                        "domcontentloaded", timeout=min(timeout, 5000)
                    )
            result: dict[str, Any] = {
                "action": action,
                "target": desc,
                "completed": completed,
                **(await self._page_summary(page)),
            }
            pending_dialogs = self._dialogs_for_page(page)
            if pending_dialogs:
                result["pending_dialogs"] = pending_dialogs
            new_downloads = self._downloads[download_count_before:]
            if new_downloads:
                result["downloads"] = [
                    self._download_summary(entry, download_count_before + offset)
                    for offset, entry in enumerate(new_downloads)
                ]
            return result

    @staticmethod
    def _describe_target(target: dict[str, Any]) -> str:
        name = (
            target.get("aria_label")
            or target.get("text")
            or target.get("title")
            or target.get("name")
            or target.get("placeholder")
            or target.get("tag", "element")
        )
        tag = target.get("tag", "element")
        return f"the {tag} {str(name)[:80]!r}"

    async def form(
        self,
        action: str = "fill",
        *,
        spec: LocatorSpec | None = None,
        value: str | None = None,
        option_label: str | None = None,
        option_index: int | None = None,
        paths: list[str] | None = None,
        delay: int | None = None,
        timeout_ms: int | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        if spec is None:
            raise BrowserError("A locator is required.")
        allowed = {
            "fill",
            "type",
            "press_sequentially",
            "clear",
            "select_option",
            "upload_file",
        }
        if action not in allowed:
            raise BrowserError(
                "Unknown form action. Use fill, type, press_sequentially, clear, "
                "select_option, or upload_file."
            )
        timeout = timeout_ms or self.config.timeout_ms
        validated_paths: list[str] = []
        if action == "upload_file":
            for path in paths or []:
                validated_paths.append(str(self.policy.validate_upload_path(path)))
            if not validated_paths:
                raise BrowserError("At least one upload path is required.")

        async with self._lock:
            page, locator = await self._resolve_locator_locked(spec)
            desc = self._fmt_locator(spec)
            locator = await self._require_single(locator, desc)
            target = await self._target_info(locator)
            target_fp = self._target_fingerprint(target)

            if action == "upload_file":
                self.policy.guard(
                    "form",
                    "upload_file",
                    target_fp,
                    f"uploading {len(validated_paths)} file(s) to "
                    f"{self._describe_target(target)}",
                )
            elif action in {
                "fill",
                "type",
                "press_sequentially",
                "clear",
            } and is_password_target(target):
                self.policy.guard_key(
                    f"form.{action}.password:{target_fp}",
                    f"entering text into {self._describe_target(target)}",
                )

            try:
                if action == "fill":
                    await locator.fill(value or "", timeout=timeout, force=force)
                elif action == "clear":
                    await locator.fill("", timeout=timeout, force=force)
                elif action == "type" or action == "press_sequentially":
                    await locator.press_sequentially(
                        value or "", timeout=timeout, delay=delay
                    )
                elif action == "select_option":
                    kwargs: dict[str, Any] = {"timeout": timeout, "force": force}
                    if value is not None:
                        kwargs["value"] = value
                    elif option_label is not None:
                        kwargs["label"] = option_label
                    elif option_index is not None:
                        kwargs["index"] = option_index
                    else:
                        raise BrowserError(
                            "select_option requires value, option_label, or option_index."
                        )
                    selected = await locator.select_option(**kwargs)
                    return {
                        "action": action,
                        "target": desc,
                        "selected": selected,
                        "url": page.url,
                    }
                else:
                    await locator.set_input_files(validated_paths, timeout=timeout)
                    return {
                        "action": action,
                        "target": desc,
                        "files": [Path(path).name for path in validated_paths],
                        "url": page.url,
                    }
            except BrowserError:
                raise
            except PlaywrightTimeoutError as exc:
                raise BrowserError(
                    f"The field {desc} did not become available in time."
                ) from exc
            except Exception as exc:
                raise BrowserError(f"I could not {action} {desc}: {exc}") from exc

            result: dict[str, Any] = {
                "action": action,
                "target": desc,
                "url": page.url,
            }
            with contextlib.suppress(Exception):
                if action in {"fill", "type", "press_sequentially", "clear"}:
                    result["value_length"] = len(
                        await locator.input_value(timeout=1000)
                    )
            return result

    # ------------------------------------------------------------------
    # Keyboard and mouse
    # ------------------------------------------------------------------
    async def keyboard(
        self,
        action: str = "press",
        *,
        key: str | None = None,
        text: str | None = None,
    ) -> dict[str, Any]:
        if action not in {"press", "key_down", "key_up", "insert_text"}:
            raise BrowserError(
                "Unknown keyboard action. Use press, key_down, key_up, or insert_text."
            )
        async with self._lock:
            page = await self._active_page_locked()

            async def invoke() -> None:
                if action == "press":
                    if not key:
                        raise BrowserError("A key is required.")
                    await page.keyboard.press(key)
                elif action == "key_down":
                    if not key:
                        raise BrowserError("A key is required.")
                    await page.keyboard.down(key)
                elif action == "key_up":
                    if not key:
                        raise BrowserError("A key is required.")
                    await page.keyboard.up(key)
                else:
                    if text is None:
                        raise BrowserError("text is required for insert_text.")
                    await page.keyboard.insert_text(text)

            try:
                completed, _ = await self._run_with_dialog_race(invoke())
            except BrowserError:
                raise
            except Exception as exc:
                raise BrowserError(f"I could not use the keyboard: {exc}") from exc
            result: dict[str, Any] = {
                "action": action,
                "url": page.url,
                "completed": completed,
            }
            pending_dialogs = self._dialogs_for_page(page)
            if pending_dialogs:
                result["pending_dialogs"] = pending_dialogs
            return result

    async def mouse(
        self,
        action: str = "move",
        *,
        x: float | None = None,
        y: float | None = None,
        delta_x: float = 0,
        delta_y: float = 0,
        button: str = "left",
        click_count: int = 1,
        direction: str | None = None,
        amount: float | None = None,
        spec: LocatorSpec | None = None,
        target_spec: LocatorSpec | None = None,
    ) -> dict[str, Any]:
        allowed = {
            "move",
            "down",
            "up",
            "wheel",
            "scroll",
            "scroll_into_view",
            "drag_and_drop",
        }
        if action not in allowed:
            raise BrowserError(
                "Unknown mouse action. Use move, down, up, wheel, scroll, "
                "scroll_into_view, or drag_and_drop."
            )
        async with self._lock:
            self._raise_pending_dialog()
            page = await self._active_page_locked()
            try:
                if action == "move":
                    if x is None or y is None:
                        raise BrowserError("x and y are required for move.")
                    await page.mouse.move(x, y)
                    return {"action": action, "x": x, "y": y, "url": page.url}
                if action in {"down", "up"}:
                    if action == "down":
                        await page.mouse.down(button=button, click_count=click_count)
                    else:
                        await page.mouse.up(button=button)
                    return {"action": action, "button": button, "url": page.url}
                if action == "wheel":
                    await page.mouse.wheel(delta_x, delta_y)
                    return {
                        "action": action,
                        "delta_x": delta_x,
                        "delta_y": delta_y,
                        "url": page.url,
                    }
                if action == "scroll":
                    direction_map = {
                        "up": (0, -(amount or 650)),
                        "down": (0, amount or 650),
                        "left": (-(amount or 650), 0),
                        "right": (amount or 650, 0),
                    }
                    if direction not in direction_map:
                        raise BrowserError(
                            "Scroll direction must be up, down, left, or right."
                        )
                    dx, dy = direction_map[direction]
                    await page.mouse.wheel(dx, dy)
                    return {"action": action, "direction": direction, "url": page.url}
                if action == "scroll_into_view":
                    if spec is None:
                        raise BrowserError(
                            "A locator is required for scroll_into_view."
                        )
                    _, locator = await self._resolve_locator_locked(spec)
                    locator = await self._require_single(
                        locator, self._fmt_locator(spec)
                    )
                    await locator.scroll_into_view_if_needed(
                        timeout=self.config.timeout_ms
                    )
                    return {"action": action, "url": page.url}
                if spec is None or target_spec is None:
                    raise BrowserError(
                        "drag_and_drop requires source and target locators."
                    )
                _, source = await self._resolve_locator_locked(spec)
                source = await self._require_single(source, self._fmt_locator(spec))
                _, target = await self._resolve_locator_locked(target_spec)
                target = await self._require_single(
                    target, self._fmt_locator(target_spec)
                )
                await source.drag_to(target, timeout=self.config.timeout_ms)
                return {"action": action, "url": page.url}
            except BrowserError:
                raise
            except Exception as exc:
                raise BrowserError(
                    f"I could not perform the mouse action: {exc}"
                ) from exc

    # ------------------------------------------------------------------
    # Waiting
    # ------------------------------------------------------------------
    async def wait(
        self,
        action: str = "selector",
        *,
        spec: LocatorSpec | None = None,
        state: str | None = None,
        expression: str | None = None,
        arg: Any = None,
        url: str | None = None,
        url_matches: str | None = None,
        use_regex: bool = False,
        timeout_ms: int | None = None,
        expectation: str | None = None,
        expected_value: Any = None,
        attribute_name: str | None = None,
    ) -> dict[str, Any]:
        allowed = {
            "selector",
            "function",
            "url",
            "load_state",
            "timeout",
            "request",
            "response",
            "expect",
        }
        if action not in allowed:
            raise BrowserError(
                "Unknown wait action. Use selector, function, url, load_state, "
                "timeout, request, response, or expect."
            )
        timeout = min(timeout_ms or self.config.timeout_ms, self.config.max_wait_ms)
        if action == "function":
            self.policy.guard(
                "wait",
                "function",
                fingerprint(expression=expression, arg=arg),
                "running a JavaScript wait function",
            )
        async with self._lock:
            self._raise_pending_dialog()
            page = await self._active_page_locked()
            try:
                if action == "selector":
                    if spec is None:
                        raise BrowserError("A locator is required for wait selector.")
                    _, locator = await self._resolve_locator_locked(spec)
                    await locator.wait_for(
                        state=state or "visible",
                        timeout=timeout,  # type: ignore[arg-type]
                    )
                    return {
                        "action": action,
                        "state": state or "visible",
                        "target": self._fmt_locator(spec),
                        "url": page.url,
                    }
                if action == "function":
                    if not expression:
                        raise BrowserError("expression is required for wait function.")
                    await page.wait_for_function(expression, arg=arg, timeout=timeout)
                    return {"action": action, "matched": True, "url": page.url}
                if action == "url":
                    pattern: Any = url_matches or url
                    if not pattern:
                        raise BrowserError("A url pattern is required.")
                    if use_regex:
                        pattern = re.compile(pattern)
                    await page.wait_for_url(pattern, timeout=timeout)
                    return {"action": action, "url": page.url}
                if action == "load_state":
                    await page.wait_for_load_state(
                        state=state or "domcontentloaded",
                        timeout=timeout,  # type: ignore[arg-type]
                    )
                    return {"action": action, "state": state or "domcontentloaded"}
                if action == "timeout":
                    wait_ms = int(timeout_ms or 1000)
                    wait_ms = max(0, min(wait_ms, self.config.max_wait_ms))
                    await page.wait_for_timeout(wait_ms)
                    return {"action": action, "waited_ms": wait_ms}
                if action in {"request", "response"}:
                    pattern = url or url_matches
                    if use_regex and pattern:
                        pattern = re.compile(pattern)
                    if action == "request":
                        async with page.expect_request(
                            pattern, timeout=timeout
                        ) as info:
                            request = await info.value
                        return {
                            "action": action,
                            "url": request.url,
                            "method": request.method,
                            "resource_type": request.resource_type,
                        }
                    async with page.expect_response(pattern, timeout=timeout) as info:
                        response = await info.value
                    result = {
                        "action": action,
                        "url": response.url,
                        "status": response.status,
                    }
                    with contextlib.suppress(Exception):
                        body = await response.body()
                        text, truncated = self._cap_text(
                            body.decode("utf-8", errors="replace"), max_chars=4000
                        )
                        result["body"] = text
                        result["truncated"] = truncated
                    return result
                if action == "expect":
                    return await self._expect_locked(
                        page,
                        spec=spec,
                        expectation=expectation,
                        expected_value=expected_value,
                        attribute_name=attribute_name,
                        timeout=timeout,
                    )
            except BrowserError:
                raise
            except PlaywrightTimeoutError as exc:
                raise BrowserError(
                    f"The wait for {action} timed out after {timeout} ms."
                ) from exc
            except Exception as exc:
                raise BrowserError(f"The wait failed: {exc}") from exc
        raise BrowserError("Unhandled wait action.")

    async def _expect_locked(
        self,
        page: Page,
        *,
        spec: LocatorSpec | None,
        expectation: str | None,
        expected_value: Any,
        attribute_name: str | None,
        timeout: int,
    ) -> dict[str, Any]:
        if not expectation:
            raise BrowserError("expectation is required for wait expect.")
        if expectation in {"url", "title"}:
            if expectation == "url":
                await pw_expect(page).to_have_url(str(expected_value), timeout=timeout)
            else:
                await pw_expect(page).to_have_title(
                    str(expected_value), timeout=timeout
                )
            return {"action": "expect", "expectation": expectation, "matched": True}

        if spec is None:
            raise BrowserError("A locator is required for this expectation.")
        _, locator = await self._resolve_locator_locked(spec)
        assertion = pw_expect(locator)
        if expectation == "visible":
            await assertion.to_be_visible(timeout=timeout)
        elif expectation == "hidden":
            await assertion.to_be_hidden(timeout=timeout)
        elif expectation == "enabled":
            await assertion.to_be_enabled(timeout=timeout)
        elif expectation == "disabled":
            await assertion.to_be_disabled(timeout=timeout)
        elif expectation == "checked":
            await assertion.to_be_checked(timeout=timeout)
        elif expectation == "editable":
            await assertion.to_be_editable(timeout=timeout)
        elif expectation == "text":
            await assertion.to_have_text(str(expected_value), timeout=timeout)
        elif expectation == "contain_text":
            await assertion.to_contain_text(str(expected_value), timeout=timeout)
        elif expectation == "value":
            await assertion.to_have_value(str(expected_value), timeout=timeout)
        elif expectation == "count":
            await assertion.to_have_count(int(expected_value), timeout=timeout)
        elif expectation == "attribute":
            if not attribute_name:
                raise BrowserError(
                    "attribute_name is required for attribute expectation."
                )
            await assertion.to_have_attribute(
                attribute_name,
                None if expected_value is None else str(expected_value),
                timeout=timeout,
            )
        elif expectation == "class":
            await assertion.to_have_class(str(expected_value), timeout=timeout)
        else:
            raise BrowserError(
                "Unknown expectation. Use visible, hidden, enabled, disabled, "
                "checked, editable, text, contain_text, value, count, attribute, "
                "class, url, or title."
            )
        return {"action": "expect", "expectation": expectation, "matched": True}

    # ------------------------------------------------------------------
    # JavaScript evaluation
    # ------------------------------------------------------------------
    async def evaluate(
        self,
        action: str = "evaluate",
        *,
        expression: str | None = None,
        spec: LocatorSpec | None = None,
        arg: Any = None,
        all_elements: bool = False,
        url: str | None = None,
        content: str | None = None,
    ) -> dict[str, Any]:
        allowed = {
            "evaluate",
            "evaluate_all",
            "add_script_tag",
            "add_style_tag",
        }
        if action not in allowed:
            raise BrowserError(
                "Unknown evaluate action. Use evaluate, evaluate_all, "
                "add_script_tag, or add_style_tag."
            )
        self.policy.guard(
            "evaluate",
            action,
            fingerprint(
                expression=expression,
                url=url,
                content=content,
                all_elements=all_elements,
            ),
            f"running JavaScript ({action}) in the browser",
        )
        async with self._lock:
            page = await self._active_page_locked()

            async def invoke() -> Any:
                if action == "add_script_tag":
                    if url:
                        await page.add_script_tag(url=url)
                    elif content is not None:
                        await page.add_script_tag(content=content)
                    else:
                        raise BrowserError("add_script_tag requires url or content.")
                    return None
                if action == "add_style_tag":
                    if url:
                        await page.add_style_tag(url=url)
                    elif content is not None:
                        await page.add_style_tag(content=content)
                    else:
                        raise BrowserError("add_style_tag requires url or content.")
                    return None
                if not expression:
                    raise BrowserError("expression is required for evaluate.")
                if spec is not None and spec.has_target():
                    _, locator = await self._resolve_locator_locked(spec)
                    if action == "evaluate_all" or all_elements:
                        return await locator.evaluate_all(expression, arg)
                    locator = await self._require_single(
                        locator, self._fmt_locator(spec)
                    )
                    return await locator.evaluate(expression, arg)
                return await page.evaluate(expression, arg)

            try:
                completed, value = await self._run_with_dialog_race(invoke())
            except BrowserError:
                raise
            except Exception as exc:
                raise BrowserError(f"JavaScript evaluation failed: {exc}") from exc
            if not completed:
                result: dict[str, Any] = {
                    "action": action,
                    "url": page.url,
                    "completed": False,
                }
                pending_dialogs = self._dialogs_for_page(page)
                if pending_dialogs:
                    result["pending_dialogs"] = pending_dialogs
                return result
            if action in {"add_script_tag", "add_style_tag"}:
                return {"action": action, "added": True, "url": page.url}
            result = {"action": action, "url": page.url, "completed": True}
            capped, truncated = self._cap_text(self._jsonable(value))
            result["result"] = capped
            result["truncated"] = truncated
            return result

    # ------------------------------------------------------------------
    # Artifacts
    # ------------------------------------------------------------------
    def _download_summary(self, entry: dict[str, Any], index: int) -> dict[str, Any]:
        item: dict[str, Any] = {
            "index": index,
            "id": entry["id"],
            "suggested_filename": entry["suggested_filename"],
            "url": entry["url"],
            "saved_path": entry["saved_path"],
            "failure": entry.get("failure"),
        }
        if entry["saved_path"]:
            saved = Path(entry["saved_path"])
            if saved.exists():
                item["bytes"] = saved.stat().st_size
        return item

    async def artifact(
        self,
        action: str = "screenshot",
        *,
        spec: LocatorSpec | None = None,
        full_page: bool = False,
        path: str | None = None,
        landscape: bool = False,
        index: int | None = None,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        allowed = {
            "screenshot",
            "pdf",
            "downloads_list",
            "download_wait",
            "download_save",
        }
        if action not in allowed:
            raise BrowserError(
                "Unknown artifact action. Use screenshot, pdf, downloads_list, "
                "download_wait, or download_save."
            )
        async with self._lock:
            if action in {"screenshot", "pdf"}:
                self._raise_pending_dialog()
            page = await self._active_page_locked()
            if action == "screenshot":
                target_path = self.policy.resolve_artifact_path(
                    path, default_stem="screenshot", suffix=".png"
                )
                try:
                    if spec is not None and spec.has_target():
                        _, locator = await self._resolve_locator_locked(spec)
                        locator = await self._require_single(
                            locator, self._fmt_locator(spec)
                        )
                        await locator.screenshot(
                            path=str(target_path),
                            timeout=self.config.timeout_ms,
                        )
                    else:
                        await page.screenshot(
                            path=str(target_path),
                            full_page=full_page,
                            timeout=self.config.timeout_ms,
                        )
                except BrowserError:
                    raise
                except Exception as exc:
                    raise BrowserError(f"I could not capture the page: {exc}") from exc
                return {
                    "action": action,
                    "captured": True,
                    "path": str(target_path),
                    "bytes": target_path.stat().st_size,
                    **(await self._page_summary(page)),
                }
            if action == "pdf":
                self.policy.guard(
                    "artifact",
                    "pdf",
                    fingerprint(path=path, landscape=landscape),
                    "exporting the page as a PDF",
                )
                target_path = self.policy.resolve_artifact_path(
                    path, default_stem="page", suffix=".pdf"
                )
                try:
                    await page.pdf(path=str(target_path), landscape=landscape)
                except Exception as exc:
                    raise BrowserError(f"I could not create the PDF: {exc}") from exc
                return {
                    "action": action,
                    "path": str(target_path),
                    "bytes": target_path.stat().st_size,
                    **(await self._page_summary(page)),
                }
            if action == "downloads_list":
                return {
                    "downloads": [
                        self._download_summary(entry, idx)
                        for idx, entry in enumerate(self._downloads)
                    ]
                }
            if action == "download_wait":
                timeout = min(
                    timeout_ms or self.config.timeout_ms, self.config.max_wait_ms
                )
                deadline = time.monotonic() + timeout / 1000
                while True:
                    if index is not None:
                        if 0 <= index < len(self._downloads):
                            return {
                                "download": self._download_summary(
                                    self._downloads[index], index
                                )
                            }
                        if index < 0:
                            raise BrowserError("Download index cannot be negative.")
                    elif self._downloads:
                        latest = len(self._downloads) - 1
                        return {
                            "download": self._download_summary(
                                self._downloads[latest], latest
                            )
                        }
                    if time.monotonic() >= deadline:
                        raise BrowserError(
                            "No download started before the timeout. Trigger the "
                            "download, then call download_wait or downloads_list."
                        )
                    self._download_event.clear()
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(
                            self._download_event.wait(),
                            timeout=max(0.01, deadline - time.monotonic()),
                        )
            if index is None:
                if not self._downloads:
                    raise BrowserError("No downloads have been captured yet.")
                index = len(self._downloads) - 1
            if not (0 <= index < len(self._downloads)):
                raise BrowserError(
                    f"Download index must be between 0 and {len(self._downloads) - 1}."
                )
            entry = self._downloads[index]
            target_path = self.policy.resolve_artifact_path(
                path,
                default_stem=self.policy.safe_filename(
                    entry["suggested_filename"], "download"
                ).rsplit(".", 1)[0]
                if "." in entry["suggested_filename"]
                else self.policy.safe_filename(entry["suggested_filename"], "download"),
                suffix=(
                    "." + entry["suggested_filename"].rsplit(".", 1)[1]
                    if "." in entry["suggested_filename"]
                    else ""
                ),
            )
            self.policy.guard(
                "artifact",
                "download_save",
                fingerprint(index=index, path=path),
                f"saving download {entry['suggested_filename']!r} to disk",
            )
            try:
                await entry["download"].save_as(str(target_path))
                entry["failure"] = await entry["download"].failure()
            except Exception as exc:
                entry["failure"] = str(exc)
                raise BrowserError(f"I could not save the download: {exc}") from exc
            entry["saved_path"] = str(target_path)
            return {
                "action": action,
                "path": str(target_path),
                "bytes": target_path.stat().st_size,
                "filename": target_path.name,
                "failure": entry.get("failure"),
            }
        raise BrowserError("Unhandled artifact action.")

    # ------------------------------------------------------------------
    # Dialogs
    # ------------------------------------------------------------------
    def _dialogs_for_page(self, page: Page) -> list[dict[str, Any]]:
        return [
            {
                "id": item["id"],
                "type": item["type"],
                "message": item["message"],
                "default_value": item.get("default_value"),
            }
            for item in self._dialogs
            if item["page"] is page
        ]

    async def dialog(
        self,
        action: str = "list",
        *,
        pending_id: str | None = None,
        prompt_text: str | None = None,
    ) -> dict[str, Any]:
        if action == "status":
            action = "list"
        if action not in {"list", "accept", "dismiss"}:
            raise BrowserError("Unknown dialog action. Use list, accept, or dismiss.")
        async with self._lock:
            page = await self._active_page_locked()
            if action == "list":
                return {"dialogs": self._dialogs_for_page(page)}
            candidates = [item for item in self._dialogs if item["page"] is page]
            if not candidates:
                candidates = list(self._dialogs)
            if not candidates:
                raise BrowserError("There is no pending dialog to handle.")
            if pending_id:
                match = next(
                    (item for item in candidates if item["id"] == pending_id), None
                )
                if match is None:
                    raise BrowserError(f"No pending dialog with id {pending_id!r}.")
                entry = match
            else:
                entry = candidates[-1]
            dialog: Dialog = entry["dialog"]
            if action == "accept":
                self.policy.guard(
                    "dialog",
                    "accept",
                    fingerprint(pending_id=entry["id"], prompt_text=prompt_text),
                    f"accepting the {entry['type']} dialog: {entry['message'][:120]!r}",
                )
            try:
                if action == "accept":
                    await dialog.accept(prompt_text)
                else:
                    await dialog.dismiss()
            except Exception as exc:
                raise BrowserError(f"I could not handle the dialog: {exc}") from exc
            with contextlib.suppress(ValueError):
                self._dialogs.remove(entry)
            if not self._dialogs:
                self._dialog_event.clear()
            return {
                "action": action,
                "id": entry["id"],
                "type": entry["type"],
                "message": entry["message"],
            }

    # ------------------------------------------------------------------
    # Network
    # ------------------------------------------------------------------
    async def network(
        self,
        action: str = "requests_list",
        *,
        url_pattern: str | None = None,
        method: str | None = None,
        resource_type: str | None = None,
        limit: int | None = None,
        index: int | None = None,
        status: int | None = None,
        body: str | None = None,
        content_type: str | None = None,
        headers: dict[str, str] | None = None,
        error_code: str | None = None,
        use_regex: bool = False,
        timeout_ms: int | None = None,
        offline: bool | None = None,
        credentials: dict[str, str] | None = None,
        har_path: str | None = None,
        route_action: str | None = None,
    ) -> dict[str, Any]:
        allowed = {
            "requests_list",
            "response_body",
            "wait_request",
            "wait_response",
            "route_abort",
            "route_fulfill",
            "route_continue",
            "unroute",
            "set_offline",
            "set_headers",
            "set_auth",
            "route_from_har",
        }
        if action not in allowed:
            raise BrowserError(
                "Unknown network action. Use requests_list, response_body, "
                "wait_request, wait_response, route_abort, route_fulfill, "
                "route_continue, unroute, set_offline, set_headers, set_auth, "
                "or route_from_har."
            )
        timeout = timeout_ms or self.config.timeout_ms
        fp = fingerprint(
            url_pattern=url_pattern,
            method=method,
            status=status,
            body=body,
            content_type=content_type,
            headers=headers,
            error_code=error_code,
            offline=offline,
            route_action=route_action,
        )
        descriptions = {
            "route_abort": f"blocking network requests matching {url_pattern!r}",
            "route_fulfill": f"fulfilling network requests matching {url_pattern!r}",
            "route_continue": f"intercepting network requests matching {url_pattern!r}",
            "unroute": "removing network request interception",
            "set_offline": f"setting browser offline mode to {offline}",
            "set_headers": "changing extra HTTP request headers",
            "set_auth": "setting HTTP authentication credentials",
            "route_from_har": f"serving routes from HAR file {har_path!r}",
        }
        if action in descriptions:
            self.policy.guard("network", action, fp, descriptions[action])

        async with self._lock:
            page = await self._active_page_locked()
            context = page.context
            try:
                if action == "requests_list":
                    entries = list(self._request_entries.values())
                    if url_pattern:
                        entries = [
                            entry
                            for entry in entries
                            if self._url_matches(entry["url"], url_pattern, use_regex)
                        ]
                    if method:
                        entries = [
                            entry
                            for entry in entries
                            if entry["method"].upper() == method.upper()
                        ]
                    if resource_type:
                        entries = [
                            entry
                            for entry in entries
                            if entry["resource_type"].lower() == resource_type.lower()
                        ]
                    if limit is not None:
                        entries = entries[-max(1, min(limit, 200)) :]
                    return {
                        "requests": [
                            {
                                "id": entry["id"],
                                "method": entry["method"],
                                "url": entry["url"],
                                "resource_type": entry["resource_type"],
                                "status": entry["status"],
                                "failure": entry["failure"],
                            }
                            for entry in entries
                        ]
                    }
                if action == "response_body":
                    entry = self._find_request_entry(
                        index=index,
                        url_pattern=url_pattern,
                        use_regex=use_regex,
                    )
                    response = entry.get("response")
                    if response is None:
                        raise BrowserError(
                            "That request has no captured response body."
                        )
                    raw = await response.body()
                    text, truncated = self._cap_text(
                        raw.decode("utf-8", errors="replace")
                    )
                    return {
                        "id": entry["id"],
                        "url": entry["url"],
                        "status": entry["status"],
                        "body": text,
                        "truncated": truncated,
                    }
                if action in {"wait_request", "wait_response"}:
                    pattern: Any = url_pattern
                    if use_regex and pattern:
                        pattern = re.compile(pattern)
                    if not pattern:
                        predicate = lambda item: True  # noqa: E731
                        pattern = predicate
                    if action == "wait_request":
                        async with page.expect_request(
                            pattern, timeout=timeout
                        ) as info:
                            request = await info.value
                        return {
                            "method": request.method,
                            "url": request.url,
                            "resource_type": request.resource_type,
                        }
                    async with page.expect_response(pattern, timeout=timeout) as info:
                        response = await info.value
                    return {"url": response.url, "status": response.status}
                if action == "route_abort":
                    await self._add_route_locked(
                        context,
                        url_pattern=url_pattern,
                        use_regex=use_regex,
                        mode="abort",
                        error_code=error_code,
                    )
                    return {"action": action, "route": url_pattern, "installed": True}
                if action == "route_fulfill":
                    await self._add_route_locked(
                        context,
                        url_pattern=url_pattern,
                        use_regex=use_regex,
                        mode="fulfill",
                        status=status if status is not None else 200,
                        body=body if body is not None else "",
                        content_type=content_type or "text/plain",
                        headers=headers,
                    )
                    return {"action": action, "route": url_pattern, "installed": True}
                if action == "route_continue":
                    await self._add_route_locked(
                        context,
                        url_pattern=url_pattern,
                        use_regex=use_regex,
                        mode="continue",
                        headers=headers,
                    )
                    return {"action": action, "route": url_pattern, "installed": True}
                if action == "unroute":
                    removed = await self._remove_routes_locked(
                        context, url_pattern=url_pattern
                    )
                    return {"action": action, "removed": removed}
                if action == "set_offline":
                    if offline is None:
                        raise BrowserError("offline (true/false) is required.")
                    await context.set_offline(offline)
                    return {"action": action, "offline": offline}
                if action == "set_headers":
                    if headers is None:
                        raise BrowserError("headers are required.")
                    await context.set_extra_http_headers(headers)
                    return {"action": action, "headers": list(headers)}
                if action == "set_auth":
                    await context.set_http_credentials(credentials or None)
                    return {"action": action, "configured": bool(credentials)}
                if action == "route_from_har":
                    if not har_path:
                        raise BrowserError("har_path is required.")
                    har = self.policy.resolve_artifact_path(
                        har_path, default_stem="archive", suffix=".har"
                    )
                    if not har.exists():
                        raise BrowserError("That HAR file does not exist.")
                    pattern = (
                        re.compile(url_pattern)
                        if use_regex and url_pattern
                        else url_pattern
                    )
                    await context.route_from_har(har=str(har), url=pattern)
                    return {"action": action, "har_path": str(har)}
            except BrowserError:
                raise
            except PlaywrightTimeoutError as exc:
                raise BrowserError(
                    f"The network wait timed out after {timeout} ms."
                ) from exc
            except Exception as exc:
                raise BrowserError(f"The network action failed: {exc}") from exc
        raise BrowserError("Unhandled network action.")

    @staticmethod
    def _url_matches(url: str, pattern: str, use_regex: bool) -> bool:
        if use_regex:
            return re.search(pattern, url) is not None
        return pattern in url

    def _find_request_entry(
        self,
        *,
        index: int | None,
        url_pattern: str | None,
        use_regex: bool,
    ) -> dict[str, Any]:
        entries = list(self._request_entries.values())
        if index is not None:
            entry = self._request_entries.get(index)
            if entry is None:
                raise BrowserError(f"No request with id {index} was captured.")
            return entry
        if url_pattern:
            entries = [
                entry
                for entry in entries
                if self._url_matches(entry["url"], url_pattern, use_regex)
            ]
        if not entries:
            raise BrowserError("No captured request matched.")
        return entries[-1]

    async def _add_route_locked(
        self,
        context: BrowserContext,
        *,
        url_pattern: str | None,
        use_regex: bool,
        mode: str,
        status: int = 200,
        body: str = "",
        content_type: str = "text/plain",
        headers: dict[str, str] | None = None,
        error_code: str | None = None,
    ) -> None:
        if not url_pattern:
            url_pattern = "**/*"
        pattern: Any = re.compile(url_pattern) if use_regex else url_pattern

        async def handler(route: Any) -> None:
            try:
                if mode == "abort":
                    await route.abort(error_code)
                elif mode == "fulfill":
                    await route.fulfill(
                        status=status,
                        body=body,
                        content_type=content_type,
                        headers=headers,
                    )
                else:
                    await route.continue_(headers=headers)
            except Exception:
                with contextlib.suppress(Exception):
                    await route.continue_()

        await context.route(pattern, handler)
        self._routes.append(
            {
                "context": context,
                "pattern": pattern,
                "pattern_str": url_pattern,
                "handler": handler,
            }
        )

    async def _remove_routes_locked(
        self, context: BrowserContext, *, url_pattern: str | None
    ) -> int:
        removed = 0
        remaining = []
        for entry in self._routes:
            same_context = entry["context"] is context
            matches = url_pattern is None or entry["pattern_str"] == url_pattern
            if same_context and matches:
                with contextlib.suppress(Exception):
                    await context.unroute(entry["pattern"], entry["handler"])
                removed += 1
            else:
                remaining.append(entry)
        self._routes = remaining
        return removed

    # ------------------------------------------------------------------
    # Storage
    # ------------------------------------------------------------------
    async def storage(
        self,
        action: str = "cookies_get",
        *,
        urls: list[str] | None = None,
        cookies: list[dict[str, Any]] | None = None,
        key: str | None = None,
        value: str | None = None,
        path: str | None = None,
    ) -> dict[str, Any]:
        allowed = {
            "cookies_get",
            "cookies_set",
            "cookies_clear",
            "local_get",
            "local_set",
            "local_clear",
            "session_get",
            "session_set",
            "session_clear",
            "state_save",
            "state_load",
            "clear_all",
        }
        if action not in allowed:
            raise BrowserError(
                "Unknown storage action. Use cookies_get, cookies_set, cookies_clear, "
                "local_get, local_set, local_clear, session_get, session_set, "
                "session_clear, state_save, state_load, or clear_all."
            )
        fp = fingerprint(
            urls=urls,
            cookies=cookies,
            key=key,
            value=value,
            path=path,
        )
        if action in {
            "cookies_set",
            "cookies_clear",
            "local_set",
            "local_clear",
            "session_set",
            "session_clear",
            "state_save",
            "state_load",
            "clear_all",
        }:
            self.policy.guard(
                "storage", action, fp, f"browser storage action: {action}"
            )

        async with self._lock:
            self._raise_pending_dialog()
            page = await self._active_page_locked()
            context = page.context
            try:
                if action == "cookies_get":
                    cookies_found = await context.cookies(urls=urls)
                    return {"cookies": cookies_found}
                if action == "cookies_set":
                    if not cookies:
                        raise BrowserError("cookies are required.")
                    await context.add_cookies(cookies)  # type: ignore[arg-type]
                    return {"action": action, "count": len(cookies)}
                if action == "cookies_clear":
                    await context.clear_cookies()
                    return {"action": action, "cleared": True}
                if action in {"local_get", "session_get"}:
                    area = "localStorage" if action == "local_get" else "sessionStorage"
                    if key is None:
                        result = await page.evaluate(
                            f"() => Object.fromEntries(Object.entries({area}))"
                        )
                        return {"storage": area, "entries": result}
                    result = await page.evaluate(f"k => {area}.getItem(k)", key)
                    return {"storage": area, "key": key, "value": result}
                if action in {"local_set", "session_set"}:
                    area = "localStorage" if action == "local_set" else "sessionStorage"
                    if key is None or value is None:
                        raise BrowserError("key and value are required.")
                    await page.evaluate(
                        f"([k, v]) => {{ {area}.setItem(k, v); return v; }}",
                        [key, value],
                    )
                    return {"storage": area, "key": key, "set": True}
                if action in {"local_clear", "session_clear"}:
                    area = (
                        "localStorage" if action == "local_clear" else "sessionStorage"
                    )
                    await page.evaluate(f"() => {area}.clear()")
                    return {"storage": area, "cleared": True}
                if action == "state_save":
                    target_path = self.policy.resolve_artifact_path(
                        path, default_stem="storage-state", suffix=".json"
                    )
                    await context.storage_state(path=str(target_path))
                    return {
                        "action": action,
                        "path": str(target_path),
                        "bytes": target_path.stat().st_size,
                    }
                if action == "state_load":
                    if not path:
                        raise BrowserError("path is required for state_load.")
                    source = self.policy.resolve_artifact_path(
                        path, default_stem="storage-state", suffix=".json"
                    )
                    if not source.exists():
                        raise BrowserError("That storage state file does not exist.")
                    new_page = await self._create_context_locked(
                        {"storage_state": str(source)}
                    )
                    return {
                        "action": action,
                        "path": str(source),
                        **(await self._page_summary(new_page)),
                    }
                if action == "clear_all":
                    await context.clear_cookies()
                    await page.evaluate(
                        "() => { localStorage.clear(); sessionStorage.clear(); }"
                    )
                    return {"action": action, "cleared": True}
            except BrowserError:
                raise
            except Exception as exc:
                raise BrowserError(f"The storage action failed: {exc}") from exc
        raise BrowserError("Unhandled storage action.")

    # ------------------------------------------------------------------
    # Emulation
    # ------------------------------------------------------------------
    async def emulate(
        self,
        action: str = "viewport",
        *,
        width: int | None = None,
        height: int | None = None,
        color_scheme: str | None = None,
        reduced_motion: str | None = None,
        media: str | None = None,
        forced_colors: str | None = None,
        latitude: float | None = None,
        longitude: float | None = None,
        accuracy: float | None = None,
        permissions: list[str] | None = None,
        origin: str | None = None,
        tick_ms: int | None = None,
        fixed_time: str | None = None,
        device_name: str | None = None,
        locale: str | None = None,
        timezone_id: str | None = None,
        user_agent: str | None = None,
    ) -> dict[str, Any]:
        allowed = {
            "viewport",
            "media",
            "geolocation",
            "permissions_grant",
            "permissions_revoke",
            "permissions_clear",
            "clock_install",
            "clock_fast_forward",
            "clock_pause",
            "clock_pause_at",
            "clock_resume",
            "clock_run_for",
            "clock_set_fixed_time",
            "clock_set_system_time",
            "device",
            "locale",
            "timezone",
            "user_agent",
        }
        if action not in allowed:
            raise BrowserError(
                "Unknown emulate action. Use viewport, media, geolocation, "
                "permissions_grant, permissions_revoke, permissions_clear, "
                "clock_install, clock_fast_forward, clock_pause, clock_resume, "
                "clock_run_for, clock_set_fixed_time, clock_set_system_time, "
                "device, locale, timezone, or user_agent."
            )
        if action == "permissions_revoke":
            action = "permissions_clear"
        elif action == "clock_pause":
            action = "clock_pause_at"
        fp = fingerprint(
            width=width,
            height=height,
            color_scheme=color_scheme,
            reduced_motion=reduced_motion,
            media=media,
            forced_colors=forced_colors,
            latitude=latitude,
            longitude=longitude,
            permissions=permissions,
            tick_ms=tick_ms,
            fixed_time=fixed_time,
            device_name=device_name,
            locale=locale,
            timezone_id=timezone_id,
            user_agent=user_agent,
        )
        if action in {
            "geolocation",
            "permissions_grant",
            "permissions_clear",
            "clock_install",
            "clock_fast_forward",
            "clock_pause_at",
            "clock_resume",
            "clock_run_for",
            "clock_set_fixed_time",
            "clock_set_system_time",
            "device",
            "locale",
            "timezone",
            "user_agent",
        }:
            self.policy.guard("emulate", action, fp, f"browser emulation: {action}")

        async with self._lock:
            page = await self._active_page_locked()
            context = page.context
            try:
                if action == "viewport":
                    if width is None or height is None:
                        raise BrowserError("width and height are required.")
                    await page.set_viewport_size({"width": width, "height": height})
                    return {"action": action, "width": width, "height": height}
                if action == "media":
                    kwargs: dict[str, Any] = {}
                    for name, val in (
                        ("color_scheme", color_scheme),
                        ("reduced_motion", reduced_motion),
                        ("media", media),
                        ("forced_colors", forced_colors),
                    ):
                        if val is not None:
                            if val == "null":
                                val = None
                            kwargs[name] = val
                    await page.emulate_media(**kwargs)
                    return {"action": action, **kwargs}
                if action == "geolocation":
                    if latitude is None or longitude is None:
                        await context.set_geolocation(None)
                        return {"action": action, "geolocation": None}
                    geo: dict[str, float] = {
                        "latitude": latitude,
                        "longitude": longitude,
                    }
                    if accuracy is not None:
                        geo["accuracy"] = accuracy
                    await context.set_geolocation(geo)
                    return {"action": action, "geolocation": geo}
                if action == "permissions_grant":
                    if not permissions:
                        raise BrowserError("permissions list is required.")
                    await context.grant_permissions(permissions, origin=origin)
                    return {"action": action, "permissions": permissions}
                if action == "permissions_clear":
                    await context.clear_permissions()
                    return {"action": action, "cleared": True}
                if action.startswith("clock_"):
                    clock = page.clock
                    if action == "clock_install":
                        await clock.install(time=fixed_time)
                    elif action == "clock_fast_forward":
                        if tick_ms is None:
                            raise BrowserError("tick_ms is required.")
                        await clock.fast_forward(tick_ms)
                    elif action == "clock_pause_at":
                        if fixed_time is None:
                            raise BrowserError("fixed_time is required.")
                        await clock.pause_at(fixed_time)
                    elif action == "clock_resume":
                        await clock.resume()
                    elif action == "clock_run_for":
                        if tick_ms is None:
                            raise BrowserError("tick_ms is required.")
                        await clock.run_for(tick_ms)
                    elif action == "clock_set_fixed_time":
                        if fixed_time is None:
                            raise BrowserError("fixed_time is required.")
                        await clock.set_fixed_time(fixed_time)
                    else:
                        if fixed_time is None:
                            raise BrowserError("fixed_time is required.")
                        await clock.set_system_time(fixed_time)
                    return {"action": action}
                if action == "device":
                    if not device_name:
                        raise BrowserError("device_name is required.")
                    devices = self._playwright.devices if self._playwright else {}
                    if device_name not in devices:
                        raise BrowserError(
                            f"Unknown device {device_name!r}. Use a Playwright "
                            "device name such as 'iPhone 13'."
                        )
                    new_page = await self._create_context_locked(
                        dict(devices[device_name])
                    )
                    return {
                        "action": action,
                        "device": device_name,
                        **(await self._page_summary(new_page)),
                    }
                if action == "locale":
                    if not locale:
                        raise BrowserError("locale is required.")
                    new_page = await self._create_context_locked({"locale": locale})
                    return {
                        "action": action,
                        "locale": locale,
                        **(await self._page_summary(new_page)),
                    }
                if action == "timezone":
                    if not timezone_id:
                        raise BrowserError("timezone_id is required.")
                    new_page = await self._create_context_locked(
                        {"timezone_id": timezone_id}
                    )
                    return {
                        "action": action,
                        "timezone_id": timezone_id,
                        **(await self._page_summary(new_page)),
                    }
                if action == "user_agent":
                    if not user_agent:
                        raise BrowserError("user_agent is required.")
                    new_page = await self._create_context_locked(
                        {"user_agent": user_agent}
                    )
                    return {
                        "action": action,
                        "user_agent": user_agent,
                        **(await self._page_summary(new_page)),
                    }
            except BrowserError:
                raise
            except Exception as exc:
                raise BrowserError(f"The emulation action failed: {exc}") from exc
        raise BrowserError("Unhandled emulation action.")

    # ------------------------------------------------------------------
    # Session/context management
    # ------------------------------------------------------------------
    async def session(
        self,
        action: str = "status",
        *,
        browser_type: str | None = None,
        options: dict[str, Any] | None = None,
        index: int | None = None,
        url: str | None = None,
        path: str | None = None,
        method: str | None = None,
        params: dict[str, Any] | None = None,
        screenshots: bool = True,
        snapshots: bool = True,
        sources: bool = True,
    ) -> dict[str, Any]:
        allowed = {
            "start",
            "close",
            "restart",
            "status",
            "new_context",
            "list_contexts",
            "close_context",
            "new_page",
            "browser_launch",
            "trace_start",
            "trace_stop",
            "cdp_send",
        }
        if action not in allowed:
            raise BrowserError(
                "Unknown session action. Use start, close, restart, status, "
                "new_context, list_contexts, close_context, new_page, "
                "browser_launch, trace_start, trace_stop, or cdp_send."
            )
        if action in {
            "close",
            "restart",
            "new_context",
            "close_context",
            "browser_launch",
            "trace_stop",
            "cdp_send",
        }:
            fp = fingerprint(
                action=action,
                browser_type=browser_type,
                options=options,
                index=index,
                path=path,
                method=method,
                params=params,
            )
            self.policy.guard(
                "session", action, fp, f"browser session action: {action}"
            )

        if action == "status":
            pages = self._context_pages_locked()
            active_url = (
                self._page.url if self._page and not self._page.is_closed() else None
            )
            return {
                "running": self._browser is not None and self._browser.is_connected(),
                "browser_type": self.config.browser_type,
                "headless": self.config.headless,
                "contexts": len(self._contexts),
                "tabs": len(pages),
                "url": active_url,
                "pending_dialogs": len(self._dialogs),
                "artifacts_dir": str(self._artifacts_dir),
                "upload_dir": str(self.config.upload_dir)
                if self.config.upload_dir
                else None,
            }

        if action == "start":
            async with self._lock:
                await self._ensure_started_locked()
            return await self.session("status")

        if action == "close":
            async with self._lock:
                await self._shutdown_locked()
            return {"running": False}

        if action in {"restart", "browser_launch"}:
            if action == "browser_launch" and not browser_type:
                raise BrowserError("browser_type is required for browser_launch.")
            async with self._lock:
                await self._shutdown_locked()
                if browser_type:
                    if browser_type not in {"chromium", "firefox", "webkit"}:
                        raise BrowserError(
                            "browser_type must be chromium, firefox, or webkit."
                        )
                    self.config.browser_type = browser_type
                await self._ensure_started_locked()
            return await self.session("status")

        if action == "new_context":
            opts = dict(options or {})
            storage_state = opts.get("storage_state")
            if isinstance(storage_state, str):
                source = self.policy.resolve_artifact_path(
                    storage_state, default_stem="storage-state", suffix=".json"
                )
                if not source.exists():
                    raise BrowserError("That storage state file does not exist.")
                opts["storage_state"] = str(source)
            elif storage_state is not None and not isinstance(storage_state, dict):
                raise BrowserError("storage_state must be a file path or JSON object.")
            for key in (
                "record_video_dir",
                "downloads_path",
                "traces_dir",
            ):
                value = opts.get(key)
                if value:
                    root = self.policy.artifacts_dir()
                    candidate = Path(str(value)).expanduser()
                    if not candidate.is_absolute():
                        candidate = root / candidate
                    resolved = candidate.resolve()
                    if resolved != root and root not in resolved.parents:
                        raise BrowserError(
                            f"{key} must stay inside the browser artifacts directory."
                        )
                    resolved.mkdir(parents=True, exist_ok=True)
                    opts[key] = str(resolved)
            har_path = opts.get("record_har_path")
            if har_path:
                resolved_har = self.policy.resolve_artifact_path(
                    str(har_path), default_stem="archive", suffix=".har"
                )
                opts["record_har_path"] = str(resolved_har)
            async with self._lock:
                await self._ensure_started_locked()
                new_page = await self._create_context_locked(opts)
                summary = await self._page_summary(new_page)
            return {
                "action": action,
                "context_index": len(self._contexts) - 1,
                **summary,
            }

        if action == "list_contexts":
            async with self._lock:
                items = []
                for idx, context in enumerate(self._contexts):
                    pages = [
                        page
                        for page in self._pages
                        if page.context is context and not page.is_closed()
                    ]
                    items.append(
                        {
                            "index": idx,
                            "active": context is self._context,
                            "pages": len(pages),
                            "urls": [page.url for page in pages],
                        }
                    )
                return {"contexts": items}

        if action == "close_context":
            async with self._lock:
                if not self._contexts:
                    raise BrowserError("There are no open contexts to close.")
                if index is None:
                    target_context = self._context or self._contexts[-1]
                elif 0 <= index < len(self._contexts):
                    target_context = self._contexts[index]
                else:
                    raise BrowserError(
                        f"Context index must be between 0 and {len(self._contexts) - 1}."
                    )
                await target_context.close()
                if target_context in self._contexts:
                    self._contexts.remove(target_context)
                self._pages = [
                    p for p in self._pages if p.context is not target_context
                ]
                self._registry.clear()
                if target_context is self._context:
                    self._context = self._contexts[-1] if self._contexts else None
                    pages = self._context_pages_locked()
                    self._page = pages[-1] if pages else None
                return {
                    "closed": True,
                    "remaining_contexts": len(self._contexts),
                }

        if action == "new_page":
            target = await self._validate_url(url) if url else None
            async with self._lock:
                page = await self._active_page_locked()
                new_page = await page.context.new_page()
                self._handle_new_page(page.context, new_page)
                self._page = new_page
                if target:
                    await new_page.goto(
                        target,
                        wait_until="domcontentloaded",
                        timeout=self.config.timeout_ms,
                    )
                result = await self._page_summary(new_page)
                result["tab_index"] = self._active_tab_index_locked()
                return result

        if action in {"trace_start", "trace_stop"}:
            async with self._lock:
                page = await self._active_page_locked()
                tracing = page.context.tracing
                if action == "trace_start":
                    await tracing.start(
                        screenshots=screenshots,
                        snapshots=snapshots,
                        sources=sources,
                    )
                    self._tracing = True
                    return {"action": action, "started": True}
                target_path = self.policy.resolve_artifact_path(
                    path, default_stem="trace", suffix=".zip"
                )
                await tracing.stop(path=str(target_path))
                self._tracing = False
                return {
                    "action": action,
                    "path": str(target_path),
                    "bytes": target_path.stat().st_size,
                }

        if action == "cdp_send":
            if not self.config.allow_cdp:
                raise BrowserError(
                    "CDP access is disabled. Set PIKACHU_BROWSER_ALLOW_CDP=true to enable."
                )
            if self.config.browser_type != "chromium":
                raise BrowserError("CDP is only available for Chromium.")
            if not method:
                raise BrowserError("method is required for cdp_send.")
            async with self._lock:
                page = await self._active_page_locked()
                session = self._cdp_sessions.get(id(page))
                if session is None:
                    session = await page.context.new_cdp_session(page)
                    self._cdp_sessions[id(page)] = session
                try:
                    result = await session.send(method, params or {})
                except Exception as exc:
                    raise BrowserError(f"CDP command failed: {exc}") from exc
                capped, truncated = self._cap_text(self._jsonable(result))
                return {
                    "action": action,
                    "method": method,
                    "result": capped,
                    "truncated": truncated,
                }
        raise BrowserError("Unhandled session action.")

    # ------------------------------------------------------------------
    # Legacy convenience wrappers used by older prompts/tests
    # ------------------------------------------------------------------
    async def open_url(self, url: str) -> dict[str, Any]:
        return await self.navigate("goto", url=url)

    async def read_page(self, *, max_chars: int = 12_000) -> dict[str, Any]:
        return await self.snapshot("summary", max_chars=max_chars)

    async def inspect_page(self, *, max_chars: int = 8_000) -> dict[str, Any]:
        result = await self.snapshot(
            "interactive", max_chars=max_chars, max_elements=self.config.max_elements
        )
        elements = [
            {"index": index, **element}
            for index, element in enumerate(result.get("elements", []))
        ]
        result["elements"] = elements
        return result

    async def go_back(self) -> dict[str, Any]:
        return await self.navigate("back")

    async def take_screenshot(self) -> dict[str, Any]:
        return await self.artifact("screenshot")

    async def scroll(self, direction: Literal["up", "down"]) -> dict[str, Any]:
        return await self.mouse("scroll", direction=direction)

    async def _legacy_spec(self, target: str, *, textbox: bool = False) -> LocatorSpec:
        async with self._lock:
            page = await self._active_page_locked()
            if textbox:
                for factory, kwargs in (
                    (
                        page.get_by_role,
                        {"role": "textbox", "name": target, "exact": True},
                    ),
                    (
                        page.get_by_role,
                        {"role": "textbox", "name": target, "exact": False},
                    ),
                    (page.get_by_label, {"text": target, "exact": True}),
                    (page.get_by_label, {"text": target, "exact": False}),
                    (page.get_by_placeholder, {"text": target, "exact": True}),
                    (page.get_by_placeholder, {"text": target, "exact": False}),
                ):
                    locator = factory(**kwargs)
                    if await locator.count():
                        if "role" in kwargs:
                            return LocatorSpec(
                                role=kwargs["role"],
                                name=target,
                                exact=bool(kwargs["exact"]),
                            )
                        if "text" in kwargs:
                            if "label" in str(factory):
                                return LocatorSpec(
                                    label=target, exact=bool(kwargs["exact"])
                                )
                            return LocatorSpec(
                                placeholder=target, exact=bool(kwargs["exact"])
                            )
                normalized = target.casefold()
                if any(
                    word in normalized for word in ("search", "query", "input", "text")
                ):
                    return LocatorSpec(selector="input:visible")
                raise BrowserError(f"I could not find a text field named {target!r}.")
            for role in ("button", "link", "tab", "menuitem", "checkbox", "radio"):
                for exact in (True, False):
                    locator = page.get_by_role(role, name=target, exact=exact)
                    if await locator.count():
                        return LocatorSpec(role=role, name=target, exact=exact)
            for exact in (True, False):
                locator = page.get_by_text(target, exact=exact)
                if await locator.count():
                    return LocatorSpec(text=target, exact=exact)
            raise BrowserError(f"I could not find a visible control named {target!r}.")

    async def click_legacy(self, target: str) -> dict[str, Any]:
        spec = await self._legacy_spec(target)
        return await self.click("click", spec=spec)

    async def type_text(self, target: str, text: str) -> dict[str, Any]:
        spec = await self._legacy_spec(target, textbox=True)
        return await self.form("fill", spec=spec, value=text)

    async def press_key(self, key: str) -> dict[str, Any]:
        return await self.keyboard("press", key=key)
