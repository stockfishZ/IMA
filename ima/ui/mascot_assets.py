"""Canonical 120x120 Cloud Blob mascot SVG parser, expression mapper, and QPixmap renderer."""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

from PySide6.QtCore import QByteArray, QPoint, QPointF, QRect, QRectF, QSize, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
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

AGY_ACCENT = "#2563EB"
AGY_ACCENT_HOVER = "#3B82F6"
AGY_ACCENT_PRESSED = "#1D4ED8"
AGY_FOCUS_BLUE = "#60A5FA"

# Legacy constant names preserved as aliases of the Antigravity-extension palette
MASCOT_PURPLE = AGY_ACCENT
SUNSHINE_GOLD = "#F59E0B"
ELECTRIC_CYAN = "#38BDF8"
CORAL_PUNCH = "#EF4444"
MIDNIGHT_NAVY = "#18191C"
LAVENDER_CREAM = "#ECEEF2"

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


_CLOUD_RIM_PATH = "M31.7 36.1 A24.3 24.3 0 0 1 64.6 24.1"


def _render_svg_to_pixmap(svg_bytes: bytes, size: int, device_pixel_ratio: float = 1.0) -> QPixmap:
    """Rasterize standalone SVG XML bytes onto a crisp transparent DPR-aware QPixmap."""
    renderer = _cached_svg_renderer(svg_bytes)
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


def build_mascot_svg(
    expression: MascotExpression,
    defs: MascotDefs | None = None,
    show_rim: bool = True,
) -> bytes:
    """Build standalone 120x120 Cloud Blob SVG XML bytes for QtSvg rendering."""
    loaded = defs or load_mascot_defs()
    eye_paths = "".join(
        f'<path fill="{fill}" fill-rule="{rule}" d="{d}"/>'
        for d, fill, rule in loaded.expressions[expression]
    )
    rim_markup = (
        '<path clip-path="url(#imaClip)" fill="none" stroke="rgba(255,255,255,0.08)" '
        f'stroke-width="2.0" stroke-linecap="round" d="{_CLOUD_RIM_PATH}"/>'
        if show_rim
        else ""
    )
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 120">'
        f'<defs><clipPath id="imaClip"><path d="{loaded.silhouette_d}"/></clipPath></defs>'
        f'<path fill="{AGY_ACCENT}" d="{loaded.silhouette_d}"/>'
        f"{rim_markup}"
        f"{eye_paths}"
        "</svg>"
    )
    return svg.encode("utf-8")


@lru_cache(maxsize=64)
def _cached_svg_renderer(svg_bytes: bytes) -> QSvgRenderer:
    return QSvgRenderer(QByteArray(svg_bytes))


def render_mascot_pixmap(
    expression: MascotExpression,
    size: int = 96,
    device_pixel_ratio: float = 1.0,
    svg_path: Path | None = None,
) -> QPixmap:
    """Render the flat #2563EB Cloud Blob mascot silhouette + expression onto a crisp transparent QPixmap."""
    defs = load_mascot_defs(svg_path)
    svg_bytes = build_mascot_svg(expression, defs=defs, show_rim=True)
    return _render_svg_to_pixmap(svg_bytes, size=size, device_pixel_ratio=device_pixel_ratio)


def build_mascot_blink_svg(
    defs: MascotDefs | None = None,
    show_rim: bool = True,
) -> bytes:
    """Build standalone 120x120 Cloud Blob SVG XML bytes with closed-eyelid crescent arcs."""
    loaded = defs or load_mascot_defs()
    eye_markup = "".join(
        f'<path fill="{fill}" fill-rule="{rule}" d="{d}"/>'
        for d, fill, rule in loaded.expressions[MascotExpression.TIRED]
    )
    rim_markup = (
        '<path clip-path="url(#imaClip)" fill="none" stroke="rgba(255,255,255,0.08)" '
        f'stroke-width="2.0" stroke-linecap="round" d="{_CLOUD_RIM_PATH}"/>'
        if show_rim
        else ""
    )
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 120">'
        f'<defs><clipPath id="imaClip"><path d="{loaded.silhouette_d}"/></clipPath></defs>'
        f'<path fill="{AGY_ACCENT}" d="{loaded.silhouette_d}"/>'
        f"{rim_markup}"
        f"{eye_markup}"
        "</svg>"
    )
    return svg.encode("utf-8")


