"""PySide6 desktop shell for BabyCAM's first vertical slice."""

from __future__ import annotations

import math
import os
import re
import sys
import tempfile
from ctypes import CDLL
from dataclasses import replace
from pathlib import Path
from typing import Callable

import ezdxf
from ezdxf import units
from PySide6.QtCore import QItemSelectionModel, QPoint, QRectF, Qt, QTimer
from PySide6.QtGui import (QAction, QColor, QKeySequence, QPainter, QPainterPath,
                          QPainterPathStroker, QPalette, QPen, QShortcut, QTransform)
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QGraphicsItem, QGraphicsPathItem, QGraphicsScene, QGraphicsView, QGroupBox,
    QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMainWindow,
    QMenu, QMessageBox, QPlainTextEdit, QPushButton, QSizePolicy, QSplitter, QSpinBox, QTabWidget,
    QToolButton, QToolTip, QVBoxLayout, QWidget,
)

from . import recent_files
from .cam import (CAMError, auto_tab_anchors, dogbone_centers, grbl_gcode, number,
                  plan_programs, planned_path, preview_paths, tab_anchors_from_positions,
                  toggled_manual_tab_anchors)
from .dxf_import import UnitSelectionRequired, load_dxf
from .model import Contour, Job, Operation, Point, Tool
from .path_edits import lengths, point_at, split_for_tabs
from .tool_library import copy_tool, load_tools, save_tools


def _path(points: tuple[Point, ...] | list[Point]) -> QPainterPath:
    graphic = QPainterPath()
    if points:
        graphic.moveTo(*points[0])
        for point in points[1:]:
            graphic.lineTo(*point)
    return graphic


def _tab_crossbar(points: tuple[Point, ...], position: float,
                  diameter: float) -> tuple[Point, Point] | None:
    distances = lengths(points)
    x, y = point_at(points, distances, position)
    for index, (a, b) in enumerate(zip(points, points[1:])):
        span = distances[index + 1] - distances[index]
        if span > 1e-9 and position <= distances[index + 1] + 1e-9:
            nx = -(b[1] - a[1]) / span * diameter / 2
            ny = (b[0] - a[0]) / span * diameter / 2
            return (x - nx, y - ny), (x + nx, y + ny)
    return None


def _float(text: str) -> float | None:
    try:
        value = float(text) if text.strip() else None
        return value if value is not None and math.isfinite(value) else None
    except ValueError:
        return None


def _positive_field(field: QLineEdit) -> bool:
    value = _float(field.text())
    return value is not None and value > 0


def _positive_integer_field(field: QLineEdit) -> bool:
    try:
        return int(field.text()) > 0
    except ValueError:
        return False


def _cut_preview_color(operation: Operation) -> str:
    if operation.depth_mode == "through":
        return "#42d2e8"
    if (operation.depth_mode == "depth" and operation.depth is not None
            and math.isfinite(operation.depth) and operation.depth > 0):
        return "#7890ff"
    return "#e47d8f"


HIT_MARGIN_PX = 6


def _centerline_hit_shape(path: QPainterPath, width: float) -> QPainterPath:
    stroker = QPainterPathStroker()
    stroker.setWidth(width)
    stroker.setCapStyle(Qt.PenCapStyle.RoundCap)
    stroker.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    return stroker.createStroke(path)


class CenterlineHitItem(QGraphicsPathItem):
    """A path with a hit area sized by the canvas's current pixel scale."""

    def __init__(self, path: QPainterPath):
        super().__init__(path)
        self._hit_width = 0.5
        self._hit_shape: QPainterPath | None = None

    def set_hit_width(self, width: float) -> None:
        if math.isclose(width, self._hit_width):
            return
        self.prepareGeometryChange()
        self._hit_width = width
        self._hit_shape = None

    def shape(self) -> QPainterPath:
        if self._hit_shape is None:
            self._hit_shape = _centerline_hit_shape(self.path(), self._hit_width)
        return self._hit_shape

    def boundingRect(self) -> QRectF:
        margin = self._hit_width / 2
        return super().boundingRect().united(
            self.path().controlPointRect().adjusted(-margin, -margin, margin, margin))


class ContourItem(CenterlineHitItem):
    """Select only near the contour line, not its enclosed area."""

    def paint(self, painter: QPainter, option, widget=None) -> None:
        # Qt's default selected-item box uses the cosmetic pen width as scene
        # units, which puts the dotted box well inside a zoomed contour.
        painter.setPen(self.pen())
        painter.setBrush(self.brush())
        painter.drawPath(self.path())


class CutHitItem(CenterlineHitItem):
    """Catch centerline clicks without drawing over cutter or path previews."""

    def __init__(self, path: QPainterPath, on_click: Callable[[Point], None]):
        super().__init__(path)
        self._on_click = on_click
        self.setAcceptedMouseButtons(Qt.MouseButton.LeftButton)

    def paint(self, painter: QPainter, option, widget=None) -> None:
        pass

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            event.accept()
            scene_point = event.scenePos()
            point = (scene_point.x(), scene_point.y())
            callback = self._on_click
            QTimer.singleShot(0, lambda: callback(point))
        else:
            event.ignore()


def _paint_invalid_outline(widget: QWidget) -> None:
    # Keep the native widget style and size hint unchanged during validation.
    if not widget.property("invalid"):
        return
    painter = QPainter(widget)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QPen(QColor("#c94343"), 2))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawRoundedRect(widget.rect().adjusted(1, 1, -2, -2), 3, 3)


class ValidatedLineEdit(QLineEdit):
    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        _paint_invalid_outline(self)


class ValidatedComboBox(QComboBox):
    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        _paint_invalid_outline(self)


class ValidatedSpinBox(QSpinBox):
    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        _paint_invalid_outline(self)


