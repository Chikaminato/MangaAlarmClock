"""Minimalist monochrome horizontal comic-panel UI, audio engine, icon processor, and autostart helper."""

from __future__ import annotations

import codecs
import ctypes
import math
import os
import sys
import uuid
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Callable

from PySide6.QtCore import (
    QEasingCurve,
    QObject,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QUrl,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QIcon,
    QImage,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QShortcut,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from alarm_core import (
    APP_VERSION,
    DAY_SHORT_NAMES,
    REPEAT_RULE_LABELS,
    AlarmItem,
    AlarmStore,
    AppConfig,
    format_clock_remaining,
    format_dial_countdown,
    format_duration_cn,
    next_fixed_occurrence,
    synthesize_chime_wav_bytes,
)

# ---------------------------------------------------------------------------
# Strict monochrome comic palette & app display name
# ---------------------------------------------------------------------------
DISPLAY_APP_NAME = f"黑白漫画风闹钟 {APP_VERSION}"

COL_WHITE = "#FFFFFF"
COL_INK = "#111111"
COL_SUBTEXT = "#444444"
COL_MUTED_TEXT = "#666666"
COL_DIVIDER = "#E0E0E0"
COL_TROUGH = "#ECECE8"
COL_GHOST_SEG = "#F2F2EF"
COL_MUTED_BG = "#F4F4F2"
COL_DONE_BG = "#FAFAFA"
COL_DONE_BORDER = "#AAAAAA"
COL_DONE_TEXT = "#999999"
FONT_FAMILY = "Microsoft YaHei UI"

AUTOSTART_VBS_NAME = "QuickAlarmDesktop_AutoStart.vbs"

_HALFTONE_TILE_CACHE: dict[tuple[int, int, str, int], QPixmap] = {}


def make_halftone_dot_pixmap(
    spacing: int = 6,
    radius_tenths: int = 11,
    color_hex: str = "#8C8C8C",
    dpr: float = 1.0,
) -> QPixmap:
    """Create a crisp HiDPI 45-degree rotated halftone dot tile QPixmap."""
    safe_dpr = max(1.0, float(dpr))
    dpr_key = int(round(safe_dpr * 100))
    key = (int(spacing), int(radius_tenths), color_hex, dpr_key)
    cached = _HALFTONE_TILE_CACHE.get(key)
    if cached is not None and not cached.isNull():
        return cached

    logical = max(6, int(spacing) * 2)
    phys = max(12, int(round(logical * safe_dpr)))
    img = QImage(phys, phys, QImage.Format.Format_RGBA8888)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.scale(safe_dpr, safe_dpr)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor(color_hex))

    s = float(spacing)
    r = max(0.5, float(radius_tenths) / 10.0)
    # 45° staggered grid inside a 2*s x 2*s tile
    for cx, cy in (
        (s * 0.5, s * 0.5),
        (s * 1.5, s * 0.5),
        (s * 0.0, s * 1.5),
        (s * 1.0, s * 1.5),
        (s * 2.0, s * 1.5),
    ):
        p.drawEllipse(QPointF(cx, cy), r, r)
    p.end()

    pm = QPixmap.fromImage(img)
    pm.setDevicePixelRatio(safe_dpr)
    _HALFTONE_TILE_CACHE[key] = pm
    return pm


def _deterministic_jitter(seed: int, seg_idx: int, amp: float) -> float:
    """Tiny deterministic offset in [-amp, amp] so G-pen lines never flicker."""
    val = math.sin(seed * 12.9898 + seg_idx * 78.233) * 43758.5453
    frac = val - math.floor(val)
    return (frac * 2.0 - 1.0) * amp


def build_ink_edge_points(
    p0: QPointF,
    p1: QPointF,
    seed: int,
    segments: int = 5,
    amp: float = 0.52,
) -> list[QPointF]:
    """Subdivide a straight line segment with subtle G-pen perpendicular wobble."""
    dx = p1.x() - p0.x()
    dy = p1.y() - p0.y()
    length = math.hypot(dx, dy)
    if length < 8.0 or segments <= 1:
        return [p0, p1]
    nx = -dy / length
    ny = dx / length
    pts: list[QPointF] = [p0]
    for i in range(1, segments):
        t = i / segments
        off = _deterministic_jitter(seed, i, amp)
        pts.append(QPointF(p0.x() + dx * t + nx * off, p0.y() + dy * t + ny * off))
    pts.append(p1)
    return pts


def draw_ink_polygon(
    painter: QPainter,
    polygon: QPolygonF,
    width: float = 2.2,
    color: QColor | None = None,
    seed: int = 7,
    amp: float = 0.50,
    fill: QColor | None = None,
) -> None:
    """Draw a closed comic panel polygon with subtle hand-drawn G-pen ink edges."""
    n = polygon.count()
    if n < 3:
        return
    path = QPainterPath()
    for i in range(n):
        a = polygon.at(i)
        b = polygon.at((i + 1) % n)
        seg_len = math.hypot(b.x() - a.x(), b.y() - a.y())
        segs = max(4, min(7, int(round(seg_len / 90.0)) + 2))
        pts = build_ink_edge_points(a, b, seed=seed + i * 31, segments=segs, amp=amp)
        if i == 0:
            path.moveTo(pts[0])
        for pt in pts[1:]:
            path.lineTo(pt)
    path.closeSubpath()

    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setBrush(fill if fill is not None else Qt.BrushStyle.NoBrush)
    if width > 0:
        painter.setPen(
            QPen(
                color if color is not None else QColor(COL_INK),
                width,
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
                Qt.PenJoinStyle.RoundJoin,
            )
        )
    else:
        painter.setPen(Qt.PenStyle.NoPen)
    painter.drawPath(path)
    painter.restore()


def draw_ink_line(
    painter: QPainter,
    p0: QPointF,
    p1: QPointF,
    width: float = 1.8,
    color: QColor | None = None,
    seed: int = 19,
    amp: float = 0.42,
) -> None:
    """Draw a single hand-drawn horizontal/vertical/diagonal ink divider line."""
    seg_len = math.hypot(p1.x() - p0.x(), p1.y() - p0.y())
    segs = max(4, min(7, int(round(seg_len / 85.0)) + 2))
    pts = build_ink_edge_points(p0, p1, seed=seed, segments=segs, amp=amp)
    path = QPainterPath(pts[0])
    for pt in pts[1:]:
        path.lineTo(pt)
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(
        QPen(
            color if color is not None else QColor(COL_INK),
            width,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin,
        )
    )
    painter.drawPath(path)
    painter.restore()


def make_crisp_font(
    pixel_size: int | None = None,
    point_size: int | None = None,
    weight: QFont.Weight = QFont.Weight.Normal,
    underline: bool = False,
) -> QFont:
    """Create a sharp HiDPI-friendly Microsoft YaHei UI font."""
    font = QFont(FONT_FAMILY)
    if pixel_size is not None:
        font.setPixelSize(max(1, int(pixel_size)))
    elif point_size is not None:
        font.setPointSize(max(1, int(point_size)))
    font.setWeight(weight)
    font.setUnderline(underline)
    font.setHintingPreference(QFont.HintingPreference.PreferFullHinting)
    font.setStyleStrategy(
        QFont.StyleStrategy.PreferAntialias | QFont.StyleStrategy.ForceOutline
    )
    return font


# ---------------------------------------------------------------------------
# Unified icon processing (BFS outer-white removal + vector fallback)
# ---------------------------------------------------------------------------
def flood_fill_outer_white_to_transparent(image: QImage, threshold: int = 245) -> QImage:
    """Convert outer connected near-white background pixels to transparent via BFS.

    Stops strictly at dark ink boundaries so enclosed white clock interiors stay opaque.
    """
    if image.isNull() or image.width() <= 0 or image.height() <= 0:
        return image.copy()

    img = image.convertToFormat(QImage.Format.Format_RGBA8888)
    w = img.width()
    h = img.height()
    bpl = img.bytesPerLine()
    thr = max(0, min(255, int(threshold)))

    ptr = img.bits()
    buf = memoryview(ptr).cast("B")

    def is_opaque_white(x: int, y: int) -> bool:
        idx = y * bpl + x * 4
        return (
            buf[idx + 3] > 0
            and buf[idx] >= thr
            and buf[idx + 1] >= thr
            and buf[idx + 2] >= thr
        )

    corners = ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1))
    if not any(is_opaque_white(cx, cy) for cx, cy in corners):
        return img

    visited = bytearray(w * h)
    q: deque[tuple[int, int]] = deque()

    def push(x: int, y: int) -> None:
        pos = y * w + x
        if visited[pos]:
            return
        if is_opaque_white(x, y):
            visited[pos] = 1
            q.append((x, y))

    for x in range(w):
        push(x, 0)
        if h > 1:
            push(x, h - 1)
    for y in range(1, h - 1):
        push(0, y)
        if w > 1:
            push(w - 1, y)

    while q:
        cx, cy = q.popleft()
        idx = cy * bpl + cx * 4
        buf[idx] = 0
        buf[idx + 1] = 0
        buf[idx + 2] = 0
        buf[idx + 3] = 0

        if cx > 0:
            push(cx - 1, cy)
        if cx + 1 < w:
            push(cx + 1, cy)
        if cy > 0:
            push(cx, cy - 1)
        if cy + 1 < h:
            push(cx, cy + 1)

    return img


def _draw_seven_seg_digit(
    painter: QPainter,
    ch: str,
    rect: QRectF,
    color: QColor,
    thickness_ratio: float = 0.185,
    ghost_color: QColor | None = None,
) -> None:
    """Draw a crisp beveled 7-segment digit using QPainterPath."""
    seg_map = {
        "0": "ABCDEF",
        "1": "BC",
        "2": "ABDEG",
        "3": "ABCDG",
        "4": "BCFG",
        "5": "ACDFG",
        "6": "ACDEFG",
        "7": "ABC",
        "8": "ABCDEFG",
        "9": "ABCDFG",
        "-": "G",
    }
    active = seg_map.get(ch, "")
    if not active and ghost_color is None:
        return

    x = rect.x()
    y = rect.y()
    w = rect.width()
    h = rect.height()
    t = max(1.6, min(w, h) * thickness_ratio)
    half_t = t * 0.5
    gap = max(0.8, t * 0.22)
    mid_y = y + h * 0.5

    def h_seg(sy: float) -> QPainterPath:
        p = QPainterPath()
        lx = x + half_t + gap
        rx = x + w - half_t - gap
        p.moveTo(lx, sy)
        p.lineTo(lx + half_t, sy - half_t)
        p.lineTo(rx - half_t, sy - half_t)
        p.lineTo(rx, sy)
        p.lineTo(rx - half_t, sy + half_t)
        p.lineTo(lx + half_t, sy + half_t)
        p.closeSubpath()
        return p

    def v_seg(sx: float, top_y: float, bot_y: float) -> QPainterPath:
        p = QPainterPath()
        ty = top_y + half_t + gap
        by = bot_y - half_t - gap
        p.moveTo(sx, ty)
        p.lineTo(sx + half_t, ty + half_t)
        p.lineTo(sx + half_t, by - half_t)
        p.lineTo(sx, by)
        p.lineTo(sx - half_t, by - half_t)
        p.lineTo(sx - half_t, ty + half_t)
        p.closeSubpath()
        return p

    paths: dict[str, QPainterPath] = {
        "A": h_seg(y + half_t),
        "G": h_seg(mid_y),
        "D": h_seg(y + h - half_t),
        "F": v_seg(x + half_t, y, mid_y),
        "E": v_seg(x + half_t, mid_y, y + h),
        "B": v_seg(x + w - half_t, y, mid_y),
        "C": v_seg(x + w - half_t, mid_y, y + h),
    }

    painter.save()
    painter.setPen(Qt.PenStyle.NoPen)
    if ghost_color is not None:
        painter.setBrush(ghost_color)
        for key, seg_path in paths.items():
            if key not in active:
                painter.drawPath(seg_path)
    painter.setBrush(color)
    for key in active:
        painter.drawPath(paths[key])
    painter.restore()


def _draw_seven_seg_time(
    painter: QPainter,
    text: str,
    area: QRectF,
    color: QColor,
    colon_visible: bool = True,
    ghost_color: QColor | None = None,
) -> None:
    """Render HH:MM centered inside area with vector 7-segment digits."""
    if len(text) != 5:
        return
    unit_count = 4.0 + 2 * 0.16 + 0.36 + 2 * 0.12
    max_digit_h = area.height() * 0.90
    max_digit_w_by_h = max_digit_h * 0.56
    digit_w = min(area.width() / unit_count, max_digit_w_by_h)
    digit_h = digit_w / 0.56
    gap_d = digit_w * 0.16
    gap_c = digit_w * 0.12
    colon_w = digit_w * 0.36
    total_w = 4 * digit_w + 2 * gap_d + 2 * gap_c + colon_w

    cx = area.x() + (area.width() - total_w) * 0.5
    cy = area.y() + (area.height() - digit_h) * 0.5

    _draw_seven_seg_digit(painter, text[0], QRectF(cx, cy, digit_w, digit_h), color, thickness_ratio=0.19, ghost_color=ghost_color)
    cx += digit_w + gap_d
    _draw_seven_seg_digit(painter, text[1], QRectF(cx, cy, digit_w, digit_h), color, thickness_ratio=0.19, ghost_color=ghost_color)
    cx += digit_w + gap_c

    dot_r = max(2.2, digit_w * 0.125)
    dot_cx = cx + colon_w * 0.5
    if colon_visible or ghost_color is not None:
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color if colon_visible else ghost_color)
        painter.drawRect(QRectF(dot_cx - dot_r, cy + digit_h * 0.30 - dot_r, dot_r * 2, dot_r * 2))
        painter.drawRect(QRectF(dot_cx - dot_r, cy + digit_h * 0.70 - dot_r, dot_r * 2, dot_r * 2))
        painter.restore()

    cx += colon_w + gap_c
    _draw_seven_seg_digit(painter, text[3], QRectF(cx, cy, digit_w, digit_h), color, thickness_ratio=0.19, ghost_color=ghost_color)
    cx += digit_w + gap_d
    _draw_seven_seg_digit(painter, text[4], QRectF(cx, cy, digit_w, digit_h), color, thickness_ratio=0.19, ghost_color=ghost_color)


def render_vector_alarm_pixmap(size: int = 256) -> QPixmap:
    """Draw a monochrome comic digital alarm clock icon via QPainter as fallback."""
    s = max(16, int(size))
    img = QImage(s, s, QImage.Format.Format_RGBA8888)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.scale(s / 256.0, s / 256.0)

    ink = QColor(COL_INK)
    white = QColor(COL_WHITE)

    btn_rect = QRectF(88, 44, 80, 30)
    p.setBrush(white)
    p.setPen(QPen(ink, 10.0))
    p.drawRoundedRect(btn_rect, 8, 8)

    body_rect = QRectF(24, 66, 198, 150)
    p.setBrush(white)
    p.setPen(QPen(ink, 11.0))
    p.drawRoundedRect(body_rect, 28, 28)

    screen_rect = QRectF(48, 92, 150, 96)
    p.setBrush(white)
    p.setPen(QPen(ink, 8.0))
    p.drawRoundedRect(screen_rect, 12, 12)

    _draw_seven_seg_time(p, "08:30", QRectF(60, 112, 126, 56), ink, colon_visible=True)
    p.end()
    return QPixmap.fromImage(img)


def _tight_crop_rgba(image: QImage, pad_px: int = 2) -> QImage:
    """Crop outer transparent padding while preserving the natural aspect ratio."""
    if image.isNull() or image.width() <= 0 or image.height() <= 0:
        return image.copy()
    img = image.convertToFormat(QImage.Format.Format_RGBA8888)
    w = img.width()
    h = img.height()
    bpl = img.bytesPerLine()
    buf = memoryview(img.bits()).cast("B")

    min_x, min_y = w, h
    max_x, max_y = -1, -1
    for y in range(h):
        row_off = y * bpl
        for x in range(w):
            if buf[row_off + x * 4 + 3] >= 16:
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y

    if max_x < min_x or max_y < min_y:
        return img

    p = max(0, int(pad_px))
    x0 = max(0, min_x - p)
    y0 = max(0, min_y - p)
    x1 = min(w - 1, max_x + p)
    y1 = min(h - 1, max_y + p)
    return img.copy(x0, y0, x1 - x0 + 1, y1 - y0 + 1)


_ASSET_IMAGE_CACHE: dict[tuple[Path, str, bool], tuple[QImage, str | None]] = {}
_ASSET_EXTS = (".png", ".jpg", ".jpeg", ".webp")


def find_manga_asset_path(assets_dir: Path, stem: str) -> Path | None:
    """Find first existing image file for stem with .png/.jpg/.jpeg/.webp."""
    for ext in _ASSET_EXTS:
        candidate = assets_dir / f"{stem}{ext}"
        if candidate.exists() and candidate.is_file():
            return candidate
    return None


def load_manga_asset_image(
    assets_dir: Path,
    stem: str,
    transparent_outer: bool = True,
    threshold: int = 245,
    pad_px: int = 2,
) -> tuple[QImage, str | None]:
    """Load a manga asset image, optionally BFS-clearing outer white and tight-cropping."""
    key = (assets_dir.resolve(), stem, bool(transparent_outer))
    cached = _ASSET_IMAGE_CACHE.get(key)
    if cached is not None:
        return cached

    path = find_manga_asset_path(assets_dir, stem)
    if path is None:
        result = (QImage(), None)
        _ASSET_IMAGE_CACHE[key] = result
        return result

    raw = QImage(str(path))
    if raw.isNull():
        result = (QImage(), None)
        _ASSET_IMAGE_CACHE[key] = result
        return result

    if transparent_outer:
        cleaned = flood_fill_outer_white_to_transparent(raw, threshold=threshold)
        out = _tight_crop_rgba(cleaned, pad_px=pad_px)
    else:
        out = raw

    result = (out, path.name)
    _ASSET_IMAGE_CACHE[key] = result
    return result


def scaled_hidpi_pixmap(
    image: QImage,
    logical_w: float,
    logical_h: float,
    dpr: float,
    aspect_mode: Qt.AspectRatioMode = Qt.AspectRatioMode.KeepAspectRatio,
) -> QPixmap:
    """Scale an image cleanly to physical pixels and tag devicePixelRatio."""
    if image.isNull() or logical_w <= 0 or logical_h <= 0:
        return QPixmap()
    safe_dpr = max(1.0, float(dpr))
    phys_w = max(1, int(round(logical_w * safe_dpr)))
    phys_h = max(1, int(round(logical_h * safe_dpr)))
    scaled = image.scaled(
        phys_w,
        phys_h,
        aspect_mode,
        Qt.TransformationMode.SmoothTransformation,
    )
    pm = QPixmap.fromImage(scaled)
    pm.setDevicePixelRatio(safe_dpr)
    return pm


def load_toast_bubble_image(assets_dir: Path) -> QImage:
    """Load toast_bubble.png/.jpg/.webp, remove outer white via BFS, and tight-crop."""
    img, _ = load_manga_asset_image(assets_dir, "toast_bubble", transparent_outer=True, threshold=245, pad_px=2)
    return img


def loaded_manga_asset_manifest(assets_dir: Path) -> dict[str, str | None]:
    """Return mapping of expected asset stems to actually resolved filenames."""
    stems = (
        "clock_panel_bg",
        "clock_corner_icon",
        "empty_sleeping_clock",
        "empty_speech_bubble",
        "halftone_pattern",
        "music_note_icon",
        "toast_bubble",
    )
    out: dict[str, str | None] = {}
    for stem in stems:
        p = find_manga_asset_path(assets_dir, stem)
        out[stem] = p.name if p is not None else None
    return out


