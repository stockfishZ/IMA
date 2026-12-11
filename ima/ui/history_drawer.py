"""Behind-the-orb History Drawer for FTS5 transcript search, re-read, and Pin management."""

from __future__ import annotations

from PySide6.QtCore import QPoint, QRectF, Qt, Signal
from PySide6.QtGui import QFont, QIcon, QPainter
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ima.models import GlassTheme, PinRecord, VisualNote
from ima.ui.mascot_assets import (
    MASCOT_PURPLE,
    SUNSHINE_GOLD,
    anchor_point_near_orb,
    detect_windows_accessibility,
    get_palette,
    paint_liquid_glass_panel,
    render_svg_icon,
)

_ICON_CLOSE = '<path d="M4.2 4.2l7.6 7.6M11.8 4.2l-7.6 7.6"/>'
_ICON_PIN = (
    '<path d="M9.8 2.4 13.6 6.2 11.4 8.4l.4 2.8-2.4-2.4-3.6 3.6-1-1 3.6-3.6-2.4-2.4 2.8.4 1-3.4Z"/>'
)


class HistoryDrawer(QWidget):
    """Liquid Glass drawer behind the orb for transcript history, FTS5 search, and pins."""

    search_requested = Signal(str)
    pin_toggled = Signal(str, bool)  # (pin_id, active)
    item_selected = Signal(str)  # item_id
    closed = Signal()

    SHADOW_INSET = 10
    PANEL_RADIUS = 20.0

    def __init__(self, theme: GlassTheme = GlassTheme.DARK, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        _, reduce_transparency = detect_windows_accessibility()
        self._reduce_transparency = reduce_transparency

        self._pins: list[PinRecord] = []
        self._notes: dict[str, VisualNote] = {}
        self._messages: list[dict] = []

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setFixedSize(400, 440)

        root = QVBoxLayout(self)
        root.setContentsMargins(
            self.SHADOW_INSET + 16,
            self.SHADOW_INSET + 14,
            self.SHADOW_INSET + 16,
            self.SHADOW_INSET + 14,
        )
        root.setSpacing(10)

        # Header
        header = QHBoxLayout()
        self.title_label = QLabel("History & Pinned Screens", self)
        self.title_label.setFont(QFont("Segoe UI Variable", 11, QFont.Weight.DemiBold))
        header.addWidget(self.title_label)
        header.addStretch(1)

        self.close_btn = QPushButton(self)
        self.close_btn.setFixedSize(26, 26)
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.clicked.connect(self._on_close)
        header.addWidget(self.close_btn)
        root.addLayout(header)

        # FTS5 Search Input
        self.search_input = QLineEdit(self)
        self.search_input.setPlaceholderText("Search transcripts & visual notes…")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self.search_requested.emit)
        self.search_input.returnPressed.connect(
            lambda: self.search_requested.emit(self.search_input.text())
        )
        root.addWidget(self.search_input)

        # Scrollable cards area
        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._list_host = QWidget(self._scroll)
        self._list_layout = QVBoxLayout(self._list_host)
        self._list_layout.setContentsMargins(0, 2, 0, 2)
        self._list_layout.setSpacing(8)
        self._list_layout.addStretch(1)
        self._scroll.setWidget(self._list_host)
        root.addWidget(self._scroll, 1)

        self._refresh_styles()
        self._rebuild_cards()

    def set_theme(self, theme: GlassTheme) -> None:
        self._theme = theme
        self._refresh_styles()
        self._rebuild_cards()
        self.update()

    def set_pins(
        self,
        pins: list[PinRecord],
        notes: dict[str, VisualNote] | None = None,
    ) -> None:
        self._pins = list(pins)
        if notes is not None:
            self._notes = dict(notes)
        self._rebuild_cards()

    def set_items(
        self,
        messages: list[dict],
        pins: list[PinRecord] | None = None,
        notes: dict[str, VisualNote] | None = None,
    ) -> None:
        self._messages = list(messages)
        if pins is not None:
            self._pins = list(pins)
        if notes is not None:
            self._notes = dict(notes)
        self._rebuild_cards()

    def set_search_results(self, results: list[dict]) -> None:
        self._messages = list(results)
        self._rebuild_cards()

    def show_near(self, anchor_center: QPoint | None = None) -> None:
        if anchor_center is not None:
            self.move(anchor_point_near_orb(anchor_center, self.width(), self.height()))
        self.show()
        self.raise_()

    def _on_close(self) -> None:
        self.hide()
        self.closed.emit()

    def _clear_cards(self) -> None:
        while self._list_layout.count() > 1:
            item = self._list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

    def _rebuild_cards(self) -> None:
        self._clear_cards()
        pal = get_palette(self._theme, self._reduce_transparency)

        for pin in self._pins:
            card = QFrame(self._list_host)
            card.setStyleSheet(
                f"background: {pal.well_bg}; border: 1px solid {pal.well_rim}; border-radius: 12px;"
            )
            row = QHBoxLayout(card)
            row.setContentsMargins(10, 8, 10, 8)
            row.setSpacing(8)

            text_col = QVBoxLayout()
            text_col.setSpacing(2)
            lbl = QLabel(pin.label, card)
            lbl.setStyleSheet(f"color: {pal.ink}; font-weight: 600; font-size: 12px; border: none;")
            lbl.setWordWrap(True)
            text_col.addWidget(lbl)

            note = self._notes.get(pin.visual_note_id)
            if note is not None:
                summary = QLabel(note.summary, card)
                summary.setStyleSheet(f"color: {pal.ink_3}; font-size: 11px; border: none;")
                summary.setWordWrap(True)
                text_col.addWidget(summary)
            row.addLayout(text_col, 1)

            pin_btn = QPushButton(card)
            pin_btn.setFixedSize(26, 26)
            pin_btn.setCheckable(True)
            pin_btn.setChecked(pin.active)
            pin_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            icon_color = SUNSHINE_GOLD if pin.active else pal.ink_3
            pin_btn.setIcon(QIcon(render_svg_icon(_ICON_PIN, icon_color, size=14)))
            pin_btn.setStyleSheet("background: transparent; border: none; border-radius: 13px;")
            pin_btn.clicked.connect(
                lambda checked, pid=pin.id: self.pin_toggled.emit(pid, checked)
            )
            row.addWidget(pin_btn)
            self._list_layout.insertWidget(self._list_layout.count() - 1, card)

        for msg in self._messages:
            card = QFrame(self._list_host)
            card.setStyleSheet(
                f"background: {pal.well_bg}; border: 1px solid {pal.well_rim}; border-radius: 12px;"
            )
            col = QVBoxLayout(card)
            col.setContentsMargins(10, 8, 10, 8)
            col.setSpacing(3)

            role = str(msg.get("role", "assistant")).title()
            app_name = msg.get("app_name") or ""
            meta_txt = f"{role} · {app_name}" if app_name else role
            meta = QLabel(meta_txt, card)
            meta.setStyleSheet(f"color: {pal.cyan_ink}; font-size: 10px; font-weight: 600; border: none;")
            col.addWidget(meta)

            content = QLabel(str(msg.get("content", "")), card)
            content.setWordWrap(True)
            content.setStyleSheet(f"color: {pal.ink_2}; font-size: 12px; border: none;")
            col.addWidget(content)

            msg_id = str(msg.get("id", ""))
            if msg_id:
                open_btn = QPushButton("Re-open", card)
                open_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                open_btn.setStyleSheet(
                    f"color: {MASCOT_PURPLE}; background: transparent; border: none; font-size: 11px; font-weight: 600; text-align: left;"
                )
                open_btn.clicked.connect(lambda _=False, mid=msg_id: self.item_selected.emit(mid))
                col.addWidget(open_btn)

            self._list_layout.insertWidget(self._list_layout.count() - 1, card)

        if not self._pins and not self._messages:
            empty = QLabel("No saved history or pinned screens yet.", self._list_host)
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty.setStyleSheet(f"color: {pal.ink_3}; font-size: 12px; padding: 24px;")
            self._list_layout.insertWidget(0, empty)

    def _refresh_styles(self) -> None:
        pal = get_palette(self._theme, self._reduce_transparency)
        self.title_label.setStyleSheet(f"color: {pal.ink}; background: transparent;")
        self.close_btn.setIcon(QIcon(render_svg_icon(_ICON_CLOSE, pal.ink_3, size=14)))
        self.close_btn.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; border-radius: 13px; }}"
            f"QPushButton:hover {{ background: {pal.well_bg}; }}"
        )
        self.search_input.setStyleSheet(
            f"QLineEdit {{"
            f"  background: {pal.well_bg};"
            f"  color: {pal.ink};"
            f"  border: 1px solid {pal.well_rim};"
            f"  border-radius: 10px;"
            f"  padding: 6px 10px;"
            f"  font-size: 12px;"
            f"}}"
        )
        self._scroll.setStyleSheet("background: transparent;")
        self._list_host.setStyleSheet("background: transparent;")

    def paintEvent(self, event) -> None:  # noqa: ANN001
        painter = QPainter(self)
        pal = get_palette(self._theme, self._reduce_transparency)
        paint_liquid_glass_panel(
            painter,
            QRectF(self.rect()),
            pal,
            radius=self.PANEL_RADIUS,
            shadow_inset=float(self.SHADOW_INSET),
        )
        painter.end()