def render_mascot_blink_pixmap(
    size: int = 92,
    device_pixel_ratio: float = 1.0,
    svg_path: Path | None = None,
) -> QPixmap:
    """Render the #2563EB Cloud Blob silhouette with soft closed-eyelid crescent arcs."""
    defs = load_mascot_defs(svg_path)
    svg_bytes = build_mascot_blink_svg(defs=defs, show_rim=True)
    return _render_svg_to_pixmap(svg_bytes, size=size, device_pixel_ratio=device_pixel_ratio)


def build_mascot_shadow_svg(
    color: str = "#090B10",
    opacity: float = 0.28,
    defs: MascotDefs | None = None,
) -> bytes:
    """Build standalone 120x120 Cloud Blob silhouette shadow SVG XML bytes."""
    loaded = defs or load_mascot_defs()
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 120">'
        f'<path fill="{color}" fill-opacity="{opacity:.3f}" d="{loaded.silhouette_d}"/>'
        "</svg>"
    ).encode("utf-8")


def render_mascot_shadow_pixmap(
    size: int = 92,
    color: str = "#090B10",
    opacity: float = 0.28,
    device_pixel_ratio: float = 1.0,
    svg_path: Path | None = None,
) -> QPixmap:
    """Render a soft Cloud Blob silhouette-matching drop shadow pixmap with no eyes or enclosing circle."""
    defs = load_mascot_defs(svg_path)
    svg_bytes = build_mascot_shadow_svg(color=color, opacity=opacity, defs=defs)
    return _render_svg_to_pixmap(svg_bytes, size=size, device_pixel_ratio=device_pixel_ratio)


@dataclass(frozen=True, slots=True)
class StudioPalette:
    """Opaque Tactile Studio Companion palette tokens built on the 6-color IMA brand palette."""

    theme: GlassTheme
    card_bg: QColor
    card_border: QColor
    raised_bg: str
    raised_hover: str
    well_bg: str
    well_hover: str
    well_rim: str
    hairline: str
    shadow_color: QColor
    ink: str
    ink_2: str
    ink_3: str
    cyan_ink: str
    gold_ink: str
    coral_ink: str
    accent_soft: str
    accent_border: str
    code_bg: str
    code_border: str
    scrollbar_handle: str
    scrollbar_hover: str
    glass_bg: QColor
    glass_border: QColor
    glass_specular: QColor
    reduce_transparency: bool = False

    @property
    def glass_rim(self) -> QColor:
        return self.glass_border


GlassPalette = StudioPalette


