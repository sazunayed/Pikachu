from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import socket
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


class BrowserError(Exception):
    """A user-facing browser operation failure."""


class ConfirmationRequired(BrowserError):  # noqa: N818
    """Raised when a high-risk browser action needs explicit approval."""

    def __init__(self, pending_id: str, description: str) -> None:
        self.pending_id = pending_id
        self.description = description
        super().__init__(
            f"Confirmation required before {description}. "
            f"Pending request id: {pending_id}. Explain the action to the user, "
            "wait for explicit confirmation, then call browser_confirm with "
            f"action='approve' and pending_id='{pending_id}', and retry the exact "
            "same action."
        )


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().casefold() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        return default


def _default_upload_dir() -> Path | None:
    downloads = Path.home() / "Downloads"
    return downloads if downloads.is_dir() else None


@dataclass
class BrowserConfig:
    headless: bool = False
    timeout_ms: int = 15_000
    artifacts_dir: Path | None = None
    upload_dir: Path | None = None
    allow_private_networks: bool = False
    require_confirmation: bool = True
    allow_cdp: bool = False
    browser_type: str = "chromium"
    max_text_chars: int = 12_000
    max_elements: int = 80
    max_request_log: int = 200
    max_wait_ms: int = 30_000
    max_upload_bytes: int = 50 * 1024 * 1024

    def __post_init__(self) -> None:
        if isinstance(self.artifacts_dir, str):
            self.artifacts_dir = Path(self.artifacts_dir)
        if isinstance(self.upload_dir, str):
            self.upload_dir = Path(self.upload_dir)

    @classmethod
    def from_env(cls) -> BrowserConfig:
        artifacts = os.getenv("PIKACHU_BROWSER_ARTIFACTS_DIR")
        upload_dir_env = os.getenv("PIKACHU_BROWSER_UPLOAD_DIR")
        upload_dir = (
            Path(upload_dir_env).expanduser()
            if upload_dir_env
            else _default_upload_dir()
        )
        return cls(
            headless=_env_bool("PIKACHU_BROWSER_HEADLESS", False),
            timeout_ms=_env_int("PIKACHU_BROWSER_TIMEOUT_MS", 15_000),
            artifacts_dir=Path(artifacts).expanduser() if artifacts else None,
            upload_dir=upload_dir,
            allow_private_networks=_env_bool(
                "PIKACHU_BROWSER_ALLOW_PRIVATE_NETWORKS", False
            ),
            require_confirmation=_env_bool(
                "PIKACHU_BROWSER_REQUIRE_CONFIRMATION", True
            ),
            allow_cdp=_env_bool("PIKACHU_BROWSER_ALLOW_CDP", False),
            browser_type=os.getenv("PIKACHU_BROWSER_TYPE", "chromium"),
            max_upload_bytes=_env_int("PIKACHU_BROWSER_MAX_UPLOAD_MB", 50)
            * 1024
            * 1024,
        )


@dataclass
class _PendingAction:
    id: str
    key: str
    description: str
    expires_at: float


RISKY_ACTIONS: set[tuple[str, str]] = {
    # JavaScript and code injection
    ("evaluate", "evaluate"),
    ("evaluate", "evaluate_all"),
    ("evaluate", "add_script_tag"),
    ("evaluate", "add_style_tag"),
    ("wait", "function"),
    # Network mutation
    ("network", "route_abort"),
    ("network", "route_fulfill"),
    ("network", "route_continue"),
    ("network", "unroute"),
    ("network", "set_offline"),
    ("network", "set_headers"),
    ("network", "set_auth"),
    ("network", "route_from_har"),
    # Storage mutation
    ("storage", "cookies_set"),
    ("storage", "cookies_clear"),
    ("storage", "local_set"),
    ("storage", "local_clear"),
    ("storage", "session_set"),
    ("storage", "session_clear"),
    ("storage", "state_save"),
    ("storage", "state_load"),
    ("storage", "clear_all"),
    # Files and artifacts
    ("form", "upload_file"),
    ("artifact", "pdf"),
    ("artifact", "download_save"),
    # Dialogs
    ("dialog", "accept"),
    # Emulation/permissions with security or privacy impact
    ("emulate", "geolocation"),
    ("emulate", "permissions_grant"),
    ("emulate", "permissions_clear"),
    ("emulate", "clock_install"),
    ("emulate", "clock_fast_forward"),
    ("emulate", "clock_pause_at"),
    ("emulate", "clock_resume"),
    ("emulate", "clock_run_for"),
    ("emulate", "clock_set_fixed_time"),
    ("emulate", "clock_set_system_time"),
    ("emulate", "device"),
    ("emulate", "locale"),
    ("emulate", "timezone"),
    ("emulate", "user_agent"),
    # Browser/session lifecycle
    ("session", "close"),
    ("session", "restart"),
    ("session", "new_context"),
    ("session", "close_context"),
    ("session", "browser_launch"),
    ("session", "trace_stop"),
    ("session", "cdp_send"),
    # Low-level events
    ("click", "dispatch_event"),
}

