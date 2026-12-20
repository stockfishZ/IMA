"""Behind-the-orb Tactile Studio History Drawer for FTS5 transcript search, re-read, and Pin management."""

from __future__ import annotations

import inspect

from PySide6.QtCore import QEasingCurve, QPoint, QPointF, QPropertyAnimation, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QIcon, QKeyEvent, QMouseEvent, QPainter
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ima.formatting import markdown_to_plain_preview
from ima.models import GlassTheme, MascotExpression, PinRecord, VisualNote
from ima.ui.mascot_assets import (
    MASCOT_PURPLE,
    SUNSHINE_GOLD,
    anchor_point_near_orb,
    detect_windows_accessibility,
    get_palette,
    ghost_btn_qss,
    input_qss,
    paint_studio_card,
    pill_tab_qss,
    render_mascot_pixmap,
    render_svg_icon,
    scrollbar_qss,
    ui_font,
)
from ima.ui.win_dwm import apply_dwm_backdrop, is_win11_backdrop_supported

_PAINT_CARD_SUPPORTS_NATIVE_DWM = "native_dwm" in inspect.signature(paint_studio_card).parameters

_ICON_CLOSE = '<path d="M4.2 4.2l7.6 7.6M11.8 4.2l-7.6 7.6"/>'
_ICON_PIN = (
    '<path d="M9.8 2.4 13.6 6.2 11.4 8.4l.4 2.8-2.4-2.4-3.6 3.6-1-1 3.6-3.6-2.4-2.4 2.8.4 1-3.4Z"/>'
)