def get_palette(theme: GlassTheme, reduce_transparency: bool = False) -> StudioPalette:
    """Return clean Antigravity Paper (Light) or Carbon (Dark) studio color tokens."""
    if theme == GlassTheme.LIGHT:
        card_bg = QColor("#FFFFFF")
        card_border = QColor("#E2E5EC")
        return StudioPalette(
            theme=theme,
            card_bg=card_bg,
            card_border=card_border,
            raised_bg="#F6F7F9",
            raised_hover="#ECEEF2",
            well_bg="#F3F4F6",
            well_hover="#E8EBF0",
            well_rim="#DDE1E8",
            hairline="#EBEEF3",
            shadow_color=QColor(15, 23, 42, 26),
            ink="#15171C",
            ink_2="#4C5362",
            ink_3="#7B8394",
            cyan_ink="#0284C7",
            gold_ink="#B45309",
            coral_ink="#DC2626",
            accent_soft="#EFF6FF",
            accent_border=AGY_ACCENT,
            code_bg="#F6F7F9",
            code_border="#E2E5EC",
            scrollbar_handle="#CBD1DC",
            scrollbar_hover="#94A0B4",
            glass_bg=QColor(card_bg) if reduce_transparency else QColor(252, 253, 255, 224),
            glass_border=QColor(card_border) if reduce_transparency else QColor(15, 23, 42, 22),
            glass_specular=QColor(255, 255, 255, 0 if reduce_transparency else 220),
            reduce_transparency=reduce_transparency,
        )

    card_bg = QColor("#18191C")
    card_border = QColor("#2A2D35")
    return StudioPalette(
        theme=theme,
        card_bg=card_bg,
        card_border=card_border,
        raised_bg="#222429",
        raised_hover="#2A2D34",
        well_bg="#111215",
        well_hover="#252830",
        well_rim="#2B2E36",
        hairline="#23262E",
        shadow_color=QColor(0, 0, 0, 175),
        ink="#ECEEF2",
        ink_2="#A7AEBC",
        ink_3="#6F7787",
        cyan_ink="#38BDF8",
        gold_ink="#FBBF24",
        coral_ink="#F87171",
        accent_soft="#1B2840",
        accent_border=AGY_ACCENT_HOVER,
        code_bg="#111215",
        code_border="#2A2D35",
        scrollbar_handle="#343844",
        scrollbar_hover="#52586A",
        glass_bg=QColor(card_bg) if reduce_transparency else QColor(24, 25, 28, 212),
        glass_border=QColor(card_border) if reduce_transparency else QColor(255, 255, 255, 26),
        glass_specular=QColor(255, 255, 255, 0 if reduce_transparency else 42),
        reduce_transparency=reduce_transparency,
    )


_FONTS_DIR = Path(__file__).resolve().parents[2] / "design" / "fonts"
_BUNDLED_FONTS_LOADED = False


def _ensure_bundled_fonts() -> None:
    """Register bundled Geist and Geist Mono TTF fonts once per Qt application."""
    global _BUNDLED_FONTS_LOADED
    if _BUNDLED_FONTS_LOADED:
        return
    if QGuiApplication.instance() is None or not _FONTS_DIR.is_dir():
        return
    loaded_any = False
    for ttf in sorted(_FONTS_DIR.glob("*.ttf")):
        if QFontDatabase.addApplicationFont(str(ttf)) >= 0:
            loaded_any = True
    _BUNDLED_FONTS_LOADED = loaded_any or True


def ui_font(point_size: int = 11, weight: QFont.Weight = QFont.Weight.Normal) -> QFont:
    """Return modern Geist UI font with optical fallback and crisp Qt hinting."""
    _ensure_bundled_fonts()
    font = QFont()
    font.setFamilies(["Geist", "Segoe UI Variable Text", "Segoe UI", "Arial"])
    font.setPointSize(point_size)
    font.setWeight(weight)
    font.setHintingPreference(QFont.HintingPreference.PreferVerticalHinting)
    font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
    if point_size >= 13:
        font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, -0.3)
    elif point_size >= 10:
        font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, -0.1)
    font.setStyleHint(QFont.StyleHint.SansSerif)
    return font


def mono_font(point_size: int = 10, weight: QFont.Weight = QFont.Weight.Normal) -> QFont:
    """Return modern Geist Mono font with Cascadia Code / Consolas fallback."""
    _ensure_bundled_fonts()
    font = QFont()
    font.setFamilies(["Geist Mono", "Cascadia Code", "Consolas", "Courier New"])
    font.setPointSize(point_size)
    font.setWeight(weight)
    font.setHintingPreference(QFont.HintingPreference.PreferVerticalHinting)
    font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
    font.setStyleHint(QFont.StyleHint.Monospace)
    return font


