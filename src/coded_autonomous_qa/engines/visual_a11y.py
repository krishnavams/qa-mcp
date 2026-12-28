"""Visual baseline comparison (pure-Python PNG diff) and static WCAG accessibility audits.

* Visual diff reads PNG files strictly from allowed roots, supports rectangular mask regions for dynamic text/tokens,
  and stores baselines under ``<data_dir>/visual-baselines/<app_id>/`` only when ``save_baseline=True``.
  Uses stdlib ``zlib`` + ``struct`` (no Pillow required). Unsupported/interlaced PNGs are compared by SHA-256 and
  honestly marked ``sha256_only``.
* Accessibility audit inspects stored ``ScreenObservation`` metadata against deterministic WCAG checks (labels,
  accessible names, duplicate names/ids, password hints, headings). It clearly distinguishes static observation
  checks from live browser axe-core runs.
"""

from __future__ import annotations

import hashlib
import shutil
import struct
import zlib
from collections import Counter
from pathlib import Path
from typing import Any

from coded_autonomous_qa.engines.context import EngineContext, result
from coded_autonomous_qa.knowledge.models import ExecutionState
from coded_autonomous_qa.safety.guards import SafetyError, data_path, resolve_readable_path

PNG_SIG = b"\x89PNG\r\n\x1a\n"
MAX_PNG_BYTES = 25 * 1024 * 1024


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    return b if pb <= pc else c


