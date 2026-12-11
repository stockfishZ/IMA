"""Canonical traced 120x120 mascot SVG parser, expression mapper, and QPixmap renderer."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

from PySide6.QtCore import QByteArray, QPoint, QRect, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QGuiApplication,
    QImage,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtSvg import QSvgRenderer

from ima.models import GlassTheme, ImaState, MascotExpression

MASCOT_PURPLE = "#8C3BF7"
SUNSHINE_GOLD = "#FFC82C"
ELECTRIC_CYAN = "#00D2D3"
CORAL_PUNCH = "#FF5E7E"
MIDNIGHT_NAVY = "#1E134A"
LAVENDER_CREAM = "#F4F0FF"

_DEFAULT_SVG_PATH = Path(__file__).resolve().parents[2] / "design" / "assets" / "mascot_defs.svg"

_STATE_EXPRESSION_MAP: dict[ImaState, MascotExpression] = {
    ImaState.IDLE: MascotExpression.NEUTRAL,
    ImaState.OFFLINE: MascotExpression.TIRED,
    ImaState.LISTENING: MascotExpression.EXCITED,
    ImaState.THINKING: MascotExpression.CONFUSED,
    ImaState.ANSWERING: MascotExpression.HAPPY,
    ImaState.SAFETY_GATE: MascotExpression.WORRIED,
    ImaState.BLOCKED: MascotExpression.SAD,
}


@dataclass(frozen=True, slots=True)
class MascotDefs:
    """Parsed canonical silhouette and 12 pure-white evenodd eye paths from mascot_defs.svg."""

    silhouette_d: str
    expressions: dict[MascotExpression, tuple[tuple[str, str, str], ...]]


@lru_cache(maxsize=4)
def _load_cached(resolved_path: str) -> MascotDefs:
    tree = ET.parse(resolved_path)
    root = tree.getroot()

    silhouette_d = ""
    expressions: dict[MascotExpression, tuple[tuple[str, str, str], ...]] = {}

    for elem in root.iter():
        tag = elem.tag.split("}")[-1]
        elem_id = elem.attrib.get("id", "")
        if tag == "path" and elem_id == "imaSilhouette":
            silhouette_d = elem.attrib["d"]
        elif tag == "g" and elem_id.startswith("exp-"):
            expr_name = elem_id.removeprefix("exp-")
            try:
                expr = MascotExpression(expr_name)
            except ValueError:
                continue
            paths: list[tuple[str, str, str]] = []
            for child in elem:
                if child.tag.split("}")[-1] == "path":
                    paths.append(
                        (
                            child.attrib["d"],
                            child.attrib.get("fill", "#FFFFFF"),
                            child.attrib.get("fill-rule", "evenodd"),
                        )
                    )
            expressions[expr] = tuple(paths)

    if not silhouette_d:
        raise ValueError(f"Missing #imaSilhouette path in {resolved_path}")
    missing = [e.value for e in MascotExpression if e not in expressions]
    if missing:
        raise ValueError(f"Missing mascot expressions {missing} in {resolved_path}")

    return MascotDefs(silhouette_d=silhouette_d, expressions=expressions)


def load_mascot_defs(svg_path: Path | None = None) -> MascotDefs:
    """Parse canonical silhouette and all 12 expressions from design/assets/mascot_defs.svg."""
    target = (svg_path or _DEFAULT_SVG_PATH).resolve()
    return _load_cached(str(target))


def expression_for_state(state: ImaState) -> MascotExpression:
    """Map runtime assistant lifecycle state to canonical mascot eye expression."""
    return _STATE_EXPRESSION_MAP.get(state, MascotExpression.NEUTRAL)


def build_mascot_svg(
    expression: MascotExpression,
    defs: MascotDefs | None = None,
    show_rim: bool = True,
) -> bytes:
    """Build standalone 120x120 SVG XML bytes for QtSvg rendering."""
    loaded = defs or load_mascot_defs()
    eye_paths = "".join(
        f'<path fill="{fill}" fill-rule="{rule}" d="{d}"/>'
        for d, fill, rule in loaded.expressions[expression]
    )
    rim_markup = (
        '<path clip-path="url(#imaClip)" fill="none" stroke="rgba(255,255,255,0.16)" '
        'stroke-width="1.4" d="M18 66 A34 34 0 0 1 67 17"/>'
        if show_rim
        else ""
    )
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 120">'
        f'<defs><clipPath id="imaClip"><path d="{loaded.silhouette_d}"/></clipPath></defs>'
        f'<path fill="{MASCOT_PURPLE}" d="{loaded.silhouette_d}"/>'
        f"{rim_markup}"
        f"{eye_paths}"
        "</svg>"
    )
    return svg.encode("utf-8")


def render_mascot_pixmap(
    expression: MascotExpression,
    size: int = 96,
    device_pixel_ratio: float = 1.0,
    svg_path: Path | None = None,
) -> QPixmap:
    """Render the flat #8C3BF7 mascot silhouette + expression onto a crisp transparent QPixmap."""
    defs = load_mascot_defs(svg_path)
    svg_bytes = build_mascot_svg(expression, defs=defs, show_rim=True)
    renderer = QSvgRenderer(QByteArray(svg_bytes))

    px_size = max(16, int(round(size * device_pixel_ratio)))
    image = QImage(px_size, px_size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)

    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    renderer.render(painter)
    painter.end()

    pixmap = QPixmap.fromImage(image)
    pixmap.setDevicePixelRatio(device_pixel_ratio)
    return pixmap