def scrollbar_qss(palette: StudioPalette) -> str:
    """Return slim studio QScrollBar QSS matching the active theme."""
    return (
        "QScrollArea { background: transparent; border: none; }"
        "QScrollBar:vertical {"
        "  background: transparent;"
        "  width: 6px;"
        "  margin: 2px 0px 2px 0px;"
        "}"
        "QScrollBar::handle:vertical {"
        f"  background: {palette.scrollbar_handle};"
        "  border-radius: 3px;"
        "  min-height: 24px;"
        "}"
        "QScrollBar::handle:vertical:hover {"
        f"  background: {palette.scrollbar_hover};"
        "}"
        "QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {"
        "  height: 0px;"
        "  background: none;"
        "}"
        "QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {"
        "  background: none;"
        "}"
        "QScrollBar:horizontal {"
        "  background: transparent;"
        "  height: 6px;"
        "  margin: 0px 2px 0px 2px;"
        "}"
        "QScrollBar::handle:horizontal {"
        f"  background: {palette.scrollbar_handle};"
        "  border-radius: 3px;"
        "  min-width: 24px;"
        "}"
        "QScrollBar::handle:horizontal:hover {"
        f"  background: {palette.scrollbar_hover};"
        "}"
        "QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {"
        "  width: 0px;"
        "  background: none;"
        "}"
        "QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {"
        "  background: none;"
        "}"
    )


def primary_btn_qss(
    palette: StudioPalette,
    radius: int = 8,
    padding: str = "8px 16px",
) -> str:
    """Return Antigravity Cobalt primary CTA button QSS."""
    del palette
    return (
        "QPushButton {"
        f"  background-color: {AGY_ACCENT};"
        "  color: #FFFFFF;"
        "  border: none;"
        f"  border-radius: {radius}px;"
        f"  padding: {padding};"
        "  font-weight: 600;"
        "  font-size: 12px;"
        "}"
        f"QPushButton:hover {{ background-color: {AGY_ACCENT_HOVER}; }}"
        f"QPushButton:pressed {{ background-color: {AGY_ACCENT_PRESSED}; }}"
        f"QPushButton:focus {{ outline: none; border: 1.5px solid {AGY_FOCUS_BLUE}; }}"
    )


def secondary_btn_qss(
    palette: StudioPalette,
    radius: int = 8,
    padding: str = "8px 16px",
) -> str:
    """Return raised studio secondary button QSS."""
    border = palette.card_border.name()
    return (
        "QPushButton {"
        f"  background-color: {palette.raised_bg};"
        f"  color: {palette.ink};"
        f"  border: 1px solid {border};"
        f"  border-radius: {radius}px;"
        f"  padding: {padding};"
        "  font-weight: 600;"
        "  font-size: 12px;"
        "}"
        f"QPushButton:hover {{ background-color: {palette.raised_hover}; border-color: {AGY_ACCENT_HOVER}; }}"
        f"QPushButton:pressed {{ background-color: {palette.well_hover}; }}"
        f"QPushButton:focus {{ outline: none; border: 1.5px solid {AGY_ACCENT_HOVER}; }}"
    )


def danger_btn_qss(
    palette: StudioPalette,
    radius: int = 8,
    padding: str = "8px 16px",
) -> str:
    """Return Crimson-outlined destructive/cancel button QSS."""
    bg = "#29171A" if palette.theme == GlassTheme.DARK else "#FEF2F2"
    hover_bg = "#361D22" if palette.theme == GlassTheme.DARK else "#FEE2E2"
    return (
        "QPushButton {"
        f"  background-color: {bg};"
        f"  color: {palette.coral_ink};"
        f"  border: 1px solid {CORAL_PUNCH};"
        f"  border-radius: {radius}px;"
        f"  padding: {padding};"
        "  font-weight: 600;"
        "  font-size: 12px;"
        "}"
        f"QPushButton:hover {{ background-color: {hover_bg}; }}"
        f"QPushButton:focus {{ outline: none; border: 1.5px solid {SUNSHINE_GOLD}; }}"
    )


