from __future__ import annotations

from dataclasses import dataclass

from playwright.async_api import Frame, Locator, Page

from browser_policy import BrowserError


@dataclass
class LocatorSpec:
    ref: str | None = None
    role: str | None = None
    name: str | None = None
    text: str | None = None
    label: str | None = None
    placeholder: str | None = None
    test_id: str | None = None
    alt_text: str | None = None
    title: str | None = None
    selector: str | None = None
    exact: bool = False
    nth: str | None = None
    has_text: str | None = None
    frame: str | None = None

    def has_target(self) -> bool:
        return bool(
            self.ref
            or self.role
            or self.text
            or self.label
            or self.placeholder
            or self.test_id
            or self.alt_text
            or self.title
            or self.selector
        )


@dataclass
class _ElementRef:
    page: Page
    selector: str


class ElementRegistry:
    """Maps snapshot refs (e1, e2, ...) to the page element that produced them."""

    def __init__(self) -> None:
        self._counter = 0
        self._refs: dict[str, _ElementRef] = {}

    def next_ref(self) -> str:
        self._counter += 1
        return f"e{self._counter}"

    def register(self, page: Page, ref: str, selector: str) -> None:
        self._refs[ref] = _ElementRef(page=page, selector=selector)

    def invalidate_page(self, page: Page) -> None:
        stale = [ref for ref, entry in self._refs.items() if entry.page is page]
        for ref in stale:
            self._refs.pop(ref, None)

    def resolve(self, ref: str) -> tuple[Page, str]:
        entry = self._refs.get(ref)
        if entry is None:
            raise BrowserError(
                f"Element reference {ref!r} is not available. Take a new snapshot "
                "of the page and use the returned ref."
            )
        if entry.page.is_closed():
            self._refs.pop(ref, None)
            raise BrowserError(
                f"Element reference {ref!r} belonged to a closed tab. "
                "Switch to an open tab and take a new snapshot."
            )
        return entry.page, entry.selector

    def clear(self) -> None:
        self._refs.clear()


def resolve_frame(page: Page, frame_spec: str | None) -> Page | Frame:
    if not frame_spec:
        return page.main_frame
    frames = page.frames
    value = str(frame_spec).strip()
    if value.isdigit():
        index = int(value)
        if 0 <= index < len(frames):
            return frames[index]
        raise BrowserError(
            f"Frame index {index} does not exist; the page has {len(frames)} frames."
        )
    for frame in frames:
        if frame.name == value or frame.url == value:
            return frame
    for frame in frames:
        if value in frame.url or value in frame.name:
            return frame
    raise BrowserError(f"I could not find a frame matching {frame_spec!r}.")


def _base_locator(container: Page | Frame, spec: LocatorSpec) -> Locator:
    provided = [
        name
        for name, value in (
            ("role", spec.role),
            ("text", spec.text),
            ("label", spec.label),
            ("placeholder", spec.placeholder),
            ("test_id", spec.test_id),
            ("alt_text", spec.alt_text),
            ("title", spec.title),
            ("selector", spec.selector),
        )
        if value is not None
    ]
    if not provided:
        raise BrowserError(
            "A locator is required. Use a snapshot ref, or provide one of: "
            "role, text, label, placeholder, test_id, alt_text, title, selector."
        )
    if len(provided) > 1:
        raise BrowserError(
            "Use only one locator strategy at a time; received: " + ", ".join(provided)
        )
    if spec.name is not None and spec.role is None:
        raise BrowserError("The 'name' field can only be used together with 'role'.")

    strategy = provided[0]
    if strategy == "role":
        kwargs: dict[str, object] = {"exact": spec.exact}
        if spec.name is not None:
            kwargs["name"] = spec.name
        return container.get_by_role(spec.role, **kwargs)  # type: ignore[arg-type]
    if strategy == "text":
        return container.get_by_text(spec.text or "", exact=spec.exact)
    if strategy == "label":
        return container.get_by_label(spec.label or "", exact=spec.exact)
    if strategy == "placeholder":
        return container.get_by_placeholder(spec.placeholder or "", exact=spec.exact)
    if strategy == "test_id":
        return container.get_by_test_id(spec.test_id or "")
    if strategy == "alt_text":
        return container.get_by_alt_text(spec.alt_text or "", exact=spec.exact)
    if strategy == "title":
        return container.get_by_title(spec.title or "", exact=spec.exact)

    selector = spec.selector or ""
    if selector.startswith("//") or selector.startswith("(//"):
        selector = f"xpath={selector}"
    return container.locator(selector)


def build_locator(
    page: Page,
    spec: LocatorSpec,
    registry: ElementRegistry,
) -> tuple[Page, Locator]:
    """Resolve a locator spec against the given page or its referenced element."""
    if spec.ref:
        other_fields = [
            field
            for field, value in (
                ("role", spec.role),
                ("name", spec.name),
                ("text", spec.text),
                ("label", spec.label),
                ("placeholder", spec.placeholder),
                ("test_id", spec.test_id),
                ("alt_text", spec.alt_text),
                ("title", spec.title),
                ("selector", spec.selector),
            )
            if value is not None
        ]
        if other_fields:
            raise BrowserError(
                "Use a snapshot ref by itself, or use locator fields without a ref."
            )
        ref_page, selector = registry.resolve(spec.ref)
        return ref_page, ref_page.locator(selector)

    container = resolve_frame(page, spec.frame)
    locator = _base_locator(container, spec)
    if spec.has_text is not None:
        locator = locator.filter(has_text=spec.has_text)
    if spec.nth is not None:
        value = str(spec.nth).strip().casefold()
        if value == "first":
            locator = locator.first
        elif value == "last":
            locator = locator.last
        else:
            try:
                index = int(value)
            except ValueError as exc:
                raise BrowserError(
                    "The 'nth' field must be 'first', 'last', or a zero-based number."
                ) from exc
            if index < 0:
                raise BrowserError("The 'nth' index cannot be negative.")
            locator = locator.nth(index)
    return page, locator