_CONSEQUENTIAL_WORDS = {
    "buy",
    "purchase",
    "order",
    "pay",
    "checkout",
    "confirm",
    "submit",
    "send",
    "delete",
    "remove",
    "destroy",
    "cancel",
    "signin",
    "login",
    "logout",
    "accept",
    "agree",
    "allow",
    "subscribe",
    "publish",
    "share",
    "download",
    "install",
    "save",
    "apply",
    "register",
    "post",
    "tweet",
    "transfer",
}

_CONSEQUENTIAL_PHRASES = (
    "sign in",
    "log in",
    "sign out",
    "log out",
    "close account",
    "delete account",
    "place order",
    "proceed to checkout",
    "add to cart",
    "reset password",
    "change password",
)

_PASSWORD_VALUE_HINTS = ("password", "passwd", "passcode", "secret", "pin")


def fingerprint(**params: Any) -> str:
    """Build a deterministic short fingerprint for an action."""
    clean = {key: value for key, value in params.items() if value is not None}
    raw = json.dumps(clean, sort_keys=True, default=str, separators=(",", ":"))
    if len(raw) > 500:
        raw = raw[:500]
    return raw


def is_consequential_target(target: dict[str, Any]) -> bool:
    """Return True when clicking/interacting with this element may have effects."""
    tag = str(target.get("tag", "")).casefold()
    input_type = str(target.get("type", "")).casefold()
    if tag == "input" and input_type in {"submit", "image", "reset"}:
        return True
    if tag == "button" and input_type == "submit":
        return True

    parts = [
        target.get("text", ""),
        target.get("aria_label", ""),
        target.get("title", ""),
        target.get("name", ""),
        target.get("id", ""),
        target.get("value", ""),
    ]
    text = " ".join(str(part or "") for part in parts).casefold()
    words = set(re.findall(r"[a-z0-9]+", text))
    if words & _CONSEQUENTIAL_WORDS:
        return True
    return any(phrase in text for phrase in _CONSEQUENTIAL_PHRASES)


def is_password_target(target: dict[str, Any]) -> bool:
    input_type = str(target.get("type", "")).casefold()
    if input_type == "password":
        return True
    hints = " ".join(
        str(target.get(key, "") or "")
        for key in ("name", "id", "aria_label", "placeholder", "autocomplete")
    ).casefold()
    tokens = set(re.findall(r"[a-z0-9]+", hints))
    if tokens & set(_PASSWORD_VALUE_HINTS):
        return True
    return any(
        marker in token
        for token in tokens
        for marker in ("password", "passwd", "passcode")
    )


