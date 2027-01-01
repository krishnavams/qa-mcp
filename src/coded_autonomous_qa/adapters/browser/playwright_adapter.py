"""Playwright engine (direct browser automation). Install with: uv sync --extra playwright
and `uv run playwright install chromium` (or set CODED_QA_BROWSER_EXECUTABLE)."""

from __future__ import annotations

import platform
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from coded_autonomous_qa.adapters.browser.base import (
    AdapterError,
    BrowserAdapter,
    CapturedFile,
    CaptureScope,
    CaseCapture,
    UrlGuard,
)
from coded_autonomous_qa.adapters.browser.semantic import CLICK_ROLES
from coded_autonomous_qa.knowledge.models import ElementTarget, EvidenceKind, StepAction


class PlaywrightAdapter(BrowserAdapter):
    engine = "playwright"
    evidence_capabilities = frozenset(
        {
            EvidenceKind.SCREENSHOT,
            EvidenceKind.VIDEO,
            EvidenceKind.PLAYWRIGHT_TRACE,
            EvidenceKind.HAR,
            EvidenceKind.CONSOLE_LOG,
            EvidenceKind.NETWORK_LOG,
            EvidenceKind.DOM_SNAPSHOT,
        }
    )

    def __init__(
        self,
        *,
        url_guard: UrlGuard,
        screenshot_dir: Path,
        browser: str = "chromium",
        executable_path: str | None = None,
        timeout_ms: int = 10_000,
        headless: bool = True,
        viewport: str = "1280x800",
    ) -> None:
        super().__init__(url_guard=url_guard, screenshot_dir=screenshot_dir, timeout_ms=timeout_ms, headless=headless)
        if browser not in ("chromium", "firefox", "webkit"):
            raise AdapterError(f"Playwright browser must be chromium, firefox or webkit (got {browser!r}).")
        self.browser_name = browser
        self.executable_path = executable_path
        w, h = (int(x) for x in viewport.lower().split("x"))
        self.viewport = {"width": w, "height": h}
        # Playwright objects: the package is optional, so they are not typed against it
        self._pw: Any = None
        self._browser: Any = None
        self._context: Any = None
        self.page: Any = None
        self._scope: CaptureScope | None = None
        self._tracing = False
        self._start_issues: list[tuple[EvidenceKind | None, str, str]] = []
        self._videos: list[Any] = []
        self._console_full: list[str] = []
        self._network_full: list[str] = []
        self._correlation: dict[str, None] = {}  # insertion-ordered set of correlation ids seen in responses

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        launch: dict[str, Any] = {"headless": self.headless}
        if self.executable_path:
            launch["executable_path"] = self.executable_path
        self._browser = getattr(self._pw, self.browser_name).launch(**launch)
        self.session_id = f"pw-{uuid.uuid4().hex[:8]}"
        self.reset()

    def reset(self) -> None:
        self._open_context()

    def _open_context(self, context_options: dict[str, Any] | None = None) -> None:
        if self._context is not None:
            self._context.close()
        self._videos, self._console_full, self._network_full, self._correlation = [], [], [], {}
        self._context = self._browser.new_context(viewport=self.viewport, **(context_options or {}))
        self._context.set_default_timeout(self.timeout_ms)
        # The guard is context-wide: it sees the main-frame navigation of EVERY page, including tabs opened by
        # target=_blank links or window.open, before the request is sent.
        self._context.route("**/*", self._route)
        self._context.on("page", self._watch)
        self.page = self._context.new_page()
        self._guard_redirects(self.page)
        self._console.clear()
        self._network.clear()

    def _watch(self, page: Any) -> None:
        if page.video is not None:
            self._videos.append(page.video)
        page.on("console", lambda m: self._console_full.append(f"{m.type}: {m.text}"))
        page.on("pageerror", lambda e: self._console_full.append(f"uncaught: {e}"))
        page.on("response", self._note_response)
        page.on("console", lambda m: self._console.append(f"{m.type}: {m.text}") if m.type == "error" else None)
        page.on("pageerror", lambda e: self._console.append(f"uncaught: {e}"))
        page.on("requestfailed", lambda r: self._network.append(f"{r.method} {r.url} ({r.failure or 'failed'})"))
        page.on(
            "response",
            lambda r: (
                self._network.append(f"{r.request.method} {r.url} -> HTTP {r.status}") if r.status >= 400 else None
            ),
        )

    def _note_response(self, response: Any) -> None:
        """Full network log line plus any correlation id the backend echoed in a response header."""
        req = response.request
        self._network_full.append(f"{req.method} {response.url} -> HTTP {response.status} ({req.resource_type})")
        if self._scope is None:
            return
        try:
            headers = response.headers
        except Exception:
            return
        for name in self._scope.correlation_headers:
            if value := headers.get(name):
                self._correlation[value[:128]] = None

    def _other_pages(self) -> list[tuple[Any, str]]:
        out = []
        for p in self._context.pages if self._context else []:
            if p is self.page or p.is_closed():
                continue
            try:
                p.wait_for_load_state("domcontentloaded", timeout=min(self.timeout_ms, 3000))
            except Exception:
                pass
            out.append((p, p.url))
        return out

    def _close_page(self, handle: Any) -> None:
        try:
            handle.close()
        except Exception:
            pass

    def _guard_redirects(self, page: Any) -> None:
        """Check every hop of a server redirect before it is requested.

        ``route`` only sees the first URL of a redirect chain, so this uses the DevTools protocol. Chromium only,
        and only for the driven tab: on other browsers and in tabs a page opens, a redirect is refused after the
        request was sent (``_check_location``)."""
        if self.browser_name != "chromium":
            return
        session = self._context.new_cdp_session(page)
        main_frame = session.send("Page.getFrameTree")["frameTree"]["frame"]["id"]

        def paused(event: dict[str, Any]) -> None:
            request = {"requestId": event["requestId"]}
            url = event["request"]["url"]
            if event.get("frameId") == main_frame:
                try:
                    self.url_guard(url)
                except Exception:
                    self._blocked.append(url)
                    session.send("Fetch.failRequest", {**request, "errorReason": "BlockedByClient"})
                    return
            session.send("Fetch.continueRequest", request)

        session.on("Fetch.requestPaused", paused)
        session.send("Fetch.enable", {"patterns": [{"urlPattern": "*", "resourceType": "Document"}]})

    def _route(self, route: Any) -> None:
        req = route.request
        top_level, popup = False, False
        if req.is_navigation_request():
            try:
                top_level = req.frame.parent_frame is None
                popup = req.frame.page is not self.page
            except Exception:  # a new tab's first navigation has no frame yet
                top_level = popup = True
        if top_level:
            try:
                self.url_guard(req.url)
            except Exception:
                self._blocked.append(req.url)
                route.abort("blockedbyclient")
                return
        if top_level and popup:
            self._follow_checked(route)
            return
        route.continue_()

    def _follow_checked(self, route: Any) -> None:
        """A new tab's redirects are followed here, one checked hop at a time. The tab keeps the first URL."""
        url, method = route.request.url, route.request.method
        try:
            response = route.fetch(max_redirects=0)
            for _ in range(10):
                location = response.headers.get("location")
                if response.status not in (301, 302, 303, 307, 308) or not location:
                    route.fulfill(response=response)
                    return
                url = urljoin(url, location)
                try:
                    self.url_guard(url)
                except Exception:
                    break
                if response.status == 303 or (response.status in (301, 302) and method == "POST"):
                    method = "GET"
                response = route.fetch(url=url, method=method, max_redirects=0)
            self._blocked.append(url)
            route.abort("blockedbyclient")
        except Exception:
            route.abort("failed")

    def stop(self) -> None:
        for obj in (self._context, self._browser):
            try:
                if obj is not None:
                    obj.close()
            except Exception:
                pass
        if self._pw is not None:
            self._pw.stop()
        self._pw = self._browser = self._context = self.page = None

    def describe(self) -> dict[str, Any]:
        return {
            **super().describe(),
            "browser": self.browser_name,
            "browser_version": self._browser.version if self._browser else None,
        }

    # ------------------------------------------------------------------ per-test-case capture
    def begin_case(self, scope: CaptureScope | None = None) -> None:
        """New browser context for one test case; video, HAR and trace start before any step runs.

        Recording that cannot start never stops the test: the context is created without it and the problem is
        reported by :meth:`end_case`."""
        self._scope, self._tracing = scope, False
        self._start_issues = []
        if scope is None:
            self.reset()
            return
        scope.work_dir.mkdir(parents=True, exist_ok=True)
        video = (
            {"record_video_dir": str(scope.work_dir / "video"), "record_video_size": dict(self.viewport)}
            if scope.video
            else {}
        )
        # Bodies are omitted from the HAR: they would carry customer data; headers/cookies are redacted afterwards.
        har = (
            {
                "record_har_path": str(scope.work_dir / "network.har"),
                "record_har_content": "omit",
                "record_har_mode": "full",
            }
            if scope.har
            else {}
        )
        # Degrade one capability at a time: no video first (it needs ffmpeg), then no HAR, then plain.
        attempts: list[tuple[dict[str, Any], str | None]] = [(video | har, None), (har, "video"), ({}, "video and HAR")]
        for i, (options, _) in enumerate(attempts):
            try:
                self._open_context(options)
                break
            except Exception as exc:
                reason = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
                if i + 1 == len(attempts):
                    raise AdapterError(f"Could not create a browser context for the test case: {reason}") from exc
                dropped = attempts[i + 1][1]
                kind = EvidenceKind.VIDEO if dropped == "video" else None
                self._start_issues.append((kind, "start", f"{dropped} will not be recorded: {reason}"))
        if scope.trace:
            try:
                self._context.tracing.start(screenshots=scope.trace_screenshots, snapshots=True, sources=False)
                self._tracing = True
            except Exception as exc:
                self._start_issues.append((EvidenceKind.PLAYWRIGHT_TRACE, "start", f"trace did not start: {exc}"))

    def end_case(self) -> CaseCapture:
        """Stop tracing, take a final DOM snapshot, close the context (which finalizes video and HAR) and return
        the raw files. Every stage is isolated so one failure does not lose the others."""
        scope = self._scope
        cap = CaseCapture(issues=list(self._start_issues))
        if scope is None or self._context is None:
            return cap
        context, page = self._context, self.page

        def attempt(kind: EvidenceKind | None, stage: str, fn: Any) -> None:
            try:
                fn()
            except Exception as exc:
                cap.issues.append(
                    (kind, stage, f"{type(exc).__name__}: {str(exc).splitlines()[0] if str(exc) else ''}")
                )

        cap.environment = self.describe() | {
            "viewport": self.viewport,
            "playwright_os": platform.platform(),
            "final_url": None,
        }
        if page is not None:
            attempt(None, "stop", lambda: cap.environment.update(final_url=page.url, final_title=page.title()))
        if scope.dom_snapshot and page is not None:
            attempt(EvidenceKind.DOM_SNAPSHOT, "stop", lambda: self._dump_dom(page, scope, cap))
        if self._tracing:
            trace_path = scope.work_dir / "trace.zip"

            def stop_trace() -> None:
                context.tracing.stop(path=str(trace_path))
                cap.files.append(
                    CapturedFile(EvidenceKind.PLAYWRIGHT_TRACE, trace_path, "Playwright trace (open with trace viewer)")
                )

            attempt(EvidenceKind.PLAYWRIGHT_TRACE, "stop", stop_trace)
        attempt(None, "stop", context.close)  # finalizes the video and HAR files; nothing is read before this
        self._context = self.page = None
        self._tracing = False
        if scope.video:
            for i, video in enumerate(self._videos):
                attempt(
                    EvidenceKind.VIDEO,
                    "stop",
                    lambda v=video, i=i: cap.files.append(
                        CapturedFile(EvidenceKind.VIDEO, Path(v.path()), "browser video", {"page_index": i})
                    ),
                )
        har = scope.work_dir / "network.har"
        if scope.har:
            if har.is_file():
                cap.files.append(CapturedFile(EvidenceKind.HAR, har, "HAR network capture (bodies omitted)"))
            else:
                cap.issues.append((EvidenceKind.HAR, "stop", "HAR file was not written"))
        if scope.console_log and self._console_full:
            self._write_log(scope.work_dir / "console.log", self._console_full, EvidenceKind.CONSOLE_LOG, cap)
        if scope.network_log and self._network_full:
            self._write_log(scope.work_dir / "network.log", self._network_full, EvidenceKind.NETWORK_LOG, cap)
        cap.correlation_ids = list(self._correlation)
        return cap

    @staticmethod
    def _write_log(path: Path, lines: list[str], kind: EvidenceKind, cap: CaseCapture) -> None:
        try:
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            cap.files.append(CapturedFile(kind, path, f"{kind.value.replace('_', ' ')} for the test case"))
        except OSError as exc:
            cap.issues.append((kind, "stop", f"could not write {path.name}: {exc}"))

    @staticmethod
    def _dump_dom(page: Any, scope: CaptureScope, cap: CaseCapture) -> None:
        path = scope.work_dir / "dom.html"
        path.write_text(page.content(), encoding="utf-8")
        cap.files.append(CapturedFile(EvidenceKind.DOM_SNAPSHOT, path, "DOM of the final page state"))

    # ------------------------------------------------------------------ primitives
    def _goto(self, url: str) -> None:
        try:
            self.page.goto(url, wait_until="load")
        except Exception as exc:
            if self._blocked:
                return  # reported by _check_location
            raise AdapterError(f"Could not open {url}: {str(exc).splitlines()[0]}") from exc

    def _recover(self) -> None:
        try:
            if self.page.url.startswith("chrome-error:") or self.page.url == "about:blank":
                self.page.go_back(wait_until="load")
        except Exception:
            pass

    def current_url(self) -> str:
        return self.page.url

    def title(self) -> str:
        return self.page.title()

    def _candidates(self, t: ElementTarget, action: StepAction) -> Any:
        p = self.page
        if t.css:
            return p.locator(t.css)
        if t.test_id:
            return p.get_by_test_id(t.test_id)
        loc = None

        def add(other: Any) -> None:
            nonlocal loc
            loc = other if loc is None else loc.or_(other)

        if action in (StepAction.FILL, StepAction.SELECT, StepAction.CHECK, StepAction.ASSERT):
            if t.field_name:
                add(p.locator(f'[name="{t.field_name}"], [id="{t.field_name}"]'))
            if t.label:
                add(p.get_by_label(t.label, exact=False))
            if t.placeholder:
                add(p.get_by_placeholder(t.placeholder, exact=False))
            if t.role and t.name:
                add(p.get_by_role(t.role, name=t.name))
        else:
            name = t.name or t.text or t.label
            if name:
                for role in [t.role] if t.role else CLICK_ROLES:
                    add(p.get_by_role(role, name=name))
        if loc is None and t.text:
            loc = p.get_by_text(t.text, exact=False)
        if loc is None:
            raise AdapterError(f"Target {t.model_dump(exclude_none=True)} has nothing to locate by.")
        return loc

    def _visible(self, loc: Any) -> Any:
        n = loc.count()
        for i in range(n):
            if loc.nth(i).is_visible():
                return loc.nth(i)
        return loc.first if n else None

    def _locate(self, target: ElementTarget, action: StepAction) -> Any:
        loc = self._candidates(target, action)
        try:
            loc.first.wait_for(state="attached", timeout=self.timeout_ms)
        except Exception as exc:
            raise AdapterError(f"Element not found: {target.model_dump(exclude_none=True)}") from exc
        el = self._visible(loc)
        if el is None:
            raise AdapterError(f"Element not found: {target.model_dump(exclude_none=True)}")
        return el

    def _count(self, target: ElementTarget, action: StepAction) -> int:
        try:
            return self._candidates(target, action).count()
        except AdapterError:
            return 0

    def _click(self, el: Any) -> None:
        el.click()
        try:
            self.page.wait_for_load_state("load", timeout=self.timeout_ms)
        except Exception:
            pass
        self.page.wait_for_timeout(300)  # let a tab opened by this click register before the location check

    def _fill(self, el: Any, value: str) -> None:
        el.fill(value)

    def _select(self, el: Any, value: str) -> None:
        try:
            el.select_option(label=value)
        except Exception:
            el.select_option(value=value)

    def _check(self, el: Any) -> None:
        el.check()

    def _press(self, el: Any | None, key: str) -> None:
        (el.press if el is not None else self.page.keyboard.press)(key)

    def _eval_page(self, script: str) -> Any:
        return self.page.evaluate(script)

    def _eval_element(self, el: Any, function_script: str) -> Any:
        return el.evaluate(function_script)

    def _screenshot(self, path: Path) -> None:
        self.page.screenshot(path=str(path), full_page=True)