def ghost_btn_qss(
    palette: StudioPalette,
    radius: int = 8,
    padding: str = "5px 10px",
    checked_bg: str | None = None,
    checked_color: str | None = None,
) -> str:
    """Return quiet ghost/icon button QSS with optional checked pill styling."""
    c_bg = checked_bg or palette.accent_soft
    c_fg = checked_color or palette.ink
    return (
        "QPushButton {"
        "  background: transparent;"
        "  border: none;"
        f"  color: {palette.ink_2};"
        f"  border-radius: {radius}px;"
        f"  padding: {padding};"
        "  font-size: 11px;"
        "  font-weight: 600;"
        "}"
        f"QPushButton:hover {{ background: {palette.well_hover}; color: {palette.ink}; }}"
        f"QPushButton:checked {{ background: {c_bg}; color: {c_fg}; }}"
    )


def input_qss(
    palette: StudioPalette,
    radius: int = 8,
    padding: str = "8px 12px",
) -> str:
    """Return high-contrast studio input field QSS."""
    return (
        "QLineEdit {"
        f"  background: {palette.well_bg};"
        f"  color: {palette.ink};"
        f"  border: 1px solid {palette.well_rim};"
        f"  border-radius: {radius}px;"
        f"  padding: {padding};"
        "  font-size: 12px;"
        "}"
        f"QLineEdit:focus {{ border: 1.5px solid {AGY_ACCENT_HOVER}; }}"
    )