class Canvas(QGraphicsView):
    def __init__(self, scene: QGraphicsScene, parent: QWidget | None = None):
        super().__init__(scene, parent)
        self.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.setViewportUpdateMode(QGraphicsView.ViewportUpdateMode.BoundingRectViewportUpdate)
        self.setTransformationAnchor(QGraphicsView.ViewportAnchor.AnchorUnderMouse)
        self.setBackgroundBrush(QColor("#181d24"))
        self.setTransform(QTransform.fromScale(1, -1))  # CNC coordinates: +Y is up.
        self.setDragMode(QGraphicsView.DragMode.RubberBandDrag)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self.setStyleSheet("""
            QScrollBar { background: #252d37; border: none; }
            QScrollBar:horizontal { height: 12px; }
            QScrollBar:vertical { width: 12px; }
            QScrollBar::handle { background: #68798b; border-radius: 5px; margin: 2px; }
            QScrollBar::handle:hover { background: #91a4b8; }
            QScrollBar::handle:pressed { background: #b0c2d4; }
            QScrollBar::handle:horizontal { min-width: 24px; }
            QScrollBar::handle:vertical { min-height: 24px; }
            QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
            QScrollBar::add-page, QScrollBar::sub-page { background: none; }
        """)
        corner = QWidget(self)
        corner.setStyleSheet("background: #252d37;")
        self.setCornerWidget(corner)
        self._pan_last_pos: QPoint | None = None
        self._pan_button: Qt.MouseButton | None = None
        self.on_right_click: Callable[[], None] | None = None
        self.mode_hint = QLabel(self.viewport())
        self.mode_hint.setStyleSheet(
            "background: rgba(16, 20, 27, 220); color: #ffffff; "
            "border: 1px solid #78828f; border-radius: 4px; padding: 8px;")
        self.mode_hint.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.mode_hint.hide()

    def show_tab_hint(self, message: str | None) -> None:
        if message is None:
            self.mode_hint.hide()
            self.setCursor(Qt.CursorShape.ArrowCursor)
            return
        self.mode_hint.setText(message)
        self.mode_hint.adjustSize()
        self.mode_hint.move(12, 12)
        self.mode_hint.show()
        self.setCursor(Qt.CursorShape.CrossCursor)

    def mousePressEvent(self, event):  # type: ignore[override]
        if (event.button() == Qt.MouseButton.MiddleButton or
                (event.button() == Qt.MouseButton.LeftButton and
                 event.modifiers() & Qt.KeyboardModifier.ShiftModifier)):
            self._pan_button = event.button()
            self._pan_last_pos = event.position().toPoint()
            self.viewport().setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        if event.button() == Qt.MouseButton.RightButton and self.on_right_click:
            self.on_right_click()
            event.accept()
            return
        if (self.on_right_click and event.button() == Qt.MouseButton.LeftButton
                and not isinstance(self.itemAt(event.position().toPoint()), CutHitItem)):
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):  # type: ignore[override]
        if self._pan_last_pos is not None:
            self._ensure_pan_room()
            position = event.position().toPoint()
            delta = position - self._pan_last_pos
            self.horizontalScrollBar().setValue(self.horizontalScrollBar().value() - delta.x())
            self.verticalScrollBar().setValue(self.verticalScrollBar().value() - delta.y())
            self._pan_last_pos = position
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):  # type: ignore[override]
        if event.button() == self._pan_button and self._pan_last_pos is not None:
            self._pan_last_pos = None
            self._pan_button = None
            self.viewport().unsetCursor()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _ensure_pan_room(self) -> None:
        visible = self.mapToScene(self.viewport().rect()).boundingRect()
        padded = visible.adjusted(-visible.width(), -visible.height(),
                                  visible.width(), visible.height())
        self.setSceneRect(self.sceneRect().united(padded))

    def wheelEvent(self, event):  # type: ignore[override]
        self.scale(1.15 if event.angleDelta().y() > 0 else 1 / 1.15,
                   1.15 if event.angleDelta().y() > 0 else 1 / 1.15)
        self.update_hit_widths()
        event.accept()

    def update_hit_widths(self) -> None:
        transform = self.viewportTransform()
        scale_x = math.hypot(transform.m11(), transform.m12())
        scale_y = math.hypot(transform.m21(), transform.m22())
        scale = min(scale_x, scale_y)
        if scale <= 0:
            return
        width = 2 * HIT_MARGIN_PX / scale
        for item in self.scene().items():
            if isinstance(item, CenterlineHitItem):
                item.set_hit_width(width)

    def fit_drawing(self) -> None:
        drawing_items = [item for item in self.scene().items()
                         if not item.flags() & QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations]
        if not drawing_items:
            return
        bounds = drawing_items[0].sceneBoundingRect()
        for item in drawing_items[1:]:
            bounds = bounds.united(item.sceneBoundingRect())
        bounds = bounds.adjusted(-2, -2, 2, 2)
        if bounds.width() > 0 and bounds.height() > 0:
            self.setSceneRect(bounds)
            self.fitInView(bounds, Qt.AspectRatioMode.KeepAspectRatio)
            self.update_hit_widths()
            self._ensure_pan_room()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.job = Job()
        try:
            self.tool_presets = load_tools()
            self.library_error = None
        except (OSError, ValueError, TypeError) as exc:
            self.tool_presets = []
            self.library_error = f"Could not read tool library: {exc}"
        try:
            self.recent_paths = recent_files.load_recent_files()
            self.recent_files_error = None
        except (OSError, ValueError, TypeError) as exc:
            self.recent_paths = []
            self.recent_files_error = f"Could not read recent files: {exc}"
        self._input_error: str | None = None
        self._refreshing = False
        self._tab_placement_id: str | None = None
        self.setWindowTitle("BabyCAM")
        self.resize(1300, 800)

        self.scene = QGraphicsScene(self)
        self.canvas = Canvas(self.scene)
        self.scene.selectionChanged.connect(self._scene_selected)
        self.contours = QListWidget()
        self.contours.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self.contours.itemSelectionChanged.connect(self._contour_selected)
        self.operations = QListWidget()
        self.operations.setSelectionMode(QListWidget.SelectionMode.ExtendedSelection)
        self.operations.itemSelectionChanged.connect(self._operation_selected)

        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.addWidget(QLabel("DXF geometry"))
        left_layout.addWidget(self.contours, 3)
        left_layout.addWidget(QLabel("Cuts"))
        left_layout.addWidget(self.operations, 2)
        self.export_button = QPushButton("Export GCode")
        self.export_button.setFixedHeight(52)
        self.export_button.clicked.connect(self._export)
        left_layout.addWidget(self.export_button)
        self.export_info = QLabel()
        self.export_info.setWordWrap(False)
        self.export_info.setFixedHeight(28)
        self.export_info.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
        left_layout.addWidget(self.export_info)
        self.export_details_button = QPushButton("Status details")
        self.export_details_button.clicked.connect(self._show_export_details)
        left_layout.addWidget(self.export_details_button)
        self._export_issue = ""
        self._export_warnings: list[str] = []
        self._last_message = ""
        self._last_message_error = False

        self.tabs = QTabWidget()
        self._setup_tab()
        self._tool_tab()
        self._cut_tab()

        splitter = QSplitter()
        splitter.addWidget(left)
        splitter.addWidget(self.canvas)
        splitter.addWidget(self.tabs)
        splitter.setSizes([235, 760, 305])
        splitter.setStretchFactor(1, 1)

        root = QWidget()
        layout = QVBoxLayout(root)
        layout.addWidget(splitter, 1)
        self.setCentralWidget(root)

        open_action = QAction("Open DXF…", self)
        open_action.setShortcut("Ctrl+O")
        open_action.triggered.connect(self._open_dialog)
        self.open_action = open_action
        self.exit_tab_placement_shortcut = QShortcut(QKeySequence("Escape"), self)
        self.exit_tab_placement_shortcut.activated.connect(self._stop_tab_placement)
        self.exit_tab_placement_shortcut.setEnabled(False)
        export_action = QAction("Export GCode", self)
        export_action.setShortcut("Ctrl+E")
        export_action.triggered.connect(self._export)
        self.export_action = export_action
        self.addAction(export_action)
        menu = self.menuBar().addMenu("File")
        menu.addAction(open_action)
        toolbar = self.addToolBar("Main")
        toolbar.addAction(open_action)
        self.recent_menu = QMenu(self)
        self.recent_menu.aboutToShow.connect(self._rebuild_recent_menu)
        self.recent_button = QToolButton(self)
        self.recent_button.setText("Open Recent")
        self.recent_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.recent_button.setMenu(self.recent_menu)
        self.recent_button.setEnabled(bool(self.recent_paths))
        toolbar.addWidget(self.recent_button)
        self._refresh()
        if self.library_error:
            self._set_message(self.library_error, error=True)
        if self.recent_files_error:
            self._set_message(self.recent_files_error, error=True)

    def _set_message(self, text: str, *, error: bool = False) -> None:
        self._last_message = f"Error: {text}" if error else text
        self._last_message_error = error
        self._update_status_counts()

    def _update_status_counts(self) -> None:
        error_count = int(bool(self._export_issue))
        if self._last_message_error and self._last_message != f"Error: {self._export_issue}":
            error_count += 1
        counts = f"Warnings: {len(self._export_warnings)}   Errors: {error_count}"
        self.export_info.setText(counts)
        self.export_info.setToolTip(counts)
        self.export_details_button.setEnabled(
            bool(self._export_issue or self._export_warnings or self._last_message))

    def _show_export_details(self) -> None:
        lines = []
        if self._last_message:
            lines.append(self._last_message)
        if self._export_issue and self._last_message != f"Error: {self._export_issue}":
            lines.append(f"Cannot export: {self._export_issue}")
        lines.extend(f"Warning: {warning}" for warning in self._export_warnings)
        if not lines:
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Status details")
        dialog.resize(620, 280)
        layout = QVBoxLayout(dialog)
        details = QPlainTextEdit()
        details.setReadOnly(True)
        details.setPlainText("\n".join(lines))
        layout.addWidget(details)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.exec()

    def _set_export_state(self, state: str, *, issue: str = "",
                          warnings: list[str] | None = None) -> None:
        self._export_issue = issue
        self._export_warnings = warnings or []
        self._last_message = ""
        self._last_message_error = False
        colors = {
            "idle": ("#747a82", "#ffffff"),
            "blocked": ("#b84747", "#ffffff"),
            "warnings": ("#e5b84f", "#24211a"),
            "ready": ("#368c61", "#ffffff"),
        }
        background, foreground = colors[state]
        if self.export_button.property("exportState") != state:
            self.export_button.setProperty("exportState", state)
            self.export_button.setStyleSheet(
                f"QPushButton {{ background: {background}; color: {foreground}; "
                "border: 1px solid #30343a; border-radius: 6px; "
                "font-size: 15px; font-weight: bold; } "
                "QPushButton:disabled { background: #747a82; color: #ffffff; }")
        self.export_button.setEnabled(state != "idle")
        self._update_status_counts()

    @staticmethod
    def _mark_invalid(widget: QWidget, invalid: bool) -> None:
        if widget.property("invalid") == invalid:
            return
        widget.setProperty("invalid", invalid)
        widget.update()

    def _update_field_highlights(self) -> None:
        for field in (self.thickness, self.safe_z, self.diameter, self.feed,
                      self.plunge, self.stepdown, self.peck_depth):
            self._mark_invalid(field, field.isEnabled() and not _positive_field(field))
        self._mark_invalid(self.tool_name, not bool(self.tool_name.text().strip()))
        for field in (self.tool_number, self.rpm):
            self._mark_invalid(field, not _positive_integer_field(field))
        for field in (self.stock_width, self.stock_height, self.cutting_length, self.tab_width):
            self._mark_invalid(field, bool(field.text().strip()) and not _positive_field(field))
        for field in (self.offset_x, self.offset_y, self.allowance, self.delay,
                      self.dogbone_clearance):
            value = _float(field.text())
            self._mark_invalid(field, value is None or (field in (self.allowance, self.delay,
                                                                  self.dogbone_clearance) and value < 0))
        rise = _float(self.tab_rise.text())
        self._mark_invalid(self.tab_rise, rise is None or not 0 < rise <= 100)
        count_invalid = self.tab_min.value() > self.tab_max.value()
        self._mark_invalid(self.tab_min, count_invalid)
        self._mark_invalid(self.tab_max, count_invalid)
        selected = self._selected_operations()
        self._mark_invalid(self.depth_mode, any(op.depth_mode is None for op in selected))
        self._mark_invalid(self.cut_depth, self.depth_mode.currentIndex() == 2 and
                           any(op.depth is None or op.depth <= 0 for op in selected))
        operation = selected[0] if len(selected) == 1 else None
        if operation is not None and operation.tabs:
            self._mark_invalid(self.cut_tab_width, not _positive_field(self.cut_tab_width))
            cut_rise = _float(self.cut_tab_rise.text())
            self._mark_invalid(self.cut_tab_rise, cut_rise is None or not 0 < cut_rise <= 100)
        else:
            self._mark_invalid(self.cut_tab_width, False)
            self._mark_invalid(self.cut_tab_rise, False)

    def _field(self, form: QFormLayout, label: str, initial: str = "", hint: str = "") -> QLineEdit:
        field = ValidatedLineEdit(initial)
        field.setPlaceholderText(hint)
        field.textChanged.connect(self._read_fields)
        form.addRow(label, field)
        return field

    def _setup_tab(self) -> None:
        page = QWidget()
        form = QFormLayout(page)
        self.thickness = self._field(form, "Stock thickness (mm)", hint="required")
        self.safe_z = self._field(form, "Safe Z above top (mm)", hint="required")
        self.stock_width = self._field(form, "Stock width (mm)", hint="optional")
        self.stock_height = self._field(form, "Stock height (mm)", hint="optional")
        self.offset_x = self._field(form, "DXF X offset (mm)", "0")
        self.offset_y = self._field(form, "DXF Y offset (mm)", "0")
        self.allowance = self._field(form, "Through allowance (mm)", "0.1")
        self.delay = self._field(form, "Spindle delay (s)", "2")
        self.auto_spindle = QCheckBox("Control spindle with M3/M5")
        self.auto_spindle.toggled.connect(self._read_fields)
        form.addRow(self.auto_spindle)
        edits = QGroupBox("Defaults for newly assigned cuts")
        edit_form = QFormLayout(edits)
        self.default_tabs = QCheckBox("Always create tabs")
        self.default_dogbones = QCheckBox("Always create dogbones")
        for box in (self.default_tabs, self.default_dogbones):
            box.toggled.connect(self._read_fields)
            edit_form.addRow(box)
        self.tab_min = ValidatedSpinBox()
        self.tab_min.setRange(1, 99)
        self.tab_min.setValue(2)
        self.tab_max = ValidatedSpinBox()
        self.tab_max.setRange(1, 99)
        self.tab_max.setValue(4)
        for label, spin in (("Auto min tabs", self.tab_min), ("Auto max tabs", self.tab_max)):
            spin.valueChanged.connect(self._read_fields)
            edit_form.addRow(label, spin)
        self.tab_width = self._field(edit_form, "Tab width (mm)", hint="stock thickness")
        self.tab_rise = self._field(edit_form, "Tab rise (%)", "75")
        self.dogbone_clearance = self._field(edit_form, "Dogbone extra clearance (mm)", "0.25")
        form.addRow(edits)
        form.addRow(QLabel("XY zero: DXF bounds lower left by default.\nZ zero: stock top."))
        self.tabs.addTab(page, "Setup")

    def _tool_tab(self) -> None:
        page = QWidget()
        form = QFormLayout(page)
        self.tool_form = form
        self.job_tool_picker = QComboBox()
        self.job_tool_picker.addItem("T1 · Unnamed endmill", 0)
        self.job_tool_picker.currentIndexChanged.connect(self._select_job_tool)
        tool_row = QHBoxLayout()
        tool_row.addWidget(self.job_tool_picker, 1)
        add_tool = QPushButton("Add tool")
        add_tool.clicked.connect(self._add_job_tool)
        tool_row.addWidget(add_tool)
        form.addRow("Job tool", tool_row)
        self.preset_picker = QComboBox()
        self._refresh_preset_picker()
        form.addRow("Global tool library", self.preset_picker)
        preset_row = QHBoxLayout()
        use_button = QPushButton("Use selected preset")
        use_button.clicked.connect(self._use_preset)
        preset_row.addWidget(use_button)
        manage_button = QPushButton("Manage presets…")
        manage_menu = QMenu(manage_button)
        manage_menu.addAction("Save or update current tool…", self._save_preset)
        manage_menu.addSeparator()
        manage_menu.addAction("Delete selected preset…", self._delete_preset)
        manage_button.setMenu(manage_menu)
        preset_row.addWidget(manage_button)
        form.addRow(preset_row)
        form.addRow(QLabel("The job uses a copy. Editing it does not change the preset."))
        self.tool_kind = QComboBox()
        self.tool_kind.addItems(["Endmill", "Drill bit"])
        self.tool_kind.currentIndexChanged.connect(self._read_fields)
        form.addRow("Tool type", self.tool_kind)
        self.tool_name = self._field(form, "Tool name", hint="required")
        self.tool_number = self._field(form, "Tool number", "1")
        self.diameter = self._field(form, "Diameter (mm)", hint="required")
        self.feed = self._field(form, "Cut feed (mm/min)", hint="required")
        self.plunge = self._field(form, "Plunge feed (mm/min)", hint="required")
        self.rpm = self._field(form, "Spindle RPM", hint="required")
        self.stepdown = self._field(form, "Stepdown (mm)", hint="required")
        self.peck_depth = self._field(form, "Peck depth (mm)", hint="required")
        self.cutting_length = self._field(form, "Usable cutting length (mm)", hint="optional")
        self.can_plunge = QCheckBox("Can plunge into material")
        self.can_plunge.toggled.connect(self._read_fields)
        form.addRow(self.can_plunge)
        blank = QPushButton("Clear tool fields")
        blank.clicked.connect(self._blank_tool)
        form.addRow(blank)
        self._update_tool_spec_fields(drilling=False)
        self.tabs.addTab(page, "Tools")

    def _cut_tab(self) -> None:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.addWidget(QLabel("Select geometry in the drawing or left list."))
        for actions in ((("Inside cut", "inside"), ("Outside cut", "outside")),
                        (("Follow Line", "follow"), ("Drill", "drill"))):
            row = QHBoxLayout()
            for label, cut in actions:
                button = QPushButton(label)
                button.clicked.connect(lambda _checked=False, cut=cut: self._assign(cut))
                row.addWidget(button)
            layout.addLayout(row)
        box = QGroupBox("Selected cuts")
        self.selected_cut_box = box
        form = QFormLayout(box)
        self.cut_form = form
        self.cut_label = QLabel("No cut selected")
        self.cut_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        form.addRow("Geometry", self.cut_label)
        self.cut_tool = QComboBox()
        self.cut_tool.currentIndexChanged.connect(self._edit_operation)
        self.depth_mode = ValidatedComboBox()
        self.depth_mode.setPlaceholderText("Mixed depth modes")
        self.depth_mode.addItems(["Depth not selected", "Through", "To depth"])
        self.depth_mode.currentIndexChanged.connect(self._edit_depth)
        form.addRow("Depth mode", self.depth_mode)
        self.cut_depth = ValidatedLineEdit()
        self.cut_depth.setPlaceholderText("mm below stock top")
        depth_palette = self.cut_depth.palette()
        depth_palette.setColor(
            QPalette.ColorGroup.Disabled, QPalette.ColorRole.Base,
            depth_palette.color(QPalette.ColorGroup.Active, QPalette.ColorRole.Midlight))
        depth_palette.setColor(
            QPalette.ColorGroup.Disabled, QPalette.ColorRole.PlaceholderText,
            depth_palette.color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text))
        self.cut_depth.setPalette(depth_palette)
        self.cut_depth.textChanged.connect(self._edit_depth)
        self.cut_depth_label = QLabel("To depth (mm)")
        form.addRow(self.cut_depth_label, self.cut_depth)
        self._set_cut_depth_enabled(False)
        form.addRow("Tool", self.cut_tool)
        self.direction = QComboBox()
        self.direction.addItems(["Climb", "Conventional"])
        self.direction.currentIndexChanged.connect(self._edit_operation)
        form.addRow("Cut direction", self.direction)
        self.reverse_follow = QCheckBox("Reverse direction")
        self.reverse_follow.toggled.connect(self._edit_operation)
        self.reverse_follow.hide()
        form.addRow(self.reverse_follow)
        tab_controls = QWidget()
        self.cut_tab_controls = tab_controls
        tab_controls.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        tab_row = QHBoxLayout(tab_controls)
        tab_row.setContentsMargins(0, 0, 0, 0)
        tab_row.addWidget(QLabel("Tabs"))
        self.tab_auto_button = QPushButton("Auto")
        self.tab_manual_button = QPushButton("Manual")
        self.tab_clear_button = QPushButton("Clear")
        self.tab_auto_button.clicked.connect(self._auto_tabs)
        self.tab_manual_button.clicked.connect(self._start_tab_placement)
        self.tab_clear_button.clicked.connect(self._clear_tabs)
        for button in (self.tab_auto_button, self.tab_manual_button, self.tab_clear_button):
            tab_row.addWidget(button)
        tab_row.addStretch()
        form.addRow(tab_controls)
        self.cut_dogbones = QCheckBox("Dogbones on this cut")
        self.cut_dogbones.toggled.connect(self._edit_operation)
        form.addRow(self.cut_dogbones)
        self.cut_tab_min = QSpinBox()
        self.cut_tab_min.setRange(1, 99)
        self.cut_tab_max = QSpinBox()
        self.cut_tab_max.setRange(1, 99)
        for label, spin in (("Auto min tabs", self.cut_tab_min),
                            ("Auto max tabs", self.cut_tab_max)):
            spin.valueChanged.connect(self._edit_operation)
            form.addRow(label, spin)
        self.cut_tab_width = ValidatedLineEdit()
        self.cut_tab_width.setPlaceholderText("mm")
        self.cut_tab_width.editingFinished.connect(self._edit_operation)
        form.addRow("Tab width (mm)", self.cut_tab_width)
        self.cut_tab_rise = ValidatedLineEdit()
        self.cut_tab_rise.editingFinished.connect(self._edit_operation)
        form.addRow("Tab rise (%)", self.cut_tab_rise)
        self.dogbone_list = QListWidget()
        self.dogbone_list.setMaximumHeight(100)
        self.dogbone_list.itemChanged.connect(self._toggle_dogbone_candidate)
        form.addRow("Relief corners", self.dogbone_list)
        self.remove_cut = QPushButton("Remove selected cut")
        self.remove_cut.clicked.connect(self._remove_operation)
        form.addRow(self.remove_cut)
        box.setEnabled(False)
        layout.addWidget(box)
        layout.addStretch()
        self.tabs.addTab(page, "Cuts")

    def _read_fields(self, *_args) -> None:
        if self._refreshing:
            return
        setup = self.job.setup
        tool = self.job.tools()[self.job_tool_picker.currentData()]
        setup.thickness = _float(self.thickness.text())
        setup.safe_z = _float(self.safe_z.text())
        setup.stock_width = _float(self.stock_width.text())
        setup.stock_height = _float(self.stock_height.text())
        setup.offset_x = _float(self.offset_x.text()) or 0.0
        setup.offset_y = _float(self.offset_y.text()) or 0.0
        setup.through_allowance = _float(self.allowance.text()) or 0.0
        setup.spindle_delay = _float(self.delay.text()) or 0.0
        setup.automatic_spindle = self.auto_spindle.isChecked()
        setup.default_tabs = self.default_tabs.isChecked()
        setup.default_dogbones = self.default_dogbones.isChecked()
        setup.tab_min = self.tab_min.value()
        setup.tab_max = self.tab_max.value()
        setup.tab_width = _float(self.tab_width.text())
        setup.tab_rise = _float(self.tab_rise.text()) or 0
        setup.dogbone_clearance = _float(self.dogbone_clearance.text()) or 0
        tool.name = self.tool_name.text().strip()
        try:
            tool.number = int(self.tool_number.text())
        except ValueError:
            tool.number = 0
        tool.diameter = _float(self.diameter.text())
        tool.feed = _float(self.feed.text())
        tool.plunge = _float(self.plunge.text())
        rpm = _float(self.rpm.text())
        tool.rpm = int(rpm) if rpm is not None and rpm.is_integer() else None
        tool.stepdown = _float(self.stepdown.text())
        tool.peck_depth = _float(self.peck_depth.text())
        tool.cutting_length = _float(self.cutting_length.text())
        tool.can_plunge = self.can_plunge.isChecked()
        drilling = self.tool_kind.currentIndex() == 1
        tool.kind = "drill" if drilling else "endmill"
        self._update_tool_spec_fields(drilling)
        self._input_error = None
        for label, field in (("X offset", self.offset_x), ("Y offset", self.offset_y),
                             ("Through allowance", self.allowance), ("Spindle delay", self.delay)):
            if _float(field.text()) is None:
                self._input_error = f"Enter a valid {label}."
                break
        for label, field in (("Stock width", self.stock_width), ("Stock height", self.stock_height),
                             ("Usable cutting length", self.cutting_length), ("Tab width", self.tab_width)):
            if field.text().strip() and _float(field.text()) is None:
                self._input_error = f"Enter a valid {label}."
                break
        if (setup.tab_max < setup.tab_min or not 0 < setup.tab_rise <= 100
                or setup.dogbone_clearance < 0 or
                (setup.tab_width is not None and setup.tab_width <= 0)):
            self._input_error = "Check tab count, width, rise (0–100%), and dogbone clearance."
        self._refresh_job_tools()
        self._refresh_cut_tools(self._current_operation())
        self._update_operation_list()
        self._refresh()

    def _update_tool_spec_fields(self, drilling: bool) -> None:
        for field in (self.feed, self.stepdown, self.can_plunge):
            self.tool_form.setRowVisible(field, not drilling)
            field.setEnabled(not drilling)
        self.tool_form.setRowVisible(self.peck_depth, drilling)
        self.peck_depth.setEnabled(drilling)

    @staticmethod
    def _tool_label(tool: Tool) -> str:
        kind = "drill bit" if tool.kind == "drill" else "endmill"
        return f"T{tool.number} · {tool.name or 'Unnamed ' + kind}"

    def _refresh_job_tools(self, selected: int | None = None) -> None:
        picker = self.job_tool_picker
        if selected is None:
            selected = picker.currentData()
        picker.blockSignals(True)
        picker.clear()
        for tool_id, tool in self.job.tools().items():
            picker.addItem(self._tool_label(tool), tool_id)
        picker.setCurrentIndex(picker.findData(selected))
        picker.blockSignals(False)

    def _refresh_cut_tools(self, operation: Operation | None) -> None:
        picker = self.cut_tool
        picker.blockSignals(True)
        picker.clear()
        if operation is not None:
            kind = "drill" if operation.kind == "drill" else "endmill"
            for tool_id, tool in self.job.tools().items():
                if tool.kind == kind:
                    picker.addItem(self._tool_label(tool), tool_id)
            picker.setCurrentIndex(picker.findData(operation.tool_id))
        picker.blockSignals(False)

    def _add_job_tool(self) -> None:
        tools = self.job.tools()
        tool_id = max(tools) + 1
        self.job.additional_tools[tool_id] = Tool(number=max(tool.number for tool in tools.values()) + 1)
        self._refresh_job_tools(tool_id)
        self._select_job_tool()

    def _select_job_tool(self) -> None:
        self._show_tool(self.job.tools()[self.job_tool_picker.currentData()])

    def _replace_job_tool(self, tool: Tool) -> None:
        tool_id = self.job_tool_picker.currentData()
        if tool_id == 0:
            self.job.tool = tool
        else:
            self.job.additional_tools[tool_id] = tool
        self._show_tool(tool)

    def _refresh_preset_picker(self) -> None:
        current = self.preset_picker.currentText() if hasattr(self, "preset_picker") else ""
        if not hasattr(self, "preset_picker"):
            return
        self.preset_picker.clear()
        for tool in self.tool_presets:
            self.preset_picker.addItem(self._tool_label(tool))
        index = self.preset_picker.findText(current)
        if index >= 0:
            self.preset_picker.setCurrentIndex(index)

    def _show_tool(self, tool: Tool) -> None:
        self._refreshing = True
        self.tool_kind.setCurrentIndex(1 if tool.kind == "drill" else 0)
        for field, value in ((self.tool_name, tool.name), (self.tool_number, tool.number),
                             (self.diameter, tool.diameter), (self.feed, tool.feed),
                             (self.plunge, tool.plunge), (self.rpm, tool.rpm),
                             (self.stepdown, tool.stepdown), (self.peck_depth, tool.peck_depth),
                             (self.cutting_length, tool.cutting_length)):
            field.setText(str(value) if value is not None else "")
        self.can_plunge.setChecked(tool.can_plunge)
        self._refreshing = False
        self._read_fields()

    def _use_preset(self) -> None:
        index = self.preset_picker.currentIndex()
        if index < 0:
            self._set_message("The tool library is empty. Enter a tool and save it as a preset.", error=True)
            return
        self._replace_job_tool(copy_tool(self.tool_presets[index]))

    def _save_preset(self) -> None:
        if self.library_error:
            self._set_message(self.library_error + " Repair the library file before saving presets.", error=True)
            return
        tool = self.job.tools()[self.job_tool_picker.currentData()]
        settings = (tool.peck_depth,) if tool.kind == "drill" else (tool.feed, tool.stepdown)
        if (not tool.name or tool.number < 1 or
                any(value is None or value <= 0 for value in
                    (tool.diameter, tool.plunge, tool.rpm, *settings))):
            self._set_message("Complete the required tool fields before saving a preset.", error=True)
            return
        previous = next((i for i, preset in enumerate(self.tool_presets)
                         if preset.name == tool.name and preset.kind == tool.kind), None)
        if previous is not None and QMessageBox.question(
                self, "Update tool preset",
                f"Replace the global preset '{tool.name}' with the current job tool?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        updated = [copy_tool(preset) for preset in self.tool_presets]
        if previous is None:
            updated.append(copy_tool(tool))
            selected = len(updated) - 1
        else:
            updated[previous] = copy_tool(tool)
            selected = previous
        try:
            save_tools(updated)
        except OSError as exc:
            self._set_message(f"Could not save tool library: {exc}", error=True)
            return
        self.tool_presets = updated
        self._refresh_preset_picker()
        self.preset_picker.setCurrentIndex(selected)
        self._set_message(f"Saved global tool preset: {tool.name}.")

    def _delete_preset(self) -> None:
        index = self.preset_picker.currentIndex()
        if index < 0:
            return
        name = self.tool_presets[index].name
        if QMessageBox.question(
                self, "Delete tool preset", f"Delete the global preset '{name}'?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        remaining = self.tool_presets[:index] + self.tool_presets[index + 1:]
        try:
            save_tools(remaining)
        except OSError as exc:
            self._set_message(f"Could not update tool library: {exc}", error=True)
            return
        self.tool_presets = remaining
        self._refresh_preset_picker()
        self._set_message(f"Deleted global tool preset: {name}.")

    def _blank_tool(self) -> None:
        tool = self.job.tools()[self.job_tool_picker.currentData()]
        self._replace_job_tool(Tool(number=tool.number, kind=tool.kind))

    def _open_dialog(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Open DXF", "", "DXF drawings (*.dxf)")
        if path:
            self.open_dxf(path)

    def _rebuild_recent_menu(self) -> None:
        self.recent_menu.clear()
        for path in self.recent_paths:
            entry = Path(path)
            action = self.recent_menu.addAction(f"{entry.name} — {entry.parent}")
            action.setToolTip(path)
            if entry.is_file():
                action.triggered.connect(lambda checked=False, selected=path: self.open_dxf(selected))
            else:
                action.setText(f"{action.text()} (missing)")
                action.setEnabled(False)
        self.recent_menu.addSeparator()
        self.recent_menu.addAction("Clear Recent Files", self._clear_recent_files)

    def _clear_recent_files(self) -> None:
        try:
            recent_files.save_recent_files([])
        except OSError as exc:
            self._set_message(f"Could not clear recent files: {exc}", error=True)
            return
        self.recent_paths = []
        self.recent_button.setEnabled(False)

    def open_dxf(self, path: str) -> None:
        try:
            try:
                drawing = load_dxf(path)
            except UnitSelectionRequired:
                choice, accepted = QInputDialog.getItem(
                    self, "DXF units", "This DXF has no usable units. Choose its units:",
                    ["Millimeters", "Inches"], 0, False)
                if not accepted:
                    return
                drawing = load_dxf(path, units.MM if choice == "Millimeters" else units.IN)
            self.job.drawing = drawing
            self.job.operations.clear()
            self.contours.clear()
            for geometry in drawing.geometry():
                label = f"{geometry.layer} · {geometry.id}"
                if not isinstance(geometry, Contour):
                    label += " · open"
                elif geometry.circle_center is not None:
                    label += " · circle"
                if geometry.error:
                    label += " · invalid"
                item = QListWidgetItem(label)
                item.setData(Qt.ItemDataRole.UserRole, geometry.id)
                self.contours.addItem(item)
            self._update_operation_list()
            self._operation_selected()
            self._refresh(fit=True)
            self.setWindowTitle(f"BabyCAM — {Path(path).name}")
            self.recent_paths = recent_files.add_recent_file(self.recent_paths, path)
            self.recent_button.setEnabled(True)
            try:
                recent_files.save_recent_files(self.recent_paths)
            except OSError as exc:
                self._set_message(f"Could not save recent files: {exc}", error=True)
        except (OSError, ValueError, ezdxf.DXFError) as exc:
            QMessageBox.warning(self, "Could not open DXF", str(exc))

    def _assign(self, side: str) -> None:
        if self.job.drawing is None:
            self._set_message("Open a DXF first.", error=True)
            return
        kind = side if side in {"follow", "drill"} else "profile"
        tool_id = self.job_tool_picker.currentData()
        tool = self.job.tools()[tool_id]
        if kind == "drill":
            valid_tool = tool.kind == "drill" and tool.name and tool.diameter and tool.diameter > 0
            tool_error = "Select a job drill bit with a name and diameter before assigning holes."
        else:
            valid_tool = (tool.kind == "endmill" and tool.name and tool.diameter
                          and tool.diameter > 0 and tool.can_plunge)
            tool_error = "Select a job endmill with a name and diameter and confirm it can plunge before assigning cuts."
        if not valid_tool:
            self._set_message(tool_error, error=True)
            self.tabs.setCurrentIndex(1)
            return
        selected = [item.data(Qt.ItemDataRole.UserRole) for item in self.contours.selectedItems()]
        if not selected:
            self._set_message("Select one or more DXF paths or circles first.", error=True)
            return
        added: list[str] = []
        creation_error: str | None = None
        for identifier in selected:
            if any(op.contour_id == identifier for op in self.job.operations):
                continue
            setup = self.job.setup
            candidate = Operation(
                identifier, side if kind == "profile" else "", kind=kind, tool_id=tool_id,
                tabs=kind == "profile" and setup.default_tabs,
                dogbones=kind == "profile" and setup.default_dogbones,
                tab_min=setup.tab_min, tab_max=setup.tab_max,
                tab_width=setup.tab_width if setup.tab_width is not None else setup.thickness,
                tab_rise=setup.tab_rise)
            try:
                planned_path(self.job, candidate, None)
            except CAMError as exc:
                creation_error = str(exc)
                continue
            self.job.operations.append(candidate)
            added.append(identifier)
        self._update_operation_list(set(added) if added else None)
        if added:
            self.tabs.setCurrentIndex(2)
        self._operation_selected()
        if creation_error:
            self._set_message(creation_error, error=True)

    def _update_operation_list(self, selected_ids: set[str] | None = None) -> None:
        if selected_ids is None:
            selected_ids = self._selected_operation_ids()
        current = self.operations.currentItem()
        current_id = current.data(Qt.ItemDataRole.UserRole) if current is not None else None
        next_current = None
        self.operations.blockSignals(True)
        self.operations.clear()
        if self.job.drawing:
            labels = {item.id: item.layer for item in self.job.drawing.geometry()}
            for operation in self.job.operations:
                depth = ("Through" if operation.depth_mode == "through" else
                         f"{number(operation.depth)} mm" if operation.depth_mode == "depth" and operation.depth
                         else "Depth not selected")
                tool = self.job.tool_for(operation)
                tool_label = f" · T{tool.number}" if tool is not None else ""
                layer = labels.get(operation.contour_id, "?")
                item = QListWidgetItem(f"{operation.label} · {layer} · {depth}{tool_label}")
                if operation.tabs:
                    item.setText(item.text() + " · Tabs")
                if operation.dogbones:
                    try:
                        count = len(dogbone_centers(self.job, operation))
                        item.setText(item.text() + f" · Dogbones {count}")
                    except CAMError:
                        item.setText(item.text() + " · Dogbones")
                item.setData(Qt.ItemDataRole.UserRole, operation.contour_id)
                self.operations.addItem(item)
                if operation.contour_id in selected_ids:
                    if next_current is None or operation.contour_id == current_id:
                        next_current = item
                    item.setSelected(True)
        if next_current is not None:
            self.operations.setCurrentItem(next_current, QItemSelectionModel.SelectionFlag.NoUpdate)
        self.operations.blockSignals(False)

    def _selected_operation_ids(self) -> set[str]:
        return {item.data(Qt.ItemDataRole.UserRole) for item in self.operations.selectedItems()}

    def _selected_operations(self) -> list[Operation]:
        selected_ids = self._selected_operation_ids()
        return [op for op in self.job.operations if op.contour_id in selected_ids]

    def _current_operation(self) -> Operation | None:
        selected = self._selected_operations()
        return selected[0] if len(selected) == 1 else None

    def _select_operation_by_id(self, identifier: str) -> None:
        for index in range(self.operations.count()):
            item = self.operations.item(index)
            if item.data(Qt.ItemDataRole.UserRole) == identifier:
                self.operations.setCurrentItem(item, QItemSelectionModel.SelectionFlag.ClearAndSelect)
                break

    def _cut_clicked(self, identifier: str, point: Point) -> None:
        if self._tab_placement_id is None:
            self._select_operation_by_id(identifier)
            return
        if identifier != self._tab_placement_id:
            self.canvas.show_tab_hint(
                "Tab placement: click the selected cut.\nRight-click in the drawing or press Esc to finish.")
            return
        operation = self._current_operation()
        if operation is None or operation.contour_id != identifier:
            return
        try:
            anchors = toggled_manual_tab_anchors(self.job, operation, point)
        except CAMError as exc:
            self.canvas.show_tab_hint(
                f"Cannot place tab: {exc}\nRight-click in the drawing or press Esc to finish.")
            return
        operation.tab_anchors = anchors
        operation.tabs = bool(anchors)
        self.canvas.show_tab_hint(
            "Tab placement: click the selected cut to add or remove tabs.\n"
            "Right-click in the drawing or press Esc to finish.")
        self._update_operation_list()
        self._refresh()

    def _operation_selected(self) -> None:
        selected = self._selected_operations()
        operation = selected[0] if len(selected) == 1 else None
        bulk = len(selected) > 1
        self._refreshing = True
        self.selected_cut_box.setEnabled(bool(selected))
        if operation and self.job.drawing:
            match = next(((index, item) for index, item in enumerate(self.job.drawing.geometry(), 1)
                          if item.id == operation.contour_id), None)
            if match:
                index, geometry = match
                source = "contour" if isinstance(geometry, Contour) else "path"
                self.cut_label.setText(f"{operation.label} · {geometry.layer} ({source} {index})")
            else:
                self.cut_label.setText(operation.label)
        elif bulk:
            self.cut_label.setText(f"{len(selected)} cuts selected")
        else:
            self.cut_label.setText("No cut selected")
        modes = {op.depth_mode for op in selected}
        mode = next(iter(modes)) if len(modes) == 1 else None
        mode_index = -1 if len(modes) > 1 else (None, "through", "depth").index(mode)
        self.depth_mode.setCurrentIndex(mode_index)
        depths = {op.depth for op in selected}
        depth = next(iter(depths)) if len(depths) == 1 else None
        self.cut_depth.setPlaceholderText("Mixed depths" if len(depths) > 1 else "mm below stock top")
        self.cut_depth.setText(number(depth) if depth else "")
        self._refresh_cut_tools(operation)
        profile = bool(operation and operation.kind == "profile")
        follow = bool(operation and operation.kind == "follow")
        self.direction.setCurrentIndex(1 if operation and operation.direction == "conventional" else 0)
        self.reverse_follow.setChecked(bool(follow and operation.reverse))
        self.cut_form.setRowVisible(self.reverse_follow, follow)
        self.cut_dogbones.setChecked(bool(operation and operation.dogbones))
        self.cut_tab_min.setValue((operation.tab_min if operation and operation.tab_min is not None
                                   else self.job.setup.tab_min))
        self.cut_tab_max.setValue((operation.tab_max if operation and operation.tab_max is not None
                                   else self.job.setup.tab_max))
        width = operation.tab_width if operation and operation.tab_width is not None else (
            self.job.setup.tab_width or self.job.setup.thickness)
        self.cut_tab_width.setText(number(width) if width is not None else "")
        rise = operation.tab_rise if operation and operation.tab_rise is not None else self.job.setup.tab_rise
        self.cut_tab_rise.setText(number(rise))
        self.dogbone_list.blockSignals(True)
        self.dogbone_list.clear()
        if operation and operation.dogbones:
            try:
                candidates = dogbone_centers(self.job, operation, include_suppressed=True)
                if not candidates:
                    item = QListWidgetItem("No sharp cutter-side corners found")
                    item.setFlags(Qt.ItemFlag.NoItemFlags)
                    self.dogbone_list.addItem(item)
                for index, (x, y) in enumerate(candidates):
                    item = QListWidgetItem(f"Corner {index + 1}: X {number(x)}, Y {number(y)}")
                    item.setData(Qt.ItemDataRole.UserRole, index)
                    item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                    item.setCheckState(Qt.CheckState.Unchecked if index in operation.suppressed_dogbones
                                       else Qt.CheckState.Checked)
                    self.dogbone_list.addItem(item)
            except CAMError:
                pass
        self.dogbone_list.blockSignals(False)
        self._set_cut_depth_enabled(mode == "depth")
        self.cut_form.setRowVisible(self.cut_tool, not bulk)
        self.cut_form.setRowVisible(self.remove_cut, not bulk)
        for field in (self.direction, self.cut_tab_controls, self.cut_dogbones, self.cut_tab_min,
                      self.cut_tab_max, self.cut_tab_width, self.cut_tab_rise, self.dogbone_list):
            self.cut_form.setRowVisible(field, profile or not selected)
        for widget in (self.tab_auto_button, self.tab_manual_button, self.tab_clear_button,
                       self.cut_dogbones, self.cut_tab_min, self.cut_tab_max,
                       self.cut_tab_width, self.cut_tab_rise):
            widget.setEnabled(profile)
        self.tab_clear_button.setEnabled(bool(operation and operation.tabs))
        self._refreshing = False
        self._refresh()

    def _auto_tabs(self) -> None:
        operation = self._current_operation()
        if operation is None:
            return
        try:
            anchors = auto_tab_anchors(self.job, operation)
        except CAMError as exc:
            self._show_tab_action_error(self.tab_auto_button, exc)
            return
        self.tab_auto_button.setToolTip("")
        operation.tabs = True
        operation.tab_anchors = anchors
        self._update_operation_list()
        self._operation_selected()

    def _clear_tabs(self) -> None:
        operation = self._current_operation()
        if operation is None:
            return
        operation.tabs = False
        operation.tab_anchors = ()
        self._update_operation_list()
        self._operation_selected()

    def _start_tab_placement(self) -> None:
        operation = self._current_operation()
        if operation is None:
            return
        original_anchors = operation.tab_anchors
        try:
            current = planned_path(self.job, operation, None)
            if operation.tabs and operation.tab_anchors is None:
                operation.tab_anchors = tab_anchors_from_positions(
                    self.job, operation, current.points, current.tabs)
                planned_path(self.job, operation, None)
            elif operation.tab_anchors is None:
                operation.tab_anchors = ()
        except CAMError as exc:
            operation.tab_anchors = original_anchors
            self._show_tab_action_error(self.tab_manual_button, exc)
            return
        self.tab_manual_button.setToolTip("")
        self._tab_placement_id = operation.contour_id
        self.canvas.on_right_click = self._stop_tab_placement
        self.canvas.setDragMode(QGraphicsView.DragMode.NoDrag)
        self.canvas.show_tab_hint(
            "Tab placement: click the selected cut to add or remove tabs.\n"
            "Right-click in the drawing or press Esc to finish.")
        self.exit_tab_placement_shortcut.setEnabled(True)
        self._apply_tab_placement_ui()

    def _stop_tab_placement(self) -> None:
        if self._tab_placement_id is None:
            return
        self._tab_placement_id = None
        self.canvas.on_right_click = None
        self.canvas.setDragMode(QGraphicsView.DragMode.RubberBandDrag)
        self.canvas.show_tab_hint(None)
        self.exit_tab_placement_shortcut.setEnabled(False)
        for widget in (self.contours, self.operations, self.tabs):
            widget.setEnabled(True)
        self.open_action.setEnabled(True)
        self._operation_selected()

    def _apply_tab_placement_ui(self) -> None:
        if self._tab_placement_id is None:
            return
        for widget in (self.contours, self.operations, self.tabs,
                       self.export_button, self.export_details_button):
            widget.setEnabled(False)
        self.open_action.setEnabled(False)
        self.export_action.setEnabled(False)

    def _show_tab_action_error(self, button: QPushButton, error: CAMError) -> None:
        message = str(error)
        button.setToolTip(message)
        QToolTip.showText(button.mapToGlobal(button.rect().bottomLeft()), message, button)
        self._set_message(message, error=True)

    def _edit_depth(self, *_args) -> None:
        if self._refreshing:
            return
        selected = self._selected_operations()
        if not selected:
            return
        typing = self.sender() is self.cut_depth
        if typing:
            depth = _float(self.cut_depth.text())
            for operation in selected:
                operation.depth = depth
        else:
            index = self.depth_mode.currentIndex()
            if index < 0:
                return
            for operation in selected:
                operation.depth_mode = (None, "through", "depth")[index]
        self._update_operation_list()
        if typing:
            self._refresh()  # Keep partially typed values in the depth field.
        else:
            self._operation_selected()

    def _edit_operation(self, *_args) -> None:
        if self._refreshing:
            return
        operation = self._current_operation()
        if operation is None:
            return
        if (operation.tabs and
                ((self.cut_tab_width.text().strip() and _float(self.cut_tab_width.text()) is None)
                 or _float(self.cut_tab_rise.text()) is None)):
            self._operation_selected()
            self._set_message("Enter a valid tab width and tab rise for this cut.", error=True)
            return
        old = replace(operation, suppressed_dogbones=set(operation.suppressed_dogbones))
        if self.cut_tool.currentData() is not None:
            operation.tool_id = self.cut_tool.currentData()
        if operation.kind == "follow":
            operation.reverse = self.reverse_follow.isChecked()
        elif operation.kind == "profile":
            operation.direction = "conventional" if self.direction.currentIndex() else "climb"
            operation.dogbones = self.cut_dogbones.isChecked()
            operation.tab_min = self.cut_tab_min.value()
            operation.tab_max = self.cut_tab_max.value()
            operation.tab_width = _float(self.cut_tab_width.text())
            operation.tab_rise = _float(self.cut_tab_rise.text())
            if operation.tabs and operation.tab_width is None:
                operation.tab_width = self.job.setup.tab_width or self.job.setup.thickness
        try:
            planned_path(self.job, operation, None)
        except CAMError as exc:
            operation.__dict__.update(old.__dict__)
            self._operation_selected()
            self._set_message(str(exc), error=True)
            return
        self._update_operation_list()
        self._operation_selected()

    def _set_cut_depth_enabled(self, enabled: bool) -> None:
        self.cut_depth.setEnabled(enabled)
        self.cut_depth_label.setEnabled(enabled)

    def _toggle_dogbone_candidate(self, item: QListWidgetItem) -> None:
        if self._refreshing:
            return
        operation = self._current_operation()
        if operation is None:
            return
        index = item.data(Qt.ItemDataRole.UserRole)
        old = set(operation.suppressed_dogbones)
        if item.checkState() == Qt.CheckState.Checked:
            operation.suppressed_dogbones.discard(index)
        else:
            operation.suppressed_dogbones.add(index)
        try:
            planned_path(self.job, operation, None)
        except CAMError as exc:
            operation.suppressed_dogbones = old
            self._operation_selected()
            self._set_message(str(exc), error=True)
            return
        self._refresh()

    def _remove_operation(self) -> None:
        operation = self._current_operation()
        if operation:
            self.job.operations.remove(operation)
            self._update_operation_list()
            self._operation_selected()

    def _scene_selected(self) -> None:
        if self._refreshing:
            return
        selected_ids = {item.data(0) for item in self.scene.selectedItems() if item.data(0)}
        self.contours.blockSignals(True)
        self.contours.clearSelection()
        for i in range(self.contours.count()):
            item = self.contours.item(i)
            item.setSelected(item.data(Qt.ItemDataRole.UserRole) in selected_ids)
        self.contours.blockSignals(False)
        self._highlight_contours(selected_ids)
        QTimer.singleShot(0, self._deselect_cut)

    def _contour_selected(self) -> None:
        selected_ids = {item.data(Qt.ItemDataRole.UserRole) for item in self.contours.selectedItems()}
        self._refreshing = True
        for item in self.scene.items():
            if item.data(0):
                item.setSelected(item.data(0) in selected_ids)
        self._refreshing = False
        self._highlight_contours(selected_ids)
        self._deselect_cut()

    def _deselect_cut(self) -> None:
        if self.operations.currentItem() is not None:
            self.operations.setCurrentRow(-1)
        self.operations.clearSelection()

    def _highlight_contours(self, selected_ids: set[str]) -> None:
        for item in self.scene.items():
            identifier = item.data(0)
            if not identifier:
                continue
            selected = identifier in selected_ids
            color = "#ffe27a" if selected else "#e79081" if item.data(1) else "#d3d8de"
            pen = QPen(QColor(color), 3.5 if selected else 1.5)
            pen.setCosmetic(True)
            item.setPen(pen)
            item.setZValue(5 if selected else 2)

    def _refresh(self, fit: bool = False) -> None:
        if self._refreshing:
            return
        self._update_field_highlights()
        self._refreshing = True
        selected_ids = {item.data(Qt.ItemDataRole.UserRole) for item in self.contours.selectedItems()}
        self.scene.clear()
        drawing = self.job.drawing
        if drawing:
            min_x, min_y, _, _ = drawing.bounds
            shift_x = self.job.setup.offset_x - min_x
            shift_y = self.job.setup.offset_y - min_y
            def placed(points):
                return [(x + shift_x, y + shift_y) for x, y in points]

            origin = QPainterPath()
            origin.moveTo(-6, 0); origin.lineTo(6, 0)
            origin.moveTo(0, -6); origin.lineTo(0, 6)
            origin_pen = QPen(QColor("#e6ba64"), 1)
            origin_pen.setCosmetic(True)
            origin_item = self.scene.addPath(origin, origin_pen)
            origin_item.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations)
            origin_item.setData(2, "origin")
            for geometry in drawing.geometry():
                is_selected = geometry.id in selected_ids
                pen = QPen(QColor("#ffe27a" if is_selected else
                                  "#e79081" if geometry.error else "#d3d8de"),
                           3.5 if is_selected else 1.5)
                pen.setCosmetic(True)
                item = ContourItem(_path(placed(geometry.points)))
                item.setPen(pen)
                self.scene.addItem(item)
                item.setData(0, geometry.id)
                item.setData(1, bool(geometry.error))
                item.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable)
                item.setZValue(5 if is_selected else 2)
                item.setSelected(is_selected)
            paths, errors = preview_paths(self.job)
            selected_cuts = self._selected_operation_ids()
            for planned in paths:
                operation = planned.operation
                selected = operation.contour_id in selected_cuts
                color = _cut_preview_color(operation)
                diameter = self.job.tool_for(operation).diameter
                x, y = planned.points[0]
                radius = diameter / 2
                drill = operation.kind == "drill"
                graphic = _path(planned.points)
                if drill:
                    graphic.addEllipse(QRectF(x - radius, y - radius, diameter, diameter))
                    graphic.moveTo(x - radius, y)
                    graphic.lineTo(x + radius, y)
                    graphic.moveTo(x, y - radius)
                    graphic.lineTo(x, y + radius)
                    disk = QColor(color)
                    disk.setAlpha(115 if selected else 75)
                    sweep = self.scene.addEllipse(x - radius, y - radius, diameter, diameter,
                                                  QPen(Qt.PenStyle.NoPen), disk)
                else:
                    sweep_color = QColor(color)
                    sweep_color.setAlpha(90 if selected else 55)
                    sweep_pen = QPen(sweep_color, diameter)
                    sweep_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                    sweep_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
                    sweep = self.scene.addPath(graphic, sweep_pen)
                sweep.setData(2, "cutter-sweep")
                sweep.setZValue(3)
                pen = QPen(QColor(color), 2.5 if selected else 1.5)
                pen.setCosmetic(True)
                self.scene.addPath(graphic, pen).setZValue(4)
                identifier = operation.contour_id
                hit = CutHitItem(
                    graphic, lambda point, identifier=identifier: self._cut_clicked(identifier, point))
                hit.setData(2, "cut-hit")
                hit.setData(3, identifier)
                hit.setZValue(9)
                self.scene.addItem(hit)
                if not drill:
                    marker = self.scene.addEllipse(x - radius, y - radius, diameter, diameter,
                                                   QPen(Qt.PenStyle.NoPen), QColor(color))
                    marker.setData(2, "start-marker")
                    marker.setZValue(5)
                if operation.kind == "follow":
                    self._draw_follow_direction(planned.points, color)
                if planned.tabs:
                    segments = split_for_tabs(planned.points, planned.tabs, planned.tab_width)
                    tab_pen = QPen(QColor("#c48cff"), 4)
                    tab_pen.setCosmetic(True)
                    for (a, is_tab), (b, _) in zip(segments, segments[1:]):
                        if is_tab:
                            self.scene.addLine(a[0], a[1], b[0], b[1], tab_pen).setZValue(6)
                    crossbar_pen = QPen(tab_pen)
                    crossbar_pen.setCapStyle(Qt.PenCapStyle.FlatCap)
                    for position in planned.tabs:
                        crossbar = _tab_crossbar(planned.points, position, diameter)
                        if crossbar:
                            a, b = crossbar
                            marker = self.scene.addLine(a[0], a[1], b[0], b[1], crossbar_pen)
                            marker.setData(2, "tab-crossbar")
                            marker.setZValue(7)
                relief_pen = QPen(QColor("#f6a552"), 2.5)
                relief_pen.setCosmetic(True)
                for i, (bx, by) in enumerate(planned.points):
                    if (bx, by) not in planned.dogbones:
                        continue
                    foot = planned.points[i - 1]
                    self.scene.addLine(foot[0], foot[1], bx, by, relief_pen).setZValue(7)
                    cutter_radius = radius
                    sweep = self.scene.addEllipse(
                        bx - cutter_radius, by - cutter_radius, 2 * cutter_radius, 2 * cutter_radius,
                        QPen(QColor("#f6a552")), QColor(246, 165, 82, 35))
                    sweep.setZValue(7)
                    relief = self.scene.addEllipse(-3, -3, 6, 6, relief_pen, QColor(246, 165, 82, 180))
                    relief.setPos(bx, by)
                    relief.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations)
                    relief.setData(2, "dogbone")
                    relief.setZValue(8)
            if fit:
                self.canvas.fit_drawing()
            else:
                self.canvas.update_hit_widths()
        else:
            errors = []
        try:
            if self._input_error:
                raise CAMError(self._input_error)
            programs = plan_programs(self.job)
            travel = QPainterPath()
            for program in programs:
                current_x: float | None = None
                current_y: float | None = None
                for move in program.moves:
                    new_x = move.x if move.x is not None else current_x
                    new_y = move.y if move.y is not None else current_y
                    if (move.kind == "G0" and (move.x is not None or move.y is not None)
                            and current_x is not None and current_y is not None
                            and new_x is not None and new_y is not None):
                        travel.moveTo(current_x, current_y)
                        travel.lineTo(new_x, new_y)
                    current_x, current_y = new_x, new_y
            travel_pen = QPen(QColor("#8190a3"), 1, Qt.PenStyle.DashLine)
            travel_pen.setCosmetic(True)
            self.scene.addPath(travel, travel_pen).setZValue(3)
            warnings = list(drawing.warnings) if drawing else []
            warnings.extend(dict.fromkeys(warning for program in programs for warning in program.warnings))
            self._set_export_state("warnings" if warnings else "ready", warnings=warnings)
        except CAMError as exc:
            issue = errors[0] if errors else str(exc)
            if self.job.operations:
                self._set_export_state("blocked", issue=issue)
            else:
                self._set_export_state("idle")
        self.export_action.setEnabled(bool(self.job.operations))
        self._refreshing = False
        self._apply_tab_placement_ui()

    def _draw_follow_direction(self, points: tuple[Point, ...], color: str) -> None:
        distances = lengths(points)
        position = distances[-1] / 3
        x, y = point_at(points, distances, position)
        ahead_x, ahead_y = point_at(points, distances, position + distances[-1] / 100)
        angle = math.atan2(y - ahead_y, ahead_x - x)
        arrow = QPainterPath()
        arrow.moveTo(-7, -4)
        arrow.lineTo(0, 0)
        arrow.lineTo(-7, 4)
        marker = self.scene.addPath(arrow, QPen(QColor(color), 2))
        marker.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIgnoresTransformations)
        marker.setPos(x, y)
        marker.setRotation(math.degrees(angle))
        marker.setData(2, "follow-direction")
        marker.setZValue(6)

    def _export(self) -> None:
        if self._tab_placement_id is not None:
            return
        try:
            if self._input_error:
                raise CAMError(self._input_error)
            programs = plan_programs(self.job)
        except CAMError as exc:
            QMessageBox.warning(self, "Cannot export", str(exc))
            return
        source = self.job.drawing.path
        if len(programs) == 1:
            filename, _ = QFileDialog.getSaveFileName(
                self, "Export GRBL G-code", str(source.with_suffix(".nc")), "G-code (*.nc)")
            if not filename:
                return
            destinations = [Path(filename)]
        else:
            directory = QFileDialog.getExistingDirectory(
                self, "Export all tool programs", str(source.parent))
            if not directory:
                return
            destinations = []
            for program in programs:
                tool = program.tool
                name = re.sub(r"[^A-Za-z0-9_-]+", "-", tool.name).strip("-_")[:48]
                suffix = f"-{name}" if name else ""
                destinations.append(Path(directory) / f"{source.stem[:128]}-T{tool.number}{suffix}.nc")
            existing = [path.name for path in destinations if path.exists() or path.is_symlink()]
            if existing and QMessageBox.question(
                    self, "Replace G-code files?",
                    "Replace the following files?\n\n" + "\n".join(existing),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
                return
        written: list[Path] = []
        try:
            for destination in destinations:
                if destination.is_dir():
                    raise IsADirectoryError(f"Cannot replace the directory {destination}.")
            with tempfile.TemporaryDirectory(dir=destinations[0].parent) as directory:
                staged = []
                for destination, program in zip(destinations, programs):
                    path = Path(directory) / destination.name
                    path.write_text(grbl_gcode(self.job, program), encoding="utf-8")
                    staged.append(path)
                for path, destination in zip(staged, destinations):
                    path.replace(destination)
                    written.append(destination)
        except OSError as exc:
            saved = "\n\nAlready exported:\n" + "\n".join(map(str, written)) if written else ""
            QMessageBox.warning(self, "Could not export", str(exc) + saved)
            return
        if len(written) == 1:
            self._set_message(f"Exported {written[0]}")
        else:
            self._set_message("Exported tool programs\n" + "\n".join(map(str, written)))


def main() -> int:
    if (sys.platform.startswith("linux")
            and (os.environ.get("QT_QPA_PLATFORM") == "xcb"
                 or (not os.environ.get("QT_QPA_PLATFORM")
                     and os.environ.get("XDG_SESSION_TYPE") != "wayland"))
            and os.environ.get("DISPLAY")):
        try:
            CDLL("libxcb-cursor.so.0")
        except OSError:
            print("BabyCAM needs libxcb-cursor.so.0 to use Qt's X11 backend. "
                  "On Ubuntu, install it with: sudo apt install libxcb-cursor0",
                  file=sys.stderr)
            return 1
    application = QApplication(sys.argv)
    window = MainWindow()
    window.show()
    result = application.exec()
    window.deleteLater()
    application.processEvents()
    return result


if __name__ == "__main__":
    raise SystemExit(main())