@dataclass(frozen=True, slots=True)
class GlassPalette:
    """Dark and Light Liquid Glass material tokens matching ima-desktop-prototype.html."""

    theme: GlassTheme
    glass_bg: QColor
    glass_rim: QColor
    glass_spec: QColor
    glass_spec_side: QColor
    shadow_color: QColor
    ink: str
    ink_2: str
    ink_3: str
    well_bg: str
    well_rim: str
    hairline: str
    cyan_ink: str
    gold_ink: str
    coral_ink: str


def get_palette(theme: GlassTheme, reduce_transparency: bool = False) -> GlassPalette:
    """Return Liquid Glass color tokens for Dark or Light theme."""
    if theme == GlassTheme.LIGHT:
        bg_alpha = 250 if reduce_transparency else 194  # 0.98 vs 0.76
        return GlassPalette(
            theme=theme,
            glass_bg=QColor(244, 240, 255, bg_alpha),
            glass_rim=QColor(30, 19, 74, 34),
            glass_spec=QColor(255, 255, 255, 240),
            glass_spec_side=QColor(255, 255, 255, 128),
            shadow_color=QColor(30, 19, 74, 56),
            ink="#1E134A",
            ink_2="rgba(30, 19, 74, 0.74)",
            ink_3="rgba(30, 19, 74, 0.48)",
            well_bg="rgba(30, 19, 74, 0.06)",
            well_rim="rgba(30, 19, 74, 0.09)",
            hairline="rgba(30, 19, 74, 0.10)",
            cyan_ink="#008B8D",
            gold_ink="#B58000",
            coral_ink="#D9385A",
        )

    bg_alpha = 245 if reduce_transparency else 173  # 0.96 vs 0.68
    return GlassPalette(
        theme=theme,
        glass_bg=QColor(20, 13, 48, bg_alpha),
        glass_rim=QColor(244, 240, 255, 42),
        glass_spec=QColor(244, 240, 255, 76),
        glass_spec_side=QColor(244, 240, 255, 24),
        shadow_color=QColor(10, 6, 28, 150),
        ink="#F4F0FF",
        ink_2="rgba(244, 240, 255, 0.76)",
        ink_3="rgba(244, 240, 255, 0.50)",
        well_bg="rgba(12, 7, 32, 0.48)",
        well_rim="rgba(244, 240, 255, 0.09)",
        hairline="rgba(244, 240, 255, 0.11)",
        cyan_ink="#32E6E7",
        gold_ink="#FFD24D",
        coral_ink="#FF7692",
    )


def detect_windows_accessibility() -> tuple[bool, bool]:
    """Return (reduce_motion, reduce_transparency) from Windows user preferences."""
    reduce_motion = False
    reduce_transparency = False
    if sys.platform != "win32":
        return (reduce_motion, reduce_transparency)

    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        ) as key:
            val, _ = winreg.QueryValueEx(key, "EnableTransparency")
            if int(val) == 0:
                reduce_transparency = True
    except OSError:
        pass

    try:
        import ctypes

        anim_enabled = ctypes.c_int(1)
        SPI_GETCLIENTAREAANIMATION = 0x1042
        if ctypes.windll.user32.SystemParametersInfoW(
            SPI_GETCLIENTAREAANIMATION, 0, ctypes.byref(anim_enabled), 0
        ):
            if anim_enabled.value == 0:
                reduce_motion = True
    except Exception:
        pass

    return (reduce_motion, reduce_transparency)


def screen_work_area(near_point: QPoint | None = None) -> tuple[int, int, int, int]:
    """Return (left, top, right, bottom) of available screen work area excluding taskbar."""
    app = QGuiApplication.instance()
    if app is None:
        return (0, 0, 1920, 1032)

    screen = (
        QGuiApplication.screenAt(near_point)
        if near_point is not None
        else QGuiApplication.primaryScreen()
    )
    if screen is None:
        screen = QGuiApplication.primaryScreen()
    if screen is None:
        return (0, 0, 1920, 1032)

    geom: QRect = screen.availableGeometry()
    return (geom.left(), geom.top(), geom.left() + geom.width(), geom.top() + geom.height())