class HistoryDrawer(QWidget):
    """Opaque Tactile Studio drawer for transcript history, FTS5 search, and pinned screens."""

    search_requested = Signal(str)
    pin_toggled = Signal(str, bool)  # (pin_id, active)
    item_selected = Signal(str)  # item_id
    closed = Signal()

    SHADOW_INSET = 10
    PANEL_RADIUS = 12.0

    def __init__(self, theme: GlassTheme = GlassTheme.DARK, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        reduce_motion, reduce_transparency = detect_windows_accessibility()
        self._reduced_motion = reduce_motion
        self._reduce_transparency = reduce_transparency
        self._use_native_dwm = is_win11_backdrop_supported() and not self._reduce_transparency
        self._native_dwm = False

        self._pins: list[PinRecord] = []
        self._notes: dict[str, VisualNote] = {}
        self._messages: list[dict] = []
        self._filter_mode = "all"
        self._drag_offset: QPointF | None = None

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        if not self._use_native_dwm:
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setFixedSize(440, 520)

        self._root_layout = QVBoxLayout(self)
        self._sync_margins()
        self._root_layout.setSpacing(12)
        root = self._root_layout

        # Draggable editorial header with Neutral Mascot avatar
        header = QHBoxLayout()
        header.setSpacing(10)

        self.mascot_badge = QLabel(self)
        self.mascot_badge.setFixedSize(34, 34)
        self.mascot_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        header.addWidget(self.mascot_badge)

        self.title_label = QLabel("History & Pinned Screens", self)
        self.title_label.setFont(ui_font(12, QFont.Weight.Bold))
        header.addWidget(self.title_label)
        header.addStretch(1)

        self.close_btn = QPushButton(self)
        self.close_btn.setFixedSize(30, 30)
        self.close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.close_btn.setToolTip("Close")
        self.close_btn.setAccessibleName("Close history drawer")
        self.close_btn.clicked.connect(self._on_close)
        header.addWidget(self.close_btn)
        root.addLayout(header)

        # FTS5 Search Input (150ms debounce to avoid rebuilding cards on every keystroke)
        self.search_input = QLineEdit(self)
        self.search_input.setFont(ui_font(10))
        self.search_input.setPlaceholderText("Search transcripts & visual notes…")
        self.search_input.setClearButtonEnabled(True)
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(150)
        self._search_timer.timeout.connect(
            lambda: self.search_requested.emit(self.search_input.text())
        )
        self.search_input.textChanged.connect(lambda _txt: self._search_timer.start())
        self.search_input.returnPressed.connect(self._flush_search)
        root.addWidget(self.search_input)

        # Segmented filter tabs with live counts: All (N) | Pinned (M)
        filter_row = QHBoxLayout()
        filter_row.setContentsMargins(0, 0, 0, 0)
        filter_row.setSpacing(0)

        self._filter_track = QFrame(self)
        self._filter_track.setObjectName("filterTrack")
        track_layout = QHBoxLayout(self._filter_track)
        track_layout.setContentsMargins(0, 0, 0, 0)
        track_layout.setSpacing(6)

        self.filter_all_btn = QPushButton("All (0)", self._filter_track)
        self.filter_all_btn.setCheckable(True)
        self.filter_all_btn.setChecked(True)
        self.filter_all_btn.setFont(ui_font(9, QFont.Weight.DemiBold))
        self.filter_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.filter_all_btn.clicked.connect(lambda: self._set_filter_mode("all"))
        track_layout.addWidget(self.filter_all_btn)

        self.filter_pinned_btn = QPushButton("Pinned (0)", self._filter_track)
        self.filter_pinned_btn.setCheckable(True)
        self.filter_pinned_btn.setFont(ui_font(9, QFont.Weight.DemiBold))
        self.filter_pinned_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.filter_pinned_btn.clicked.connect(lambda: self._set_filter_mode("pinned"))
        track_layout.addWidget(self.filter_pinned_btn)

        filter_row.addWidget(self._filter_track)
        filter_row.addStretch(1)
        root.addLayout(filter_row)

        # Scrollable cards area
        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.viewport().setAutoFillBackground(False)

        self._list_host = QWidget(self._scroll)
        self._list_layout = QVBoxLayout(self._list_host)
        self._list_layout.setContentsMargins(0, 2, 2, 2)
        self._list_layout.setSpacing(4)
        self._list_layout.addStretch(1)
        self._scroll.setWidget(self._list_host)
        root.addWidget(self._scroll, 1)

        self._fade_anim = QPropertyAnimation(self, b"windowOpacity", self)
        self._fade_anim.setDuration(160)
        self._fade_anim.setEasingCurve(QEasingCurve.Type.OutCubic)

        self._refresh_styles()
        self._rebuild_cards()

    def _sync_margins(self) -> None:
        inset = 0 if (self._native_dwm or self._use_native_dwm) else self.SHADOW_INSET
        self._root_layout.setContentsMargins(
            inset + 20,
            inset + 18,
            inset + 20,
            inset + 16,
        )

    def _apply_backdrop(self) -> None:
        if not self._use_native_dwm:
            self._native_dwm = False
            self._sync_margins()
            return
        pal = get_palette(self._theme, self._reduce_transparency)
        border_col = getattr(pal, "glass_border", pal.card_border)
        border_hex = border_col.name() if isinstance(border_col, QColor) else str(border_col)
        self._native_dwm = apply_dwm_backdrop(
            self,
            material="mica",
            dark=(self._theme == GlassTheme.DARK),
            reduce_transparency=self._reduce_transparency,
            border_color=border_hex,
        )
        self._sync_margins()

    def _sync_list_width(self) -> None:
        inset = 0 if (self._native_dwm or self._use_native_dwm) else self.SHADOW_INSET
        vp_w = self._scroll.viewport().width()
        fallback_w = self.width() - 2 * (inset + 20) - 8
        max_w = vp_w if vp_w > 60 else fallback_w
        if max_w > 0:
            self._list_host.setMaximumWidth(max_w)

    def resizeEvent(self, event) -> None:  # noqa: ANN001
        super().resizeEvent(event)
        self._sync_list_width()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = event.globalPosition() - QPointF(self.pos())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            target = event.globalPosition() - self._drag_offset
            self.move(int(round(target.x())), int(round(target.y())))
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = None
        super().mouseReleaseEvent(event)

    def set_theme(self, theme: GlassTheme) -> None:
        self._theme = theme
        self._refresh_styles()
        self._rebuild_cards()
        if self.isVisible() or self.testAttribute(Qt.WidgetAttribute.WA_WState_Created):
            self._apply_backdrop()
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

    def showEvent(self, event) -> None:  # noqa: ANN001
        super().showEvent(event)
        self._apply_backdrop()
        self._sync_list_width()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape:
            event.accept()
            self._on_close()
            return
        super().keyPressEvent(event)

    def _flush_search(self) -> None:
        self._search_timer.stop()
        self.search_requested.emit(self.search_input.text())

    def show_near(self, anchor_center: QPoint | None = None) -> None:
        was_visible = self.isVisible()
        if anchor_center is not None:
            self.move(anchor_point_near_orb(anchor_center, self.width(), self.height()))
        self._fade_anim.stop()
        if self._reduced_motion or was_visible:
            self.setWindowOpacity(1.0)
            self.show()
            self.raise_()
            return
        self.setWindowOpacity(0.0)
        self.show()
        self.raise_()
        self._fade_anim.setStartValue(0.0)
        self._fade_anim.setEndValue(1.0)
        self._fade_anim.start()

    def _set_filter_mode(self, mode: str) -> None:
        self._filter_mode = mode
        self._refresh_styles()
        self._rebuild_cards()

    def _on_close(self) -> None:
        self._fade_anim.stop()
        self.setWindowOpacity(1.0)
        self.hide()
        self.closed.emit()

    def _update_filter_counts(self) -> None:
        total_count = len(self._pins) + len(self._messages)
        pin_count = len(self._pins)
        self.filter_all_btn.setText(f"All ({total_count})")
        self.filter_pinned_btn.setText(f"Pinned ({pin_count})")

    def _clear_cards(self) -> None:
        while self._list_layout.count() > 1:
            item = self._list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

    def _rebuild_cards(self) -> None:
        self._clear_cards()
        self._sync_list_width()
        self._update_filter_counts()
        pal = get_palette(self._theme, self._reduce_transparency)
        dark = self._theme == GlassTheme.DARK
        gold_bg = "#241F14" if dark else "#FFFBEB"
        pin_tint = "rgba(245, 158, 11, 0.08)" if dark else "rgba(245, 158, 11, 0.09)"
        pin_hover = "rgba(245, 158, 11, 0.13)" if dark else "rgba(245, 158, 11, 0.14)"
        row_hover = "rgba(255, 255, 255, 0.05)" if dark else "rgba(15, 23, 42, 0.04)"
        chip_bg = "rgba(56, 189, 248, 0.12)" if dark else "rgba(2, 132, 199, 0.09)"

        for pin in self._pins:
            card = QFrame(self._list_host)
            card.setObjectName("pinnedCard")
            card.setStyleSheet(
                f"#pinnedCard {{ background: {pin_tint}; border: none; border-radius: 10px; }}"
                f"#pinnedCard:hover {{ background: {pin_hover}; }}"
            )
            row = QHBoxLayout(card)
            row.setContentsMargins(10, 10, 10, 10)
            row.setSpacing(10)

            accent_bar = QFrame(card)
            accent_bar.setFixedWidth(3)
            accent_bar.setStyleSheet(f"background: {SUNSHINE_GOLD}; border-radius: 1px; border: none;")
            row.addWidget(accent_bar)

            text_col = QVBoxLayout()
            text_col.setSpacing(3)
            lbl = QLabel(pin.label, card)
            lbl.setTextFormat(Qt.TextFormat.PlainText)
            lbl.setFont(ui_font(10, QFont.Weight.Bold))
            lbl.setStyleSheet(f"color: {pal.ink}; background: transparent;")
            lbl.setWordWrap(True)
            text_col.addWidget(lbl)

            note = self._notes.get(pin.visual_note_id)
            if note is not None:
                summary = QLabel(note.summary, card)
                summary.setTextFormat(Qt.TextFormat.PlainText)
                summary.setFont(ui_font(9))
                summary.setStyleSheet(f"color: {pal.ink_3}; background: transparent;")
                summary.setWordWrap(True)
                text_col.addWidget(summary)
            row.addLayout(text_col, 1)

            pin_btn = QPushButton(card)
            pin_btn.setFixedSize(28, 28)
            pin_btn.setCheckable(True)
            pin_btn.setChecked(pin.active)
            pin_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            icon_color = pal.gold_ink if pin.active else pal.ink_3
            pin_bg = gold_bg if pin.active else "transparent"
            pin_btn.setIcon(QIcon(render_svg_icon(_ICON_PIN, icon_color, size=14)))
            pin_btn.setStyleSheet(
                f"QPushButton {{ background: {pin_bg}; border: none; border-radius: 8px; }}"
                f"QPushButton:hover {{ background: {pal.well_hover}; }}"
            )
            pin_btn.clicked.connect(
                lambda checked, pid=pin.id: self.pin_toggled.emit(pid, checked)
            )
            row.addWidget(pin_btn, 0, Qt.AlignmentFlag.AlignTop)
            self._list_layout.insertWidget(self._list_layout.count() - 1, card)

        visible_messages = [] if self._filter_mode == "pinned" else self._messages
        for msg in visible_messages:
            card = QFrame(self._list_host)
            card.setObjectName("historyCard")
            card.setStyleSheet(
                f"#historyCard {{ background: transparent; border: none; border-bottom: 1px solid {pal.hairline}; border-radius: 0px; }}"
                f"#historyCard:hover {{ background: {row_hover}; border-bottom: 1px solid transparent; border-radius: 10px; }}"
            )
            col = QVBoxLayout(card)
            col.setContentsMargins(10, 10, 10, 11)
            col.setSpacing(6)

            top = QHBoxLayout()
            top.setContentsMargins(0, 0, 0, 0)
            role = str(msg.get("role", "assistant")).title()
            app_name = msg.get("app_name") or ""
            meta_txt = f"{role} · {app_name}" if app_name else role
            meta = QLabel(meta_txt, card)
            meta.setTextFormat(Qt.TextFormat.PlainText)
            meta.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
            meta.setContentsMargins(7, 2, 7, 2)
            meta.setFont(ui_font(9, QFont.Weight.DemiBold))
            meta.setStyleSheet(
                f"color: {pal.cyan_ink}; background: {chip_bg}; border: none; border-radius: 6px;"
            )
            top.addWidget(meta)
            top.addStretch(1)

            msg_id = str(msg.get("id", ""))
            if msg_id:
                open_btn = QPushButton("Open in HUD →", card)
                open_btn.setFont(ui_font(9, QFont.Weight.DemiBold))
                open_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                open_btn.setStyleSheet(
                    f"QPushButton {{ color: {MASCOT_PURPLE if not dark else pal.ink}; background: {pal.accent_soft}; "
                    f"border: none; border-radius: 7px; padding: 3px 10px; font-size: 11px; font-weight: 600; }}"
                    f"QPushButton:hover {{ background: {MASCOT_PURPLE}; color: #FFFFFF; }}"
                )
                open_btn.clicked.connect(lambda _=False, mid=msg_id: self.item_selected.emit(mid))
                top.addWidget(open_btn)
            col.addLayout(top)

            raw_content = str(msg.get("content", ""))
            preview = markdown_to_plain_preview(raw_content, max_chars=220)
            content = QLabel(preview, card)
            content.setTextFormat(Qt.TextFormat.PlainText)
            content.setFont(ui_font(10))
            content.setWordWrap(True)
            content.setStyleSheet(f"color: {pal.ink_2}; background: transparent;")
            col.addWidget(content)

            self._list_layout.insertWidget(self._list_layout.count() - 1, card)

        if not self._pins and not visible_messages:
            empty_msg = (
                "No pinned screens yet."
                if self._filter_mode == "pinned"
                else "No saved history or pinned screens yet."
            )
            empty = QLabel(empty_msg, self._list_host)
            empty.setFont(ui_font(10))
            empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
            empty.setStyleSheet(f"color: {pal.ink_3}; padding: 32px 16px; background: transparent;")
            self._list_layout.insertWidget(0, empty)

    def _refresh_styles(self) -> None:
        pal = get_palette(self._theme, self._reduce_transparency)
        dpr = self.devicePixelRatioF() or 1.0
        self.mascot_badge.setPixmap(
            render_mascot_pixmap(MascotExpression.NEUTRAL, size=28, device_pixel_ratio=dpr)
        )
        self.mascot_badge.setStyleSheet("background: transparent; border: none;")
        self.title_label.setStyleSheet(f"color: {pal.ink}; background: transparent;")

        self.close_btn.setIcon(QIcon(render_svg_icon(_ICON_CLOSE, pal.ink_3, size=14)))
        self.close_btn.setStyleSheet(ghost_btn_qss(pal, radius=8, padding="4px"))

        self.search_input.setStyleSheet(input_qss(pal, radius=8, padding="8px 12px"))

        self._filter_track.setStyleSheet(
            "#filterTrack { background: transparent; border: none; }"
        )
        self.filter_all_btn.setChecked(self._filter_mode == "all")
        self.filter_pinned_btn.setChecked(self._filter_mode == "pinned")
        self.filter_all_btn.setStyleSheet(
            pill_tab_qss(pal, active=self._filter_mode == "all", radius=8, padding="5px 12px")
        )
        self.filter_pinned_btn.setStyleSheet(
            pill_tab_qss(pal, active=self._filter_mode == "pinned", radius=8, padding="5px 12px")
        )

        self._scroll.setStyleSheet(scrollbar_qss(pal))
        self._list_host.setStyleSheet("background: transparent;")

    def paintEvent(self, event) -> None:  # noqa: ANN001
        painter = QPainter(self)
        pal = get_palette(self._theme, self._reduce_transparency)
        rect = QRectF(self.rect())
        if self._native_dwm:
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
            painter.fillRect(rect, Qt.GlobalColor.transparent)
            painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
            if _PAINT_CARD_SUPPORTS_NATIVE_DWM:
                paint_studio_card(
                    painter,
                    rect,
                    pal,
                    radius=0.0,
                    shadow_inset=0.0,
                    accent_color=None,
                    accent_height=0.0,
                    native_dwm=True,
                )
            else:
                tint = QColor(getattr(pal, "glass_bg", pal.card_bg))
                if tint.alpha() == 255:
                    tint.setAlpha(214 if self._theme == GlassTheme.DARK else 208)
                painter.fillRect(rect, tint)
                spec = QColor(
                    getattr(
                        pal,
                        "glass_specular",
                        QColor(255, 255, 255, 28 if self._theme == GlassTheme.DARK else 140),
                    )
                )
                painter.fillRect(QRectF(rect.left(), rect.top(), rect.width(), 1.0), spec)
        else:
            inset = 0.0 if self._use_native_dwm else float(self.SHADOW_INSET)
            radius = 0.0 if self._use_native_dwm else self.PANEL_RADIUS
            paint_studio_card(
                painter,
                rect,
                pal,
                radius=radius,
                shadow_inset=inset,
                accent_color=None,
                accent_height=0.0,
            )
        painter.end()
