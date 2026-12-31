from __future__ import annotations

import asyncio
import json
from typing import Any, Literal

from ddgs import DDGS
from livekit.agents import RunContext, function_tool
from livekit.agents.llm import ToolError
from livekit.agents.llm.tool_context import ToolFlag

from browser import BrowserManager
from browser_locators import LocatorSpec
from browser_policy import BrowserError


def _duckduckgo_text_search(query: str, max_results: int = 5) -> list[dict[str, str]]:
    query = query.strip()
    if not query:
        raise ValueError("The search query cannot be empty.")
    max_results = max(1, min(int(max_results), 8))
    rows: list[dict[str, Any]] = []
    last_error: Exception | None = None
    for backend in ("duckduckgo", "bing", "brave", "google"):
        try:
            with DDGS() as client:
                rows = client.text(query, max_results=max_results, backend=backend)
        except Exception as exc:
            last_error = exc
            continue
        if rows:
            break
    if not rows and last_error is not None:
        raise last_error
    results: list[dict[str, str]] = []
    for row in rows or []:
        results.append(
            {
                "title": str(row.get("title", ""))[:200],
                "url": str(row.get("href", ""))[:500],
                "snippet": str(row.get("body", ""))[:600],
            }
        )
    return results


class PlaywrightTools:
    """Grouped Playwright browser tools exposed to the voice agent."""

    def __init__(self, browser: BrowserManager) -> None:
        self.browser = browser

    def get_tools(self) -> list[Any]:
        from livekit.agents.llm.tool_context import find_function_tools

        return list(find_function_tools(self))

    def _spec(
        self,
        *,
        ref: str | None = None,
        role: str | None = None,
        name: str | None = None,
        text: str | None = None,
        label: str | None = None,
        placeholder: str | None = None,
        test_id: str | None = None,
        alt_text: str | None = None,
        title: str | None = None,
        selector: str | None = None,
        exact: bool = False,
        nth: str | None = None,
        has_text: str | None = None,
        frame: str | None = None,
    ) -> LocatorSpec:
        return LocatorSpec(
            ref=ref,
            role=role,
            name=name,
            text=text,
            label=label,
            placeholder=placeholder,
            test_id=test_id,
            alt_text=alt_text,
            title=title,
            selector=selector,
            exact=exact,
            nth=nth,
            has_text=has_text,
            frame=frame,
        )

    @staticmethod
    def _json_value(value: str | None, field: str) -> Any:
        if value is None or not value.strip():
            return None
        try:
            return json.loads(value)
        except (TypeError, ValueError) as exc:
            raise ToolError(f"{field} must be valid JSON: {exc}") from exc

    @staticmethod
    def _json_object(value: str | None, field: str) -> dict[str, Any]:
        parsed = PlaywrightTools._json_value(value, field)
        if parsed is None:
            return {}
        if not isinstance(parsed, dict):
            raise ToolError(f"{field} must be a JSON object.")
        return parsed

    async def _guard(self, awaitable: Any) -> Any:
        try:
            return await awaitable
        except BrowserError as exc:
            raise ToolError(str(exc)) from exc

    @function_tool(flags=ToolFlag.CANCELLABLE)
    async def browser_navigate(
        self,
        context: RunContext,
        action: Literal[
            "goto", "back", "forward", "reload", "wait_for_load_state"
        ] = "goto",
        url: str | None = None,
        wait_until: str | None = None,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        """Navigate the active browser tab, go back, go forward, reload, or wait for a load state. Actions: goto (requires url), back, forward, reload, wait_for_load_state. Only complete http or https URLs are allowed."""
        return await self._guard(
            self.browser.navigate(
                action,
                url=url,
                wait_until=wait_until,
                timeout_ms=timeout_ms,
            )
        )

    @function_tool()
    async def browser_tabs(
        self,
        context: RunContext,
        action: Literal[
            "list",
            "new",
            "switch",
            "close",
            "close_all",
            "close_all_except",
            "bring_to_front",
        ] = "list",
        index: int | None = None,
        url: str | None = None,
    ) -> dict[str, Any]:
        """Manage browser tabs. Actions: list all tabs with their indexes, new (opens a tab and optionally navigates to url), switch (by index), close (by index, defaults to active), close_all, close_all_except (keeps index or active tab), bring_to_front."""
        return await self._guard(self.browser.tabs(action, index=index, url=url))

    @function_tool()
    async def browser_snapshot(
        self,
        context: RunContext,
        mode: Literal["summary", "interactive", "aria"] = "interactive",
        max_chars: int | None = None,
        max_elements: int | None = None,
        include_text: bool = True,
    ) -> dict[str, Any]:
        """Inspect the current page before acting. Modes: summary (URL, title, readable text), interactive (adds visible controls with element refs e1, e2... for click/form actions), aria (ARIA accessibility snapshot). Prefer interactive snapshots before clicking or typing."""
        return await self._guard(
            self.browser.snapshot(
                mode,
                max_chars=max_chars,
                max_elements=max_elements,
                include_text=include_text,
            )
        )

    @function_tool()
    async def browser_query(
        self,
        context: RunContext,
        action: Literal[
            "count",
            "text",
            "text_content",
            "html",
            "outer_html",
            "attribute",
            "input_value",
            "box",
            "is_visible",
            "is_enabled",
            "is_checked",
            "is_editable",
            "title",
            "url",
            "content",
            "frames",
        ] = "count",
        ref: str | None = None,
        role: str | None = None,
        name: str | None = None,
        text: str | None = None,
        label: str | None = None,
        placeholder: str | None = None,
        test_id: str | None = None,
        alt_text: str | None = None,
        title: str | None = None,
        selector: str | None = None,
        exact: bool = False,
        nth: str | None = None,
        has_text: str | None = None,
        frame: str | None = None,
        attribute: str | None = None,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        """Read information from the page or an element without changing it. Actions: count, text, text_content, html, outer_html, attribute (requires attribute), input_value, box, is_visible, is_enabled, is_checked, is_editable, title, url, content, frames. Locator fields: ref alone, or one of role (+ name), text, label, placeholder, test_id, alt_text, title, selector; optional exact, nth, has_text, frame."""
        if not (
            ref
            or role
            or text
            or label
            or placeholder
            or test_id
            or alt_text
            or title
            or selector
        ):
            spec = None
        else:
            spec = self._spec(
                ref=ref,
                role=role,
                name=name,
                text=text,
                label=label,
                placeholder=placeholder,
                test_id=test_id,
                alt_text=alt_text,
                title=title,
                selector=selector,
                exact=exact,
                nth=nth,
                has_text=has_text,
                frame=frame,
            )
        return await self._guard(
            self.browser.query(
                action,
                spec=spec,
                attribute=attribute,
                timeout_ms=timeout_ms,
            )
        )

    @function_tool(flags=ToolFlag.CANCELLABLE)
    async def browser_click(
        self,
        context: RunContext,
        action: Literal[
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
        ] = "click",
        ref: str | None = None,
        role: str | None = None,
        name: str | None = None,
        text: str | None = None,
        label: str | None = None,
        placeholder: str | None = None,
        test_id: str | None = None,
        alt_text: str | None = None,
        title: str | None = None,
        selector: str | None = None,
        exact: bool = False,
        nth: str | None = None,
        has_text: str | None = None,
        frame: str | None = None,
        modifiers: list[str] | None = None,
        button: str | None = None,
        click_count: int | None = None,
        position_x: float | None = None,
        position_y: float | None = None,
        force: bool = False,
        timeout_ms: int | None = None,
        event_name: str | None = None,
        event_init_json: str | None = None,
    ) -> dict[str, Any]:
        """Click or interact with an element. Actions: click, double_click, right_click, tap, hover, check, uncheck, focus, blur, dispatch_event (requires event_name). Consequential clicks require user confirmation first via browser_confirm. Locator fields: ref alone, or one of role (+ name), text, label, placeholder, test_id, alt_text, title, selector; optional exact, nth, has_text, frame."""
        spec = self._spec(
            ref=ref,
            role=role,
            name=name,
            text=text,
            label=label,
            placeholder=placeholder,
            test_id=test_id,
            alt_text=alt_text,
            title=title,
            selector=selector,
            exact=exact,
            nth=nth,
            has_text=has_text,
            frame=frame,
        )
        event_init = self._json_value(event_init_json, "event_init_json")
        if event_init is not None and not isinstance(event_init, dict):
            raise ToolError("event_init_json must be a JSON object.")
        position = None
        if position_x is not None and position_y is not None:
            position = {"x": position_x, "y": position_y}
        return await self._guard(
            self.browser.click(
                action,
                spec=spec,
                modifiers=modifiers,
                button=button,
                click_count=click_count,
                position=position,
                force=force,
                timeout_ms=timeout_ms,
                event_name=event_name,
                event_init=event_init,
            )
        )

    @function_tool()
    async def browser_form(
        self,
        context: RunContext,
        action: Literal[
            "fill",
            "type",
            "press_sequentially",
            "clear",
            "select_option",
            "upload_file",
        ] = "fill",
        ref: str | None = None,
        role: str | None = None,
        name: str | None = None,
        text: str | None = None,
        label: str | None = None,
        placeholder: str | None = None,
        test_id: str | None = None,
        alt_text: str | None = None,
        title: str | None = None,
        selector: str | None = None,
        exact: bool = False,
        nth: str | None = None,
        has_text: str | None = None,
        frame: str | None = None,
        value: str | None = None,
        option_label: str | None = None,
        option_index: int | None = None,
        paths: list[str] | None = None,
        delay: int | None = None,
        force: bool = False,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        """Fill or change a form control. Actions: fill (replace text with value), clear, type or press_sequentially (type value character by character), select_option (by value, option_label, or option_index), upload_file (requires paths). Password fields and uploads require user confirmation via browser_confirm. Locator fields: ref alone, or one of role (+ name), text, label, placeholder, test_id, alt_text, title, selector; optional exact, nth, has_text, frame."""
        spec = self._spec(
            ref=ref,
            role=role,
            name=name,
            text=text,
            label=label,
            placeholder=placeholder,
            test_id=test_id,
            alt_text=alt_text,
            title=title,
            selector=selector,
            exact=exact,
            nth=nth,
            has_text=has_text,
            frame=frame,
        )
        return await self._guard(
            self.browser.form(
                action,
                spec=spec,
                value=value,
                option_label=option_label,
                option_index=option_index,
                paths=paths,
                delay=delay,
                force=force,
                timeout_ms=timeout_ms,
            )
        )

    @function_tool()
    async def browser_keyboard(
        self,
        context: RunContext,
        action: Literal["press", "key_down", "key_up", "insert_text"] = "press",
        key: str | None = None,
        text: str | None = None,
    ) -> dict[str, Any]:
        """Use the keyboard on the focused element. Actions: press (for example Enter, Control+A), key_down, key_up, insert_text (requires text)."""
        return await self._guard(self.browser.keyboard(action, key=key, text=text))

    @function_tool()
    async def browser_mouse(
        self,
        context: RunContext,
        action: Literal[
            "move",
            "down",
            "up",
            "wheel",
            "scroll",
            "scroll_into_view",
            "drag_and_drop",
        ] = "scroll",
        ref: str | None = None,
        role: str | None = None,
        name: str | None = None,
        text: str | None = None,
        label: str | None = None,
        placeholder: str | None = None,
        test_id: str | None = None,
        alt_text: str | None = None,
        title: str | None = None,
        selector: str | None = None,
        exact: bool = False,
        nth: str | None = None,
        has_text: str | None = None,
        frame: str | None = None,
        target_ref: str | None = None,
        target_selector: str | None = None,
        target_text: str | None = None,
        target_role: str | None = None,
        target_name: str | None = None,
        x: float | None = None,
        y: float | None = None,
        delta_x: float = 0,
        delta_y: float = 0,
        button: str = "left",
        click_count: int = 1,
        direction: str | None = None,
        amount: float | None = None,
    ) -> dict[str, Any]:
        """Control scrolling and mouse actions. Actions: scroll (direction up/down/left/right), wheel (delta_x, delta_y), move (x, y), down, up, scroll_into_view (uses locator fields), drag_and_drop (source via locator fields, target via target_ref, target_selector, target_text, target_role, and target_name). Locator fields: ref alone, or one of role (+ name), text, label, placeholder, test_id, alt_text, title, selector; optional exact, nth, has_text, frame."""
        spec = (
            self._spec(
                ref=ref,
                role=role,
                name=name,
                text=text,
                label=label,
                placeholder=placeholder,
                test_id=test_id,
                alt_text=alt_text,
                title=title,
                selector=selector,
                exact=exact,
                nth=nth,
                has_text=has_text,
                frame=frame,
            )
            if (
                ref
                or role
                or text
                or label
                or placeholder
                or test_id
                or alt_text
                or title
                or selector
            )
            else None
        )
        target_spec = (
            self._spec(
                ref=target_ref,
                selector=target_selector,
                text=target_text,
                role=target_role,
                name=target_name,
            )
            if (target_ref or target_selector or target_text or target_role)
            else None
        )
        return await self._guard(
            self.browser.mouse(
                action,
                x=x,
                y=y,
                delta_x=delta_x,
                delta_y=delta_y,
                button=button,
                click_count=click_count,
                direction=direction,
                amount=amount,
                spec=spec,
                target_spec=target_spec,
            )
        )

    @function_tool(flags=ToolFlag.CANCELLABLE)
    async def browser_wait(
        self,
        context: RunContext,
        action: Literal[
            "selector",
            "function",
            "url",
            "load_state",
            "timeout",
            "request",
            "response",
            "expect",
        ] = "selector",
        ref: str | None = None,
        role: str | None = None,
        name: str | None = None,
        text: str | None = None,
        label: str | None = None,
        placeholder: str | None = None,
        test_id: str | None = None,
        alt_text: str | None = None,
        title: str | None = None,
        selector: str | None = None,
        exact: bool = False,
        nth: str | None = None,
        has_text: str | None = None,
        frame: str | None = None,
        state: str | None = None,
        expression: str | None = None,
        arg_json: str | None = None,
        url: str | None = None,
        url_matches: str | None = None,
        use_regex: bool = False,
        timeout_ms: int | None = None,
        expectation: str | None = None,
        expected_value: str | None = None,
        attribute_name: str | None = None,
    ) -> dict[str, Any]:
        """Wait for page conditions or assert state. Actions: selector (locator + state attached/detached/visible/hidden), function (JavaScript expression, requires confirmation), url, load_state, timeout (milliseconds), request, response, expect (expectation visible/hidden/enabled/disabled/checked/editable/text/contain_text/value/count/attribute/class/url/title with expected_value). Locator fields: ref alone, or one of role (+ name), text, label, placeholder, test_id, alt_text, title, selector; optional exact, nth, has_text, frame."""
        spec = (
            self._spec(
                ref=ref,
                role=role,
                name=name,
                text=text,
                label=label,
                placeholder=placeholder,
                test_id=test_id,
                alt_text=alt_text,
                title=title,
                selector=selector,
                exact=exact,
                nth=nth,
                has_text=has_text,
                frame=frame,
            )
            if (
                ref
                or role
                or text
                or label
                or placeholder
                or test_id
                or alt_text
                or title
                or selector
            )
            else None
        )
        arg = self._json_value(arg_json, "arg_json")
        return await self._guard(
            self.browser.wait(
                action,
                spec=spec,
                state=state,
                expression=expression,
                arg=arg,
                url=url,
                url_matches=url_matches,
                use_regex=use_regex,
                timeout_ms=timeout_ms,
                expectation=expectation,
                expected_value=expected_value,
                attribute_name=attribute_name,
            )
        )

    @function_tool()
    async def browser_evaluate(
        self,
        context: RunContext,
        action: Literal[
            "evaluate", "evaluate_all", "add_script_tag", "add_style_tag"
        ] = "evaluate",
        expression: str | None = None,
        ref: str | None = None,
        role: str | None = None,
        name: str | None = None,
        text: str | None = None,
        label: str | None = None,
        placeholder: str | None = None,
        test_id: str | None = None,
        alt_text: str | None = None,
        title: str | None = None,
        selector: str | None = None,
        exact: bool = False,
        nth: str | None = None,
        has_text: str | None = None,
        frame: str | None = None,
        arg_json: str | None = None,
        all_elements: bool = False,
        url: str | None = None,
        content: str | None = None,
    ) -> dict[str, Any]:
        """Run JavaScript in the page or on an element, or add a script/style tag. Actions: evaluate, evaluate_all (or all_elements=true), add_script_tag and add_style_tag (url or content). Requires user confirmation via browser_confirm. Locator fields: ref alone, or one of role (+ name), text, label, placeholder, test_id, alt_text, title, selector; optional exact, nth, has_text, frame."""
        spec = (
            self._spec(
                ref=ref,
                role=role,
                name=name,
                text=text,
                label=label,
                placeholder=placeholder,
                test_id=test_id,
                alt_text=alt_text,
                title=title,
                selector=selector,
                exact=exact,
                nth=nth,
                has_text=has_text,
                frame=frame,
            )
            if (
                ref
                or role
                or text
                or label
                or placeholder
                or test_id
                or alt_text
                or title
                or selector
            )
            else None
        )
        arg = self._json_value(arg_json, "arg_json")
        return await self._guard(
            self.browser.evaluate(
                action,
                expression=expression,
                spec=spec,
                arg=arg,
                all_elements=all_elements,
                url=url,
                content=content,
            )
        )

    @function_tool()
    async def browser_artifact(
        self,
        context: RunContext,
        action: Literal[
            "screenshot",
            "pdf",
            "downloads_list",
            "download_wait",
            "download_save",
        ] = "screenshot",
        ref: str | None = None,
        role: str | None = None,
        name: str | None = None,
        text: str | None = None,
        label: str | None = None,
        placeholder: str | None = None,
        test_id: str | None = None,
        alt_text: str | None = None,
        title: str | None = None,
        selector: str | None = None,
        exact: bool = False,
        nth: str | None = None,
        has_text: str | None = None,
        frame: str | None = None,
        full_page: bool = False,
        path: str | None = None,
        landscape: bool = False,
        index: int | None = None,
        timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        """Capture or manage downloaded files. Actions: screenshot (page or element via locator fields; full_page optional), pdf (requires confirmation), downloads_list, download_wait (wait for a download, optional index), download_save (optional index; requires confirmation). Files are saved in the browser artifacts directory. Locator fields: ref alone, or one of role (+ name), text, label, placeholder, test_id, alt_text, title, selector; optional exact, nth, has_text, frame."""
        spec = (
            self._spec(
                ref=ref,
                role=role,
                name=name,
                text=text,
                label=label,
                placeholder=placeholder,
                test_id=test_id,
                alt_text=alt_text,
                title=title,
                selector=selector,
                exact=exact,
                nth=nth,
                has_text=has_text,
                frame=frame,
            )
            if (
                ref
                or role
                or text
                or label
                or placeholder
                or test_id
                or alt_text
                or title
                or selector
            )
            else None
        )
        return await self._guard(
            self.browser.artifact(
                action,
                spec=spec,
                full_page=full_page,
                path=path,
                landscape=landscape,
                index=index,
                timeout_ms=timeout_ms,
            )
        )

    @function_tool()
    async def browser_dialog(
        self,
        context: RunContext,
        action: Literal["list", "status", "accept", "dismiss"] = "list",
        pending_id: str | None = None,
        prompt_text: str | None = None,
    ) -> dict[str, Any]:
        """Inspect or handle JavaScript browser dialogs (alert, confirm, prompt, beforeunload). Actions: list, status, accept (optional prompt_text), dismiss. Accept requires user confirmation via browser_confirm."""
        return await self._guard(
            self.browser.dialog(action, pending_id=pending_id, prompt_text=prompt_text)
        )

    @function_tool()
    async def browser_network(
        self,
        context: RunContext,
        action: Literal[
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
        ] = "requests_list",
        url_pattern: str | None = None,
        method: str | None = None,
        resource_type: str | None = None,
        limit: int | None = None,
        index: int | None = None,
        status: int | None = None,
        body: str | None = None,
        content_type: str | None = None,
        headers_json: str | None = None,
        error_code: str | None = None,
        use_regex: bool = False,
        timeout_ms: int | None = None,
        offline: bool | None = None,
        credentials_json: str | None = None,
        har_path: str | None = None,
    ) -> dict[str, Any]:
        """Observe or modify network traffic. Read actions: requests_list (filter by url_pattern, method, resource_type, limit), response_body (index or url_pattern), wait_request, wait_response. Mutating actions require confirmation: route_abort, route_fulfill (status, body, content_type, headers_json), route_continue (headers_json), unroute, set_offline, set_headers (headers_json), set_auth (credentials_json), route_from_har (har_path in artifacts directory)."""
        headers = (
            self._json_object(headers_json, "headers_json")
            if headers_json is not None
            else None
        )
        credentials = (
            self._json_object(credentials_json, "credentials_json")
            if credentials_json is not None
            else None
        )
        return await self._guard(
            self.browser.network(
                action,
                url_pattern=url_pattern,
                method=method,
                resource_type=resource_type,
                limit=limit,
                index=index,
                status=status,
                body=body,
                content_type=content_type,
                headers=headers,
                error_code=error_code,
                use_regex=use_regex,
                timeout_ms=timeout_ms,
                offline=offline,
                credentials=credentials,
                har_path=har_path,
            )
        )

    @function_tool()
    async def browser_storage(
        self,
        context: RunContext,
        action: Literal[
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
        ] = "cookies_get",
        urls: list[str] | None = None,
        cookies_json: str | None = None,
        key: str | None = None,
        value: str | None = None,
        path: str | None = None,
    ) -> dict[str, Any]:
        """Read or change cookies and browser storage. Read actions: cookies_get, local_get, session_get (optional key returns all entries). Mutating actions require confirmation: cookies_set (cookies_json array), cookies_clear, local_set/session_set (key and value), local_clear, session_clear, state_save (path in artifacts directory), state_load (creates a new context from saved state), clear_all."""
        cookies = None
        if cookies_json is not None:
            parsed = self._json_value(cookies_json, "cookies_json")
            if not isinstance(parsed, list):
                raise ToolError("cookies_json must be a JSON array.")
            cookies = parsed
        return await self._guard(
            self.browser.storage(
                action,
                urls=urls,
                cookies=cookies,
                key=key,
                value=value,
                path=path,
            )
        )

    @function_tool()
    async def browser_emulate(
        self,
        context: RunContext,
        action: Literal[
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
        ] = "viewport",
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
        """Emulate browser environment settings. Actions: viewport (width, height), media (color_scheme, reduced_motion, media, forced_colors), permissions_grant/permissions_revoke/permissions_clear, geolocation, clock_install/clock_fast_forward/clock_pause/clock_resume/clock_run_for/clock_set_fixed_time/clock_set_system_time, and device/locale/timezone/user_agent (these create a new browser context). Security-sensitive actions require confirmation."""
        return await self._guard(
            self.browser.emulate(
                action,
                width=width,
                height=height,
                color_scheme=color_scheme,
                reduced_motion=reduced_motion,
                media=media,
                forced_colors=forced_colors,
                latitude=latitude,
                longitude=longitude,
                accuracy=accuracy,
                permissions=permissions,
                origin=origin,
                tick_ms=tick_ms,
                fixed_time=fixed_time,
                device_name=device_name,
                locale=locale,
                timezone_id=timezone_id,
                user_agent=user_agent,
            )
        )

    @function_tool()
    async def browser_session(
        self,
        context: RunContext,
        action: Literal[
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
        ] = "status",
        browser_type: str | None = None,
        options_json: str | None = None,
        index: int | None = None,
        url: str | None = None,
        path: str | None = None,
        method: str | None = None,
        params_json: str | None = None,
        screenshots: bool = True,
        snapshots: bool = True,
        sources: bool = True,
    ) -> dict[str, Any]:
        """Manage browser sessions, contexts, tabs, tracing and advanced Chromium debugging. Actions: status, start, close, restart, new_context (options_json), list_contexts, close_context, new_page, browser_launch (browser_type), trace_start, trace_stop (path), cdp_send (method, params_json; requires PIKACHU_BROWSER_ALLOW_CDP). Lifecycle and context actions require confirmation."""
        options = (
            self._json_object(options_json, "options_json")
            if options_json is not None
            else None
        )
        params = (
            self._json_object(params_json, "params_json")
            if params_json is not None
            else None
        )
        return await self._guard(
            self.browser.session(
                action,
                browser_type=browser_type,
                options=options,
                index=index,
                url=url,
                path=path,
                method=method,
                params=params,
                screenshots=screenshots,
                snapshots=snapshots,
                sources=sources,
            )
        )

    @function_tool()
    async def browser_confirm(
        self,
        context: RunContext,
        action: Literal["approve", "deny"] = "approve",
        pending_id: str = "",
    ) -> dict[str, Any]:
        """Approve or deny a pending high-risk browser action. Never call immediately after a confirmation-required error: first ask the user and wait for their reply. Call approve only after the user explicitly confirms, then retry the original action."""
        if not pending_id:
            raise ToolError("pending_id is required.")
        return await self._guard(
            self.browser.confirm(pending_id, approve=action == "approve")
        )

    @function_tool()
    async def search_the_web(
        self,
        context: RunContext,
        query: str,
        max_results: int = 5,
    ) -> dict[str, Any]:
        """Search DuckDuckGo for web results. Use this for every web search request, including when the user names DuckDuckGo, Google or Bing. Always call this before answering a search request, even for well-known facts. Returns titles, URLs and snippets; use browser_navigate to open a result for more detail. When the user explicitly asks to open DuckDuckGo in the browser, also use browser_navigate to open https://duckduckgo.com/?q=<query> (or https://duckduckgo.com for the home page)."""
        try:
            results = await asyncio.to_thread(
                _duckduckgo_text_search, query, max_results
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        except Exception as exc:
            raise ToolError(f"Web search failed: {exc}") from exc
        return {"query": query.strip(), "results": results}


BrowserTools = PlaywrightTools