def anchor_point_near_orb(
    anchor_center: QPoint,
    panel_width: int,
    panel_height: int,
    gap: int = 16,
    margin: int = 16,
) -> QPoint:
    """Position a floating HUD/sheet beside and above the orb, clamped above taskbar."""
    left, top, right, bottom = screen_work_area(anchor_center)
    mid_x = (left + right) * 0.5

    if anchor_center.x() >= mid_x:
        x = anchor_center.x() - 48 - gap - panel_width
    else:
        x = anchor_center.x() + 48 + gap

    y = anchor_center.y() - int(panel_height * 0.65)
    max_x = max(left + margin, right - panel_width - margin)
    max_y = max(top + margin, bottom - panel_height - margin)
    return QPoint(
        max(left + margin, min(max_x, x)),
        max(top + margin, min(max_y, y)),
    )


def paint_liquid_glass_panel(
    painter: QPainter,
    rect: QRectF,
    palette: GlassPalette,
    radius: float = 20.0,
    shadow_inset: float = 0.0,
) -> None:
    """Paint multi-layered Apple Liquid Glass surface with specular rim and outer shadow."""
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    panel_rect = rect.adjusted(shadow_inset, shadow_inset, -shadow_inset, -shadow_inset)
    if shadow_inset > 0.0:
        for step, alpha_scale in ((4, 0.14), (2, 0.24), (1, 0.32)):
            c = QColor(palette.shadow_color)
            c.setAlpha(int(c.alpha() * alpha_scale))
            shadow_path = QPainterPath()
            shadow_path.addRoundedRect(
                panel_rect.adjusted(-step, step * 0.5, step, step * 1.5),
                radius + step,
                radius + step,
            )
            painter.fillPath(shadow_path, c)

    path = QPainterPath()
    path.addRoundedRect(panel_rect, radius, radius)

    # Subtle vertical luminance gradient over base translucent fill
    grad = QLinearGradient(panel_rect.topLeft(), panel_rect.bottomLeft())
    top_col = QColor(palette.glass_bg)
    bot_col = QColor(palette.glass_bg)
    if palette.theme == GlassTheme.DARK:
        top_col = top_col.lighter(110)
    else:
        top_col = top_col.lighter(103)
    grad.setColorAt(0.0, top_col)
    grad.setColorAt(1.0, bot_col)
    painter.fillPath(path, grad)

    # 1px outer glass rim
    painter.setPen(QPen(palette.glass_rim, 1.0))
    painter.drawPath(path)

    # Top specular edge catch
    painter.setClipPath(path)
    painter.setPen(QPen(palette.glass_spec, 1.2))
    painter.drawLine(
        QPoint(int(panel_rect.left() + radius * 0.5), int(panel_rect.top() + 1)),
        QPoint(int(panel_rect.right() - radius * 0.5), int(panel_rect.top() + 1)),
    )
    painter.restore()


def _svg_color_attrs(color: str) -> tuple[str, str]:
    """Convert hex or CSS rgba(r,g,b,a) into QtSvg-compatible (hex, opacity) attributes."""
    raw = color.strip()
    if raw.startswith("rgba(") and raw.endswith(")"):
        parts = [p.strip() for p in raw[5:-1].split(",")]
        if len(parts) == 4:
            r, g, b = int(float(parts[0])), int(float(parts[1])), int(float(parts[2]))
            a = float(parts[3])
            if a > 1.0:
                a = a / 255.0
            return (f"#{r:02x}{g:02x}{b:02x}", f"{max(0.0, min(1.0, a)):.3f}")
    return (raw, "1.0")


def render_svg_icon(svg_body: str, color: str, size: int = 16, viewbox: str = "0 0 16 16") -> QPixmap:
    """Render a crisp single-color vector icon from inline SVG elements."""
    stroke_hex, stroke_op = _svg_color_attrs(color)
    xml = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{viewbox}" '
        f'fill="none" stroke="{stroke_hex}" stroke-opacity="{stroke_op}" stroke-width="1.6" '
        f'stroke-linecap="round" stroke-linejoin="round">{svg_body}</svg>'
    )
    renderer = QSvgRenderer(QByteArray(xml.encode("utf-8")))
    img = QImage(size * 2, size * 2, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    renderer.render(p)
    p.end()
    pix = QPixmap.fromImage(img)
    pix.setDevicePixelRatio(2.0)
    return pix