def _tight_crop_and_square(image: QImage, margin_ratio: float = 0.04) -> QImage:
    """Crop outer transparent padding and center on a square RGBA canvas."""
    if image.isNull() or image.width() <= 0 or image.height() <= 0:
        return image.copy()
    img = image.convertToFormat(QImage.Format.Format_RGBA8888)
    w = img.width()
    h = img.height()
    bpl = img.bytesPerLine()
    buf = memoryview(img.bits()).cast("B")

    min_x, min_y = w, h
    max_x, max_y = -1, -1
    for y in range(h):
        row_off = y * bpl
        for x in range(w):
            if buf[row_off + x * 4 + 3] >= 16:
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y

    if max_x < min_x or max_y < min_y:
        return img

    cw = max_x - min_x + 1
    ch = max_y - min_y + 1
    cropped = img.copy(min_x, min_y, cw, ch)
    side = max(cw, ch)
    margin = max(1, int(round(side * margin_ratio)))
    canvas_size = side + margin * 2
    canvas = QImage(canvas_size, canvas_size, QImage.Format.Format_RGBA8888)
    canvas.fill(Qt.GlobalColor.transparent)
    p = QPainter(canvas)
    p.drawImage((canvas_size - cw) // 2, (canvas_size - ch) // 2, cropped)
    p.end()
    return canvas


def load_unified_alarm_pixmap(assets_dir: Path, size: int = 256) -> QPixmap:
    """Load alarm icon from alarm_icon.ico, PNG/WEBP (BFS + tight crop), or vector fallback."""
    ico_path = assets_dir / "alarm_icon.ico"
    if ico_path.exists():
        ico = QIcon(str(ico_path))
        pm = ico.pixmap(size, size)
        if not pm.isNull():
            return pm

    for filename in ("alarm_icon.png", "alarm_icon.webp"):
        icon_path = assets_dir / filename
        if not icon_path.exists():
            continue
        img = QImage(str(icon_path))
        if img.isNull():
            continue
        cleaned = flood_fill_outer_white_to_transparent(img, threshold=245)
        squared = _tight_crop_and_square(cleaned, margin_ratio=0.04)
        scaled = squared.scaled(
            size,
            size,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        return QPixmap.fromImage(scaled)
    return render_vector_alarm_pixmap(size)


def build_unified_alarm_icon(assets_dir: Path) -> QIcon:
    """Build multi-size QIcon for window/taskbar/tray consistency."""
    ico_path = assets_dir / "alarm_icon.ico"
    if ico_path.exists():
        file_icon = QIcon(str(ico_path))
        if not file_icon.isNull() and file_icon.availableSizes():
            return file_icon

    base_pm = load_unified_alarm_pixmap(assets_dir, size=256)
    icon = QIcon()
    for sz in (16, 24, 32, 48, 64, 128, 256):
        scaled = base_pm.scaled(
            sz,
            sz,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        icon.addPixmap(scaled)
    return icon


# ---------------------------------------------------------------------------
# Pure sharp 90° monochrome comic panel primitives
# ---------------------------------------------------------------------------
class ComicCard(QFrame):
    """Monochrome comic panel with subtle G-pen ink border and optional edge halftone."""

    def __init__(
        self,
        parent: QWidget | None = None,
        border_width: float = 2.2,
        bg_color: str = COL_WHITE,
        border_color: str = COL_INK,
        ink_seed: int = 11,
        ink_jitter: float = 0.48,
        halftone_bottom: bool = False,
        divider_y: float | None = None,
    ) -> None:
        super().__init__(parent)
        self._border_width = border_width
        self._bg_color = bg_color
        self._border_color = border_color
        self._ink_seed = int(ink_seed)
        self._ink_jitter = float(ink_jitter)
        self._halftone_bottom = bool(halftone_bottom)
        self._divider_y = divider_y
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)

    def set_divider_y(self, y: float | None) -> None:
        self._divider_y = y
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = float(self.width())
        h = float(self.height())
        bw = self._border_width
        half = bw * 0.5 + 0.6

        poly = QPolygonF(
            [
                QPointF(half, half),
                QPointF(max(half + 1.0, w - half), half),
                QPointF(max(half + 1.0, w - half), max(half + 1.0, h - half)),
                QPointF(half, max(half + 1.0, h - half)),
            ]
        )

        # Fill clean background
        p.fillRect(QRectF(0.0, 0.0, w, h), QColor(self._bg_color))

        # Subtle 45° halftone band strictly along bottom edge/corners (never behind text)
        if self._halftone_bottom and h > 40.0:
            dpr = max(1.0, float(self.devicePixelRatioF()))
            tile = make_halftone_dot_pixmap(spacing=6, radius_tenths=9, color_hex="#BDBDBD", dpr=dpr)
            band_h = min(30.0, h * 0.22)
            p.save()
            p.setClipRect(QRectF(half, h - band_h - half, max(1.0, w - half * 2), band_h))
            p.setOpacity(0.28)
            p.drawTiledPixmap(QRectF(0.0, h - band_h - half, w, band_h + 2.0), tile)
            p.restore()

        if self._divider_y is not None and 8.0 < self._divider_y < h - 8.0:
            draw_ink_line(
                p,
                QPointF(half + 1.0, self._divider_y),
                QPointF(w - half - 1.0, self._divider_y),
                width=1.8,
                color=QColor(self._border_color),
                seed=self._ink_seed + 97,
                amp=0.38,
            )

        if bw > 0:
            draw_ink_polygon(
                p,
                poly,
                width=bw,
                color=QColor(self._border_color),
                seed=self._ink_seed,
                amp=self._ink_jitter,
                fill=None,
            )
        p.end()


class ComicButton(QPushButton):
    """Rounded monochrome comic button with optional 45° halftone dot chip fill."""

    def __init__(
        self,
        text: str = "",
        parent: QWidget | None = None,
        primary: bool = False,
        compact: bool = False,
        checkable: bool = False,
        ghost: bool = False,
        invert_hover: bool = False,
        pill: bool = False,
        radius: float = 5.0,
        halftone_bg: bool = False,
    ) -> None:
        super().__init__(text, parent)
        self._primary = primary
        self._compact = compact
        self._ghost = ghost
        self._invert_hover = invert_hover
        self._pill = pill
        self._radius = float(radius)
        self._halftone_bg = bool(halftone_bg)
        self._hovered = False
        self._pressed = False
        self.setCheckable(checkable)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        if pill:
            font = make_crisp_font(pixel_size=12, weight=QFont.Weight.DemiBold)
        else:
            font = make_crisp_font(
                point_size=9 if compact else 10,
                weight=QFont.Weight.Bold if (primary or halftone_bg) else QFont.Weight.Normal,
            )
        self.setFont(font)
        self.setMinimumHeight(24 if compact else 36)

    def sizeHint(self) -> QSize:  # noqa: N802
        fm = self.fontMetrics()
        pad_x = 14 if self._compact else 22
        pad_y = 4 if self._compact else 8
        return QSize(fm.horizontalAdvance(self.text()) + pad_x, max(self.minimumHeight(), fm.height() + pad_y))

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self._pressed = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self.isEnabled():
            self._pressed = True
            self.update()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        self._pressed = False
        self.update()
        super().mouseReleaseEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        enabled = self.isEnabled()
        active_dark = self._primary or (self.isCheckable() and self.isChecked())
        bw = 1.6 if (self._invert_hover or self._pill or self._halftone_bg) else 1.2
        use_halftone = False

        if not enabled:
            bg = QColor(COL_WHITE)
            fg = QColor("#B4B4B4")
            border = QColor("#CCCCCC")
            bw = 1.0
        elif active_dark:
            bg = QColor("#2A2A2A" if self._hovered else ("#000000" if self._pressed else COL_INK))
            fg = QColor(COL_WHITE)
            border = QColor(COL_INK)
        elif self._halftone_bg:
            if self._hovered or self._pressed:
                bg = QColor(COL_INK)
                fg = QColor(COL_WHITE)
                border = QColor(COL_INK)
            else:
                bg = QColor("#F8F8F8")
                fg = QColor(COL_INK)
                border = QColor(COL_INK)
                use_halftone = True
        elif self._invert_hover:
            bg = QColor(COL_INK if self._hovered else COL_WHITE)
            fg = QColor(COL_WHITE if self._hovered else COL_INK)
            border = QColor(COL_INK)
        elif self._ghost:
            bg = QColor(COL_INK if self._hovered else COL_WHITE)
            fg = QColor(COL_WHITE if self._hovered else COL_SUBTEXT)
            border = QColor(COL_INK if self._hovered else "#BFBFBF")
            bw = 1.1
        else:
            bg = QColor("#E6E6E6" if self._pressed else ("#F3F3F3" if self._hovered else COL_WHITE))
            fg = QColor(COL_INK)
            border = QColor(COL_INK)
            bw = 1.2

        half = bw * 0.5 + 0.3
        body = QRectF(half, half, max(1.0, self.width() - bw - 0.6), max(1.0, self.height() - bw - 0.6))
        rad = body.height() * 0.5 if self._pill else max(0.0, min(self._radius, body.height() * 0.5))

        path = QPainterPath()
        path.addRoundedRect(body, rad, rad)
        p.fillPath(path, bg)

        if use_halftone:
            dpr = max(1.0, float(self.devicePixelRatioF()))
            tile = make_halftone_dot_pixmap(spacing=5, radius_tenths=9, color_hex="#C6C6C6", dpr=dpr)
            p.save()
            p.setClipPath(path)
            p.setOpacity(0.55)
            p.drawTiledPixmap(body, tile)
            p.restore()
            # Clean soft white pill behind label text so chip text stays ultra legible
            fm = self.fontMetrics()
            tw = fm.horizontalAdvance(self.text())
            th = fm.height()
            label_pad = QRectF(
                body.center().x() - tw * 0.5 - 6.0,
                body.center().y() - th * 0.5 + 1.0,
                tw + 12.0,
                th - 2.0,
            )
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(255, 255, 255, 210))
            p.drawRoundedRect(label_pad, 4.0, 4.0)

        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(border, bw, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.drawPath(path)
        p.setPen(fg)
        p.setFont(self.font())
        p.drawText(body, Qt.AlignmentFlag.AlignCenter, self.text())
        p.end()


def _stroke_handdrawn_variable_path(
    p: QPainter,
    path: QPainterPath,
    color: QColor,
    base_width: float = 1.85,
    min_width: float = 1.65,
    max_width: float = 2.45,
    seed: int = 1,
    segments: int = 96,
) -> None:
    """Stroke a closed comic bubble path with deterministic G-pen line-weight variation."""
    # Thin base pass preserves crisp sharp tail tips and closes all joins cleanly.
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.setPen(
        QPen(
            color,
            min_width,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin,
        )
    )
    p.drawPath(path)

    # Overlay smooth variable-weight strokes (heavier on lower arc & corners, lighter near top).
    phase = (seed * 1.37) % (math.tau)
    prev = path.pointAtPercent(0.0)
    for i in range(1, segments + 1):
        t = i / segments
        curr = path.pointAtPercent(1.0 if i == segments else t)
        # Weight peaks around lower half (t ~ 0.35..0.68) with subtle harmonic wobble
        lower_bias = 0.5 + 0.5 * math.sin((t - 0.18) * math.tau)
        wobble = 0.5 + 0.5 * math.sin(t * 3.0 * math.tau + phase)
        weight = base_width + (max_width - base_width) * (0.62 * lower_bias + 0.38 * wobble)
        weight = max(min_width, min(max_width, weight))
        p.setPen(
            QPen(
                color,
                weight,
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
                Qt.PenJoinStyle.RoundJoin,
            )
        )
        p.drawLine(prev, curr)
        prev = curr


def _draw_handdrawn_bubble_shape(
    p: QPainter,
    x0: float,
    y0: float,
    rw: float,
    rh: float,
    tail_h: float,
    tail_side: str = "bottom",
    tail_x_ratio: float = 0.28,
    seed: int = 1,
    ink_color: QColor | None = None,
) -> None:
    """Draw a plump comic speech bubble directly in logical pixels with uniform ink stroke.

    End arcs use a fixed semicircular radius (rh * 0.5) and the tail uses fixed pixel
    dimensions so wide bubbles never stretch flat or distort line width.
    """
    ink = ink_color if ink_color is not None else QColor(COL_INK)
    r = rh * 0.5
    k = r * 0.5522847498
    mid_x = x0 + rw * 0.5
    mid_y = y0 + r
    # Restrained 0.2-0.25px hand-drawn micro-undulation along straight spans only
    j_top = math.sin(seed * 1.7) * 0.22
    j_bot = math.cos(seed * 2.3) * 0.20

    path = QPainterPath()
    if tail_side == "right":
        # Fixed pixel tail dimensions for right-pointing bubble
        tail_top = mid_y - 4.0
        tail_bot = mid_y + 4.2
        tip_x = x0 + rw + tail_h
        tip_y = mid_y + 0.6

        path.moveTo(x0 + r, y0)
        path.quadTo(mid_x, y0 - j_top, x0 + rw - r, y0)
        # Upper-right rounded shoulder into fixed right tail
        path.cubicTo(
            x0 + rw - r + k, y0,
            x0 + rw, y0 + r - k * 0.85,
            x0 + rw, tail_top,
        )
        path.quadTo(x0 + rw + tail_h * 0.52, mid_y - 1.1, tip_x, tip_y)
        path.quadTo(x0 + rw + tail_h * 0.38, mid_y + 2.8, x0 + rw, tail_bot)
        # Lower-right rounded shoulder back to straight bottom edge
        path.cubicTo(
            x0 + rw, y0 + r + k * 0.85,
            x0 + rw - r + k, y0 + rh,
            x0 + rw - r, y0 + rh,
        )
        path.quadTo(mid_x, y0 + rh + j_bot, x0 + r, y0 + rh)
        # True semicircular left cap
        path.cubicTo(
            x0 + r - k, y0 + rh,
            x0, y0 + r + k,
            x0, mid_y,
        )
        path.cubicTo(
            x0, y0 + r - k,
            x0 + r - k, y0,
            x0 + r, y0,
        )
    else:
        # Fixed pixel bottom tail width & height
        tail_w_l = 4.2
        tail_w_r = 4.8
        straight_l = x0 + r + 1.0
        straight_r = x0 + rw - r - 1.0
        raw_tx = x0 + rw * max(0.16, min(0.84, tail_x_ratio))
        if straight_r - straight_l > (tail_w_l + tail_w_r + 2.0):
            tx = max(straight_l + tail_w_l, min(straight_r - tail_w_r, raw_tx))
            tail_l = tx - tail_w_l
            tail_r = tx + tail_w_r
        else:
            tx = mid_x
            tail_l = max(x0 + r * 0.65, tx - tail_w_l * 0.85)
            tail_r = min(x0 + rw - r * 0.65, tx + tail_w_r * 0.85)
        tip_lean = -3.2 if tail_x_ratio < 0.45 else (2.8 if tail_x_ratio > 0.62 else -0.8)
        tip_x = tx + tip_lean * 0.72
        tip_y = y0 + rh + tail_h

        path.moveTo(x0 + r, y0)
        path.quadTo(mid_x, y0 - j_top, x0 + rw - r, y0)
        # True semicircular right cap
        path.cubicTo(
            x0 + rw - r + k, y0,
            x0 + rw, y0 + r - k,
            x0 + rw, mid_y,
        )
        path.cubicTo(
            x0 + rw, y0 + r + k,
            x0 + rw - r + k, y0 + rh,
            x0 + rw - r, y0 + rh,
        )
        # Straight bottom edge into fixed bottom tail
        path.lineTo(tail_r, y0 + rh)
        path.quadTo(tx + 0.9 + tip_lean * 0.22, y0 + rh + tail_h * 0.56, tip_x, tip_y)
        path.quadTo(tx - 1.1 + tip_lean * 0.22, y0 + rh + tail_h * 0.34, tail_l, y0 + rh)
        path.lineTo(x0 + r, y0 + rh)
        # True semicircular left cap
        path.cubicTo(
            x0 + r - k, y0 + rh,
            x0, y0 + r + k,
            x0, mid_y,
        )
        path.cubicTo(
            x0, y0 + r - k,
            x0 + r - k, y0,
            x0 + r, y0,
        )
    path.closeSubpath()

    # Single closed path: solid pure white fill, then uniform crisp ink stroke
    p.setBrush(QColor(COL_WHITE))
    p.setPen(
        QPen(
            ink,
            1.9,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin,
        )
    )
    p.drawPath(path)


class ComicBubbleLabel(QWidget):
    """Plump hand-drawn comic speech-bubble tag with uniform ink stroke, curved tail & accents."""

    def __init__(
        self,
        text: str,
        parent: QWidget | None = None,
        font_px: int = 12,
        tail_x_ratio: float = 0.28,
        tail_height: float = 6.5,
        pad_x: int = 13,
        bubble_height: int = 27,
        angle_deg: float = -1.6,
        tail_side: str = "bottom",
        asymmetry_seed: int = 7,
        accent_style: str = "none",
    ) -> None:
        super().__init__(parent)
        self._text = text
        self._font_px = int(font_px)
        self._tail_x_ratio = max(0.16, min(0.84, float(tail_x_ratio)))
        self._tail_h = float(tail_height)
        self._pad_x = int(pad_x)
        self._bubble_h = max(26, int(bubble_height) + 2)
        self._angle_deg = float(angle_deg)
        self._tail_side = tail_side if tail_side in ("bottom", "right") else "bottom"
        self._seed = int(asymmetry_seed)
        self._accent_style = accent_style
        self._font = make_crisp_font(pixel_size=self._font_px, weight=QFont.Weight.Bold)
        self.setFont(self._font)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._update_fixed_size()

    def text(self) -> str:
        return self._text

    def setText(self, text: str) -> None:  # noqa: N802
        if text == self._text:
            return
        self._text = text
        self._update_fixed_size()
        self.update()

    def _compute_body_width(self) -> float:
        fm = self.fontMetrics()
        tw = fm.horizontalAdvance(self._text)
        return float(max(self._bubble_h + 22, tw + self._pad_x * 2 + 4))

    def _update_fixed_size(self) -> None:
        rw = self._compute_body_width()
        rh = float(self._bubble_h)
        extra_accent_w = 10.0 if self._accent_style in ("ticks", "ticks_dot", "dot") else 0.0
        tail_w = (self._tail_h + 2.0) if self._tail_side == "right" else 0.0
        tail_h = self._tail_h if self._tail_side == "bottom" else 0.0
        box_w = rw + tail_w + extra_accent_w
        box_h = rh + tail_h

        theta = math.radians(abs(self._angle_deg))
        rot_w = box_w * math.cos(theta) + box_h * math.sin(theta)
        rot_h = box_w * math.sin(theta) + box_h * math.cos(theta)
        # Reserve at least 4px safe margin on all four sides plus extra tail clearance
        pad_side = 5.0 + (4.0 if self._tail_side == "right" else 0.0)
        pad_vert = 5.0 + (4.0 if self._tail_side == "bottom" else 0.0)
        self.setFixedSize(int(math.ceil(rot_w + pad_side * 2.0)), int(math.ceil(rot_h + pad_vert * 2.0)))

    def sizeHint(self) -> QSize:  # noqa: N802
        return self.size()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        w = float(self.width())
        h = float(self.height())
        rw = self._compute_body_width()
        rh = float(self._bubble_h)
        th = self._tail_h
        extra_accent_w = 10.0 if self._accent_style in ("ticks", "ticks_dot", "dot") else 0.0
        tail_w = (th + 1.0) if self._tail_side == "right" else 0.0
        tail_h_extra = th if self._tail_side == "bottom" else 0.0

        # Center the bubble body cleanly inside the padded canvas so rotation never clips
        cx = w * 0.5 - (tail_w + extra_accent_w) * 0.25
        cy = h * 0.5 - tail_h_extra * 0.30
        x0 = cx - rw * 0.5
        y0 = cy - rh * 0.5

        p.save()
        if abs(self._angle_deg) > 0.05:
            p.translate(cx, cy)
            p.rotate(self._angle_deg)
            p.translate(-cx, -cy)

        _draw_handdrawn_bubble_shape(
            p,
            x0,
            y0,
            rw,
            rh,
            th,
            tail_side=self._tail_side,
            tail_x_ratio=self._tail_x_ratio,
            seed=self._seed,
            ink_color=QColor(COL_INK),
        )

        # Restrained small manga accents on selected bubbles
        ink = QColor(COL_INK)
        if self._accent_style in ("ticks", "ticks_dot"):
            p.setPen(QPen(ink, 1.3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.setBrush(Qt.BrushStyle.NoBrush)
            t1 = QPainterPath()
            t1.moveTo(x0 + rw + 2.2, y0 + 2.5)
            t1.quadTo(x0 + rw + 4.8, y0 + 0.8, x0 + rw + 6.2, y0 - 0.8)
            p.drawPath(t1)
            t2 = QPainterPath()
            t2.moveTo(x0 + rw + 3.0, y0 + 7.2)
            t2.quadTo(x0 + rw + 5.6, y0 + 6.2, x0 + rw + 7.4, y0 + 5.4)
            p.drawPath(t2)
        if self._accent_style in ("dot", "ticks_dot"):
            dot_x = x0 + rw + 3.8 if self._accent_style == "ticks_dot" else x0 + rw + 4.2
            dot_y = y0 + rh - 1.5 if self._accent_style == "ticks_dot" else y0 + rh - 2.2
            p.setBrush(QColor(COL_WHITE))
            p.setPen(QPen(ink, 1.25))
            p.drawEllipse(QPointF(dot_x, dot_y), 2.1, 2.1)
        p.restore()

        # Draw text strictly horizontal (0°) & transparent directly over the white bubble fill
        p.setFont(self._font)
        p.setPen(ink)
        p.drawText(
            QRectF(round(x0), round(y0), round(rw), round(rh)),
            Qt.AlignmentFlag.AlignCenter,
            self._text,
        )
        p.end()


class MangaIconLabel(QWidget):
    """Crisp HiDPI manga asset icon widget with optional slight rotation & vector fallback."""

    def __init__(
        self,
        assets_dir: Path,
        stem: str,
        logical_size: int = 18,
        angle_deg: float = 0.0,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._assets_dir = assets_dir
        self._stem = stem
        self._logical_size = int(logical_size)
        self._angle_deg = float(angle_deg)
        self._image, _ = load_manga_asset_image(assets_dir, stem, transparent_outer=True, threshold=245, pad_px=1)
        self._pixmap = QPixmap()
        pad = 4 if abs(self._angle_deg) > 0.1 else 0
        self.setFixedSize(self._logical_size + pad, self._logical_size + pad)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._refresh_pixmap()

    def _refresh_pixmap(self) -> None:
        if self._image.isNull():
            self._pixmap = QPixmap()
            return
        dpr = max(1.0, float(self.devicePixelRatioF()))
        self._pixmap = scaled_hidpi_pixmap(
            self._image,
            float(self._logical_size),
            float(self._logical_size),
            dpr,
            Qt.AspectRatioMode.KeepAspectRatio,
        )

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._refresh_pixmap()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        cx = self.width() * 0.5
        cy = self.height() * 0.5
        p.save()
        if abs(self._angle_deg) > 0.05:
            p.translate(cx, cy)
            p.rotate(self._angle_deg)
            p.translate(-cx, -cy)
        if not self._pixmap.isNull():
            dpr = max(1.0, self._pixmap.devicePixelRatio())
            lw = self._pixmap.width() / dpr
            lh = self._pixmap.height() / dpr
            x = round((self.width() - lw) * 0.5)
            y = round((self.height() - lh) * 0.5)
            p.drawPixmap(QPointF(x, y), self._pixmap)
        elif self._stem == "music_note_icon":
            p.setFont(make_crisp_font(pixel_size=max(12, self._logical_size - 1), weight=QFont.Weight.Bold))
            p.setPen(QColor(COL_INK))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "♪")
        p.restore()
        p.end()


class HalftoneRootWidget(QWidget):
    """Main window canvas: crisp white base with subtle halftone texture only in outer gutters."""

    def __init__(self, assets_dir: Path, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("centralRoot")
        self._image, _ = load_manga_asset_image(assets_dir, "halftone_pattern", transparent_outer=False)
        self._tile = QPixmap()
        self._refresh_tile()

    def _refresh_tile(self) -> None:
        if self._image.isNull():
            self._tile = QPixmap()
            return
        dpr = max(1.0, float(self.devicePixelRatioF()))
        self._tile = scaled_hidpi_pixmap(
            self._image,
            260.0,
            260.0,
            dpr,
            Qt.AspectRatioMode.KeepAspectRatio,
        )

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._refresh_tile()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(COL_WHITE))
        if not self._tile.isNull():
            p.save()
            p.setOpacity(0.18)
            p.drawTiledPixmap(self.rect(), self._tile)
            p.restore()
        p.end()


class EmptyStateComicWidget(QWidget):
    """Empty reminder list visual: sleeping alarm clock + speech bubble with sharp centered text."""

    def __init__(self, assets_dir: Path, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._assets_dir = assets_dir
        self._clock_img, _ = load_manga_asset_image(
            assets_dir, "empty_sleeping_clock", transparent_outer=True, threshold=245, pad_px=2
        )
        self._bubble_img, _ = load_manga_asset_image(
            assets_dir, "empty_speech_bubble", transparent_outer=True, threshold=245, pad_px=2
        )
        self._clock_pm = QPixmap()
        self._bubble_pm = QPixmap()
        self._last_dpr = 0.0
        self.setMinimumHeight(200)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

    def _ensure_pixmaps(self, clock_w: float, clock_h: float, bub_w: float, bub_h: float) -> None:
        dpr = max(1.0, float(self.devicePixelRatioF()))
        if (
            abs(dpr - self._last_dpr) < 0.01
            and not self._clock_pm.isNull()
            and not self._bubble_pm.isNull()
        ):
            return
        self._last_dpr = dpr
        if not self._clock_img.isNull():
            self._clock_pm = scaled_hidpi_pixmap(
                self._clock_img, clock_w, clock_h, dpr, Qt.AspectRatioMode.KeepAspectRatio
            )
        if not self._bubble_img.isNull():
            self._bubble_pm = scaled_hidpi_pixmap(
                self._bubble_img, bub_w, bub_h, dpr, Qt.AspectRatioMode.KeepAspectRatio
            )

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        w = float(self.width())
        h = float(self.height())
        clock_size = min(156.0, max(112.0, h * 0.54))
        if not self._clock_img.isNull() and self._clock_img.height() > 0:
            clock_ratio = self._clock_img.width() / self._clock_img.height()
            clock_h = clock_size / max(0.8, clock_ratio)
            clock_w = clock_size
        else:
            clock_w, clock_h = clock_size, clock_size * 0.88

        # Speech bubble ~15% smaller than previous, lifted diagonally to upper-right of the clock
        bub_w = min(144.0, max(114.0, w * 0.31))
        if not self._bubble_img.isNull() and self._bubble_img.width() > 0:
            bub_h = bub_w * self._bubble_img.height() / self._bubble_img.width()
        else:
            bub_h = bub_w * 0.68

        self._ensure_pixmaps(clock_w, clock_h, bub_w, bub_h)

        # Speech bubble tucked cleanly to upper-right so tail tip sits ~6–10px from the right bell
        group_w = clock_w + bub_w * 0.64
        base_x = (w - group_w) * 0.5
        clock_x = round(base_x)
        clock_y = round(h * 0.42)
        bub_x = round(clock_x + clock_w * 0.80)
        bub_y = round(max(12.0, clock_y - bub_h * 0.56))

        if not self._clock_pm.isNull():
            p.drawPixmap(QPointF(clock_x, clock_y), self._clock_pm)
        else:
            fb_rect = QRectF(clock_x + 18, clock_y + 20, clock_w - 36, clock_w - 36)
            p.setBrush(QColor(COL_WHITE))
            p.setPen(QPen(QColor(COL_INK), 2.0))
            p.drawEllipse(fb_rect)

        if not self._bubble_pm.isNull():
            p.drawPixmap(QPointF(bub_x, bub_y), self._bubble_pm)
            # Measured safe white interior of cropped empty_speech_bubble: x [0.16, 0.90], y [0.18, 0.82]
            text_rect = QRectF(
                round(bub_x + bub_w * 0.16),
                round(bub_y + bub_h * 0.18),
                round(bub_w * 0.74),
                round(bub_h * 0.64),
            )
        else:
            fb_bub = QRectF(bub_x, bub_y, bub_w, bub_h)
            p.setBrush(QColor(COL_WHITE))
            p.setPen(QPen(QColor(COL_INK), 1.8))
            p.drawEllipse(fb_bub)
            text_rect = fb_bub.adjusted(14, 14, -14, -14)

        p.setFont(make_crisp_font(pixel_size=12, weight=QFont.Weight.DemiBold))
        p.setPen(QColor(COL_INK))
        p.drawText(text_rect, Qt.AlignmentFlag.AlignCenter, "暂无提醒，\n快来加一个吧！")
        p.end()


class ComicProgressBar(QWidget):
    """Flat sharp monochrome progress bar."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._value = 0.0
        self._muted = False
        self.setFixedHeight(4)

    def set_progress(self, value: float, muted: bool = False) -> None:
        self._value = max(0.0, min(1.0, float(value)))
        self._muted = bool(muted)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        rect = QRectF(0.0, 0.0, max(1.0, float(self.width())), max(1.0, float(self.height())))
        p.fillRect(rect, QColor(COL_TROUGH))
        if self._value > 0.0:
            fill_w = max(2.0, rect.width() * self._value)
            p.fillRect(QRectF(0.0, 0.0, min(rect.width(), fill_w), rect.height()), QColor("#BBBBBB" if self._muted else COL_INK))
        p.end()


class _StepperGlyphButton(QPushButton):
    """Sharp stepper button with crisp QPainter minus/plus strokes."""

    def __init__(self, glyph: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._glyph = glyph
        self._hovered = False
        self._pressed = False
        self.setFixedSize(26, 30)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self._pressed = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._pressed = True
            self.update()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        self._pressed = False
        self.update()
        super().mouseReleaseEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if self._pressed or self._hovered:
            bg = QColor("#DCDCDC" if self._pressed else "#EFEFEF")
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(bg)
            p.drawRoundedRect(QRectF(1.0, 1.0, max(1.0, self.width() - 2.0), max(1.0, self.height() - 2.0)), 4.0, 4.0)

        cx = self.width() * 0.5
        cy = self.height() * 0.5
        p.setPen(QPen(QColor(COL_INK), 2.1, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        p.drawLine(QPointF(cx - 5.0, cy), QPointF(cx + 5.0, cy))
        if self._glyph == "+":
            p.drawLine(QPointF(cx, cy - 5.0), QPointF(cx, cy + 5.0))
        p.end()


class NumberStepper(QWidget):
    """Inline sharp [ - ][ value ][ + ] unit stepper keeping QSpinBox wheel/typing support."""

    valueChanged = Signal(int)

    def __init__(self, lo: int, hi: int, value: int, unit: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(32)

        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(4)

        self._box = QFrame(self)
        self._box.setObjectName("stepperBox")
        self._box.setFixedHeight(32)
        self._box.setStyleSheet(
            f"QFrame#stepperBox {{ background:{COL_WHITE}; border:2px solid {COL_INK}; border-radius:6px; }}"
        )
        box_layout = QHBoxLayout(self._box)
        box_layout.setContentsMargins(2, 2, 2, 2)
        box_layout.setSpacing(0)

        self.minus_btn = _StepperGlyphButton("-", self._box)
        self.minus_btn.setFixedSize(24, 26)
        self.spin = QSpinBox(self._box)
        self.spin.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self.spin.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.spin.setRange(lo, hi)
        self.spin.setValue(value)
        self.spin.setFixedHeight(26)
        self.spin.setMinimumWidth(32)
        self.spin.setFrame(False)
        spin_font = QFont(FONT_FAMILY, 11)
        spin_font.setBold(True)
        self.spin.setFont(spin_font)
        pal = self.spin.palette()
        pal.setColor(pal.ColorRole.Base, QColor(COL_WHITE))
        pal.setColor(pal.ColorRole.Text, QColor(COL_INK))
        self.spin.setPalette(pal)
        le = self.spin.lineEdit()
        if le is not None:
            le.setFont(spin_font)
            le.setPalette(pal)
            le.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.plus_btn = _StepperGlyphButton("+", self._box)
        self.plus_btn.setFixedSize(24, 26)

        div_l = QFrame(self._box)
        div_l.setFixedWidth(1)
        div_l.setStyleSheet(f"background:{COL_INK}; border:none;")
        div_r = QFrame(self._box)
        div_r.setFixedWidth(1)
        div_r.setStyleSheet(f"background:{COL_INK}; border:none;")

        box_layout.addWidget(self.minus_btn, 0)
        box_layout.addWidget(div_l, 0)
        box_layout.addWidget(self.spin, 1)
        box_layout.addWidget(div_r, 0)
        box_layout.addWidget(self.plus_btn, 0)

        outer.addWidget(self._box, 1)
        unit_lbl = QLabel(unit, self)
        unit_lbl.setStyleSheet(f"color:{COL_SUBTEXT}; font-size:12px; background:transparent;")
        outer.addWidget(unit_lbl, 0)

        self.minus_btn.clicked.connect(lambda: self.spin.stepDown())
        self.plus_btn.clicked.connect(lambda: self.spin.stepUp())
        self.spin.valueChanged.connect(self.valueChanged.emit)

    def value(self) -> int:
        return self.spin.value()

    def setValue(self, val: int) -> None:  # noqa: N802
        self.spin.setValue(int(val))

    def setRange(self, lo: int, hi: int) -> None:  # noqa: N802
        self.spin.setRange(int(lo), int(hi))


class InsCheckBox(QCheckBox):
    """Crisp 90° square monochrome checkbox."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet(
            f"QCheckBox {{ color:{COL_INK}; font-family:'{FONT_FAMILY}'; font-size:12px; spacing:7px; background:transparent; }}"
            "QCheckBox::indicator { width:0px; height:0px; }"
        )

    def sizeHint(self) -> QSize:  # noqa: N802
        fm = self.fontMetrics()
        tw = fm.horizontalAdvance(self.text())
        w = 15 + (7 + tw if self.text() else 0) + 4
        h = max(20, fm.height() + 4)
        return QSize(w, h)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        box_sz = 14.0
        bx = 1.0
        by = (self.height() - box_sz) * 0.5
        rect = QRectF(bx, by, box_sz, box_sz)

        if self.isChecked():
            p.setPen(QPen(QColor(COL_INK), 1.5))
            p.setBrush(QColor(COL_INK))
            p.drawRoundedRect(rect, 3.0, 3.0)
            p.setPen(
                QPen(QColor(COL_WHITE), 1.9, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
            )
            p.drawPolyline(
                QPolygonF(
                    [
                        QPointF(bx + 3.0, by + 7.2),
                        QPointF(bx + 5.8, by + 10.2),
                        QPointF(bx + 11.0, by + 4.0),
                    ]
                )
            )
        else:
            p.setPen(QPen(QColor(COL_INK if self.underMouse() else "#555555"), 1.5))
            p.setBrush(QColor(COL_WHITE))
            p.drawRoundedRect(rect, 3.0, 3.0)

        if self.text():
            p.setFont(self.font())
            p.setPen(QColor(COL_INK if self.isEnabled() else COL_DONE_TEXT))
            text_rect = QRectF(
                bx + box_sz + 7.0,
                0.0,
                max(1.0, self.width() - (bx + box_sz + 7.0)),
                float(self.height()),
            )
            p.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, self.text())
        p.end()


# ---------------------------------------------------------------------------
# Panel 1 (Top-left main clock) + Panel 1b (Top-right 3-column status)
# ---------------------------------------------------------------------------
class ComicClockDialWidget(QWidget):
    """Top row: left main clock manga panel | 10px gutter | right 3-bubble status panel."""

    mute_button_clicked = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._now = datetime.now()
        self._next_alarm = "--:--"
        self._countdown_text = "空闲"
        self._ringing = False
        self._muted = False
        self._top_btn_rect = QRectF()
        self._hover_top = False
        self._press_top = False
        self._anim_phase = 0
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(300)
        self._anim_timer.timeout.connect(self._on_anim_tick)

        self._assets_dir = Path(__file__).resolve().parent / "assets"
        self._bg_img, _ = load_manga_asset_image(
            self._assets_dir, "clock_panel_bg", transparent_outer=False
        )
        self._corner_img, _ = load_manga_asset_image(
            self._assets_dir, "clock_corner_icon", transparent_outer=True, threshold=245, pad_px=1
        )
        self._bg_pm = QPixmap()
        self._bg_cache_key: tuple[int, int, float] = (0, 0, 0.0)
        self._corner_pm = QPixmap()
        self._corner_dpr = 0.0

        self.setFixedHeight(148)
        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._update_tooltip()

    def _update_tooltip(self) -> None:
        state = "已静音（点击左上角小闹钟取消静音）" if self._muted else "声音开启（点击左上角小闹钟静音）"
        self.setToolTip(state)

    def _ensure_bg_pixmap(self, panel_w: int, panel_h: int) -> QPixmap:
        if self._bg_img.isNull() or panel_w <= 0 or panel_h <= 0:
            return QPixmap()
        dpr = max(1.0, float(self.devicePixelRatioF()))
        key = (panel_w, panel_h, round(dpr, 2))
        if key == self._bg_cache_key and not self._bg_pm.isNull():
            return self._bg_pm
        phys_w = max(1, int(round(panel_w * dpr)))
        phys_h = max(1, int(round(panel_h * dpr)))
        scaled = self._bg_img.scaled(
            phys_w,
            phys_h,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        sx = max(0, (scaled.width() - phys_w) // 2)
        sy = max(0, (scaled.height() - phys_h) // 2)
        cropped = scaled.copy(sx, sy, phys_w, phys_h)
        pm = QPixmap.fromImage(cropped)
        pm.setDevicePixelRatio(dpr)
        self._bg_pm = pm
        self._bg_cache_key = key
        return pm

    @staticmethod
    def _darken_ink_strokes(image: QImage) -> QImage:
        """Deepen thin gray linework toward #111111 while keeping the white clock dial pure white."""
        if image.isNull():
            return image
        out = image.convertToFormat(QImage.Format.Format_ARGB32)
        w = out.width()
        h = out.height()
        for y in range(h):
            for x in range(w):
                c = out.pixel(x, y)
                a = (c >> 24) & 0xFF
                if a == 0:
                    continue
                r = (c >> 16) & 0xFF
                g = (c >> 8) & 0xFF
                b = c & 0xFF
                lum = 0.299 * r + 0.587 * g + 0.114 * b
                if lum >= 234.0:
                    continue
                if lum < 175.0:
                    v = int(max(17.0, min(255.0, 17.0 + max(0.0, lum - 17.0) * 0.28)))
                else:
                    t = (lum - 175.0) / 59.0
                    v = int(max(17.0, min(255.0, 61.0 + (255.0 - 61.0) * (t ** 1.35))))
                out.setPixel(x, y, (a << 24) | (v << 16) | (v << 8) | v)
        return out

    def _ensure_corner_pixmap(self, logical_sz: int) -> QPixmap:
        if self._corner_img.isNull():
            return QPixmap()
        dpr = max(1.0, float(self.devicePixelRatioF()))
        if abs(dpr - self._corner_dpr) < 0.01 and not self._corner_pm.isNull():
            return self._corner_pm
        darkened = self._darken_ink_strokes(self._corner_img)
        self._corner_pm = scaled_hidpi_pixmap(
            darkened,
            float(logical_sz),
            float(logical_sz),
            dpr,
            Qt.AspectRatioMode.KeepAspectRatio,
        )
        self._corner_dpr = dpr
        return self._corner_pm

    def set_state(
        self,
        now: datetime,
        next_alarm_hhmm: str,
        countdown_sec: float | None,
        ringing: bool,
        muted: bool,
    ) -> None:
        self._now = now
        self._next_alarm = next_alarm_hhmm or "--:--"
        self._countdown_text = format_dial_countdown(countdown_sec) if countdown_sec is not None else "空闲"
        self._muted = bool(muted)
        self._update_tooltip()
        if ringing != self._ringing:
            self._ringing = bool(ringing)
            if self._ringing:
                self._anim_timer.start()
            else:
                self._anim_timer.stop()
                self._anim_phase = 0
        self.update()

    def stop_timers(self) -> None:
        if self._anim_timer.isActive():
            self._anim_timer.stop()

    def _on_anim_tick(self) -> None:
        self._anim_phase = (self._anim_phase + 1) % 2
        self.update()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        hovered = self._top_btn_rect.contains(event.position())
        if hovered != self._hover_top:
            self._hover_top = hovered
            self.setCursor(Qt.CursorShape.PointingHandCursor if hovered else Qt.CursorShape.ArrowCursor)
            self.update()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hover_top = False
        self._press_top = False
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self._top_btn_rect.contains(event.position()):
            self._press_top = True
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if self._press_top:
            self._press_top = False
            inside = self._top_btn_rect.contains(event.position())
            self.update()
            if inside and event.button() == Qt.MouseButton.LeftButton:
                self.mute_button_clicked.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _draw_mini_bubble(
        self,
        p: QPainter,
        cx: float,
        top_y: float,
        text: str,
        angle_deg: float = 0.0,
        tail_x_ratio: float = 0.50,
        seed: int = 11,
    ) -> None:
        font = make_crisp_font(pixel_size=12, weight=QFont.Weight.Bold)
        p.setFont(font)
        fm = p.fontMetrics()
        tw = fm.horizontalAdvance(text)
        rw = max(52.0, float(tw) + 26.0)
        rh = 26.0
        x0 = round(cx - rw * 0.5)
        y0 = round(top_y - 1.0)
        th = 6.8

        p.save()
        if abs(angle_deg) > 0.05:
            p.translate(x0 + rw * 0.5, y0 + rh * 0.5)
            p.rotate(angle_deg)
            p.translate(-(x0 + rw * 0.5), -(y0 + rh * 0.5))

        _draw_handdrawn_bubble_shape(
            p,
            x0,
            y0,
            rw,
            rh,
            th,
            tail_side="bottom",
            tail_x_ratio=tail_x_ratio,
            seed=seed,
            ink_color=QColor(COL_INK),
        )
        p.restore()

        # Draw text strictly horizontal (0°) & pixel-aligned inside the bubble body
        p.setFont(font)
        p.setPen(QColor(COL_INK))
        p.drawText(QRectF(round(x0), round(y0), round(rw), round(rh)), Qt.AlignmentFlag.AlignCenter, text)

    @staticmethod
    def _draw_tapered_flick(
        p: QPainter,
        start: QPointF,
        ctrl: QPointF,
        end: QPointF,
        mid_width: float,
        color: QColor,
        steps: int = 10,
    ) -> None:
        """Draw a sharp-tipped G-pen tapered curved stroke (thicker mid, pointed ends)."""
        left_pts: list[QPointF] = []
        right_pts: list[QPointF] = []
        for i in range(steps + 1):
            t = i / steps
            mt = 1.0 - t
            # Quadratic Bézier point
            x = mt * mt * start.x() + 2.0 * mt * t * ctrl.x() + t * t * end.x()
            y = mt * mt * start.y() + 2.0 * mt * t * ctrl.y() + t * t * end.y()
            # Tangent vector
            dx = 2.0 * mt * (ctrl.x() - start.x()) + 2.0 * t * (end.x() - ctrl.x())
            dy = 2.0 * mt * (ctrl.y() - start.y()) + 2.0 * t * (end.y() - ctrl.y())
            length = math.hypot(dx, dy)
            if length < 1e-5:
                nx, ny = 0.0, 0.0
            else:
                nx, ny = -dy / length, dx / length
            hw = mid_width * 0.5 * math.sin(t * math.pi)
            left_pts.append(QPointF(x + nx * hw, y + ny * hw))
            right_pts.append(QPointF(x - nx * hw, y - ny * hw))
        poly = QPolygonF(left_pts + list(reversed(right_pts)))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color)
        p.drawPolygon(poly)

    @staticmethod
    def _draw_focus_speed_lines(
        p: QPainter,
        left_pad: float,
        l_top_x: float,
        l_bot_x: float,
        py0: float,
        py1: float,
        digit_area: QRectF,
        ink: QColor,
    ) -> None:
        """Draw crisp manga focus lines radiating inward from left/right borders toward HH:MM."""
        cx = digit_area.center().x()
        cy = digit_area.center().y()
        left_stop = digit_area.left() - 26.0
        right_stop = digit_area.right() + 26.0

        # Deterministic (y_ratio, base_width, stop_offset_px, opacity)
        left_specs = (
            (0.24, 2.3, 18.0, 0.78),
            (0.36, 3.0, 28.0, 0.86),
            (0.49, 2.2, 16.0, 0.80),
            (0.60, 3.2, 26.0, 0.88),
            (0.73, 2.6, 20.0, 0.82),
            (0.86, 2.0, 12.0, 0.76),
        )
        right_specs = (
            (0.16, 2.6, 22.0, 0.82),
            (0.29, 3.2, 28.0, 0.88),
            (0.43, 2.1, 14.0, 0.78),
            (0.55, 3.0, 26.0, 0.86),
            (0.68, 2.4, 18.0, 0.80),
            (0.82, 2.9, 24.0, 0.85),
        )

        p.save()
        p.setPen(Qt.PenStyle.NoPen)

        def _emit_wedge(ox: float, oy: float, reach_stop_x: float, base_w: float, alpha: float) -> None:
            dx = cx - ox
            dy = cy - oy
            dist = math.hypot(dx, dy)
            if dist < 1e-3:
                return
            ux, uy = dx / dist, dy / dist
            if abs(ux) < 1e-3:
                return
            t_max = (reach_stop_x - ox) / ux
            if t_max <= 10.0:
                return
            ex = ox + ux * t_max
            ey = oy + uy * t_max
            nx, ny = -uy, ux
            hw = base_w * 0.5
            col = QColor(ink)
            col.setAlphaF(alpha)
            p.setBrush(col)
            p.drawPolygon(
                QPolygonF(
                    [
                        QPointF(ox + nx * hw, oy + ny * hw),
                        QPointF(ex, ey),
                        QPointF(ox - nx * hw, oy - ny * hw),
                    ]
                )
            )

        for y_ratio, bw, extra_out, alpha in left_specs:
            oy = py0 + (py1 - py0) * y_ratio
            _emit_wedge(left_pad - 2.0, oy, left_stop - extra_out, bw, alpha)

        for y_ratio, bw, extra_out, alpha in right_specs:
            oy = py0 + (py1 - py0) * y_ratio
            ox = l_top_x + (l_bot_x - l_top_x) * y_ratio + 2.0
            _emit_wedge(ox, oy, right_stop + extra_out, bw, alpha)

        p.restore()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        ink = QColor(COL_INK)
        white = QColor(COL_WHITE)

        w = float(self.width())
        h = float(self.height())
        # Extra top/left inset so the tilted corner alarm clock's bells & handle never clip
        top_pad = 15.0
        left_pad = 12.0
        panel_h = max(90.0, h - top_pad - 2.0)
        py0 = top_pad
        py1 = top_pad + panel_h

        # Diagonal white gutter (/) slanting from top-right down to bottom-left
        gutter = 12.0
        slant = 20.0
        split_mid = round(w * 0.595)
        l_top_x = split_mid + slant * 0.5 - gutter * 0.5
        l_bot_x = split_mid - slant * 0.5 - gutter * 0.5
        r_top_x = l_top_x + gutter
        r_bot_x = l_bot_x + gutter

        left_poly = QPolygonF(
            [
                QPointF(left_pad, py0),
                QPointF(l_top_x, py0),
                QPointF(l_bot_x, py1),
                QPointF(left_pad, py1),
            ]
        )
        right_poly = QPolygonF(
            [
                QPointF(r_top_x, py0),
                QPointF(w - 2.0, py0),
                QPointF(w - 2.0, py1),
                QPointF(r_bot_x, py1),
            ]
        )

        bw_left = 3.6 if (self._ringing and self._anim_phase == 0) else (2.8 if self._ringing else 2.2)
        bw_right = 2.2

        # --- Left trapezoid panel: Main Clock ---
        left_clip = QPainterPath()
        left_clip.addPolygon(left_poly)
        left_w = l_top_x - left_pad

        p.save()
        p.setClipPath(left_clip)
        p.fillPath(left_clip, white)

        bg_w = max(120, int(round(left_w * 1.06)))
        bg_h = max(60, int(round(panel_h * 1.06)))
        bg_pm = self._ensure_bg_pixmap(bg_w, bg_h)
        if not bg_pm.isNull():
            p.drawPixmap(QPointF(left_pad - (bg_w - left_w) * 0.5, py0 - (bg_h - panel_h) * 0.5), bg_pm)

        # Clean centered 7-segment HH:MM with no unlit ghost shadow segments
        digit_area = QRectF(
            round(left_pad + left_w * 0.17),
            round(py0 + 15.0),
            max(160.0, round(left_w * 0.64)),
            max(74.0, round(panel_h - 30.0)),
        )
        # Crisp tapered manga focus lines radiating inward from left/right borders toward HH:MM
        self._draw_focus_speed_lines(p, left_pad, l_top_x, l_bot_x, py0, py1, digit_area, ink)

        time_str = self._now.strftime("%H:%M")
        colon_on = True if not self._ringing else (self._anim_phase == 0)
        _draw_seven_seg_time(
            p,
            time_str,
            digit_area,
            ink,
            colon_visible=colon_on,
            ghost_color=None,
        )
        p.restore()

        draw_ink_polygon(p, left_poly, width=bw_left, color=ink, seed=101, amp=0.52)

        # --- Right trapezoid panel: 3-column Status (闹铃 / 日期 / 计时) ---
        right_clip = QPainterPath()
        right_clip.addPolygon(right_poly)
        right_inner_left = (r_top_x + r_bot_x) * 0.5
        right_w = (w - 2.0) - right_inner_left

        p.save()
        p.setClipPath(right_clip)
        p.fillPath(right_clip, white)

        # Subtle halftone dot strip hugging the diagonal left edge of the status panel
        dpr = max(1.0, float(self.devicePixelRatioF()))
        tile = make_halftone_dot_pixmap(spacing=6, radius_tenths=9, color_hex="#BDBDBD", dpr=dpr)
        band_poly = QPolygonF(
            [
                QPointF(r_top_x, py0),
                QPointF(r_top_x + 30.0, py0),
                QPointF(r_bot_x + 30.0, py1),
                QPointF(r_bot_x, py1),
            ]
        )
        band_path = QPainterPath()
        band_path.addPolygon(band_poly)
        p.save()
        p.setClipPath(band_path, Qt.ClipOperation.IntersectClip)
        p.setOpacity(0.32)
        p.drawTiledPixmap(QRectF(r_bot_x - 4.0, py0, 62.0, panel_h + 2.0), tile)
        p.restore()

        cell_start = r_top_x + 12.0
        cell_area_w = (w - 6.0) - cell_start
        cell_w = cell_area_w / 3.0
        date_text = f"{self._now.month:02d} | {self._now.day:02d}"
        cells = (
            ("闹铃", self._next_alarm, self._next_alarm == "--:--", -2.0, 0.38, 11),
            ("日期", date_text, False, 1.2, 0.52, 23),
            ("计时", self._countdown_text, self._countdown_text == "空闲", -1.8, 0.64, 37),
        )

        val_num_font = make_crisp_font(pixel_size=21, weight=QFont.Weight.Bold)
        val_cn_font = make_crisp_font(pixel_size=19, weight=QFont.Weight.Bold)

        for idx, (lbl, val, is_muted, ang, txr, bseed) in enumerate(cells):
            cx = cell_start + idx * cell_w
            center_x = cx + cell_w * 0.5
            if idx > 0:
                p.setPen(QPen(QColor("#D8D8D8"), 1.0))
                p.drawLine(QPointF(round(cx), py0 + 34.0), QPointF(round(cx), py1 - 30.0))

            self._draw_mini_bubble(
                p,
                center_x,
                round(py0 + panel_h * 0.335),
                lbl,
                angle_deg=ang,
                tail_x_ratio=txr,
                seed=bseed,
            )

            use_cn = any("\u4e00" <= ch <= "\u9fff" for ch in val)
            p.setFont(val_cn_font if use_cn else val_num_font)
            p.setPen(QColor("#777777") if is_muted else ink)
            p.drawText(
                QRectF(round(cx), round(py0 + panel_h * 0.55), round(cell_w), 32.0),
                Qt.AlignmentFlag.AlignCenter,
                val,
            )
        p.restore()

        draw_ink_polygon(p, right_poly, width=bw_right, color=ink, seed=207, amp=0.52)

        # --- Breakout corner alarm clock icon (mute toggle hotspot) drawn AFTER frame border ---
        corner_sz = 62
        corner_pm = self._ensure_corner_pixmap(corner_sz)
        icon_cx = left_pad + 23.0
        icon_cy = py0 + 23.0
        self._top_btn_rect = QRectF(icon_cx - corner_sz * 0.52, icon_cy - corner_sz * 0.52, corner_sz * 1.04, corner_sz * 1.04)

        p.save()
        p.translate(icon_cx, icon_cy)
        p.rotate(-16.0)
        # Subtle white halo behind the breakout icon so the panel ink line doesn't cut through
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(255, 255, 255, 240))
        p.drawEllipse(QPointF(0.0, 2.0), corner_sz * 0.43, corner_sz * 0.43)
        if not corner_pm.isNull():
            p.drawPixmap(QPointF(-corner_sz * 0.5, -corner_sz * 0.5), corner_pm)

        # Tapered G-pen bell vibration arcs rotating WITH the tilted alarm clock (hug both bells)
        # Left bell outer arc: 3 staggered curved flicks (lengths ~7 / 10 / 6 px)
        self._draw_tapered_flick(p, QPointF(-27.0, -14.0), QPointF(-31.2, -16.2), QPointF(-33.8, -19.2), 1.9, ink)
        self._draw_tapered_flick(p, QPointF(-29.2, -7.5), QPointF(-34.2, -8.5), QPointF(-38.8, -10.8), 2.1, ink)
        self._draw_tapered_flick(p, QPointF(-28.8, -1.0), QPointF(-32.2, -0.5), QPointF(-34.6, -1.8), 1.7, ink)
        # Right bell outer arc: 3 staggered curved flicks (lengths ~7 / 10 / 6 px)
        self._draw_tapered_flick(p, QPointF(26.2, -14.8), QPointF(30.4, -17.0), QPointF(33.2, -20.0), 1.9, ink)
        self._draw_tapered_flick(p, QPointF(29.0, -8.2), QPointF(34.0, -9.2), QPointF(38.6, -11.4), 2.1, ink)
        self._draw_tapered_flick(p, QPointF(28.5, -1.4), QPointF(31.8, -0.8), QPointF(34.4, -2.0), 1.7, ink)

        if self._hover_top:
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(QPen(QColor(17, 17, 17, 120), 1.4, Qt.PenStyle.DashLine))
            p.drawEllipse(QPointF(0.0, 2.0), corner_sz * 0.48, corner_sz * 0.48)
        if self._muted:
            # Crisp diagonal mute slash (white backing + bold black ink)
            p.setPen(QPen(QColor(COL_WHITE), 5.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(QPointF(-19.0, 19.0), QPointF(19.0, -17.0))
            p.setPen(QPen(ink, 2.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(QPointF(-19.0, 19.0), QPointF(19.0, -17.0))
        p.restore()
        p.end()


# ---------------------------------------------------------------------------
# Bottom-right comic speech bubble toast (full rounded bubble + crisp text)
# ---------------------------------------------------------------------------
class AlarmToast(QWidget):
    """Frameless top-most speech bubble toast using assets/toast_bubble.png|.jpg|.webp."""

    closed_signal = Signal(str)

    # Subtle manga vibration flicks + pop-in bounce. Keeps the top margin transparent so the
    # opaque white inner panel and its text stay crisp and untouched by parent-layer transforms.
    SFX_PAD_TOP = 24
    POP_PAD_BOTTOM = 5  # absorbs the ~3px OutBack overshoot so the tail never clips
    POP_DURATION_MS = 420
    POP_DROP_PX = 16  # integer px; must stay <= SFX_PAD_TOP

    def __init__(
        self,
        alarm_id: str,
        source_label: str,
        trigger_time: str,
        message: str,
        icon_pixmap: QPixmap,
        on_ack: Callable[[str], None],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.alarm_id = alarm_id
        self._on_ack = on_ack
        self._acted = False
        self._anim_phase = 0
        self._content_dy = 0
        self._pop_started = False
        # Keep parameter in signature for caller compatibility; intentionally not rendered.
        self._unused_icon_pixmap = icon_pixmap
        self._assets_dir = Path(__file__).resolve().parent / "assets"
        self._bubble_image = load_toast_bubble_image(self._assets_dir)
        self._bubble_pixmap = QPixmap()

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

        logical_w = 396
        if not self._bubble_image.isNull() and self._bubble_image.width() > 0:
            logical_h = max(168, int(round(logical_w * self._bubble_image.height() / self._bubble_image.width())))
        else:
            logical_h = 200
        self._bubble_w = logical_w
        self._bubble_h = logical_h
        self.setFixedSize(logical_w, logical_h + self.SFX_PAD_TOP + self.POP_PAD_BOTTOM)

        # Exact safe inner oval rect excluding black outline & bottom-right tail:
        # Use rounded border-radius on the solid #FFFFFF backing so its corners never nick
        # the curved black ink outline while keeping Qt text rendering on opaque white.
        safe_x = int(round(logical_w * 0.115))
        safe_y = int(round(logical_h * 0.115)) + self.SFX_PAD_TOP
        safe_w = int(round(logical_w * 0.77))
        safe_h = int(round(logical_h * 0.545))

        # Opaque #FFFFFF container strictly inside the white oval so Windows DWM renders
        # crisp non-blurry text on solid white instead of alpha-blended transparency.
        self._inner_panel = QWidget(self)
        self._inner_panel.setObjectName("toastInnerPanel")
        self._inner_panel.setGeometry(int(safe_x), int(safe_y), int(safe_w), int(safe_h))
        self._inner_base_x = int(safe_x)
        self._inner_base_y = int(safe_y)
        corner_r = max(24, int(round(safe_h * 0.44)))
        self._inner_panel.setStyleSheet(
            f"QWidget#toastInnerPanel {{ background-color: {COL_WHITE}; border: none; border-radius: {corner_r}px; }}"
        )

        root = QVBoxLayout(self._inner_panel)
        root.setContentsMargins(6, 2, 6, 2)
        root.setSpacing(4)
        text_max_w = max(160, safe_w - 14)

        root.addStretch(1)

        # 1. Meta (trigger time only — no type prefix or dot)
        meta_text = trigger_time.strip() if trigger_time else ""
        meta_lbl = QLabel(meta_text, self._inner_panel)
        meta_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        meta_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        meta_lbl.setFont(make_crisp_font(pixel_size=11, weight=QFont.Weight.DemiBold))
        meta_lbl.setStyleSheet(f"color: {COL_SUBTEXT}; background-color: {COL_WHITE}; border: none;")
        if not meta_text:
            meta_lbl.setVisible(False)
        root.addWidget(meta_lbl, 0)

        # 2. Message body (full safe width, auto-wraps & fits inside safe zone without clipping)
        self.msg_label = QLabel(message, self._inner_panel)
        self.msg_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.msg_label.setWordWrap(True)
        self.msg_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self.msg_label.setMinimumWidth(text_max_w)
        self.msg_label.setMaximumWidth(text_max_w)
        self.msg_label.setStyleSheet(f"color: {COL_INK}; background-color: {COL_WHITE}; border: none;")
        self._fit_message_font(message, text_max_w, max(30, safe_h - 54))
        root.addWidget(self.msg_label, 0, Qt.AlignmentFlag.AlignHCenter)

        root.addSpacing(2)

        # 3. Single centered pill button ONLY ('知道了'). No snooze buttons allowed.
        self.ack_btn = ComicButton(
            "知道了",
            self._inner_panel,
            primary=False,
            compact=True,
            invert_hover=True,
            pill=True,
        )
        self.ack_btn.setFixedSize(82, 26)
        self.ack_btn.clicked.connect(self._on_ack_clicked)
        root.addWidget(self.ack_btn, 0, Qt.AlignmentFlag.AlignHCenter)

        root.addStretch(1)

        self._refresh_bubble_pixmap()

        self._pop_anim = QVariantAnimation(self)
        self._pop_anim.setStartValue(0.0)
        self._pop_anim.setEndValue(1.0)
        self._pop_anim.setDuration(self.POP_DURATION_MS)
        pop_curve = QEasingCurve(QEasingCurve.Type.OutBack)
        pop_curve.setOvershoot(2.6)
        self._pop_anim.setEasingCurve(pop_curve)
        self._pop_anim.valueChanged.connect(self._on_pop_value)
        self._pop_anim.finished.connect(self._on_pop_finished)
        self._on_pop_value(0.0)  # pre-position content at the top of the drop

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(450)
        self._anim_timer.timeout.connect(self._on_anim_tick)
        self._anim_timer.start()

    def _fit_message_font(self, text: str, max_w: int, max_h: int) -> None:
        """Pick largest crisp bold font (16 -> 12px) that fits fully inside the safe box."""
        chosen = 12
        for px in (16, 15, 14, 13, 12):
            f = make_crisp_font(pixel_size=px, weight=QFont.Weight.Bold)
            self.msg_label.setFont(f)
            fm = self.msg_label.fontMetrics()
            bound = fm.boundingRect(
                0,
                0,
                max_w,
                1000,
                int(Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap),
                text,
            )
            if bound.height() <= max_h:
                chosen = px
                break
        self.msg_label.setFont(make_crisp_font(pixel_size=chosen, weight=QFont.Weight.Bold))

    def _refresh_bubble_pixmap(self) -> None:
        if self._bubble_image.isNull():
            self._bubble_pixmap = QPixmap()
            return
        dpr = max(1.0, float(self.devicePixelRatioF()))
        self._bubble_pixmap = scaled_hidpi_pixmap(
            self._bubble_image,
            float(self._bubble_w),
            float(self._bubble_h),
            dpr,
            Qt.AspectRatioMode.KeepAspectRatio,
        )

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._refresh_bubble_pixmap()
        self.move(int(round(self.x())), int(round(self.y())))
        if not self._pop_started:
            self._pop_started = True
            self._pop_anim.start()

    def _on_anim_tick(self) -> None:
        self._anim_phase = (self._anim_phase + 1) % 2
        self.update()

    def _on_pop_value(self, value) -> None:
        v = float(value)
        new_dy = int(round((v - 1.0) * self.POP_DROP_PX))  # -16 -> ~+3 overshoot -> 0
        if new_dy == self._content_dy and self._pop_started:
            return
        self._content_dy = new_dy
        self._inner_panel.move(int(self._inner_base_x), int(self._inner_base_y + self._content_dy))
        self.update()

    def _on_pop_finished(self) -> None:
        self._content_dy = 0
        self._inner_panel.move(int(self._inner_base_x), int(self._inner_base_y))
        self.update()

    def _paint_vibration_flicks(self, p: QPainter) -> None:
        """Restrained bell-style vibration flicks near the bubble's top-right shoulder."""
        ink = QColor(COL_INK)
        flick = ComicClockDialWidget._draw_tapered_flick
        ext = 2.0 if self._anim_phase == 0 else 0.0

        ax = int(self._bubble_w - 62)
        ay = int(self.SFX_PAD_TOP + 5 + self._content_dy)
        flick(p, QPointF(ax, ay - 2), QPointF(ax + 2.5, ay - 7), QPointF(ax + 4, ay - 11 - ext), 1.6, ink)
        flick(p, QPointF(ax + 7, ay), QPointF(ax + 12, ay - 4), QPointF(ax + 16 + ext, ay - 7 - ext * 0.5), 1.8, ink)
        flick(p, QPointF(ax + 11, ay + 4), QPointF(ax + 16, ay + 2.5), QPointF(ax + 21 + ext, ay + 1), 1.5, ink)

    def _on_ack_clicked(self) -> None:
        if self._acted:
            return
        self._acted = True
        self.ack_btn.setEnabled(False)
        self._anim_timer.stop()
        self._pop_anim.stop()
        try:
            self._on_ack(self.alarm_id)
        finally:
            self.close()

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._anim_timer.isActive():
            self._anim_timer.stop()
        self._pop_anim.stop()
        self.closed_signal.emit(self.alarm_id)
        super().closeEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        top = int(self.SFX_PAD_TOP + self._content_dy)
        if not self._bubble_pixmap.isNull():
            dpr = max(1.0, self._bubble_pixmap.devicePixelRatio())
            lw = self._bubble_pixmap.width() / dpr
            lh = self._bubble_pixmap.height() / dpr
            x = int(round((self._bubble_w - lw) * 0.5))
            y = int(top + round((self._bubble_h - lh) * 0.5))
            p.drawPixmap(x, y, self._bubble_pixmap)
        else:
            w = float(self._bubble_w)
            h = float(self._bubble_h)
            bw = 2.0
            half = bw * 0.5
            p.setBrush(QColor(COL_WHITE))
            p.setPen(QPen(QColor(COL_INK), bw))
            p.drawRoundedRect(QRectF(half, top + half, w - bw, h - 24.0), 42.0, 42.0)
        # Subtle vibration flicks drawn in the outer transparent margin above the bubble
        self._paint_vibration_flicks(p)
        p.end()


# ---------------------------------------------------------------------------
# Audio engine (QtMultimedia -> winmm MCI -> in-memory wind-chime WAV)
# ---------------------------------------------------------------------------
class AlarmAudioPlayer(QObject):
    """Plays custom or built-in default alarm audio with seamless fallback to MCI / in-memory chime WAV."""

    playback_changed = Signal(bool)
    audio_notice = Signal(str)
    CUSTOM_ALARM_NAMES = ("custom_alarm.mp3", "custom_alarm.wav", "custom_alarm.ogg")
    FALLBACK_NOTICE_TEXT = "找不到自定义铃声或格式不支持，已临时使用默认纯白瓷铃声"
    DEFAULT_RINGTONE_LABEL = "纯白瓷（默认）"
    MAX_RING_DURATION_SEC = 180

    def __init__(
        self,
        base_dir: Path,
        assets_dir: Path | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.base_dir = Path(base_dir)
        self.assets_dir = Path(assets_dir) if assets_dir is not None else (self.base_dir / "assets")
        self._playing = False
        self._last_backend = "none"
        self._used_fallback = False
        self._active_is_custom = False
        self._playing_default_fallback = False
        self._mci_alias: str | None = None
        self._chime_wav_bytes: bytes | None = None
        self._chime_wav_buf = None
        self._active_volume = 80
        self._active_muted = False
        self._start_ms = 0
        self._end_ms = 16000
        self._loop = False

        self._player = None
        self._audio_output = None
        self._init_qt_audio()

        self._clip_timer = QTimer(self)
        self._clip_timer.setInterval(50)
        self._clip_timer.timeout.connect(self._on_clip_tick)

        self._max_ring_timer = QTimer(self)
        self._max_ring_timer.setSingleShot(True)
        self._max_ring_timer.timeout.connect(self._on_max_ring_timeout)

    def _init_qt_audio(self) -> None:
        try:
            from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer

            self._audio_output = QAudioOutput(self)
            self._player = QMediaPlayer(self)
            self._player.setAudioOutput(self._audio_output)
            self._player.mediaStatusChanged.connect(self._on_media_status_changed)
            self._player.errorOccurred.connect(self._on_qt_error)
        except Exception:
            self._player = None
            self._audio_output = None

    @property
    def is_playing(self) -> bool:
        return self._playing

    @property
    def last_backend(self) -> str:
        return self._last_backend

    @property
    def used_fallback(self) -> bool:
        return self._used_fallback

    @property
    def is_alarm_ringing(self) -> bool:
        """True only while a formal (looping) alarm ring is active; preview playback returns False."""
        return self._playing and self._loop

    def _effective_volume_float(self) -> float:
        if self._active_muted:
            return 0.0
        return max(0.0, min(1.0, self._active_volume / 100.0))

    def apply_volume(self, volume: int, muted: bool) -> None:
        self._active_volume = max(0, min(100, int(volume)))
        self._active_muted = bool(muted)
        if self._audio_output is not None:
            self._audio_output.setVolume(self._effective_volume_float())
            self._audio_output.setMuted(self._active_muted)
        if self._mci_alias:
            vol_1000 = 0 if self._active_muted else self._active_volume * 10
            self._mci_send(f"setaudio {self._mci_alias} volume to {vol_1000}")

    def _asset_search_dirs(self) -> list[Path]:
        dirs: list[Path] = []
        for d in (self.base_dir / "assets", self.assets_dir):
            if d not in dirs:
                dirs.append(d)
        return dirs

    @staticmethod
    def _is_valid_audio_file(path: Path) -> bool:
        try:
            return path.exists() and path.is_file() and path.stat().st_size > 0
        except OSError:
            return False

    def find_default_alarm_path(self) -> Path | None:
        for d in self._asset_search_dirs():
            default_wav = d / "default_alarm.wav"
            if self._is_valid_audio_file(default_wav):
                return default_wav
        return None

    def find_auto_custom_alarm_path(self) -> Path | None:
        for name in self.CUSTOM_ALARM_NAMES:
            candidate = self.base_dir / name
            if self._is_valid_audio_file(candidate):
                return candidate
        for d in self._asset_search_dirs():
            for name in self.CUSTOM_ALARM_NAMES:
                candidate = d / name
                if self._is_valid_audio_file(candidate):
                    return candidate
        return None

    def describe_active_ringtone(self, config: AppConfig) -> tuple[str, str, bool]:
        """Return (display_name, tooltip, is_custom_missing) for the UI."""
        mode = config.alarm_sound_mode
        if mode == "default":
            return (self.DEFAULT_RINGTONE_LABEL, "内置原创铃声：assets/default_alarm.wav", False)
        if mode == "custom":
            raw_path = (config.custom_alarm_path or "").strip()
            if raw_path:
                p = Path(raw_path)
                if self._is_valid_audio_file(p):
                    return (p.name, str(p), False)
                return (f"{p.name}（不可用）", f"{self.FALLBACK_NOTICE_TEXT}\n原路径：{p}", True)
            return (self.DEFAULT_RINGTONE_LABEL, "内置原创铃声：assets/default_alarm.wav", False)
        auto_path = self.find_auto_custom_alarm_path()
        if auto_path is not None:
            return (auto_path.name, str(auto_path), False)
        return (self.DEFAULT_RINGTONE_LABEL, "内置原创铃声：assets/default_alarm.wav", False)

    def resolve_alarm_audio_path(self, config: AppConfig) -> tuple[Path | None, bool, bool]:
        """Resolve alarm audio path according to mode priority.

        Returns (path_or_none, is_custom_source, used_missing_fallback).
        """
        mode = config.alarm_sound_mode

        # 1. Explicit custom selection
        if mode == "custom":
            raw_path = (config.custom_alarm_path or "").strip()
            if raw_path:
                p = Path(raw_path)
                if self._is_valid_audio_file(p):
                    return (p, True, False)
            return (self.find_default_alarm_path(), False, True)

        # 2. Force built-in default (not overridden by same-dir custom_alarm.*)
        if mode == "default":
            return (self.find_default_alarm_path(), False, False)

        # 3. Auto mode: respect legacy explicit non-default audio_file first
        raw_cfg = (config.audio_file or "").strip().replace("\\", "/")
        is_default_cfg = raw_cfg in ("", "assets/default_alarm.wav")
        if not is_default_cfg:
            configured = config.resolve_audio_path(self.base_dir)
            if self._is_valid_audio_file(configured):
                return (configured, True, False)
            bundled = config.resolve_audio_path(self.assets_dir.parent)
            if self._is_valid_audio_file(bundled):
                return (bundled, True, False)
            return (None, False, True)

        # Auto-discover custom_alarm.* in program dir or assets/
        auto_custom = self.find_auto_custom_alarm_path()
        if auto_custom is not None:
            return (auto_custom, True, False)

        # Built-in default_alarm.wav
        return (self.find_default_alarm_path(), False, False)

    def _play_default_fallback(self, emit_notice: bool = False) -> bool:
        self._used_fallback = True
        self._active_is_custom = False
        self._playing_default_fallback = True
        if emit_notice:
            self.audio_notice.emit(self.FALLBACK_NOTICE_TEXT)
        default_wav = self.find_default_alarm_path()
        if default_wav is not None:
            if self._try_play_qt(default_wav):
                return True
            if self._try_play_mci(default_wav):
                return True
        return self._try_play_fallback_wav()

    def play(self, config: AppConfig, preview: bool = False) -> bool:
        """Play alarm audio using config. Respects mute and falls back gracefully."""
        self.stop()
        self._active_volume = max(0, min(100, int(config.audio_volume)))
        self._active_muted = bool(config.audio_muted)
        if self._active_muted and not preview:
            self._last_backend = "muted"
            return False

        self._start_ms = max(0, int(round(config.audio_start_sec * 1000.0)))
        self._end_ms = int(round(config.audio_end_sec * 1000.0)) if config.audio_end_sec > 0 else 0
        # Formal alarm ringing always loops until acknowledged (or safety timeout); preview plays once.
        self._loop = not preview
        self._used_fallback = False
        self._active_is_custom = False
        self._playing_default_fallback = False

        started = False
        audio_path, is_custom, missing_fallback = self.resolve_alarm_audio_path(config)
        if missing_fallback:
            started = self._play_default_fallback(emit_notice=(config.alarm_sound_mode == "custom"))
        elif audio_path is not None and audio_path.exists() and audio_path.is_file():
            self._active_is_custom = is_custom
            if self._try_play_qt(audio_path):
                started = True
            elif self._try_play_mci(audio_path):
                started = True
            elif is_custom:
                started = self._play_default_fallback(emit_notice=True)

        if not started:
            self._used_fallback = True
            started = self._try_play_fallback_wav()

        if started and not preview and self.MAX_RING_DURATION_SEC > 0:
            self._max_ring_timer.start(int(self.MAX_RING_DURATION_SEC * 1000))
        return started

    def _try_play_qt(self, audio_path: Path) -> bool:
        if self._player is None or self._audio_output is None:
            return False
        try:
            self._audio_output.setVolume(self._effective_volume_float())
            self._audio_output.setMuted(self._active_muted)
            self._player.setSource(QUrl.fromLocalFile(str(audio_path)))
            if self._start_ms > 0:
                self._player.setPosition(self._start_ms)
            self._player.play()
            self._playing = True
            self._last_backend = "qt"
            self._clip_timer.start()
            self.playback_changed.emit(True)
            return True
        except Exception:
            return False

    def _on_max_ring_timeout(self) -> None:
        if not self._playing:
            return
        self.stop()
        mins = max(1, int(round(self.MAX_RING_DURATION_SEC / 60)))
        self.audio_notice.emit(f"响铃已达 {mins} 分钟上限，已自动停止（提醒仍保留待确认）")

    def _on_media_status_changed(self, status) -> None:
        if not self._playing or self._last_backend != "qt" or self._player is None:
            return
        try:
            from PySide6.QtMultimedia import QMediaPlayer

            if status == QMediaPlayer.MediaStatus.EndOfMedia:
                if self._loop:
                    if self._audio_output is not None:
                        self._audio_output.setVolume(self._effective_volume_float())
                    self._player.setPosition(self._start_ms)
                    self._player.play()
                else:
                    self.stop()
        except Exception:
            pass

    def _on_qt_error(self, *args) -> None:
        if self._playing and self._last_backend == "qt":
            self._clip_timer.stop()
            if self._player is not None:
                try:
                    self._player.stop()
                except Exception:
                    pass
            if self._active_is_custom and not self._playing_default_fallback:
                self._play_default_fallback(emit_notice=True)
            else:
                self._used_fallback = True
                self._try_play_fallback_wav()

    def _on_clip_tick(self) -> None:
        if not self._playing:
            self._clip_timer.stop()
            return
        if self._last_backend == "qt" and self._player is not None and self._audio_output is not None:
            dur_ms = int(self._player.duration())
            pos_ms = int(self._player.position())
            target_end = 0
            if self._end_ms > self._start_ms:
                target_end = self._end_ms if (dur_ms <= 0 or self._end_ms <= dur_ms) else 0
            if target_end > 0:
                remaining_ms = target_end - pos_ms
                if remaining_ms <= 0:
                    if self._loop:
                        self._audio_output.setVolume(self._effective_volume_float())
                        self._player.setPosition(self._start_ms)
                        self._player.play()
                    else:
                        self.stop()
                    return
                if remaining_ms <= 300:
                    fade = max(0.0, remaining_ms / 300.0)
                    self._audio_output.setVolume(self._effective_volume_float() * fade)
        elif self._last_backend == "mci" and self._mci_alias:
            if self._end_ms > self._start_ms:
                pos_str = self._mci_query(f"status {self._mci_alias} position")
                len_str = self._mci_query(f"status {self._mci_alias} length")
                try:
                    pos_ms = int(pos_str)
                    dur_ms = int(len_str)
                    target_end = self._end_ms if (dur_ms <= 0 or self._end_ms <= dur_ms) else 0
                    if target_end > 0:
                        rem = target_end - pos_ms
                        if rem <= 0:
                            if self._loop:
                                vol_1000 = 0 if self._active_muted else self._active_volume * 10
                                self._mci_send(f"setaudio {self._mci_alias} volume to {vol_1000}")
                                self._mci_send(f"play {self._mci_alias} from {self._start_ms}")
                            else:
                                self.stop()
                        elif rem <= 300:
                            fade = max(0.0, rem / 300.0)
                            vol_1000 = 0 if self._active_muted else int(self._active_volume * 10 * fade)
                            self._mci_send(f"setaudio {self._mci_alias} volume to {vol_1000}")
                except (TypeError, ValueError):
                    pass

    @staticmethod
    def _mci_send(cmd: str) -> int:
        if sys.platform != "win32":
            return 1
        try:
            winmm = ctypes.WinDLL("winmm")
            return int(winmm.mciSendStringW(cmd, None, 0, None))
        except Exception:
            return 1

    @staticmethod
    def _mci_query(cmd: str) -> str:
        if sys.platform != "win32":
            return ""
        try:
            winmm = ctypes.WinDLL("winmm")
            buf = ctypes.create_unicode_buffer(128)
            rc = winmm.mciSendStringW(cmd, buf, len(buf), None)
            return buf.value if rc == 0 else ""
        except Exception:
            return ""

    def _try_play_mci(self, audio_path: Path) -> bool:
        if sys.platform != "win32":
            return False
        alias = f"qa_{uuid.uuid4().hex[:8]}"
        escaped = str(audio_path).replace('"', '""')
        if self._mci_send(f'open "{escaped}" type mpegvideo alias {alias}') != 0:
            return False
        self._mci_send(f"set {alias} time format milliseconds")
        vol_1000 = 0 if self._active_muted else self._active_volume * 10
        self._mci_send(f"setaudio {alias} volume to {vol_1000}")
        cmd = f"play {alias} from {self._start_ms}"
        if self._loop and self._end_ms <= self._start_ms:
            cmd += " repeat"
        if self._mci_send(cmd) != 0:
            self._mci_send(f"close {alias}")
            return False
        self._mci_alias = alias
        self._playing = True
        self._last_backend = "mci"
        self._clip_timer.start()
        self.playback_changed.emit(True)
        return True

    def _try_play_fallback_wav(self) -> bool:
        if self._chime_wav_bytes is None:
            self._chime_wav_bytes = synthesize_chime_wav_bytes()
            self._chime_wav_buf = ctypes.create_string_buffer(
                self._chime_wav_bytes,
                len(self._chime_wav_bytes),
            )
        self._last_backend = "wav"
        self._playing = True
        if sys.platform == "win32":
            try:
                winmm = ctypes.WinDLL("winmm")
                winmm.PlaySoundW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]
                winmm.PlaySoundW.restype = ctypes.c_bool
                snd_async = 0x0001
                snd_nodefault = 0x0002
                snd_memory = 0x0004
                snd_loop = 0x0008
                flags = snd_memory | snd_async | snd_nodefault
                if self._loop:
                    flags |= snd_loop
                if not winmm.PlaySoundW(self._chime_wav_buf, None, flags):
                    self._playing = False
                    return False
            except Exception:
                self._playing = False
                return False
        self.playback_changed.emit(True)
        return True

    def stop(self) -> None:
        was_playing = self._playing
        self._playing = False
        if self._clip_timer.isActive():
            self._clip_timer.stop()
        if self._max_ring_timer.isActive():
            self._max_ring_timer.stop()
        if self._player is not None:
            try:
                self._player.stop()
                self._player.setSource(QUrl())
            except Exception:
                pass
        if self._mci_alias:
            alias = self._mci_alias
            self._mci_alias = None
            self._mci_send(f"stop {alias}")
            self._mci_send(f"close {alias}")
        if sys.platform == "win32" and self._last_backend == "wav":
            try:
                winmm = ctypes.WinDLL("winmm")
                winmm.PlaySoundW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]
                winmm.PlaySoundW.restype = ctypes.c_bool
                winmm.PlaySoundW(None, None, 0)
            except Exception:
                pass
        if was_playing:
            self.playback_changed.emit(False)


# ---------------------------------------------------------------------------
# Auto-start manager (read-only on init; write/delete ONLY on user toggle)
# ---------------------------------------------------------------------------
class AutoStartManager:
    """Manages Windows Startup folder silent VBS launcher."""

    def __init__(self, launcher_script: Path, startup_dir: Path | None = None) -> None:
        self.launcher_script = Path(launcher_script)
        if startup_dir is not None:
            self.startup_dir = Path(startup_dir)
        else:
            appdata = os.environ.get("APPDATA", "")
            self.startup_dir = Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
        self.vbs_path = self.startup_dir / AUTOSTART_VBS_NAME

    def is_enabled(self) -> bool:
        try:
            return self.vbs_path.exists()
        except OSError:
            return False

    def set_enabled(self, enabled: bool) -> bool:
        if enabled:
            try:
                self.startup_dir.mkdir(parents=True, exist_ok=True)
                content = (
                    "Option Explicit\r\n"
                    "Dim shell, fso, target\r\n"
                    'Set shell = CreateObject("WScript.Shell")\r\n'
                    'Set fso = CreateObject("Scripting.FileSystemObject")\r\n'
                    f'target = "{str(self.launcher_script).replace(chr(34), chr(34) * 2)}"\r\n'
                    "If fso.FileExists(target) Then\r\n"
                    '    shell.Run "wscript.exe """ & target & """", 0, False\r\n'
                    "End If\r\n"
                )
                self.vbs_path.write_bytes(codecs.BOM_UTF16_LE + content.encode("utf-16-le"))
                return True
            except OSError:
                return False
        else:
            try:
                if self.vbs_path.exists():
                    self.vbs_path.unlink()
                return True
            except OSError:
                return False


# ---------------------------------------------------------------------------
# Alarm row card widget (clean 1px solid #111111 sharp strip)
# ---------------------------------------------------------------------------
class AlarmRowCard(ComicCard):
    """Single item strip in the reminder list."""

    def __init__(
        self,
        item: AlarmItem,
        checked: bool,
        mono: float,
        callbacks: dict[str, Callable[[str], None]],
        on_check_changed: Callable[[str, bool], None],
        editing: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        is_done = item.status == "completed"
        is_waiting = item.status == "waiting_ack"
        self._editing = bool(editing)
        bw = 2.6 if self._editing else (2.0 if is_waiting else 1.0)
        bcol = COL_INK if (self._editing or is_waiting) else (COL_DONE_BORDER if is_done else COL_INK)
        super().__init__(
            parent=parent,
            border_width=bw,
            bg_color=COL_DONE_BG if (is_done and not self._editing) else COL_WHITE,
            border_color=bcol,
            halftone_bottom=self._editing,
        )
        self.alarm_id = item.id
        self._callbacks = callbacks
        self._on_check_changed = on_check_changed

        outer = QHBoxLayout(self)
        outer.setContentsMargins(10, 8, 10, 8)
        outer.setSpacing(8)

        self.checkbox = InsCheckBox("", self)
        self.checkbox.setFixedWidth(18)
        self.checkbox.setChecked(checked)
        self.checkbox.toggled.connect(lambda state: self._on_check_changed(self.alarm_id, state))
        outer.addWidget(self.checkbox, 0, Qt.AlignmentFlag.AlignVCenter)

        info_col = QVBoxLayout()
        info_col.setSpacing(3)

        meta_row = QHBoxLayout()
        meta_row.setSpacing(6)
        kind_text = {"countdown": "倒计时", "interval": "循环", "fixed": "闹钟"}.get(item.kind, "提醒")
        badge_bg = COL_DONE_BORDER if is_done else (COL_INK if is_waiting else COL_MUTED_BG)
        badge_fg = COL_WHITE if (is_done or is_waiting) else COL_INK
        kind_lbl = QLabel(kind_text, self)
        kind_lbl.setStyleSheet(
            f"background:{badge_bg}; color:{badge_fg}; font-family:'{FONT_FAMILY}'; "
            "font-size:10px; font-weight:bold; padding:1px 5px; border-radius:0px;"
        )
        meta_row.addWidget(kind_lbl, 0)

        status_col = COL_DONE_TEXT if is_done else (COL_INK if is_waiting else COL_SUBTEXT)
        status_lbl = QLabel(item.status_label(), self)
        status_lbl.setStyleSheet(
            f"color:{status_col}; font-family:'{FONT_FAMILY}'; font-size:10px; font-weight:bold;"
        )
        meta_row.addWidget(status_lbl, 0)

        if item.kind == "fixed":
            rep_lbl = QLabel(item.repeat_label(), self)
            rep_lbl.setStyleSheet(
                f"color:{COL_DONE_TEXT if is_done else COL_SUBTEXT}; font-family:'{FONT_FAMILY}'; font-size:10px;"
            )
            meta_row.addWidget(rep_lbl, 0)
        elif item.kind == "interval" and item.round_count > 0:
            rnd_lbl = QLabel(f"第{item.round_count + 1}轮", self)
            rnd_lbl.setStyleSheet(
                f"color:{COL_DONE_TEXT if is_done else COL_SUBTEXT}; font-family:'{FONT_FAMILY}'; font-size:10px;"
            )
            meta_row.addWidget(rnd_lbl, 0)

        meta_row.addStretch(1)
        info_col.addLayout(meta_row)

        if item.kind == "fixed":
            time_str = f"{item.hour:02d}:{item.minute:02d}"
        else:
            rem = item.current_remaining(mono)
            time_str = format_clock_remaining(rem)

        time_lbl = QLabel(time_str, self)
        time_lbl.setStyleSheet(
            f"color:{COL_DONE_TEXT if is_done else COL_INK}; font-family:'{FONT_FAMILY}'; "
            "font-size:16px; font-weight:bold;"
        )
        self.time_label = time_lbl

        desc_text = item.note.strip() if item.note.strip() else item.display_message()
        note_lbl = QLabel(desc_text, self)
        note_lbl.setWordWrap(True)
        note_lbl.setStyleSheet(
            f"color:{COL_DONE_TEXT if is_done else COL_SUBTEXT}; font-family:'{FONT_FAMILY}'; font-size:11px;"
        )

        head_row = QHBoxLayout()
        head_row.setSpacing(6)
        head_row.addWidget(time_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        if item.kind != "fixed":
            total_lbl = QLabel(f"/ {format_duration_cn(item.duration_sec)}", self)
            total_lbl.setStyleSheet(
                f"color:{COL_DONE_TEXT if is_done else COL_SUBTEXT}; font-family:'{FONT_FAMILY}'; font-size:10px;"
            )
            head_row.addWidget(total_lbl, 0, Qt.AlignmentFlag.AlignBottom)
        head_row.addStretch(1)
        info_col.addLayout(head_row)
        info_col.addWidget(note_lbl)

        self.progress_bar: ComicProgressBar | None = None
        if item.kind in ("countdown", "interval"):
            bar = ComicProgressBar(self)
            bar.set_progress(item.progress(mono), muted=is_done)
            self.progress_bar = bar
            info_col.addWidget(bar)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(5)
        btn_row.addStretch(1)

        if is_waiting:
            ack_btn = ComicButton("知道了", self, primary=True, compact=True)
            ack_btn.clicked.connect(lambda: self._callbacks["ack"](self.alarm_id))
            btn_row.addWidget(ack_btn)
        elif is_done:
            re_btn = ComicButton("重开", self, compact=True)
            re_btn.clicked.connect(lambda: self._callbacks["restart"](self.alarm_id))
            btn_row.addWidget(re_btn)
        elif item.kind in ("countdown", "interval"):
            toggle_text = "暂停" if item.status == "running" else "继续"
            tg_btn = ComicButton(toggle_text, self, compact=True)
            tg_btn.clicked.connect(lambda: self._callbacks["toggle"](self.alarm_id))
            btn_row.addWidget(tg_btn)

            rs_btn = ComicButton("重置", self, compact=True)
            rs_btn.clicked.connect(lambda: self._callbacks["reset"](self.alarm_id))
            btn_row.addWidget(rs_btn)
        else:
            en_text = "停用" if item.enabled else "启用"
            en_btn = ComicButton(en_text, self, compact=True)
            en_btn.clicked.connect(lambda: self._callbacks["toggle"](self.alarm_id))
            btn_row.addWidget(en_btn)

        ed_btn = ComicButton("编辑", self, compact=True)
        ed_btn.clicked.connect(lambda: self._callbacks["edit"](self.alarm_id))
        btn_row.addWidget(ed_btn)

        del_btn = ComicButton("删除", self, compact=True)
        del_btn.clicked.connect(lambda: self._callbacks["delete"](self.alarm_id))
        btn_row.addWidget(del_btn)

        info_col.addLayout(btn_row)
        outer.addLayout(info_col, 1)

    def refresh_live(self, item: AlarmItem, mono: float) -> None:
        if item.kind in ("countdown", "interval"):
            self.time_label.setText(format_clock_remaining(item.current_remaining(mono)))
            if self.progress_bar is not None:
                self.progress_bar.set_progress(item.progress(mono), muted=(item.status == "completed"))


# ---------------------------------------------------------------------------
# Main window: Pure horizontal B&W comic panel layout (5 panels total)
# ---------------------------------------------------------------------------
class AlarmMainWindow(QMainWindow):
    """Main desktop panel for 黑白漫画风闹钟 v1.3.1 (horizontal 5-panel B&W comic grid)."""

    state_changed = Signal()
    autostart_toggled = Signal(bool)
    config_changed = Signal()
    mute_toggled = Signal(bool)
    preview_requested = Signal(bool)
    ringtone_selected = Signal(str)
    ringtone_reset_requested = Signal()
    hidden_to_tray = Signal()

    def __init__(
        self,
        store: AlarmStore,
        icon_pixmap: QPixmap,
        app_icon: QIcon,
        autostart_enabled: bool,
        on_ack_callback: Callable[[str], None] | None = None,
        assets_dir: Path | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.store = store
        self._icon_pixmap = icon_pixmap
        self._app_icon = app_icon
        self._on_ack_callback = on_ack_callback
        self._selected_ids: set[str] = set()
        self._editing_id: str | None = None
        self._row_widgets: dict[str, AlarmRowCard] = {}
        self._allow_close = False
        self._updating_controls = False
        self._prefs_ready = False
        self._assets_dir = Path(assets_dir) if assets_dir is not None else (Path(__file__).resolve().parent / "assets")
        self._ico_path = self._assets_dir / "alarm_icon.ico"
        self._win32_hicons: list[int] = []
        self._win32_icon_applied = False
        self._ringtone_name_full = AlarmAudioPlayer.DEFAULT_RINGTONE_LABEL

        self.setWindowTitle(DISPLAY_APP_NAME)
        self.setWindowIcon(app_icon)
        self.setMinimumSize(860, 560)
        self._restore_window_geometry()
        self._apply_stylesheet()
        self._build_ui(autostart_enabled)
        self._restore_form_prefs()
        self.refresh_list()
        self.refresh_dial()
        self.sync_audio_controls()
        self._prefs_ready = True

    def _restore_window_geometry(self) -> None:
        cfg = self.store.config
        w = max(860, int(cfg.window_w))
        h = max(560, int(cfg.window_h))
        self.resize(w, h)
        if cfg.window_x is None or cfg.window_y is None:
            return
        cand = QRect(int(cfg.window_x), int(cfg.window_y), w, h)
        screens = QGuiApplication.screens()
        visible = any(
            (inter := cand.intersected(s.availableGeometry())).width() >= 120 and inter.height() >= 80
            for s in screens
        )
        if visible:
            self.move(int(cfg.window_x), int(cfg.window_y))
        else:
            primary = QGuiApplication.primaryScreen()
            if primary is not None:
                avail = primary.availableGeometry()
                self.move(avail.x() + max(0, (avail.width() - w) // 2), avail.y() + max(0, (avail.height() - h) // 2))

    def _restore_form_prefs(self) -> None:
        cfg = self.store.config
        self._updating_controls = True
        try:
            self._apply_preset(max(1, int(cfg.last_countdown_sec)))
            self.cd_loop_chk.setChecked(bool(cfg.last_interval_checked))
            self._switch_mode(int(cfg.last_mode))
        finally:
            self._updating_controls = False

    def _sync_window_geometry_to_config(self) -> bool:
        if self.isMinimized() or self.isMaximized():
            return False
        geo = self.geometry()
        cfg = self.store.config
        nx, ny, nw, nh = int(geo.x()), int(geo.y()), max(860, int(geo.width())), max(560, int(geo.height()))
        if (cfg.window_x, cfg.window_y, cfg.window_w, cfg.window_h) == (nx, ny, nw, nh):
            return False
        cfg.window_x = nx
        cfg.window_y = ny
        cfg.window_w = nw
        cfg.window_h = nh
        return True

    def _apply_stylesheet(self) -> None:
        self.setStyleSheet(
            f"""
            QMainWindow, QWidget#centralRoot {{
                background: {COL_WHITE};
                font-family: '{FONT_FAMILY}';
                color: {COL_INK};
            }}
            QLabel {{
                color: {COL_INK};
                background: transparent;
            }}
            QLineEdit#noteEdit, QComboBox {{
                background: {COL_WHITE};
                color: {COL_INK};
                border: 1.5px solid {COL_INK};
                border-radius: 5px;
                padding: 4px 10px;
                font-family: '{FONT_FAMILY}';
                font-size: 12px;
            }}
            QLineEdit#noteEdit:focus, QComboBox:focus {{
                border: 2px solid {COL_INK};
                background: {COL_WHITE};
            }}
            QComboBox::drop-down {{
                border: none;
                width: 24px;
            }}
            QSlider::groove:horizontal {{
                height: 5px;
                background: #DFDFDF;
                border: 1px solid #BDBDBD;
                border-radius: 2px;
            }}
            QSlider::sub-page:horizontal {{
                height: 5px;
                background: {COL_INK};
                border: 1px solid {COL_INK};
                border-radius: 2px;
            }}
            QSlider::handle:horizontal {{
                width: 15px;
                height: 15px;
                margin: -6px 0;
                background: {COL_WHITE};
                border: 2px solid {COL_INK};
                border-radius: 8px;
            }}
            QSlider::handle:horizontal:hover {{
                background: {COL_INK};
            }}
            QScrollArea {{
                border: none;
                background: transparent;
            }}
            QScrollBar:vertical {{
                width: 6px;
                background: transparent;
                margin: 2px 0;
            }}
            QScrollBar::handle:vertical {{
                background: #BBBBBB;
                border-radius: 0px;
                min-height: 24px;
            }}
            QScrollBar::handle:vertical:hover {{
                background: {COL_INK};
            }}
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
                height: 0px;
            }}
            """
        )

    def _build_ui(self, autostart_enabled: bool) -> None:
        root = HalftoneRootWidget(self._assets_dir, self)
        self.setCentralWidget(root)

        outer = QVBoxLayout(root)
        outer.setContentsMargins(0, 0, 10, 10)
        outer.setSpacing(8)

        # Non-blocking corrupt-guard banner (only visible on corrupt JSON)
        self.corrupt_banner = ComicCard(root, border_width=2.0, bg_color=COL_WHITE, border_color=COL_INK, ink_seed=55)
        banner_layout = QHBoxLayout(self.corrupt_banner)
        banner_layout.setContentsMargins(12, 6, 12, 6)
        banner_layout.setSpacing(8)
        self.corrupt_label = QLabel("", self.corrupt_banner)
        self.corrupt_label.setWordWrap(True)
        self.corrupt_label.setStyleSheet(f"font-size:11px; font-weight:bold; color:{COL_INK};")
        banner_layout.addWidget(self.corrupt_label, 1)
        reset_guard_btn = ComicButton("恢复保存", self.corrupt_banner, compact=True, radius=4.5)
        reset_guard_btn.clicked.connect(self._on_reset_corrupt_guard)
        banner_layout.addWidget(reset_guard_btn, 0)
        self.corrupt_banner.setVisible(self.store.corrupt_guard)
        if self.store.corrupt_guard:
            self.corrupt_label.setText(self.store.corrupt_message)
        outer.addWidget(self.corrupt_banner, 0)

        # --------------------------------------------------------------
        # Panel 1: Top row (diagonal '/' split clock panel + 3-bubble status)
        # --------------------------------------------------------------
        self.dial_widget = ComicClockDialWidget(root)
        self.dial_widget.mute_button_clicked.connect(self._on_dial_mute_clicked)
        outer.addWidget(self.dial_widget, 0)

        # --------------------------------------------------------------
        # Bottom row: Left main panel + 10px gutter + Right 2 stacked panels (390)
        # --------------------------------------------------------------
        bottom_row = QHBoxLayout()
        bottom_row.setContentsMargins(10, 0, 2, 0)
        bottom_row.setSpacing(10)

        # Panel 2: Bottom-left Reminder List
        self.list_card = ComicCard(
            root, border_width=2.2, bg_color=COL_WHITE, border_color=COL_INK, ink_seed=303, halftone_bottom=False
        )
        lc_layout = QVBoxLayout(self.list_card)
        lc_layout.setContentsMargins(10, 5, 14, 12)
        lc_layout.setSpacing(6)

        list_head = QHBoxLayout()
        list_head.setSpacing(6)
        self.list_bubble_lbl = ComicBubbleLabel(
            "提醒列表 (0)",
            self.list_card,
            font_px=12,
            tail_x_ratio=0.22,
            tail_height=6.5,
            pad_x=13,
            bubble_height=25,
            angle_deg=-2.5,
            asymmetry_seed=17,
            accent_style="ticks_dot",
        )
        list_head.addWidget(self.list_bubble_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        list_head.addStretch(1)

        self.select_done_btn = ComicButton("勾选已完成", self.list_card, compact=True, ghost=True, radius=4.5)
        self.select_done_btn.setFixedHeight(23)
        self.select_done_btn.clicked.connect(self._on_select_all_completed)
        self.clear_sel_btn = ComicButton("取消全选", self.list_card, compact=True, ghost=True, radius=4.5)
        self.clear_sel_btn.setFixedHeight(23)
        self.clear_sel_btn.clicked.connect(self._on_clear_selection)
        self.del_sel_btn = ComicButton("删除所选", self.list_card, compact=True, ghost=True, radius=4.5)
        self.del_sel_btn.setFixedHeight(23)
        self.del_sel_btn.clicked.connect(self._on_delete_selected)
        list_head.addWidget(self.select_done_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        list_head.addWidget(self.clear_sel_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        list_head.addWidget(self.del_sel_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        lc_layout.addLayout(list_head)

        self.scroll_area = QScrollArea(self.list_card)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list_container = QWidget()
        self.list_container.setStyleSheet("background: transparent;")
        self.list_layout = QVBoxLayout(self.list_container)
        self.list_layout.setContentsMargins(0, 2, 4, 4)
        self.list_layout.setSpacing(7)
        self.list_layout.addStretch(1)
        self.scroll_area.setWidget(self.list_container)
        lc_layout.addWidget(self.scroll_area, 1)

        bottom_row.addWidget(self.list_card, 1)

        # Right column: New Reminder + Merged (Ringtone / Auto-start) comic panel
        right_col_wrap = QWidget(root)
        right_col_wrap.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        right_col_wrap.setFixedWidth(390)
        right_col = QVBoxLayout(right_col_wrap)
        right_col.setContentsMargins(0, 0, 0, 0)
        right_col.setSpacing(10)

        # Panel 3: New / Edit Reminder
        self.input_panel = ComicCard(
            right_col_wrap,
            border_width=2.2,
            bg_color=COL_WHITE,
            border_color=COL_INK,
            ink_seed=409,
            halftone_bottom=True,
        )
        self.input_panel.setMinimumHeight(242)
        ic_layout = QVBoxLayout(self.input_panel)
        ic_layout.setContentsMargins(10, 4, 14, 11)
        ic_layout.setSpacing(2)

        form_head = QHBoxLayout()
        form_head.setSpacing(6)
        self.form_caption_lbl = ComicBubbleLabel(
            "新建提醒",
            self.input_panel,
            font_px=12,
            tail_x_ratio=0.35,
            tail_height=6.5,
            pad_x=13,
            bubble_height=25,
            angle_deg=-1.5,
            asymmetry_seed=29,
            accent_style="ticks",
        )
        form_head.addWidget(self.form_caption_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        form_head.addStretch(1)

        self.link_cd_btn = QPushButton("倒计时", self.input_panel)
        self.link_cd_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.link_cd_btn.setFlat(True)
        self.link_cd_btn.clicked.connect(lambda: self._switch_mode(0))
        form_head.addWidget(self.link_cd_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        sep_lbl = QLabel("|", self.input_panel)
        sep_lbl.setStyleSheet(f"color:{COL_MUTED_TEXT}; font-size:11px;")
        form_head.addWidget(sep_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self.link_fx_btn = QPushButton("闹钟", self.input_panel)
        self.link_fx_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.link_fx_btn.setFlat(True)
        self.link_fx_btn.clicked.connect(lambda: self._switch_mode(1))
        form_head.addWidget(self.link_fx_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        ic_layout.addLayout(form_head)

        self.form_stack = QStackedWidget(self.input_panel)
        self.form_stack.addWidget(self._build_countdown_page())
        self.form_stack.addWidget(self._build_fixed_page())
        ic_layout.addWidget(self.form_stack, 1)

        self.form_feedback_lbl = QLabel("", self.input_panel)
        self.form_feedback_lbl.setWordWrap(False)
        self.form_feedback_lbl.setFixedHeight(16)
        self.form_feedback_lbl.setStyleSheet(
            f"color:{COL_SUBTEXT}; font-family:'{FONT_FAMILY}'; font-size:10px; font-weight:bold; padding-left:4px;"
        )
        self.form_feedback_lbl.setVisible(False)
        ic_layout.addWidget(self.form_feedback_lbl, 0)

        self._feedback_timer = QTimer(self)
        self._feedback_timer.setSingleShot(True)
        self._feedback_timer.setInterval(4500)
        self._feedback_timer.timeout.connect(self._clear_form_feedback)

        self._shake_anim = QVariantAnimation(self)
        self._shake_anim.setDuration(260)
        self._shake_anim.setStartValue(0.0)
        self._shake_anim.setEndValue(1.0)
        self._shake_anim.valueChanged.connect(self._on_shake_value)
        self._shake_anim.finished.connect(self._on_shake_finished)

        right_col.addWidget(self.input_panel, 1)

        # Panel 4 (merged): Ringtone Settings + horizontal ink divider + Auto-start
        self.ringtone_panel = ComicCard(
            right_col_wrap,
            border_width=2.2,
            bg_color=COL_WHITE,
            border_color=COL_INK,
            ink_seed=521,
            halftone_bottom=True,
            divider_y=134.0,
        )
        self.ringtone_panel.setFixedHeight(196)
        self.autostart_panel = self.ringtone_panel
        rt_layout = QVBoxLayout(self.ringtone_panel)
        rt_layout.setContentsMargins(0, 0, 0, 0)
        rt_layout.setSpacing(0)

        # Top section (fixed to match divider_y=134 so notice toggle never shifts the divider gap)
        top_section = QWidget(self.ringtone_panel)
        top_section.setFixedHeight(134)
        top_section.setStyleSheet("background: transparent;")
        top_layout = QVBoxLayout(top_section)
        top_layout.setContentsMargins(11, 4, 14, 6)
        top_layout.setSpacing(0)

        rt_head = QHBoxLayout()
        rt_head.setSpacing(1)
        rt_title = ComicBubbleLabel(
            "铃声设置",
            top_section,
            font_px=12,
            tail_x_ratio=0.58,
            tail_height=6.0,
            pad_x=11,
            bubble_height=24,
            angle_deg=1.5,
            asymmetry_seed=43,
            accent_style="dot",
        )
        rt_head.addWidget(rt_title, 0, Qt.AlignmentFlag.AlignVCenter)
        rt_note_icon = MangaIconLabel(
            self._assets_dir, "music_note_icon", logical_size=17, angle_deg=8.0, parent=top_section
        )
        rt_head.addWidget(rt_note_icon, 0, Qt.AlignmentFlag.AlignTop)
        rt_head.addStretch(1)
        self.preview_btn = ComicButton("试听", top_section, compact=True, invert_hover=True, radius=5.0)
        self.preview_btn.setFixedSize(58, 25)
        self.preview_btn.clicked.connect(self._on_preview_clicked)
        rt_head.addWidget(self.preview_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        top_layout.addLayout(rt_head)

        vol_row = QHBoxLayout()
        vol_row.setContentsMargins(3, 0, 0, 0)
        vol_row.setSpacing(10)
        self.volume_slider = QSlider(Qt.Orientation.Horizontal, top_section)
        self.volume_slider.setFixedHeight(18)
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setValue(self.store.config.audio_volume)
        self.volume_slider.valueChanged.connect(self._on_volume_changed)
        vol_row.addWidget(self.volume_slider, 1)

        self.volume_val_lbl = QLabel(f"{self.store.config.audio_volume}%", top_section)
        self.volume_val_lbl.setFixedWidth(36)
        self.volume_val_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.volume_val_lbl.setStyleSheet(f"font-size:12px; color:{COL_INK}; font-weight:bold;")
        vol_row.addWidget(self.volume_val_lbl, 0)

        self.mute_checkbox = InsCheckBox("静音", top_section)
        self.mute_checkbox.setChecked(self.store.config.audio_muted)
        self.mute_checkbox.toggled.connect(self._on_mute_checkbox_toggled)
        vol_row.addWidget(self.mute_checkbox, 0)

        top_layout.addLayout(vol_row)
        top_layout.addSpacing(6)

        # Custom ringtone row (name + choose + reset default)
        pick_row = QHBoxLayout()
        pick_row.setContentsMargins(3, 0, 0, 0)
        pick_row.setSpacing(6)

        self.ringtone_name_lbl = QLabel(AlarmAudioPlayer.DEFAULT_RINGTONE_LABEL, top_section)
        self.ringtone_name_lbl.setMinimumWidth(80)
        self.ringtone_name_lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.ringtone_name_lbl.setStyleSheet(f"font-size:11px; color:{COL_SUBTEXT};")
        pick_row.addWidget(self.ringtone_name_lbl, 1)

        self.choose_ringtone_btn = ComicButton(
            "选择铃声", top_section, compact=True, invert_hover=True, radius=5.0
        )
        self.choose_ringtone_btn.setFixedSize(68, 24)
        self.choose_ringtone_btn.clicked.connect(self._on_choose_ringtone_clicked)
        pick_row.addWidget(self.choose_ringtone_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self.reset_ringtone_btn = ComicButton(
            "恢复默认", top_section, compact=True, invert_hover=False, radius=5.0
        )
        self.reset_ringtone_btn.setFixedSize(68, 24)
        self.reset_ringtone_btn.clicked.connect(self._on_reset_ringtone_clicked)
        pick_row.addWidget(self.reset_ringtone_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        top_layout.addLayout(pick_row)
        top_layout.addSpacing(4)

        self.ringtone_notice_lbl = QLabel("", top_section)
        self.ringtone_notice_lbl.setWordWrap(False)
        self.ringtone_notice_lbl.setFixedHeight(16)
        self.ringtone_notice_lbl.setStyleSheet(f"font-size:10px; color:{COL_MUTED_TEXT}; padding-left:3px;")
        self.ringtone_notice_lbl.setVisible(False)
        top_layout.addWidget(self.ringtone_notice_lbl)
        top_layout.addStretch(1)

        rt_layout.addWidget(top_section, 0)

        # Bottom section: vertically centered between divider_y=134 and bottom border
        bottom_section = QWidget(self.ringtone_panel)
        bottom_section.setStyleSheet("background: transparent;")
        bottom_layout = QVBoxLayout(bottom_section)
        bottom_layout.setContentsMargins(11, 2, 14, 2)
        bottom_layout.setSpacing(0)
        bottom_layout.addStretch(1)

        as_row = QHBoxLayout()
        as_row.setContentsMargins(0, 0, 0, 0)
        as_row.setSpacing(9)
        as_title = ComicBubbleLabel(
            "自启设置",
            bottom_section,
            font_px=12,
            tail_side="right",
            tail_height=7.0,
            pad_x=11,
            bubble_height=24,
            angle_deg=-1.0,
            asymmetry_seed=61,
            accent_style="none",
        )
        as_row.addWidget(as_title, 0, Qt.AlignmentFlag.AlignVCenter)

        self.autostart_checkbox = InsCheckBox("开机静默自启", bottom_section)
        self.autostart_checkbox.setChecked(autostart_enabled)
        self.autostart_checkbox.toggled.connect(self._on_autostart_checkbox_toggled)
        as_row.addWidget(self.autostart_checkbox, 0, Qt.AlignmentFlag.AlignVCenter)
        as_row.addStretch(1)
        bottom_layout.addLayout(as_row)
        bottom_layout.addStretch(1)

        rt_layout.addWidget(bottom_section, 1)

        right_col.addWidget(self.ringtone_panel, 0)

        bottom_row.addWidget(right_col_wrap, 0)
        outer.addLayout(bottom_row, 1)

        self._update_mode_links(0)

    def _update_mode_links(self, index: int) -> None:
        for idx, btn in ((0, self.link_cd_btn), (1, self.link_fx_btn)):
            active = idx == index
            locked = self._editing_id is not None
            f = QFont(FONT_FAMILY, 9)
            f.setBold(active)
            f.setUnderline(active)
            btn.setFont(f)
            btn.setEnabled(not locked)
            btn.setCursor(Qt.CursorShape.ArrowCursor if locked else Qt.CursorShape.PointingHandCursor)
            col = COL_INK if active else ("#B4B4B4" if locked else COL_MUTED_TEXT)
            btn.setStyleSheet(
                f"QPushButton {{ background:transparent; border:none; padding:1px 4px; color:{col}; }}"
                f"QPushButton:hover {{ color:{COL_INK if not locked else col}; }}"
            )

    def _build_countdown_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(4, 0, 0, 1)
        layout.setSpacing(7)

        self.cd_time_row_widget = QWidget(page)
        self.cd_time_row_layout = QHBoxLayout(self.cd_time_row_widget)
        self.cd_time_row_layout.setContentsMargins(0, 0, 0, 0)
        self.cd_time_row_layout.setSpacing(8)
        self.cd_hour = NumberStepper(0, 99, 1, "时", self.cd_time_row_widget)
        self.cd_min = NumberStepper(0, 59, 0, "分", self.cd_time_row_widget)
        self.cd_sec = NumberStepper(0, 59, 0, "秒", self.cd_time_row_widget)
        self.cd_time_row_layout.addWidget(self.cd_hour, 1)
        self.cd_time_row_layout.addWidget(self.cd_min, 1)
        self.cd_time_row_layout.addWidget(self.cd_sec, 1)
        layout.addWidget(self.cd_time_row_widget)

        preset_row = QHBoxLayout()
        preset_row.setSpacing(7)
        for label, secs in (("15分", 900), ("30分", 1800), ("1小时", 3600), ("2小时", 7200)):
            pb = ComicButton(label, page, compact=True, radius=7.0, halftone_bg=True)
            pb.setFixedHeight(27)
            pb.clicked.connect(lambda _=False, s=secs: self._apply_preset(s))
            preset_row.addWidget(pb, 1)
        layout.addLayout(preset_row)

        self.cd_note = QLineEdit(page)
        self.cd_note.setObjectName("noteEdit")
        self.cd_note.setFixedHeight(32)
        self.cd_note.setPlaceholderText("备注（留空默认：\u65f6\u95f4\u5230\u4e86(\u0e51\u2022\u0300\u3142\u2022\u0301)\u0648\u2727）")
        self.cd_note.returnPressed.connect(self._on_submit_countdown)
        self._cd_esc_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self.cd_note)
        self._cd_esc_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
        self._cd_esc_shortcut.activated.connect(self._on_note_escape)
        layout.addWidget(self.cd_note)

        self.cd_hour.valueChanged.connect(self._update_cd_placeholder)
        self.cd_min.valueChanged.connect(self._update_cd_placeholder)
        self.cd_sec.valueChanged.connect(self._update_cd_placeholder)

        self.cd_loop_chk = InsCheckBox("手动循环 · 点击「知道了」", page)
        self.cd_loop_chk.setToolTip("点击「知道了」后开始新一轮倒数")
        self.cd_loop_chk.toggled.connect(self._on_cd_loop_toggled)
        layout.addWidget(self.cd_loop_chk)

        layout.addStretch(1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.cd_submit_btn = ComicButton("开始计时", page, primary=True, radius=7.0)
        self.cd_submit_btn.setFixedHeight(36)
        self.cd_submit_btn.clicked.connect(self._on_submit_countdown)
        self.cd_cancel_btn = ComicButton("取消编辑", page, radius=6.0)
        self.cd_cancel_btn.setFixedHeight(36)
        self.cd_cancel_btn.setVisible(False)
        self.cd_cancel_btn.clicked.connect(self._cancel_edit)
        btn_row.addWidget(self.cd_submit_btn, 1)
        btn_row.addWidget(self.cd_cancel_btn, 0)
        layout.addLayout(btn_row)
        return page

    def _build_fixed_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 2, 0, 0)
        layout.setSpacing(9)

        time_row = QHBoxLayout()
        time_row.setSpacing(8)
        now = self.store.now_fn()
        init_h = (now.hour + 1) % 24 if now.minute + 5 >= 60 else now.hour
        init_m = (now.minute + 5) % 60
        self.fx_hour = NumberStepper(0, 23, init_h, "时", page)
        self.fx_min = NumberStepper(0, 59, init_m, "分", page)
        time_row.addWidget(self.fx_hour, 1)
        time_row.addWidget(self.fx_min, 1)
        fmt_lbl = QLabel("24小时制", page)
        fmt_lbl.setStyleSheet(f"color:{COL_MUTED_TEXT}; font-size:11px;")
        time_row.addWidget(fmt_lbl, 0)
        layout.addLayout(time_row)

        self.fx_note = QLineEdit(page)
        self.fx_note.setObjectName("noteEdit")
        self.fx_note.setFixedHeight(32)
        self.fx_note.setPlaceholderText("备注（留空默认：\u65f6\u95f4\u5230\u4e86(\u0e51\u2022\u0300\u3142\u2022\u0301)\u0648\u2727）")
        self.fx_note.returnPressed.connect(self._on_submit_fixed)
        self._fx_esc_shortcut = QShortcut(QKeySequence(Qt.Key.Key_Escape), self.fx_note)
        self._fx_esc_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
        self._fx_esc_shortcut.activated.connect(self._on_note_escape)
        layout.addWidget(self.fx_note)

        rep_row = QHBoxLayout()
        rep_row.setSpacing(8)
        rep_lbl = QLabel("重复", page)
        rep_lbl.setStyleSheet(f"color:{COL_SUBTEXT}; font-size:12px;")
        rep_row.addWidget(rep_lbl)
        self.fx_repeat = QComboBox(page)
        self.fx_repeat.setFixedHeight(30)
        for key in ("once", "daily", "weekdays", "weekends", "custom"):
            self.fx_repeat.addItem(REPEAT_RULE_LABELS[key], key)
        self.fx_repeat.currentIndexChanged.connect(self._on_repeat_changed)
        rep_row.addWidget(self.fx_repeat, 1)
        layout.addLayout(rep_row)

        self.custom_days_box = QWidget(page)
        cd_row = QHBoxLayout(self.custom_days_box)
        cd_row.setContentsMargins(0, 0, 0, 0)
        cd_row.setSpacing(4)
        self.day_btns: list[ComicButton] = []
        for idx, dname in enumerate(DAY_SHORT_NAMES):
            db = ComicButton(dname, self.custom_days_box, compact=True, checkable=True)
            db.setChecked(idx < 5)
            self.day_btns.append(db)
            cd_row.addWidget(db, 1)
        self.custom_days_box.setVisible(False)
        layout.addWidget(self.custom_days_box)

        layout.addStretch(1)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.fx_submit_btn = ComicButton("添加闹钟", page, primary=True, radius=7.0)
        self.fx_submit_btn.setFixedHeight(37)
        self.fx_submit_btn.clicked.connect(self._on_submit_fixed)
        self.fx_cancel_btn = ComicButton("取消编辑", page, radius=6.0)
        self.fx_cancel_btn.setFixedHeight(37)
        self.fx_cancel_btn.setVisible(False)
        self.fx_cancel_btn.clicked.connect(self._cancel_edit)
        btn_row.addWidget(self.fx_submit_btn, 1)
        btn_row.addWidget(self.fx_cancel_btn, 0)
        layout.addLayout(btn_row)
        return page

    # ------------------------------------------------------------------
    # Slots & actions
    # ------------------------------------------------------------------
    def _show_form_feedback(self, message: str, duration_ms: int = 4500) -> None:
        text = (message or "").strip()
        if not text:
            self._clear_form_feedback()
            return
        self.form_feedback_lbl.setText(text)
        self.form_feedback_lbl.setVisible(True)
        self._feedback_timer.start(int(max(800, duration_ms)))

    def _clear_form_feedback(self) -> None:
        if self._feedback_timer.isActive():
            self._feedback_timer.stop()
        self.form_feedback_lbl.clear()
        self.form_feedback_lbl.setVisible(False)

    def _trigger_stepper_shake(self) -> None:
        if self._shake_anim.state() == QVariantAnimation.State.Running:
            self._shake_anim.stop()
        self._shake_anim.start()

    def _on_shake_value(self, value) -> None:
        t = float(value)
        amp = 6.0 * (1.0 - t)
        dx = int(round(math.sin(t * math.pi * 6.0) * amp))
        self.cd_time_row_layout.setContentsMargins(max(0, dx), 0, max(0, -dx), 0)

    def _on_shake_finished(self) -> None:
        self.cd_time_row_layout.setContentsMargins(0, 0, 0, 0)

    def _format_fixed_feedback(self, item: AlarmItem) -> str:
        now = self.store.now_fn()
        occ = next_fixed_occurrence(item, now)
        if occ is None:
            return "已保存定点闹钟"
        diff_sec = max(0.0, (occ - now).total_seconds())
        day_delta = (occ.date() - now.date()).days
        if day_delta == 0:
            day_str = "今天"
        elif day_delta == 1:
            day_str = "明天"
        else:
            day_str = f"{occ.month}月{occ.day}日"
        hhmm = occ.strftime("%H:%M")
        return f"将于{day_str} {hhmm} 响 · 还有 {format_duration_cn(diff_sec)}"

    def _on_note_escape(self) -> None:
        if self._editing_id is not None:
            self._cancel_edit()

    def _switch_mode(self, index: int, force: bool = False) -> None:
        if self._editing_id is not None and not force:
            return
        index = 0 if index <= 0 else 1
        self.form_stack.setCurrentIndex(index)
        self._update_mode_links(index)
        if not force:
            self._clear_form_feedback()
        if self._prefs_ready and not self._updating_controls and self._editing_id is None:
            if self.store.config.last_mode != index:
                self.store.config.last_mode = index
                self.config_changed.emit()

    def _on_cd_loop_toggled(self, checked: bool) -> None:
        if not self._prefs_ready or self._updating_controls or self._editing_id is not None:
            return
        checked = bool(checked)
        if self.store.config.last_interval_checked != checked:
            self.store.config.last_interval_checked = checked
            self.config_changed.emit()

    def _apply_preset(self, secs: int) -> None:
        hours, rem = divmod(secs, 3600)
        mins, s = divmod(rem, 60)
        self.cd_hour.setValue(hours)
        self.cd_min.setValue(mins)
        self.cd_sec.setValue(s)

    def _update_cd_placeholder(self) -> None:
        total = self.cd_hour.value() * 3600 + self.cd_min.value() * 60 + self.cd_sec.value()
        if total > 0:
            self.cd_note.setPlaceholderText("备注（留空默认：\u65f6\u95f4\u5230\u4e86(\u0e51\u2022\u0300\u3142\u2022\u0301)\u0648\u2727）")
            if self.form_feedback_lbl.isVisible() and "时长不能为 0" in self.form_feedback_lbl.text():
                self._clear_form_feedback()
            if self._prefs_ready and not self._updating_controls and self._editing_id is None:
                if self.store.config.last_countdown_sec != total:
                    self.store.config.last_countdown_sec = total
                    self.config_changed.emit()
        else:
            self.cd_note.setPlaceholderText("备注（请先设置大于 0 的时长）")

    def _on_repeat_changed(self) -> None:
        rule = self.fx_repeat.currentData()
        self.custom_days_box.setVisible(rule == "custom")

    def _on_submit_countdown(self) -> None:
        total = self.cd_hour.value() * 3600 + self.cd_min.value() * 60 + self.cd_sec.value()
        if total <= 0:
            self._show_form_feedback("时长不能为 0，请先设置时间！", duration_ms=3200)
            self._trigger_stepper_shake()
            return
        self._clear_form_feedback()
        note = self.cd_note.text().strip()
        is_interval = self.cd_loop_chk.isChecked()

        if self._editing_id is not None:
            self.store.update_countdown(self._editing_id, total, note=note, is_interval=is_interval, restart=True)
            self._cancel_edit()
        else:
            self.store.add_countdown(total, note=note, is_interval=is_interval, start_now=True)
            self.cd_note.clear()

        self.refresh_list()
        self.refresh_dial()
        self.state_changed.emit()

    def _on_submit_fixed(self) -> None:
        hour = self.fx_hour.value()
        minute = self.fx_min.value()
        note = self.fx_note.text().strip()
        rule = self.fx_repeat.currentData() or "once"
        custom_days = [i for i, btn in enumerate(self.day_btns) if btn.isChecked()]
        if rule == "custom" and not custom_days:
            custom_days = [self.store.now_fn().weekday()]

        target_item: AlarmItem | None
        if self._editing_id is not None:
            target_item = self.store.update_fixed(
                self._editing_id,
                hour=hour,
                minute=minute,
                note=note,
                repeat_rule=rule,
                custom_days=custom_days,
            )
            self._cancel_edit()
        else:
            target_item = self.store.add_fixed(
                hour=hour,
                minute=minute,
                note=note,
                repeat_rule=rule,
                custom_days=custom_days,
                enabled=True,
            )
            self.fx_note.clear()

        if target_item is not None:
            self._show_form_feedback(self._format_fixed_feedback(target_item), duration_ms=5200)

        self.refresh_list()
        self.refresh_dial()
        self.state_changed.emit()

    def _start_edit(self, alarm_id: str) -> None:
        item = self.store.get(alarm_id)
        if item is None:
            return
        self._editing_id = alarm_id
        self.form_caption_lbl.setText("编辑提醒")
        self._clear_form_feedback()
        if item.kind in ("countdown", "interval"):
            self._switch_mode(0, force=True)
            self._apply_preset(item.duration_sec)
            self.cd_note.setText(item.note)
            self.cd_loop_chk.setChecked(item.kind == "interval")
            self.cd_submit_btn.setText("保存修改")
            self.cd_cancel_btn.setVisible(True)
        else:
            self._switch_mode(1, force=True)
            self.fx_hour.setValue(item.hour)
            self.fx_min.setValue(item.minute)
            self.fx_note.setText(item.note)
            idx = self.fx_repeat.findData(item.repeat_rule)
            if idx >= 0:
                self.fx_repeat.setCurrentIndex(idx)
            for i, btn in enumerate(self.day_btns):
                btn.setChecked(i in item.custom_days)
            self.custom_days_box.setVisible(item.repeat_rule == "custom")
            self.fx_submit_btn.setText("保存修改")
            self.fx_cancel_btn.setVisible(True)
        self.refresh_list()

    def _cancel_edit(self) -> None:
        was_editing = self._editing_id is not None
        self._editing_id = None
        self.form_caption_lbl.setText("新建提醒")
        self.cd_submit_btn.setText("开始计时")
        self.cd_cancel_btn.setVisible(False)
        self.fx_submit_btn.setText("添加闹钟")
        self.fx_cancel_btn.setVisible(False)
        self._update_mode_links(self.form_stack.currentIndex())
        if was_editing:
            self.refresh_list()

    def _on_row_ack(self, alarm_id: str) -> None:
        if self._on_ack_callback is not None:
            self._on_ack_callback(alarm_id)
        else:
            self.store.acknowledge(alarm_id)
            self.refresh_list()
            self.refresh_dial()
            self.state_changed.emit()

    def _on_row_toggle(self, alarm_id: str) -> None:
        self.store.toggle_pause(alarm_id)
        self.refresh_list()
        self.refresh_dial()
        self.state_changed.emit()

    def _on_row_reset(self, alarm_id: str) -> None:
        self.store.reset_item(alarm_id)
        self.refresh_list()
        self.refresh_dial()
        self.state_changed.emit()

    def _on_row_restart(self, alarm_id: str) -> None:
        self.store.restart(alarm_id)
        self.refresh_list()
        self.refresh_dial()
        self.state_changed.emit()

    def _on_row_delete(self, alarm_id: str) -> None:
        if self._editing_id == alarm_id:
            self._cancel_edit()
        self._selected_ids.discard(alarm_id)
        self.store.delete_alarm(alarm_id)
        self.refresh_list()
        self.refresh_dial()
        self.state_changed.emit()

    def _on_check_changed(self, alarm_id: str, checked: bool) -> None:
        if checked:
            self._selected_ids.add(alarm_id)
        else:
            self._selected_ids.discard(alarm_id)
        self._update_batch_buttons()

    def _update_batch_buttons(self) -> None:
        done_ids = self.store.completed_ids()
        self.select_done_btn.setEnabled(bool(done_ids))
        self.clear_sel_btn.setEnabled(bool(self._selected_ids))
        self.del_sel_btn.setEnabled(bool(self._selected_ids))

    def _on_select_all_completed(self) -> None:
        self._selected_ids.update(self.store.completed_ids())
        self.refresh_list()

    def _on_clear_selection(self) -> None:
        self._selected_ids.clear()
        self.refresh_list()

    def _on_delete_selected(self) -> None:
        if not self._selected_ids:
            return
        if self._editing_id in self._selected_ids:
            self._cancel_edit()
        self.store.delete_alarms(self._selected_ids)
        self._selected_ids.clear()
        self.refresh_list()
        self.refresh_dial()
        self.state_changed.emit()

    def _on_reset_corrupt_guard(self) -> None:
        self.store.reset_corrupt_guard()
        self.corrupt_banner.setVisible(False)
        self.refresh_list()

    def _on_dial_mute_clicked(self) -> None:
        self.mute_toggled.emit(not self.store.config.audio_muted)

    def _on_volume_changed(self, value: int) -> None:
        if self._updating_controls:
            return
        self.store.config.audio_volume = int(value)
        self.volume_val_lbl.setText(f"{value}%")
        self.config_changed.emit()

    def _on_mute_checkbox_toggled(self, checked: bool) -> None:
        if self._updating_controls:
            return
        self.mute_toggled.emit(bool(checked))

    def _on_autostart_checkbox_toggled(self, checked: bool) -> None:
        if self._updating_controls:
            return
        self.autostart_toggled.emit(bool(checked))

    def _on_preview_clicked(self) -> None:
        self.preview_requested.emit(self.preview_btn.text() == "试听")

    def _on_choose_ringtone_clicked(self) -> None:
        start_dir = ""
        current_custom = (self.store.config.custom_alarm_path or "").strip()
        if current_custom:
            parent_dir = Path(current_custom).parent
            if parent_dir.exists():
                start_dir = str(parent_dir)
        selected, _ = QFileDialog.getOpenFileName(
            self,
            "选择自定义铃声",
            start_dir,
            "音频文件 (*.wav *.mp3 *.ogg *.flac *.m4a);;所有文件 (*.*)",
        )
        if selected:
            self.ringtone_selected.emit(selected)

    def _on_reset_ringtone_clicked(self) -> None:
        self.ringtone_reset_requested.emit()

    def show_audio_notice(self, message: str) -> None:
        text = (message or "").strip()
        if not text:
            self.clear_audio_notice()
            return
        fm = QFontMetrics(self.ringtone_notice_lbl.font())
        elided = fm.elidedText(text, Qt.TextElideMode.ElideRight, 355)
        self.ringtone_notice_lbl.setText(elided)
        self.ringtone_notice_lbl.setToolTip(text)
        self.ringtone_notice_lbl.setVisible(True)

    def clear_audio_notice(self) -> None:
        self.ringtone_notice_lbl.clear()
        self.ringtone_notice_lbl.setToolTip("")
        self.ringtone_notice_lbl.setVisible(False)

    def _update_ringtone_label(self) -> None:
        cfg = self.store.config
        mode = cfg.alarm_sound_mode
        tooltip = "内置原创铃声：assets/default_alarm.wav"
        name = AlarmAudioPlayer.DEFAULT_RINGTONE_LABEL
        is_missing = False
        if mode == "custom":
            raw_path = (cfg.custom_alarm_path or "").strip()
            if raw_path:
                p = Path(raw_path)
                if AlarmAudioPlayer._is_valid_audio_file(p):
                    name = p.name
                    tooltip = str(p)
                else:
                    name = f"{p.name}（不可用）"
                    tooltip = f"{AlarmAudioPlayer.FALLBACK_NOTICE_TEXT}\n原路径：{p}"
                    is_missing = True
        elif mode == "auto":
            base_dir = self.store.data_path.parent
            for cand_dir in (base_dir, base_dir / "assets", self._assets_dir):
                found = None
                for fname in AlarmAudioPlayer.CUSTOM_ALARM_NAMES:
                    c = cand_dir / fname
                    if AlarmAudioPlayer._is_valid_audio_file(c):
                        found = c
                        break
                if found is not None:
                    name = found.name
                    tooltip = str(found)
                    break

        self._ringtone_name_full = name
        fm = QFontMetrics(self.ringtone_name_lbl.font())
        max_w = max(90, self.ringtone_name_lbl.width() if self.ringtone_name_lbl.width() > 20 else 200)
        elided = fm.elidedText(name, Qt.TextElideMode.ElideMiddle, max_w)
        self.ringtone_name_lbl.setText(elided)
        self.ringtone_name_lbl.setToolTip(tooltip)
        if is_missing:
            self.show_audio_notice(AlarmAudioPlayer.FALLBACK_NOTICE_TEXT)

    # ------------------------------------------------------------------
    # Public refresh helpers
    # ------------------------------------------------------------------
    def sync_audio_controls(self) -> None:
        self._updating_controls = True
        try:
            cfg = self.store.config
            self.volume_slider.setValue(cfg.audio_volume)
            self.volume_val_lbl.setText(f"{cfg.audio_volume}%")
            self.mute_checkbox.setChecked(cfg.audio_muted)
            self._update_ringtone_label()
        finally:
            self._updating_controls = False
        self.refresh_dial()

    def sync_autostart_checkbox(self, enabled: bool) -> None:
        self._updating_controls = True
        try:
            self.autostart_checkbox.setChecked(bool(enabled))
        finally:
            self._updating_controls = False

    def set_preview_playing(self, playing: bool) -> None:
        self.preview_btn.setText("停止" if playing else "试听")

    def refresh_dial(self) -> None:
        now = self.store.now_fn()
        next_hhmm = self.store.next_alarm_hhmm()
        rem_sec = self.store.nearest_countdown_remaining()
        self.dial_widget.set_state(
            now=now,
            next_alarm_hhmm=next_hhmm,
            countdown_sec=rem_sec,
            ringing=self.store.has_waiting_ack(),
            muted=self.store.config.audio_muted,
        )

    def refresh_live_rows(self) -> None:
        mono = self.store.mono_fn()
        for alarm_id, widget in self._row_widgets.items():
            item = self.store.get(alarm_id)
            if item is not None:
                widget.refresh_live(item, mono)

    def refresh_list(self) -> None:
        while self.list_layout.count():
            child = self.list_layout.takeAt(0)
            w = child.widget()
            if w is not None:
                w.deleteLater()
        self._row_widgets.clear()

        alarms = self.store.sorted_alarms()
        existing_ids = {a.id for a in alarms}
        self._selected_ids.intersection_update(existing_ids)
        self.list_bubble_lbl.setText(f"提醒列表 ({len(alarms)})")
        self._update_batch_buttons()

        if self.store.corrupt_guard:
            self.corrupt_label.setText(self.store.corrupt_message)
            self.corrupt_banner.setVisible(True)
        else:
            self.corrupt_banner.setVisible(False)

        if not alarms:
            empty_widget = EmptyStateComicWidget(self._assets_dir, self.list_container)
            self.list_layout.addWidget(empty_widget, 1)
            return

        callbacks = {
            "ack": self._on_row_ack,
            "toggle": self._on_row_toggle,
            "reset": self._on_row_reset,
            "restart": self._on_row_restart,
            "edit": self._start_edit,
            "delete": self._on_row_delete,
        }
        mono = self.store.mono_fn()
        for item in alarms:
            row = AlarmRowCard(
                item=item,
                checked=(item.id in self._selected_ids),
                mono=mono,
                callbacks=callbacks,
                on_check_changed=self._on_check_changed,
                editing=(item.id == self._editing_id),
                parent=self.list_container,
            )
            self._row_widgets[item.id] = row
            self.list_layout.addWidget(row)
        self.list_layout.addStretch(1)

    def _apply_win32_window_icons(self) -> None:
        """Explicitly bind alarm_icon.ico to the Win32 HWND via LoadImageW + WM_SETICON."""
        if sys.platform != "win32" or self._win32_icon_applied:
            return
        if not self._ico_path.exists():
            return
        try:
            hwnd = int(self.winId())
            if not hwnd:
                return
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.LoadImageW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_wchar_p,
                ctypes.c_uint,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint,
            ]
            user32.LoadImageW.restype = ctypes.c_void_p
            user32.SendMessageW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_uint,
                ctypes.c_size_t,
                ctypes.c_void_p,
            ]
            user32.SendMessageW.restype = ctypes.c_ssize_t
            user32.GetSystemMetrics.argtypes = [ctypes.c_int]
            user32.GetSystemMetrics.restype = ctypes.c_int

            image_icon = 1
            lr_loadfromfile = 0x0010
            wm_seticon = 0x0080
            icon_small = 0
            icon_big = 1
            sm_cxsmicon = 49
            sm_cysmicon = 50
            sm_cxicon = 11
            sm_cyicon = 12

            sm_w = max(16, user32.GetSystemMetrics(sm_cxsmicon))
            sm_h = max(16, user32.GetSystemMetrics(sm_cysmicon))
            bg_w = max(32, user32.GetSystemMetrics(sm_cxicon))
            bg_h = max(32, user32.GetSystemMetrics(sm_cyicon))

            ico_str = str(self._ico_path)
            h_small = user32.LoadImageW(None, ico_str, image_icon, sm_w, sm_h, lr_loadfromfile)
            h_big = user32.LoadImageW(None, ico_str, image_icon, bg_w, bg_h, lr_loadfromfile)
            if h_small:
                user32.SendMessageW(hwnd, wm_seticon, icon_small, h_small)
                self._win32_hicons.append(int(h_small))
            if h_big:
                user32.SendMessageW(hwnd, wm_seticon, icon_big, h_big)
                self._win32_hicons.append(int(h_big))
            if h_small or h_big:
                self._win32_icon_applied = True
        except Exception:
            pass

    def moveEvent(self, event) -> None:  # noqa: N802
        super().moveEvent(event)
        if self._prefs_ready and self.isVisible() and self._sync_window_geometry_to_config():
            self.config_changed.emit()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if hasattr(self, "ringtone_name_lbl"):
            self._update_ringtone_label()
        if self._prefs_ready and self.isVisible() and self._sync_window_geometry_to_config():
            self.config_changed.emit()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._apply_win32_window_icons()

    def prepare_quit(self) -> None:
        self._allow_close = True
        self._sync_window_geometry_to_config()
        self.dial_widget.stop_timers()

    def closeEvent(self, event) -> None:  # noqa: N802
        if not self._allow_close:
            self._sync_window_geometry_to_config()
            self.hide()
            self.hidden_to_tray.emit()
            event.ignore()
            return
        self._sync_window_geometry_to_config()
        self.dial_widget.stop_timers()
        super().closeEvent(event)