class SafetyPolicy:
    """Confirmation broker plus URL/path safety checks."""

    def __init__(self, config: BrowserConfig) -> None:
        self.config = config
        self._pending: dict[str, _PendingAction] = {}
        self._approved: dict[str, float] = {}
        self._temp_artifacts_dir: Path | None = None

    # -- risk checks -----------------------------------------------------
    def is_risky(self, category: str, action: str) -> bool:
        return (category, action) in RISKY_ACTIONS

    def guard(self, category: str, action: str, fp: str, description: str) -> None:
        if not self.config.require_confirmation or not self.is_risky(category, action):
            return
        self.guard_key(f"{category}.{action}:{fp}", description)

    def guard_key(self, key: str, description: str) -> None:
        if not self.config.require_confirmation:
            return
        now = time.monotonic()
        self._prune(now)
        expires = self._approved.get(key)
        if expires is not None and expires > now:
            self._approved.pop(key, None)
            return
        for pending in self._pending.values():
            if pending.key == key:
                raise ConfirmationRequired(pending.id, pending.description)
        pending_id = f"c{uuid.uuid4().hex[:6]}"
        self._pending[pending_id] = _PendingAction(
            id=pending_id,
            key=key,
            description=description,
            expires_at=now + 120.0,
        )
        raise ConfirmationRequired(pending_id, description)

    def confirm(self, pending_id: str, approve: bool) -> str:
        now = time.monotonic()
        self._prune(now)
        pending = self._pending.pop(pending_id, None)
        if pending is None:
            raise BrowserError(
                "That confirmation request is unknown or has expired. "
                "Ask the user again and retry the action to get a new request."
            )
        if not approve:
            return f"Denied {pending.description}."
        self._approved[pending.key] = now + 120.0
        return f"Approved {pending.description}. Retry the exact same action now."

    def invalidate(self) -> None:
        """Forget pending and unused approvals after navigation/page changes."""
        self._pending.clear()
        self._approved.clear()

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

    # -- URL validation --------------------------------------------------
    async def validate_url(self, url: str) -> str:
        if not isinstance(url, str) or not url.strip():
            raise BrowserError("A URL is required.")
        url = url.strip()
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise BrowserError(
                "Only complete http or https URLs can be opened "
                "(for example https://example.com)."
            )
        if parsed.username or parsed.password:
            raise BrowserError("URLs containing embedded credentials are not allowed.")
        host = parsed.hostname
        if not host:
            raise BrowserError("The URL has no hostname.")
        if not self.config.allow_private_networks:
            await self._reject_private_host(host)
        return url

    async def _reject_private_host(self, host: str) -> None:
        lowered = host.casefold().rstrip(".")
        if lowered == "localhost" or lowered.endswith(".localhost"):
            raise BrowserError(
                "Access to localhost/private network addresses is disabled."
            )
        try:
            ipaddress.ip_address(lowered.strip("[]"))
            addresses = [lowered.strip("[]")]
        except ValueError:
            try:
                infos = await asyncio.to_thread(
                    socket.getaddrinfo, lowered, None, type=socket.SOCK_STREAM
                )
            except OSError:
                # Unresolvable hostnames are left for the browser to report.
                return
            addresses = sorted({info[4][0] for info in infos})
        for address in addresses:
            try:
                ip = ipaddress.ip_address(address)
            except ValueError:
                continue
            if (
                ip.is_private
                or ip.is_loopback
                or ip.is_link_local
                or ip.is_reserved
                or ip.is_multicast
                or ip.is_unspecified
            ):
                raise BrowserError(
                    "Access to localhost/private network addresses is disabled."
                )

    # -- path validation -------------------------------------------------
    def artifacts_dir(self) -> Path:
        if self.config.artifacts_dir is not None:
            path = self.config.artifacts_dir.expanduser().resolve()
        else:
            if self._temp_artifacts_dir is None:
                self._temp_artifacts_dir = (
                    Path(os.getenv("TMPDIR", "/tmp"))
                    / f"pikachu-browser-{uuid.uuid4().hex[:8]}"
                )
            path = self._temp_artifacts_dir
        path.mkdir(parents=True, exist_ok=True)
        return path

    def resolve_artifact_path(
        self, name: str | None, *, default_stem: str, suffix: str
    ) -> Path:
        root = self.artifacts_dir()
        if name:
            candidate = Path(name).expanduser()
            if not candidate.is_absolute():
                candidate = root / candidate
            resolved = candidate.resolve()
        else:
            resolved = (
                root / f"{default_stem}-{uuid.uuid4().hex[:8]}{suffix}"
            ).resolve()
        if root != resolved and root not in resolved.parents:
            raise BrowserError(
                "Artifact paths must stay inside the browser artifacts directory."
            )
        resolved.parent.mkdir(parents=True, exist_ok=True)
        return resolved

    def validate_upload_path(self, path_str: str) -> Path:
        if not path_str or not path_str.strip():
            raise BrowserError("A file path is required.")
        if self.config.upload_dir is None:
            raise BrowserError(
                "File uploads are disabled. Set PIKACHU_BROWSER_UPLOAD_DIR to allow them."
            )
        root = self.config.upload_dir.expanduser().resolve()
        candidate = Path(path_str).expanduser()
        if not candidate.is_absolute():
            candidate = root / candidate
        resolved = candidate.resolve()
        if root != resolved and root not in resolved.parents:
            raise BrowserError(
                "Uploads must come from the configured browser upload directory."
            )
        if not resolved.exists():
            raise BrowserError(f"The file {resolved.name!r} does not exist.")
        if not resolved.is_file():
            raise BrowserError(f"{resolved.name!r} is not a file.")
        if resolved.stat().st_size > self.config.max_upload_bytes:
            limit_mb = self.config.max_upload_bytes // (1024 * 1024)
            raise BrowserError(
                f"{resolved.name!r} is too large to upload (limit {limit_mb} MB)."
            )
        return resolved

    @staticmethod
    def safe_filename(filename: str, fallback: str = "download") -> str:
        name = Path(filename or "").name.strip()
        name = re.sub(r"[^A-Za-z0-9._ -]", "_", name)
        name = name.strip(" .")
        return name or fallback