def decode_png_rgb(path: Path) -> tuple[int, int, bytes] | None:
    """Decode a non-interlaced 8-bit RGB or RGBA PNG into ``(width, height, rgb_bytes)``.

    Returns ``None`` if the file is not a supported PNG format (e.g. interlaced, indexed palette, 16-bit, or non-PNG).
    """
    if path.stat().st_size > MAX_PNG_BYTES:
        return None
    raw = path.read_bytes()
    if not raw.startswith(PNG_SIG):
        return None
    pos = 8
    width = height = bit_depth = color_type = interlace = 0
    idat = bytearray()
    while pos + 8 <= len(raw):
        length = struct.unpack(">I", raw[pos : pos + 4])[0]
        ctype = raw[pos + 4 : pos + 8]
        data = raw[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR" and len(data) >= 13:
            width, height, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(">IIBBBBB", data[:13])
        elif ctype == b"IDAT":
            idat.extend(data)
        elif ctype == b"IEND":
            break
    if width <= 0 or height <= 0 or bit_depth != 8 or interlace != 0 or color_type not in (2, 6):
        return None
    bpp = 3 if color_type == 2 else 4
    stride = width * bpp
    try:
        inflated = zlib.decompress(bytes(idat))
    except zlib.error:
        return None
    if len(inflated) < height * (stride + 1):
        return None
    recon = bytearray(height * stride)
    for y in range(height):
        src_off = y * (stride + 1)
        ftype = inflated[src_off]
        row = inflated[src_off + 1 : src_off + 1 + stride]
        dst_off = y * stride
        prev_off = (y - 1) * stride
        for i in range(stride):
            left = recon[dst_off + i - bpp] if i >= bpp else 0
            up = recon[prev_off + i] if y > 0 else 0
            up_left = recon[prev_off + i - bpp] if (y > 0 and i >= bpp) else 0
            val = row[i]
            if ftype == 0:
                out = val
            elif ftype == 1:
                out = (val + left) & 0xFF
            elif ftype == 2:
                out = (val + up) & 0xFF
            elif ftype == 3:
                out = (val + ((left + up) >> 1)) & 0xFF
            elif ftype == 4:
                out = (val + _paeth(left, up, up_left)) & 0xFF
            else:
                return None
            recon[dst_off + i] = out
    if bpp == 3:
        return width, height, bytes(recon)
    # Strip alpha channel to RGB for consistent pixel comparison
    rgb = bytearray(width * height * 3)
    j = 0
    for i in range(0, len(recon), 4):
        rgb[j] = recon[i]
        rgb[j + 1] = recon[i + 1]
        rgb[j + 2] = recon[i + 2]
        j += 3
    return width, height, bytes(rgb)


def _in_mask(x: int, y: int, masks: list[dict[str, int]]) -> bool:
    return any(m["x"] <= x < m["x"] + m["width"] and m["y"] <= y < m["y"] + m["height"] for m in masks)


def diff_images(
    baseline: Path,
    current: Path,
    *,
    mask_regions: list[dict[str, int]] | None = None,
    channel_tolerance: int = 8,
) -> dict[str, Any]:
    """Compare two PNG images pixel-by-pixel (with optional mask rectangles); fall back to SHA-256 otherwise."""
    b_sha = hashlib.sha256(baseline.read_bytes()).hexdigest()
    c_sha = hashlib.sha256(current.read_bytes()).hexdigest()
    if b_sha == c_sha:
        return {"method": "sha256_exact", "diff_ratio": 0.0, "changed_pixels": 0, "total_pixels": None}
    b_img, c_img = decode_png_rgb(baseline), decode_png_rgb(current)
    if b_img is None or c_img is None:
        return {"method": "sha256_only", "diff_ratio": 1.0, "changed_pixels": None, "total_pixels": None}
    bw, bh, brgb = b_img
    cw, ch, crgb = c_img
    if (bw, bh) != (cw, ch):
        return {
            "method": "dimension_mismatch",
            "diff_ratio": 1.0,
            "baseline_size": [bw, bh],
            "current_size": [cw, ch],
        }
    masks = [m for m in (mask_regions or []) if {"x", "y", "width", "height"} <= set(m)]
    changed = 0
    total = 0
    for y in range(bh):
        row_off = y * bw * 3
        for x in range(bw):
            if masks and _in_mask(x, y, masks):
                continue
            total += 1
            idx = row_off + x * 3
            if (
                abs(brgb[idx] - crgb[idx]) > channel_tolerance
                or abs(brgb[idx + 1] - crgb[idx + 1]) > channel_tolerance
                or abs(brgb[idx + 2] - crgb[idx + 2]) > channel_tolerance
            ):
                changed += 1
    ratio = round(changed / total, 6) if total else 0.0
    return {
        "method": "pixel_rgb",
        "diff_ratio": ratio,
        "changed_pixels": changed,
        "total_pixels": total,
        "size": [bw, bh],
        "masked_regions": len(masks),
    }


class VisualA11yEngine:
    """Visual baseline comparison and static WCAG accessibility audits on observed screens."""

    def __init__(self, ctx: EngineContext) -> None:
        self.ctx = ctx

    def _baseline_path(self, app_id: str, screen_id: str) -> Path:
        return data_path(self.ctx.settings, "visual-baselines", f"{app_id}-{screen_id}.png")

    def compare_visual_baseline(
        self,
        app_id: str,
        screen_id: str,
        image_path: str,
        *,
        threshold: float = 0.02,
        save_baseline: bool = False,
        mask_regions: list[dict[str, int]] | None = None,
    ) -> dict[str, Any]:
        app = self.ctx.repo.get_application(app_id)
        screen = self.ctx.repo.get_screen(screen_id)
        if screen.app_id != app.id:
            raise SafetyError(f"Screen {screen_id} does not belong to application '{app.name}'.", code="foreign_screen")
        if not 0.0 <= threshold <= 1.0:
            raise SafetyError("threshold must be between 0.0 and 1.0.", code="invalid_threshold")
        current = resolve_readable_path(image_path, self.ctx.settings)
        if current.stat().st_size > MAX_PNG_BYTES:
            raise SafetyError("Image exceeds the 25 MB limit.", code="file_too_large")
        baseline = self._baseline_path(app.id, screen.id)
        if save_baseline:
            baseline.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(current, baseline)
            return result(
                ExecutionState.RECORDED,
                f"Visual baseline saved for screen '{screen.name}'.",
                status="baseline_saved",
                app_id=app.id,
                screen_id=screen.id,
                baseline_path=str(baseline),
                sha256=hashlib.sha256(baseline.read_bytes()).hexdigest(),
            )
        if not baseline.is_file():
            return result(
                ExecutionState.ANALYZED,
                f"No visual baseline exists for '{screen.name}'; call again with save_baseline=true to set one.",
                status="baseline_missing",
                app_id=app.id,
                screen_id=screen.id,
            )
        comparison = diff_images(baseline, current, mask_regions=mask_regions)
        changed = comparison["diff_ratio"] > threshold
        status = "changed" if changed else "match"
        return result(
            ExecutionState.ANALYZED,
            (
                f"Visual diff for '{screen.name}': {status} "
                f"(diff {comparison['diff_ratio']:.4%}, threshold {threshold:.4%}, method {comparison['method']})."
            ),
            status=status,
            app_id=app.id,
            screen_id=screen.id,
            baseline_path=str(baseline),
            threshold=threshold,
            **comparison,
        )

    def audit_accessibility(self, app_id: str, screen_id: str) -> dict[str, Any]:
        """Static WCAG audit over stored screen observation metadata (never claims a live axe-core run)."""
        app = self.ctx.repo.get_application(app_id)
        screen = self.ctx.repo.get_screen(screen_id)
        if screen.app_id != app.id:
            raise SafetyError(f"Screen {screen_id} does not belong to application '{app.name}'.", code="foreign_screen")
        obs = screen.last_observation
        findings: list[dict[str, str]] = []

        def add(severity: str, wcag: str, rule: str, target: str, message: str, fix: str) -> None:
            findings.append(
                {
                    "severity": severity,
                    "wcag": wcag,
                    "rule": rule,
                    "target": target,
                    "message": message,
                    "fix": fix,
                }
            )

        if not (obs.title or "").strip():
            add(
                "moderate",
                "2.4.2",
                "page-has-title",
                screen.url,
                "The observed page has no document title.",
                "Add a descriptive <title> element describing the screen purpose.",
            )

        field_names = Counter(f.name for f in obs.fields if f.name)
        for name, count in field_names.items():
            if count > 1:
                add(
                    "serious",
                    "4.1.1",
                    "duplicate-field-name",
                    name,
                    f"Field name '{name}' appears {count} times on the screen.",
                    "Give each distinct input a unique name/id and associated label.",
                )

        for f in obs.fields:
            if not f.visible:
                continue
            label = (f.label or "").strip()
            placeholder = (f.placeholder or "").strip()
            if not label:
                sev = "critical" if placeholder else "serious"
                note = " (relies on placeholder only)" if placeholder else ""
                add(
                    sev,
                    "3.3.2" if not placeholder else "1.3.1",
                    "input-missing-label",
                    f.name or f.selector or f.type,
                    f"Visible input '{f.name or f.type}' has no label{note}.",
                    "Associate a visible <label for=...> element or aria-label.",
                )
            if f.type == "password" and not (label or f.name):
                add(
                    "critical",
                    "1.3.1",
                    "password-unlabelled",
                    f.selector or "password",
                    "Password field has neither a label nor a descriptive name.",
                    "Add an explicit label and autocomplete attribute (e.g. current-password / new-password).",
                )

        for c in obs.controls:
            if not (c.label or "").strip():
                add(
                    "critical",
                    "4.1.2",
                    "control-missing-accessible-name",
                    c.selector or c.kind,
                    f"Interactive {c.kind} has no accessible label or text.",
                    "Provide visible button/link text or an aria-label attribute.",
                )
            elif (c.label or "").strip().lower() in {"click here", "here", "more", "read more", "submit"}:
                add(
                    "minor",
                    "2.4.4",
                    "generic-control-label",
                    c.label,
                    f"Control label '{c.label}' is generic out of context.",
                    "Use a label describing the action (e.g. 'Submit loan application').",
                )

        if not obs.headings:
            add(
                "moderate",
                "1.3.1",
                "missing-heading",
                screen.url,
                "No heading was observed on this screen.",
                "Include a clear primary <h1> heading for screen-reader navigation.",
            )

        counts = Counter(f["severity"] for f in findings)
        return result(
            ExecutionState.ANALYZED,
            (
                f"Static WCAG audit of '{screen.name}': {len(findings)} finding(s) "
                f"({counts.get('critical', 0)} critical, {counts.get('serious', 0)} serious). "
                "Basis: stored screen observation (not a live axe-core browser scan)."
            ),
            app_id=app.id,
            screen_id=screen.id,
            audit_basis="observed_static_audit",
            summary={
                "total": len(findings),
                "by_severity": {k: counts.get(k, 0) for k in ("critical", "serious", "moderate", "minor")},
            },
            findings=findings,
            limitations=[
                "Color contrast, keyboard focus order, ARIA live regions and dynamic states require a live browser "
                "accessibility scan (e.g. axe-core via Playwright)."
            ],
        )