def pill_tab_qss(
    palette: StudioPalette,
    active: bool,
    radius: int = 8,
    padding: str = "5px 12px",
) -> str:
    """Return crisp segmented/filter pill QSS."""
    if active:
        return (
            "QPushButton {"
            f"  background: {AGY_ACCENT};"
            "  color: #FFFFFF;"
            "  border: none;"
            f"  border-radius: {radius}px;"
            f"  padding: {padding};"
            "  font-size: 11px;"
            "  font-weight: 600;"
            "}"
            f"QPushButton:hover {{ background: {AGY_ACCENT_HOVER}; }}"
        )
    return (
        "QPushButton {"
        f"  background: {palette.well_bg};"
        f"  color: {palette.ink_2};"
        f"  border: 1px solid {palette.well_rim};"
        f"  border-radius: {radius}px;"
        f"  padding: {padding};"
        "  font-size: 11px;"
        "  font-weight: 600;"
        "}"
        f"QPushButton:hover {{ background: {palette.well_hover}; color: {palette.ink}; }}"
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


def top_center_anchor(size: QSize, work_area: QRect, top_margin: int = 18) -> QPoint:
    """Position a floating surface centered along the top edge, clamped cleanly inside work_area."""
    x = work_area.left() + (work_area.width() - size.width()) // 2
    y = work_area.top() + top_margin
    max_x = max(work_area.left(), work_area.right() - size.width() + 1)
    max_y = max(work_area.top(), work_area.bottom() - size.height() + 1)
    return QPoint(
        max(work_area.left(), min(max_x, x)),
        max(work_area.top(), min(max_y, y)),
    )


def paint_studio_card(
    painter: QPainter,
    rect: QRectF,
    palette: StudioPalette,
    radius: float = 12.0,
    shadow_inset: float = 10.0,
    accent_color: str | QColor | None = None,
    accent_height: float = 2.0,
    native_dwm: bool = False,
) -> None:
    """Paint crisp studio card (or full-bleed frosted DWM surface when native_dwm=True)."""
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    if native_dwm:
        painter.fillRect(rect, palette.glass_bg)
        if accent_color is not None and accent_height > 0.0:
            base_col = QColor(accent_color) if not isinstance(accent_color, QColor) else QColor(accent_color)
            grad = QLinearGradient(rect.left(), rect.top(), rect.right(), rect.top())
            c_edge = QColor(base_col)
            c_edge.setAlpha(40)
            c_mid = QColor(base_col)
            c_mid.setAlpha(220)
            grad.setColorAt(0.0, c_edge)
            grad.setColorAt(0.18, c_mid)
            grad.setColorAt(0.82, c_mid)
            grad.setColorAt(1.0, c_edge)
            painter.fillRect(QRectF(rect.left(), rect.top(), rect.width(), accent_height), grad)
        if palette.glass_specular.alpha() > 0:
            painter.setPen(QPen(palette.glass_specular, 1.0))
            painter.drawLine(
                QPointF(rect.left() + 1.0, rect.top() + 0.5),
                QPointF(rect.right() - 1.0, rect.top() + 0.5),
            )
        painter.setPen(QPen(palette.glass_border, 1.0))
        painter.drawRect(rect.adjusted(0.5, 0.5, -0.5, -0.5))
        painter.restore()
        return

    panel_rect = rect.adjusted(shadow_inset, shadow_inset, -shadow_inset, -shadow_inset)
    if shadow_inset > 0.0:
        for step, y_off, alpha_scale in (
            (7.0, 5.5, 0.08),
            (4.5, 3.5, 0.14),
            (2.5, 2.0, 0.22),
            (1.0, 1.0, 0.30),
        ):
            c = QColor(palette.shadow_color)
            c.setAlpha(int(c.alpha() * alpha_scale))
            shadow_path = QPainterPath()
            shadow_path.addRoundedRect(
                panel_rect.adjusted(-step * 0.5, y_off, step * 0.5, y_off + step),
                radius + step * 0.5,
                radius + step * 0.5,
            )
            painter.fillPath(shadow_path, c)

    path = QPainterPath()
    path.addRoundedRect(panel_rect, radius, radius)
    painter.fillPath(path, palette.card_bg)

    if accent_color is not None and accent_height > 0.0:
        painter.save()
        painter.setClipPath(path)
        base_col = QColor(accent_color) if not isinstance(accent_color, QColor) else QColor(accent_color)
        grad = QLinearGradient(panel_rect.left(), panel_rect.top(), panel_rect.right(), panel_rect.top())
        c_edge = QColor(base_col)
        c_edge.setAlpha(40)
        c_mid = QColor(base_col)
        c_mid.setAlpha(220)
        grad.setColorAt(0.0, c_edge)
        grad.setColorAt(0.18, c_mid)
        grad.setColorAt(0.82, c_mid)
        grad.setColorAt(1.0, c_edge)
        painter.fillRect(
            QRectF(panel_rect.left(), panel_rect.top(), panel_rect.width(), accent_height),
            grad,
        )
        painter.restore()

    if palette.theme == GlassTheme.DARK:
        inner_path = QPainterPath()
        inner_path.addRoundedRect(panel_rect.adjusted(1.0, 1.0, -1.0, -1.0), max(1.0, radius - 1.0), max(1.0, radius - 1.0))
        painter.setPen(QPen(QColor(255, 255, 255, 10), 1.0))
        painter.drawPath(inner_path)

    painter.setPen(QPen(palette.card_border, 1.0))
    painter.drawPath(path)
    painter.restore()


def paint_liquid_glass_panel(
    painter: QPainter,
    rect: QRectF,
    palette: StudioPalette,
    radius: float = 12.0,
    shadow_inset: float = 0.0,
) -> None:
    """Backwards-compatible alias delegating to paint_studio_card."""
    paint_studio_card(painter, rect, palette, radius=radius, shadow_inset=shadow_inset)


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
    renderer = _cached_svg_renderer(xml.encode("utf-8"))
    img = QImage(size * 2, size * 2, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    renderer.render(p)
    p.end()
    pix = QPixmap.fromImage(img)
    pix.setDevicePixelRatio(2.0)
    return pix

