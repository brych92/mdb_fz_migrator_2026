# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import sqlite3
from html import escape
from datetime import datetime
from pathlib import Path

from qgis.PyQt.QtCore import Qt, QUrl, QObject, QRect, QTimer, QEvent, QItemSelectionModel, pyqtSignal, pyqtSlot
from qgis.PyQt import sip
from qgis.PyQt.QtGui import QColor, QDesktopServices, QIcon, QPalette
from qgis.PyQt.QtWidgets import (QAction, QActionGroup, QComboBox, QDialog, QDialogButtonBox, QFrame, QHeaderView, QHBoxLayout,
                                QInputDialog, QLabel, QListWidget, QListWidgetItem, QMenu, QMessageBox,
                                QListView, QProgressBar, QPushButton, QStyle, QStyledItemDelegate, QStyleOptionViewItem, QTabWidget, QTableWidget,
                                QTableWidgetItem, QVBoxLayout, QToolButton, QToolTip, QAbstractItemView, QWidget)
from qgis.core import (QgsFeatureRequest, QgsGeometry, QgsProject, QgsVectorLayer,
                       QgsAttributeTableConfig, QgsApplication, QgsMapLayer, Qgis,
                       QgsMapLayerStyle, QgsReadWriteContext, QgsRectangle, QgsTask,
                       QgsUnitTypes, QgsVectorLayerFeatureSource, QgsWkbTypes)
from qgis.gui import (QgsDualView, QgsAttributeEditorContext, QgsAttributeForm, QgsAttributeTableFilterModel, QgsFeatureListView,
                      QgsEditorWidgetWrapper, QgsRubberBand)
from .OSPT_integration import uaSPT
from .rules import (CLASS_MAPPING, LEGACY_TYPE_PROMPT, ROOT, SCHEMA, choices, class_expression,
                    clear_resolved_value_errors, convert, mappings)
from .engine import (NAMES, Session, SourceChangedError, source, fresh, fingerprint, migrate, zones,
                     backup_file, write_layer, import_gpkg, replace_json, value)
from .engine import has_new_structure
from .engine import configure_metric_fields, synchronize_classes, reshape_zones, zone_merge_neighbors, zone_merge_key
from .backups import (BACKUP_ROOT, BACKUP_STAMP, README, ZONES, MigrationBackup,
                      restoration_points, restore_names, zone_source)
from .preparation import (DUPLICATE_VERTEX, GRID_SIZE, OVERLAP, SPIKE, TOPOLOGY_REPAIRS,
                          apply_grid, check_projected, delete_defect_vertices, edit_geometries,
                          grid_size_mm, plan_automatic_repairs, repair_topology, surface_area)


STRUCTURE_ORDER = 'https://zakon.rada.gov.ua/laws/show/z1405-26#Text'


def form_fields(layer):
    if hasattr(Qgis, 'AttributeEditorType'):
        field_type = Qgis.AttributeEditorType.Field
    else:
        from qgis.core import QgsAttributeEditorElement

        field_type = QgsAttributeEditorElement.AeTypeField
    root = layer.editFormConfig().invisibleRootContainer()
    return {element.name() for element in root.findElements(field_type)}


def form_needs_update(layer, name):
    expected = {key for key, spec in SCHEMA['classes'][name]['fields'].items() if spec['data_type'] != 'Geometry'}
    if form_fields(layer) != expected:
        return True
    for key, spec in SCHEMA['classes'][name]['fields'].items():
        if key == 'class':
            wanted = {row['class']: row['class'] + ' – ' + row['label'] for row in CLASS_MAPPING.values()}
        elif spec.get('domain'):
            wanted = {str(row['code']): str(row['code']) + ' – ' + row['label'] for row in SCHEMA['domains'][spec['domain']]['values']}
        else:
            continue
        setup = layer.editorWidgetSetup(layer.fields().indexFromName(key))
        if setup.type() != 'ValueMap':
            return True
        mapping = setup.config().get('map', [])
        entries = [mapping] if isinstance(mapping, dict) else mapping
        actual = {str(value): label for entry in entries for label, value in entry.items()}
        if actual != wanted:
            return True
    guid_idx = layer.fields().indexFromName('guid')
    class_idx = layer.fields().indexFromName('class')
    return (layer.editorWidgetSetup(guid_idx).type() != 'UuidGenerator'
            or not layer.editFormConfig().readOnly(guid_idx)
            or not layer.editFormConfig().readOnly(class_idx)
            or layer.defaultValueDefinition(class_idx).expression() != class_expression())


def apply_layer_style(layer, name):
    message, ok = layer.loadNamedStyle(str(ROOT / 'styles' / (name + '.qml')), True, QgsMapLayer.AllStyleCategories)
    if not ok:
        raise ValueError('Не вдалося застосувати QML ' + name + ': ' + message)
    expected = {key for key, spec in SCHEMA['classes'][name]['fields'].items() if spec['data_type'] != 'Geometry'}
    if form_fields(layer) != expected:
        raise ValueError('Форма шару ' + name + ' не відповідає новій структурі')
    if form_needs_update(layer, name):
        raise ValueError('Довідники форми ' + name + ' не відповідають новій структурі')
    configure_metric_fields(layer)


QtMessageBox = QMessageBox


class QMessageBox(QtMessageBox):
    """Стандартні повідомлення Qt зі значком плагіну у заголовку."""
    @staticmethod
    def _show(parent, title, text, kind, buttons=QtMessageBox.Ok, default=QtMessageBox.Ok):
        box = QtMessageBox(parent)
        box.setWindowTitle(title)
        box.setWindowIcon(QIcon(str(ROOT / 'icon.svg')))
        box.setText(text)
        box.setTextInteractionFlags(Qt.TextBrowserInteraction)
        box.setIcon(kind)
        box.setStandardButtons(buttons)
        box.setDefaultButton(default)
        return box.exec_()

    @staticmethod
    def warning(parent, title, text, buttons=QtMessageBox.Ok, default=QtMessageBox.Ok):
        return QMessageBox._show(parent, title, text, QtMessageBox.Warning, buttons, default)

    @staticmethod
    def critical(parent, title, text):
        return QMessageBox._show(parent, title, text, QtMessageBox.Critical)

    @staticmethod
    def information(parent, title, text):
        return QMessageBox._show(parent, title, text, QtMessageBox.Information)

    @staticmethod
    def question(parent, title, text, buttons=QtMessageBox.Yes | QtMessageBox.No, default=QtMessageBox.No):
        return QMessageBox._show(parent, title, text, QtMessageBox.Question, buttons, default)

    @staticmethod
    def choose(parent, title, text, options, *, cancel_label='Закрити'):
        box = QtMessageBox(QtMessageBox.Question, title, text, parent=parent)
        box.setWindowIcon(QIcon(str(ROOT / 'icon.svg')))
        box.setTextFormat(Qt.PlainText)
        buttons = {box.addButton(label, QtMessageBox.ActionRole): key for key, label in options}
        close = box.addButton(cancel_label, QtMessageBox.RejectRole)
        box.setDefaultButton(close)
        box.setEscapeButton(close)
        box.exec_()
        return buttons.get(box.clickedButton())


class GeometryCheckProgress(QObject):
    changed = pyqtSignal(str, object)


class ZoneListDelegate(QStyledItemDelegate):
    BADGES_WIDTH = 40

    def __init__(self, view, layer, pending, origins):
        super().__init__(view)
        self.view = view
        self.original = view.itemDelegate()
        self.layer = layer
        self.pending = pending
        self.origins = origins
        self.merge_icon = QIcon(str(ROOT / 'merge.svg'))
        self.merged_icon = QIcon(str(ROOT / 'merged.svg'))
        self.update_candidates()

    def install(self):
        current = self.view.itemDelegate()
        if sip.unwrapinstance(current) != sip.unwrapinstance(self):
            self.original = current
            self.view.setResizeMode(QListView.Adjust)
            self.view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            self.view.setItemDelegate(self)

    def update_candidates(self):
        if sip.isdeleted(self.layer):
            return
        self.neighbors = zone_merge_neighbors(self.layer, {int(fid) for fid in self.pending})
        self.view.viewport().update()

    def merge_group(self, fid):
        if fid not in self.neighbors:
            return []
        group = {fid: self.layer.getFeature(fid).geometry()}
        remaining = [fid]
        while remaining:
            current = remaining.pop()
            for other in sorted(self.neighbors[current] - group.keys()):
                geometry = self.layer.getFeature(other).geometry()
                if any(geometry.boundingBox().intersects(selected.boundingBox())
                       and geometry.intersection(selected).area() > 0 for selected in group.values()):
                    continue
                group[other] = geometry
                remaining.append(other)
        return list(group)

    def badge_rect(self, row, slot):
        right = min(row.right(), self.view.viewport().rect().right())
        return QRect(right - self.BADGES_WIDTH + 1 + slot * 18, row.center().y() - 8, 16, 16)

    def sizeHint(self, option, index):
        size = self.original.sizeHint(option, index)
        size.setWidth(self.view.viewport().width())
        return size

    def helpEvent(self, event, view, option, index):
        badge = self.badge_rect(option.rect, 0)
        if badge.contains(event.pos()) and self.view.featureListModel().idxToFid(index) in self.neighbors:
            QToolTip.showText(event.globalPos(), 'Можливо об’єднати. Натисніть, щоб виділити групу зон.',
                              view.viewport(), badge)
            return True
        return self.original.helpEvent(event, view, option, index)

    def paint(self, painter, option, index):
        fid = self.view.featureListModel().idxToFid(index)
        icons = ((self.merge_icon, fid in self.neighbors),
                 (self.merged_icon, len(self.origins.get(str(fid), {}).get('parts', [])) > 1))
        if not any(visible for _, visible in icons):
            self.original.paint(painter, option, index)
            return
        text = QStyleOptionViewItem(option)
        text.rect.setRight(self.badge_rect(option.rect, 0).left() - 1)
        text.textElideMode = Qt.ElideRight
        background = QStyleOptionViewItem(option)
        background.rect = QRect(text.rect.right() + 1, option.rect.top(), self.BADGES_WIDTH, option.rect.height())
        self.view.style().drawPrimitive(QStyle.PE_PanelItemViewItem, background, painter, self.view)
        painter.save()
        painter.setClipRect(text.rect, Qt.IntersectClip)
        self.original.paint(painter, text, index)
        painter.restore()
        for i, (icon, visible) in enumerate(icons):
            if visible:
                icon.paint(painter, self.badge_rect(option.rect, i))


class ReviewDialog(QDialog):
    def __init__(self, plugin):
        super().__init__(plugin.iface.mainWindow())
        self.plugin = plugin
        self.session = plugin.session
        self._projected_save_layer = None
        self._visible_review_layer = None
        self._review_layer = None
        self._review_filters = {}
        self._updating_selection = False
        self._selection_from_map = False
        self._selection_timer = QTimer(self, singleShot=True)
        self._selection_timer.timeout.connect(self.apply_pending_selection)
        self._candidate_timer = QTimer(self, singleShot=True)
        self._candidate_timer.timeout.connect(self.update_merge_candidates)
        self.geometry_task = None
        self.session.prune_optional_empty_notes()
        self.setWindowTitle('Узгодження функціонального зонування')
        self.setWindowIcon(QIcon(str(ROOT / 'icon.svg')))
        self.resize(1100, 720)
        self.setModal(False)
        layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)
        self.geometry_pages = {}
        topology_tabs = ((NAMES[0], 'Топологія функціонального використання'),
                         (NAMES[1], 'Топологія функціонального призначення'))
        for name, label in topology_tabs:
            if name == NAMES[1] or self.session.check_land_use:
                page = QWidget()
                self.geometry_pages[name] = QVBoxLayout(page)
                self.tabs.addTab(page, label)
        self.geometry_panel = QWidget()
        geometry_layout = QVBoxLayout(self.geometry_panel)
        geometry_layout.setContentsMargins(0, 0, 0, 0)
        geometry_header = QHBoxLayout()
        self.defect_filter = QComboBox()
        self.defect_filter.setAccessibleName('Тип помилки')
        self.defect_filter.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        geometry_header.addWidget(self.defect_filter)
        self.grid_notice = QLabel()
        geometry_header.addWidget(self.grid_notice)
        geometry_header.addStretch()
        self.try_grid = QPushButton('Привести до сітки')
        self.try_grid.setToolTip('Повторити перевірку з пробним округленням поточного шару')
        self.try_grid.clicked.connect(self.try_rounding)
        self.try_grid.hide()
        geometry_header.addWidget(self.try_grid)
        self.auto_repair_button = QPushButton('Автовиправлення')
        self.auto_repair_button.clicked.connect(self.auto_repair_geometry)
        geometry_header.addWidget(self.auto_repair_button)
        geometry_layout.addLayout(geometry_header)
        self.defect_table = QTableWidget(0, 3)
        self.defect_table.setObjectName('fzDefectTable')
        self.defect_table.setHorizontalHeaderLabels(['Помилка', 'ID об’єктів', 'Деталі'])
        self.defect_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.defect_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.defect_table.verticalHeader().hide()
        self.defect_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.defect_table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.defect_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.defect_table.currentCellChanged.connect(self.focus_defect)
        self.defect_table.cellClicked.connect(self.focus_defect)
        self.defect_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.defect_table.customContextMenuRequested.connect(self.defect_menu)
        geometry_layout.addWidget(self.defect_table, 1)
        geometry_layout.addStretch()
        self.geometry_progress = QProgressBar()
        self.geometry_progress.setTextVisible(False)
        self.geometry_progress.setMinimumHeight(self.fontMetrics().height() + 8)
        progress_layout = QVBoxLayout(self.geometry_progress)
        progress_layout.setContentsMargins(6, 0, 6, 0)
        # Native progress bars may hide their text while the range is indeterminate.
        self.geometry_progress_text = QLabel(alignment=Qt.AlignCenter)
        progress_layout.addWidget(self.geometry_progress_text)
        self.geometry_progress.hide()
        geometry_layout.addWidget(self.geometry_progress)
        self.geometry_status = QLabel('Натисніть «Перевірити», щоб перевірити поточний шар.')
        self.geometry_status.setWordWrap(True)
        geometry_layout.addWidget(self.geometry_status)
        self.defects = []
        self.repaired_defects = set()
        self.marker = None
        self.overlap_marker = None
        self.defect_filter.currentIndexChanged.connect(self.filter_defects)
        self.review_pages = {}
        for phase, label in ((1, 'Атрибутив Використання та призначення'),
                             (2, "Атрибутив та об'єднення Функціональних зон")):
            page = QWidget()
            self.review_pages[phase] = QVBoxLayout(page)
            self.tabs.addTab(page, label)
        self.review_panel = QWidget()
        review_layout = QVBoxLayout(self.review_panel)
        review_layout.setContentsMargins(0, 0, 0, 0)
        self.selector = QComboBox()
        review_layout.addWidget(self.selector)
        self.layer_label = QLabel()
        self.layer_label.setFrameShape(QFrame.StyledPanel)
        self.layer_label.setBackgroundRole(QPalette.AlternateBase)
        self.layer_label.setAutoFillBackground(True)
        self.layer_label.setMargin(6)
        self.layer_label.setWordWrap(True)
        review_layout.addWidget(self.layer_label)
        self.dual = None
        self._form = None
        self._zone_delegate = None
        self.host = QVBoxLayout()
        review_layout.addLayout(self.host, 1)
        bottom = QHBoxLayout()
        self.cancel_button = QPushButton('Скасувати міграцію')
        self.cancel_button.setObjectName('fzCancelMigration')
        self.cancel_button.setIcon(QgsApplication.getThemeIcon('/mActionUndo.svg'))
        self.cancel_button.clicked.connect(self.cancel_migration)
        help_button = QPushButton('Довідка')
        help_button.setIcon(QgsApplication.getThemeIcon('/mActionHelpContents.svg'))
        help_button.clicked.connect(plugin.help)
        bottom.addWidget(help_button)
        bottom.addWidget(self.cancel_button)
        self.save_session_button = QPushButton('Зберегти сесію')
        self.save_session_button.setObjectName('fzSaveSession')
        self.save_session_button.setIcon(QgsApplication.getThemeIcon('/mActionFileSave.svg'))
        self.save_session_button.setToolTip('Зберегти поточний стан для продовження після закриття QGIS. Автозбереження вимкнене.')
        self.save_session_button.clicked.connect(self.save_session)
        bottom.addWidget(self.save_session_button)
        self.save_session_status = QLabel('Стан сесії збережено...')
        self.save_session_status.hide()
        bottom.addWidget(self.save_session_status)
        self.save_session_status_timer = QTimer(self)
        self.save_session_status_timer.setSingleShot(True)
        self.save_session_status_timer.timeout.connect(self.save_session_status.hide)
        self.back = QPushButton('До попереднього етапу')
        self.back.setObjectName('fzPreviousStage')
        self.back.clicked.connect(self.previous_stage)
        bottom.addWidget(self.back)
        bottom.addStretch()
        self.ready = QPushButton('Підтвердити об’єкт')
        self.ready.setObjectName('fzConfirmFeatureButton')
        self.ready.setAccessibleName('Підтвердити об’єкт')
        self.ready.setIcon(QIcon(str(ROOT / 'confirm.svg')))
        self.ready.setToolTip('Підтвердити та прибрати вибрані об’єкти зі списку узгодження')
        self.ready.clicked.connect(self.advance)
        bottom.addWidget(self.ready)
        layout.addLayout(bottom)
        self.selector.currentIndexChanged.connect(self.show_layer)
        self.refresh()

    def refresh(self, *, layer_name=None):
        phase = self.session.phase
        if phase == 0:
            panel = self.geometry_panel
            page = self.geometry_pages[self.session.topology_layer]
        else:
            panel = self.review_panel
            page = self.review_pages[phase]
        entered_page = self.tabs.currentWidget() != page.parentWidget() or panel.parentWidget() != page.parentWidget()
        if panel.parentWidget() != page.parentWidget():
            page.addWidget(panel)
        panel.show()
        tab = self.tabs.indexOf(page.parentWidget())
        self.tabs.setTabEnabled(tab, True)
        self.tabs.setCurrentIndex(tab)
        for index in range(self.tabs.count()):
            self.tabs.setTabEnabled(index, index == tab)
        for button in (self.back, self.cancel_button, self.save_session_button):
            button.setVisible(phase > 0)
        if phase == 0:
            self._visible_review_layer = None
            self.save_session_status.hide()
            if entered_page:
                self.show_defects([], 'Натисніть «Перевірити», щоб перевірити поточний шар.')
                project = QgsProject.instance()
                layer = project.mapLayer(self.session.infos[self.session.topology_layer]['id'])
                if layer is not None:
                    self.plugin.focus_functional_layer(layer)
            self.update_grid_notice()
            self.ready.setText('Перевірити')
            self.ready.setAccessibleName('Перевірити')
            self.ready.setToolTip('Перевірити геометрію й топологію всього поточного шару')
            waiting = not self.geometry_progress.isHidden()
            self.ready.setEnabled(not waiting)
            self.auto_repair_button.setEnabled(not waiting)
            return
        self.clear_marker()
        self.ready.setToolTip('Підтвердити та прибрати вибрані об’єкти зі списку узгодження')
        current = layer_name if layer_name is not None else self.selector.currentData()
        self.selector.blockSignals(True)
        self.selector.clear()
        layers = self.active_names()
        display_layers = [name for name in layers if self.session.review_ids(name)]
        if phase == 1 and display_layers:
            if current not in layers:
                current = NAMES[1] if self.session.review_previous and NAMES[1] in display_layers else display_layers[0]
            display_layers = [name for name in layers if name in self.session.layers]
        if not display_layers and phase == 2:
            display_layers = layers
        for name in display_layers:
            self.selector.addItem(f"{SCHEMA['classes'][name]['alias']} ({name})", name)
        idx = self.selector.findData(current)
        if idx < 0 and self.session.review_previous:
            idx = self.selector.findData(NAMES[1])
        self.selector.setCurrentIndex(max(idx, 0))
        self.selector.blockSignals(False)
        can_switch_layers = self.selector.count() > 1
        self.selector.setVisible(can_switch_layers)
        self.layer_label.setVisible(not can_switch_layers)
        if not can_switch_layers:
            self.layer_label.setText(self.selector.currentText() or 'На цьому етапі немає об’єктів для узгодження.')
        self.show_layer()

    def advance(self):
        if self.session.phase == 0:
            self.plugin.check_geometry()
        elif self.session.phase == 1 and self.name is None:
            self.finish()
        else:
            self.accept_feature()

    def set_geometry_busy(self, message=None, *, hide_defects=False):
        busy = message is not None
        self.geometry_progress.setVisible(busy)
        if busy:
            self.update_geometry_progress(message, None)
        self.defect_table.setVisible(not hide_defects)
        self.defect_filter.setVisible(not hide_defects)
        self.geometry_status.setVisible(not busy)
        for widget in (self.ready, self.auto_repair_button, self.cancel_button, self.save_session_button,
                       self.try_grid, self.defect_table, self.defect_filter):
            widget.setEnabled(not busy)

    @pyqtSlot(str, object)
    def update_geometry_progress(self, stage, percent):
        if self.geometry_progress.isHidden():
            return
        self.geometry_progress_text.setText(stage)
        self.geometry_progress.setAccessibleName(stage)
        self.geometry_progress.setRange(0, 0 if percent is None else 100)
        if percent is not None:
            self.geometry_progress.setValue(percent)

    def cancel_geometry_task(self):
        if self.geometry_task is not None:
            self.geometry_task.cancel()
            self.geometry_task = None

    def auto_repair_geometry(self):
        if self.session.phase != 0 or not self.auto_repair_button.isEnabled():
            return
        choice = QMessageBox.warning(
            self, 'Автовиправлення',
            'Автовиправлення автоматично змінить геометрію об’єктів поточного шару там, де це можливо '
            'для усунення топологічних та геометричних помилок. Повністю перекриті вироджені полігони '
            'з однаковими атрибутами можуть бути видалені. Деталі наведено в довідці мігратора.',
            QMessageBox.Ok | QMessageBox.Cancel, QMessageBox.Cancel)
        if (choice != QMessageBox.Ok or self.geometry_task is not None or self.plugin.dialog is not self
                or self.plugin.session is not self.session or self.session.phase != 0):
            return
        defects = {index: defect for index, defect in enumerate(self.defects) if index not in self.repaired_defects}
        self.plugin.auto_repair(defects)

    def wait_for_projected_save(self, layer):
        self._projected_save_layer = layer
        layer.afterCommitChanges.connect(self.recheck_after_projected_save, Qt.QueuedConnection)

    def stop_waiting_for_projected_save(self):
        layer = self._projected_save_layer
        self._projected_save_layer = None
        if layer is not None and not sip.isdeleted(layer):
            layer.afterCommitChanges.disconnect(self.recheck_after_projected_save)

    @pyqtSlot()
    def recheck_after_projected_save(self):
        layer = self._projected_save_layer
        if (layer is not None and not sip.isdeleted(layer) and not layer.isModified()
                and self.plugin.session is self.session and self.plugin.dialog is self and self.session.phase == 0):
            self.plugin.check_geometry()

    def update_grid_notice(self):
        grid = self.session.topology_grids[self.session.topology_layer]
        if grid.applied:
            self.grid_notice.setText(f'Геометрію округлено до точності {grid_size_mm(grid.size)}')
        self.grid_notice.setVisible(grid.applied)

    def try_rounding(self):
        try:
            name = self.session.topology_layer
            layer = self.plugin.session_inputs()[name]
            if layer.crs().mapUnits() != QgsUnitTypes.DistanceMeters:
                raise ValueError('Для округлення потрібна система координат у метрах.')
            self.session.topology_grids[name].size = GRID_SIZE
            self.try_grid.hide()
            self.plugin.check_geometry()
        except Exception as error:
            self.geometry_status.setText(str(error))

    def show_defects(self, defects, message):
        self.clear_marker()
        current = self.defect_filter.currentText()
        self.defects = defects
        self.repaired_defects.clear()
        self.defect_filter.blockSignals(True)
        self.defect_filter.clear()
        self.defect_filter.addItem('Усі помилки')
        self.defect_filter.addItems(sorted({defect.kind for defect in defects}))
        self.defect_filter.setCurrentIndex(max(0, self.defect_filter.findText(current)))
        self.defect_filter.blockSignals(False)
        self.filter_defects()
        name = self.session.topology_layer
        layer = QgsProject.instance().mapLayer(self.session.infos[name]['id']) if defects else None
        self.try_grid.setVisible(layer is not None and self.session.topology_grids[name].size is None
                                 and layer.crs().mapUnits() == QgsUnitTypes.DistanceMeters)
        self.geometry_status.setText(message)

    def filter_defects(self):
        self.clear_marker()
        filtered = [(i, defect) for i, defect in enumerate(self.defects)
                    if self.defect_filter.currentIndex() == 0 or self.defect_filter.currentText() == defect.kind]
        self.defect_table.clearContents()
        self.defect_table.setRowCount(len(filtered))
        for row, (i, defect) in enumerate(filtered):
            for col, value in enumerate((defect.kind, ', '.join(map(str, defect.ids)) or '—', defect.details)):
                item = QTableWidgetItem(value)
                item.setData(Qt.UserRole, i)
                item.setToolTip(value)
                if i in self.repaired_defects:
                    item.setFlags(Qt.NoItemFlags)
                self.defect_table.setItem(row, col, item)

    def defect_menu(self, position):
        if self.session.phase != 0:
            return
        table = self.defect_table
        item = table.itemAt(position)
        if item is None or not item.flags() & Qt.ItemIsEnabled:
            return
        selection = table.selectionModel()
        flags = (QItemSelectionModel.NoUpdate if item.isSelected()
                 else QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
        table.setCurrentCell(item.row(), item.column(), flags)
        selected = sorted(index.data(Qt.UserRole) for index in selection.selectedRows()
                          if index.flags() & Qt.ItemIsEnabled)
        defects = self.defects
        ids = sorted({fid for index in selected for fid in defects[index].ids})
        repairable = {index for index in selected if defects[index].removal is not None}
        menu = QMenu()
        select = menu.addAction('Виділити об’єкти')
        select.setEnabled(bool(ids))
        remove = None
        if any(defects[index].kind in (DUPLICATE_VERTEX, SPIKE) for index in selected):
            remove = menu.addAction('Видалити вершини' if len(repairable) > 1 else 'Видалити вершину')
            remove.setEnabled(bool(repairable))
        topology = {index: defects[index] for index in selected if defects[index].kind in TOPOLOGY_REPAIRS}
        automatic = menu.addAction('Виправити автоматично') if topology else None
        chosen = menu.exec_(table.viewport().mapToGlobal(position))
        if chosen is None:
            return
        if (self.plugin.dialog is not self or self.plugin.session is not self.session
                or self.session.phase != 0 or self.defects is not defects
                or self.repaired_defects.intersection(selected)):
            return
        try:
            name = self.session.topology_layer
            layer = self.plugin.session_inputs()[name]
            grid_size = self.session.topology_grids[name].size
            if chosen == select:
                layer.selectByIds(ids)
            elif chosen == remove:
                fixes = [defects[index] for index in selected if index in repairable]
                pending = [defect for index, defect in enumerate(defects)
                           if index not in self.repaired_defects and index not in repairable]
                additional, removed_rings = delete_defect_vertices(layer, fixes, pending, grid_size)
                fixed = {id(defect) for defect in additional}
                self.mark_repaired(repairable | {i for i, defect in enumerate(defects) if id(defect) in fixed})
                message = 'Вироджені внутрішні кільця видалено.' if removed_rings else 'Правки внесено.'
                self.geometry_status.setText(message + ' Натисніть «Перевірити», щоб оновити список помилок.')
            elif chosen == automatic:
                repaired, partial = repair_topology(layer, topology, grid_size)
                if repaired or partial:
                    self.mark_repaired(repaired)
                    if partial:
                        self.update_partial_gaps(partial)
                    message = f'Виправлено {len(repaired)} з {len(topology)} помилок топології.'
                    if partial:
                        message += f' Частково виправлено {len(partial)}.'
                    self.geometry_status.setText(message + ' Натисніть «Перевірити», щоб оновити список.')
                else:
                    self.geometry_status.setText('Вибрані помилки топології потребують ручного виправлення або повторної перевірки.')
        except Exception as error:
            self.geometry_status.setText(str(error))

    def mark_repaired(self, repaired):
        self.repaired_defects.update(repaired)
        table = self.defect_table
        for row in range(table.rowCount()):
            if table.item(row, 0).data(Qt.UserRole) not in repaired:
                continue
            table.selectionModel().select(table.model().index(row, 0), QItemSelectionModel.Deselect | QItemSelectionModel.Rows)
            for column in range(table.columnCount()):
                table.item(row, column).setFlags(Qt.NoItemFlags)
        self.clear_marker()

    def update_partial_gaps(self, partial):
        for index, geometry in partial.items():
            defect = self.defects[index]
            defect.geometry = geometry
            defect.details = f'Частково виправлено. Залишок {surface_area(geometry):.8g} м²'
        table = self.defect_table
        visible = []
        for row in range(table.rowCount()):
            index = table.item(row, 0).data(Qt.UserRole)
            if index in partial:
                item = table.item(row, 2)
                item.setText(self.defects[index].details)
                item.setToolTip(self.defects[index].details)
                visible.append(row)
        if visible:
            current = table.currentRow()
            self.focus_defect(current if current in visible else visible[0], 0)

    def clear_marker(self):
        for marker in (self.marker, self.overlap_marker):
            if marker is not None:
                self.plugin.iface.mapCanvas().scene().removeItem(marker)
        self.marker = None
        self.overlap_marker = None

    def focus_defect(self, row, _column, *_):
        if self.session.phase != 0:
            return
        self.clear_marker()
        item = self.defect_table.item(row, 0) if row >= 0 else None
        if item is None or not item.flags() & Qt.ItemIsEnabled:
            return
        layer = QgsProject.instance().mapLayer(self.session.infos[self.session.topology_layer]['id'])
        if layer is None:
            return
        if hasattr(self.plugin.iface, 'setActiveLayer'):
            self.plugin.iface.setActiveLayer(layer)
        defect = self.defects[item.data(Qt.UserRole)]
        if defect.geometry.isEmpty():
            layer.selectByIds(list(defect.ids))
            return
        canvas = self.plugin.iface.mapCanvas()
        self.marker = QgsRubberBand(canvas)
        self.marker.setToGeometry(defect.geometry, layer)
        self.marker.setStrokeColor(QColor('#da1046'))
        self.marker.setFillColor(QColor(255, 42, 93, 92))
        self.marker.setWidth(3)
        self.marker.setIcon(QgsRubberBand.ICON_CIRCLE)
        self.marker.setIconSize(14)
        if defect.kind == OVERLAP:
            parts = defect.geometry.asGeometryCollection() or [defect.geometry]
            locations = [part.pointOnSurface() for part in parts if part.area() > 0]
            points = [location.asPoint() for location in locations if not location.isEmpty()]
            if points:
                self.overlap_marker = QgsRubberBand(canvas, QgsWkbTypes.PointGeometry)
                self.overlap_marker.setToGeometry(QgsGeometry.fromMultiPointXY(points), layer)
                self.overlap_marker.setStrokeColor(QColor('#da1046'))
                self.overlap_marker.setFillColor(QColor(Qt.transparent))
                self.overlap_marker.setWidth(2)
                self.overlap_marker.setIcon(QgsRubberBand.ICON_CIRCLE)
                self.overlap_marker.setIconSize(14)
        bounds = canvas.mapSettings().layerToMapCoordinates(layer, defect.geometry.boundingBox())
        minimum = 5 * QgsUnitTypes.fromUnitToUnitFactor(QgsUnitTypes.DistanceMeters, canvas.mapSettings().mapUnits())
        center = bounds.center()
        dx, dy = max(bounds.width() * 0.75, minimum / 2), max(bounds.height() * 0.75, minimum / 2)
        canvas.setExtent(QgsRectangle(center.x() - dx, center.y() - dy, center.x() + dx, center.y() + dy))
        canvas.refresh()

    def ensure_editing(self, layer):
        # Лише робочі шари в пам’яті. Вихідні файли залишаються заблоковані.
        layer.setReadOnly(False)
        if not layer.isEditable() and not layer.startEditing():
            raise ValueError('Не вдалося відновити редагування робочого шару')

    def reopen(self):
        if self.session.completed:
            return
        if self.session.cancelling:
            self.show()
            self.raise_()
            self.activateWindow()
            return
        feature = self.current_feature()
        fid = feature.id() if feature is not None and feature.isValid() else None
        self.refresh()
        if fid is not None and self.dual and self.visible_fids([fid]):
            self.dual.setCurrentEditSelection([fid])
        self.show()
        self.raise_()
        self.activateWindow()
        QTimer.singleShot(0, self.update_selected)

    def save_form(self):
        if self.session.completed or self.session.cancelling:
            return
        form = self.child(QgsAttributeForm, required=False)
        if form is not None and form.isEnabled():
            view = self.child(QgsFeatureListView, required=False)
            ids = list(view.currentEditSelection()) if view is not None else []
            if not form.save():
                raise ValueError('Форма містить некоректні значення')
            # Штатна мультиформа після save() може звузити edit selection до одного запису.
            if len(ids) > 1 and set(view.currentEditSelection()) != set(ids):
                view.setEditSelection(ids)
                self.dual.setMultiEditEnabled(True)
                form.setMultiEditFeatureIds(ids)

    def save_session(self):
        if self.session.phase == 0:
            return
        try:
            self.save_form()
            self.session.checkpoint()
            self.save_session_button.setToolTip('Сесію збережено. Наступні зміни зберігайте цією кнопкою.')
        except Exception as e:
            self.save_session_status_timer.stop()
            self.save_session_status.hide()
            QMessageBox.warning(self, 'Не вдалося зберегти сесію', str(e))
        else:
            self.save_session_status.show()
            self.save_session_status_timer.start(3000)

    def current_feature(self):
        form = self.child(QgsAttributeForm, required=False)
        return form.feature() if form is not None else None

    def show_layer(self, *_):
        if self.dual:
            try:
                self.save_form()
            except ValueError as e:
                QMessageBox.warning(self, 'Значення форми', str(e))
            self.discard_view(deferred=True)
        self._form = self._zone_delegate = None
        self.name = self.selector.currentData()
        if self.name is None:
            self._visible_review_layer = None
            self.ready.setText('Продовжити')
            self.ready.setAccessibleName(self.ready.text())
            self.ready.setToolTip('Перейти до функціональних зон')
            self.ready.setEnabled(True)
            return
        layer = self.session.layers[self.name]
        if self._visible_review_layer != layer.id():
            self.plugin.focus_functional_layer(layer)
            self._visible_review_layer = layer.id()
        self.ensure_editing(layer)
        configure_metric_fields(layer)
        config = layer.editFormConfig()
        config.setReadOnly(layer.fields().indexFromName('guid'), True)
        config.setReadOnly(layer.fields().indexFromName('class'), True)
        if self.name == 'function_zones':
            config.setReadOnly(layer.fields().indexFromName('type'), True)
        layer.setEditFormConfig(config)
        # Ранжування повного довідника для поточного запису оновлюється при виборі.
        self.dual = QgsDualView(self)
        context = QgsAttributeEditorContext()
        self.dual.init(layer, self.plugin.iface.mapCanvas(), QgsFeatureRequest(), context)
        self.dual.setView(QgsDualView.AttributeEditor)
        self.host.addWidget(self.dual)
        view = self.child(QgsFeatureListView)
        model = view.featureListModel()
        if self.name == ZONES:
            self._zone_delegate = ZoneListDelegate(view, layer, self.session.pending[ZONES], self.session.extras[ZONES])
            self._zone_delegate.install()
        model.setSortByDisplayExpression(True, Qt.AscendingOrder)
        view.setSelectionMode(QAbstractItemView.ExtendedSelection)
        view.viewport().installEventFilter(self)
        self._selection_anchor = None
        view.currentEditSelectionChanged.connect(self.selected)
        self._review_layer = layer
        self.install_review_filters()
        self.apply_review_filter()
        # Значки геометричних операцій належать штатній панелі навігації.
        anchor = self.dual.findChild(QLabel, 'mProgressCount')
        if anchor is None:
            anchor = self.dual.findChild(QToolButton, 'mLastFeatureButton')
        if anchor is None or anchor.parentWidget().layout() is None:
            raise RuntimeError('Не знайдено штатну панель навігації списку об’єктів')
        panel = anchor.parentWidget()
        self.split_button = QToolButton(panel)
        self.split_button.setObjectName('fzSplitZones')
        self.split_button.setIcon(QIcon(str(ROOT / 'split.svg')))
        self.split_button.setToolTip('Розбити на вихідні зони')
        self.split_button.setAccessibleName('Розбити на вихідні зони')
        self.split_button.setAutoRaise(True)
        self.split_button.clicked.connect(lambda: self.reshape_selected(True))
        panel.layout().insertWidget(panel.layout().indexOf(anchor) + 1, self.split_button)
        self.merge_button = QToolButton(panel)
        self.merge_button.setObjectName('fzMergeZones')
        self.merge_button.setIcon(QIcon(str(ROOT / 'merge.svg')))
        self.merge_button.setToolTip('Об’єднати виділені суміжні зони з однаковими type і katotth')
        self.merge_button.setAccessibleName('Об’єднати виділені зони')
        self.merge_button.setAutoRaise(True)
        self.merge_button.clicked.connect(lambda: self.reshape_selected(False))
        panel.layout().insertWidget(panel.layout().indexOf(self.split_button) + 1, self.merge_button)
        self.split_button.setVisible(self.session.phase == 2)
        self.merge_button.setVisible(self.session.phase == 2)
        self.split_button.setEnabled(False)
        self.merge_button.setEnabled(False)
        first = model.index(0, 0)
        self.dual.setCurrentEditSelection([model.idxToFid(first)] if first.isValid() else [])
        view.scrollToTop()
        layer.selectionChanged.connect(self.map_selection_changed)
        if self._zone_delegate is not None:
            layer.attributeValueChanged.connect(self.zone_attribute_changed)
            layer.geometryChanged.connect(self.schedule_merge_candidates)
        self.update_selected()

    def install_review_filters(self):
        button = self.dual.findChild(QToolButton, 'mFeatureListPreviewButton')
        group = QActionGroup(button)
        # Наприкінці меню QGIS тримає список нещодавніх виразів відображення.
        recent_expressions = next((action for action in button.actions() if action.isSeparator()), None)
        separator = QAction(button)
        separator.setSeparator(True)
        button.insertAction(recent_expressions, separator)
        self._review_filter_key = self.name, self.session.review_previous
        default = 'previous' if self.session.review_previous else 'pending'
        self._review_filter = self._review_filters.get(self._review_filter_key, default)
        filters = []
        if self._zone_delegate is not None:
            filters.extend((('merged', 'Відображати тільки об’єднані'),
                            ('mergeable', 'Відображати тільки ті, що можна об’єднати')))
        filters.extend((('pending', 'Відображати всі до узгодження'), ('all', 'Відображати всі')))
        self._review_filter_actions = {}
        for mode, label in filters:
            action = QAction(label, group, checkable=True, checked=mode == self._review_filter)
            action.triggered.connect(lambda _checked, mode=mode: self.change_review_filter(mode))
            button.insertAction(recent_expressions, action)
            self._review_filter_actions[mode] = action

    def apply_review_filter(self, mode=None):
        if mode is not None:
            self._review_filter = self._review_filters[self._review_filter_key] = mode
            self._review_filter_actions[mode].setChecked(True)
        mode = self._review_filter
        if mode == 'all':
            self.dual.setFilterMode(QgsAttributeTableFilterModel.ShowAll)
            return
        if mode == 'merged':
            origins = self.session.extras[self.name]
            fids = [int(fid) for fid, origin in origins.items() if len(origin.get('parts', [])) > 1]
        elif mode == 'mergeable':
            fids = list(self._zone_delegate.neighbors)
        elif mode == 'previous':
            fids = [int(fid) for fid in self.session.review_ids(self.name)]
        else:
            fids = [int(fid) for fid in self.session.pending.get(self.name, {})]
        self.dual.setFilteredFeatures(fids)

    def change_review_filter(self, mode):
        try:
            self.save_form()
        except ValueError as error:
            previous = self._review_filter_actions.get(self._review_filter)
            if previous is not None:
                previous.setChecked(True)
            QMessageBox.warning(self, 'Значення форми', str(error))
            return
        self.apply_review_filter(mode)
        self.map_selection_changed()

    def visible_fids(self, ids):
        model = self.child(QgsFeatureListView).featureListModel()
        return [fid for fid in ids if model.fidToIdx(fid).isValid()]

    def zone_attribute_changed(self, _fid, field, _value):
        if self._review_layer.fields().at(field).name() in ('type', 'katotth'):
            self.schedule_merge_candidates()

    def schedule_merge_candidates(self, *_):
        self._candidate_timer.start(0)

    def update_merge_candidates(self):
        if self._zone_delegate is None or self.session.completed or self.session.cancelling:
            return
        self._zone_delegate.update_candidates()
        if self._review_filter == 'mergeable':
            self.apply_review_filter()
            self.map_selection_changed()

    def active_names(self):
        return NAMES if self.session.phase == 1 else ('function_zones',)

    def selected(self, *_):
        if not self._updating_selection and not self._selection_timer.isActive():
            self._selection_timer.start(0)

    def map_selection_changed(self, *_):
        if not self._updating_selection:
            self._selection_from_map = True
            self._selection_timer.start(0)

    def apply_pending_selection(self):
        # Після виділення на карті або фільтрації QGIS може сам вибрати рядок.
        self.update_selected(from_map=self._selection_from_map)

    def eventFilter(self, watched, event):
        view = self.child(QgsFeatureListView, required=False)
        if view is not None and watched is view.viewport() and event.type() in (QEvent.MouseButtonPress, QEvent.MouseButtonRelease):
            if event.button() == Qt.LeftButton:
                index = view.indexAt(event.pos())
                modifiers = event.modifiers()
                if index.isValid():
                    fid = view.featureListModel().idxToFid(index)
                    delegate = self._zone_delegate
                    if delegate is not None and fid in delegate.neighbors and delegate.badge_rect(
                            view.visualRect(index), 0).contains(event.pos()):
                        if event.type() == QEvent.MouseButtonPress:
                            self.select_merge_group(fid)
                        return True
                if index.isValid() and event.type() == QEvent.MouseButtonPress:
                    if modifiers & (Qt.ControlModifier | Qt.ShiftModifier):
                        try:
                            self.save_form()
                            ids = set(self.selected_fids())
                            if modifiers & Qt.ShiftModifier and self._selection_anchor is not None:
                                anchor = view.featureListModel().fidToIdx(self._selection_anchor)
                                lo, hi = sorted((anchor.row(), index.row()))
                                selected = {view.featureListModel().idxToFid(view.model().index(row, 0)) for row in range(lo, hi + 1)}
                                ids = ids | selected if modifiers & Qt.ControlModifier else selected
                            elif fid in ids:
                                ids.remove(fid)
                            else:
                                ids.add(fid)
                            view.setEditSelection(sorted(ids))
                            self.update_selected()
                        except Exception as error:
                            QMessageBox.warning(self, 'Значення форми', str(error))
                        return True
                    self._selection_anchor = fid
                if modifiers & (Qt.ControlModifier | Qt.ShiftModifier):
                    return True
        return super().eventFilter(watched, event)

    def select_merge_group(self, fid):
        try:
            self.save_form()
        except ValueError as error:
            QMessageBox.warning(self, 'Значення форми', str(error))
            return
        self._candidate_timer.stop()
        self.update_merge_candidates()
        ids = self._zone_delegate.merge_group(fid)
        if len(ids) < 2:
            return
        if len(self.visible_fids(ids)) != len(ids):
            self.apply_review_filter('mergeable')
        view = self.child(QgsFeatureListView)
        self._selection_anchor = fid
        view.setEditSelection(ids)
        view.scrollTo(view.featureListModel().fidToIdx(fid), QAbstractItemView.EnsureVisible)
        self.update_selected()

    def selected_fids(self):
        view = self.child(QgsFeatureListView, required=False)
        return sorted(self.visible_fids(view.currentEditSelection())) if view is not None else []

    def confirmable_fids(self, ids):
        review_ids = self.session.pending.get(self.name, {})
        if self.session.phase == 1 and self.session.review_previous:
            review_ids = set(self.session.review_ids(self.name))
        return [fid for fid in ids if str(fid) in review_ids]

    def update_selected(self, *, from_map=False):
        if self._updating_selection:
            return
        self._selection_timer.stop()
        self._selection_from_map = False
        self._updating_selection = True
        try:
            self._update_selected(from_map)
        except ValueError as error:
            QMessageBox.warning(self, 'Значення форми', str(error))
        finally:
            self._updating_selection = False
            # QGIS 3.28 resets its list delegate when the edit mode changes.
            if self._zone_delegate is not None and not sip.isdeleted(self._zone_delegate):
                self._zone_delegate.install()

    def _update_selected(self, from_map):
        if self.session.completed or self.session.cancelling or not self.dual or sip.isdeleted(self.dual):
            return
        layer = self._review_layer
        if layer is None or sip.isdeleted(layer):
            return
        view = self.child(QgsFeatureListView)
        ids = self.visible_fids(layer.selectedFeatureIds()) if from_map else self.selected_fids()
        form = self.child(QgsAttributeForm)
        multi = len(ids) > 1
        if multi != (form.mode() == QgsAttributeEditorContext.MultiEditMode):
            self.save_form()
            self.dual.setMultiEditEnabled(multi)
        if set(view.currentEditSelection()) != set(ids):
            view.setEditSelection(ids)
        if multi:
            form.setMultiEditFeatureIds(ids)
        elif ids and form.feature().id() != ids[0]:
            form.setFeature(layer.getFeature(ids[0]))
        form.setEnabled(bool(ids))
        if not from_map and set(layer.selectedFeatureIds()) != set(ids):
            layer.selectByIds(ids)
            # Штатна форма може звузити виділення в списку до одного рядка.
            self._selection_from_map = True
            self._selection_timer.start(0)
        confirmable = self.confirmable_fids(ids)
        self.ready.setEnabled(bool(confirmable))
        self.ready.setText('Підтвердити об’єкти' if len(confirmable) > 1 else 'Підтвердити об’єкт')
        self.ready.setAccessibleName(self.ready.text())
        origins = self.session.extras.get(self.name, {})
        can_reshape = self.session.phase == 2 and bool(ids) and len(confirmable) == len(ids)
        self.split_button.setEnabled(can_reshape and all(len(origins.get(str(fid), {}).get('parts', [])) > 1 for fid in ids))
        can_merge = False
        if can_reshape and multi:
            selected = (layer.getFeature(fid) for fid in ids)
            keys = {zone_merge_key(feature) if feature.isValid() else None for feature in selected}
            can_merge = len(keys) == 1 and None not in keys
        self.merge_button.setEnabled(can_merge)
        if multi or not ids:
            return
        f = layer.getFeature(ids[0])
        if not f.isValid():
            return
        problems = self.session.pending.get(self.name, {}).get(str(f.id()), {})
        clear_resolved_value_errors(problems, {field.name(): value(f[field.name()]) for field in layer.fields()}, SCHEMA['classes'][self.name]['fields'])
        type_problem = problems.get('type', '')
        if type_problem.startswith(LEGACY_TYPE_PROMPT):
            old_code = type_problem[len(LEGACY_TYPE_PROMPT):]
            old_label = mappings().get(old_code, {}).get('old_label')
            if old_label:
                problems = {**problems, 'type': f'{type_problem} – {old_label}'}
        old = self.session.extras.get(self.name, {}).get(str(f.id()), {}).get('old_type', str(f['type']))
        domain = 'function_in' if self.name == 'function_zoning_in' else 'function_zone'
        ranked = choices(old, domain)
        if self.name == 'function_zones':
            current = str(f['type'])
            values = SCHEMA['domains'][domain]['values']
            ranked = [(v['code'], v['label']) for v in values if v['code'] == current] + [(v['code'], v['label']) for v in values if v['code'] != current]
        # ValueMap зберігає порядок списку; віджет форми оновлюємо без перебудови списку об’єктів.
        form = self.child(QgsAttributeForm)
        from qgis.PyQt.QtWidgets import QWidget
        wrappers = {}
        for widget in form.findChildren(QWidget):
            key = widget.objectName()
            if key in SCHEMA['classes'][self.name]['fields']:
                widget.setStyleSheet('')
                wrapper = QgsEditorWidgetWrapper.fromWidget(widget)
                if wrapper is not None:
                    wrappers[key] = wrapper
        for key, wrapper in wrappers.items():
            wrapper.setEnabled(layer.isEditable() and not layer.editFormConfig().readOnly(layer.fields().indexFromName(key)))
            wrapper.updateConstraint(f)
            required = not SCHEMA['classes'][self.name]['fields'][key].get('nullable', True)
            if required and key in problems:
                if Qgis.QGIS_VERSION_INT >= 33600:
                    wrapper.updateConstraint(QgsEditorWidgetWrapper.ConstraintResultFailSoft, problems[key])
                elif wrapper.constraintResult() != QgsEditorWidgetWrapper.ConstraintResultFailHard:
                    widget = wrapper.widget()
                    widget.setStyleSheet(widget.styleSheet() + '\n' + 'border: 1px solid #b7791f;')
        for widget in form.findChildren(QWidget):
            if widget.objectName() in SCHEMA['classes'][self.name]['fields']:
                widget.setToolTip(problems.get(widget.objectName(), ''))
        for label in form.findChildren(QLabel):
            buddy = label.buddy()
            if buddy is not None and buddy.objectName() in SCHEMA['classes'][self.name]['fields']:
                label.setToolTip(problems.get(buddy.objectName(), ''))
        widget = form.findChild(QComboBox, 'type')
        if widget:
            widget.blockSignals(True)
            widget.clear()
            for code, label in ranked:
                widget.addItem(code + ' – ' + label, code)
            widget.setCurrentIndex(widget.findData(str(f['type'])))
            widget.blockSignals(False)

    def reshape_selected(self, split):
        ids = self.selected_fids()
        text = ('Розбити виділені об’єкти на вихідні проєктні зони? '
                'Правки буде відкинуто та повернуто початкові значення атрибутів зон.' if split else
                'Об’єднати виділені зони? Розбіжності атрибутів потрібно буде узгодити.')
        if QMessageBox.question(self, 'Розбиття зон' if split else 'Об’єднання зон', text) != QMessageBox.Yes:
            return
        try:
            self.save_form()
            created = reshape_zones(self.session.layers[self.name], ids,
                                    self.session.pending[self.name], self.session.extras[self.name], split)
            self.refresh()
            self.child(QgsFeatureListView).setEditSelection(self.visible_fids(created))
            self.update_selected()
        except Exception as e:
            QMessageBox.warning(self, 'Операцію не виконано', str(e))

    def previous_stage(self):
        try:
            if self.session.phase == 2:
                text = ('Повернутися до узгодження використання та призначення? Правки функціональних зон '
                        'буде відкинуто. Зони буде сформовано заново після наступного переходу.')
                if QMessageBox.question(self, 'Попередній етап', text) != QMessageBox.Yes:
                    return
            else:
                self.save_form()
            self.discard_view()
            self.plugin.previous_stage()
            self.refresh()
        except Exception as error:
            QMessageBox.warning(self, 'Не вдалося повернутися до попереднього етапу', str(error))

    def child(self, cls, required=True):
        children = self.dual.findChildren(QObject) if self.dual and not sip.isdeleted(self.dual) else []
        for child in children:
            if not sip.isdeleted(child) and child.inherits(cls.__name__):
                result = sip.cast(child, cls)
                if cls is QgsAttributeForm:
                    self._form = result
                return result
        if cls is QgsAttributeForm and self._form is not None and not sip.isdeleted(self._form):
            return self._form
        if required:
            raise RuntimeError('Відсутній штатний віджет: ' + cls.__name__)
        return None

    def cancel_migration(self):
        text = ('Скасувати міграцію? Робочі шари буде прибрано. '
                'Якщо оригінальні дані ще не змінені плагіном, усі файли та резервні копії цієї сесії буде видалено. '
                'Якщо оригінальні дані вже змінені, їхні резерви залишаться для ручного відновлення.')
        if QMessageBox.question(self, 'Скасування міграції', text, QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        try:
            self.discard_view()
            self.ready.setEnabled(False)
            self.save_session_button.setEnabled(False)
            self.back.setEnabled(False)
            self.selector.setEnabled(False)
            self.plugin.cancel_migration()
            self.hide()
        except Exception as e:
            QMessageBox.critical(self, 'Міграцію не скасовано', str(e))

    def discard_view(self, *, deferred=False):
        """Від’єднати форму без збереження перед вилученням її робочого шару."""
        self._selection_timer.stop()
        self._selection_from_map = False
        self._candidate_timer.stop()
        layer = self._review_layer
        if layer is not None and not sip.isdeleted(layer):
            layer.selectionChanged.disconnect(self.map_selection_changed)
            if self._zone_delegate is not None:
                layer.attributeValueChanged.disconnect(self.zone_attribute_changed)
                layer.geometryChanged.disconnect(self.schedule_merge_candidates)
        self._review_layer = None
        old = self.dual
        if old is None or sip.isdeleted(old):
            return
        self.dual = self._form = self._zone_delegate = None
        self.host.removeWidget(old)
        if deferred:
            old.hide()
            old.deleteLater()
        else:
            sip.delete(old)

    def accept_feature(self):
        try:
            self.save_form()
            ids = self.confirmable_fids(self.selected_fids())
            if not ids:
                return
            layer = self.session.layers[self.name]
            for fid in ids:
                f = layer.getFeature(fid)
                if not f.isValid():
                    raise ValueError('Об’єкт більше не існує: ' + str(fid))
                for key, spec in SCHEMA['classes'][self.name]['fields'].items():
                    if spec['data_type'] == 'Geometry':
                        continue
                    _, error = convert(value(f[key]), spec)
                    if error:
                        raise ValueError('Об’єкт %s - %s: %s' % (fid, spec['alias'], error))
            pending = self.session.pending[self.name]
            for fid in ids:
                pending.pop(str(fid), None)
            if pending:
                self.show_remaining_review_objects(ids)
                return
            for name in self.active_names():
                if self.session.pending.get(name):
                    self.refresh(layer_name=name)
                    return
            self.finish()
        except Exception as e:
            QMessageBox.warning(self, 'Не вдалося зберегти сесію' if isinstance(e, OSError) else 'Перевірте атрибути', str(e))

    def show_remaining_review_objects(self, confirmed):
        if self._zone_delegate is not None:
            self._zone_delegate.update_candidates()
        if self._review_filter == 'previous':
            self._review_filter = 'pending'
            self._review_filter_actions['pending'].setChecked(True)
        elif self._review_filter != 'pending':
            self.apply_review_filter()
            self.map_selection_changed()
            return
        view = self.child(QgsFeatureListView)
        model = view.featureListModel()
        rows = [model.fidToIdx(fid).row() for fid in confirmed]
        row = min((row for row in rows if row >= 0), default=0)
        scroll = view.verticalScrollBar()
        offset = scroll.value()
        multi = len(confirmed) > 1
        if multi:
            self.dual.setMultiEditEnabled(False)
        self.apply_review_filter()
        if self._zone_delegate is not None:
            self._zone_delegate.install()
        next_index = model.index(min(row, model.rowCount() - 1), 0)
        self.ready.setEnabled(next_index.isValid())
        self._selection_anchor = None
        if not next_index.isValid():
            return
        fid = model.idxToFid(next_index)
        dual = self.dual

        def select_next():
            if self.dual is not dual or sip.isdeleted(dual):
                return
            dual.setCurrentEditSelection([fid])
            self._selection_anchor = fid
            scroll.setValue(offset)
            view.scrollTo(model.fidToIdx(fid), QAbstractItemView.EnsureVisible)
            self.update_selected()

        # Штатний список QGIS 3.28 сам змінює рядок після застосування фільтра.
        QTimer.singleShot(0, select_next)

    def finish(self):
        try:
            self.save_form()
            if any(self.session.pending.get(k) for k in self.active_names()):
                return
            self.plugin.finish_phase()
            if self.session.completed:
                self.hide()
            else:
                self.refresh()
                if not self.session.pending.get('function_zones'):
                    self.finish()
        except SourceChangedError as e:
            self.plugin.offer_restart(e)
        except Exception as e:
            QMessageBox.critical(self, 'Міграцію не завершено', str(e))

    def hide_saved(self):
        try:
            self.save_form()
            self.clear_marker()
            self.hide()
        except Exception as e:
            QMessageBox.warning(self, 'Не вдалося зберегти сесію', str(e))

    def closeEvent(self, event):
        event.ignore()
        self.hide_saved()


class MigratorPlugin:
    def __init__(self, iface):
        self.iface, self.ospt = iface, None
        self.session = self.dialog = None
        self.locked = {}

    def initGui(self):
        self.action = QAction(QIcon(str(ROOT / 'icon.svg')), 'Міграція функціонального зонування 2026', self.iface.mainWindow())
        self.action.triggered.connect(self.run)
        self.help_action = QAction('Довідка мігратора', self.iface.mainWindow())
        self.help_action.setIcon(QgsApplication.getThemeIcon('/mActionHelpContents.svg'))
        self.help_action.triggered.connect(self.help)
        self.rollback_action = QAction('Відкотити міграцію', self.iface.mainWindow())
        self.rollback_action.setIcon(QgsApplication.getThemeIcon('/mActionUndo.svg'))
        self.rollback_action.triggered.connect(self.rollback_from_menu)
        self.delete_backup_action = QAction('Видалити резервну копію', self.iface.mainWindow())
        self.delete_backup_action.setIcon(QgsApplication.getThemeIcon('/mActionDeleteSelected.svg'))
        self.delete_backup_action.triggered.connect(self.delete_backup_from_menu)
        self.ospt = uaSPT(
            iface=self.iface,
            plugin_id='mdb_fz_migrator_2026',
            plugin_menu_name='Мігратор функціонального зонування',
            plugin_menu_icon=self.action.icon(),
        )
        self.ospt.add_action('run', self.action, toolbar=True)
        self.ospt.add_action('rollback', self.rollback_action)
        self.ospt.add_action('delete_backup', self.delete_backup_action)
        self.ospt.add_action('help', self.help_action)

    def help(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(ROOT / 'docs/help.html')))

    def unload(self):
        if self.dialog:
            self.dialog.cancel_geometry_task()
            self.dialog.stop_waiting_for_projected_save()
            self.dialog.hide_saved()
            self.dialog.deleteLater()
        for layer, previous in self.locked.values():
            layer.setReadOnly(previous)
        if self.session is not None and not self.session.completed:
            self.restore_input_visibility(self.session)
        if self.ospt:
            self.ospt.unload()

    def run(self, *, restart_inputs=None, check_land_use=False):
        inputs = {}
        try:
            if self.session and not self.session.completed:
                if self.session.writing:
                    raise ValueError('Запис було перервано. Перевірте дані й резервні копії перед продовженням: ' + str(self.session.folder))
                if not self.session.cancelling and self.session.phase != 0:
                    self.session.verify_sources()
                if self.dialog is not None:
                    self.dialog.reopen()
                else:
                    if self.session.phase == 0:
                        self.open_geometry_review()
                    else:
                        self.activate(self.session_inputs())
                return
            project = QgsProject.instance()
            updated = {}
            for layer in project.mapLayers().values():
                if isinstance(layer, QgsVectorLayer):
                    try:
                        info = source(layer)
                        name = info['name']
                        if has_new_structure(layer, name):
                            updated.setdefault(name, []).append(info)
                    except ValueError:
                        pass
            candidates = {name: [] for name in NAMES}
            for layer in project.mapLayers().values():
                if not isinstance(layer, QgsVectorLayer):
                    continue
                try:
                    info = source(layer)
                except ValueError:
                    continue
                if info['name'] in candidates and not has_new_structure(layer, info['name']):
                    candidates[info['name']].append(layer)
            if not any(candidates.values()) and updated:
                if set(updated) == {*NAMES, ZONES}:
                    points = [(backup, status, True)
                              for backup, status in restoration_points(project.fileName(), updated, completed=True)]
                    self.show_completed_migration(points)
                else:
                    text = ('У проєкті є шари за новою структурою: ' + ', '.join(sorted(updated))
                            + '. Шарів старої структури для міграції не знайдено.')
                    QMessageBox.information(self.iface.mainWindow(), 'Шари за новою структурою', text)
                return
            selected = self.iface.layerTreeView().selectedLayers()
            for name, layers in candidates.items():
                if restart_inputs is None:
                    pick = layers if len(layers) == 1 else [l for l in layers if l in selected]
                else:
                    pick = [l for l in layers if l.id() == restart_inputs[name].id()]
                if len(pick) != 1:
                    raise ValueError('Виділіть один потрібний шар ' + name + ' у панелі шарів і запустіть знову.\n' + '\n'.join(l.source() for l in layers))
                inputs[name] = pick[0]
            infos = {k: source(v) for k, v in inputs.items()}
            for layer in inputs.values():
                if layer.subsetString():
                    raise ValueError('Зніміть фільтр вихідного шару «' + layer.name() + '» і повторіть запуск. Міграція має охоплювати всі об’єкти.')
            if restart_inputs is None:
                roots = {Path(i['path']).parent / BACKUP_ROOT for i in infos.values()}
                for root in roots:
                    for folder in sorted(root.glob('*'), reverse=True):
                        if not folder.is_dir():
                            continue
                        for path in Session.checkpoint_files(folder):
                            try:
                                data = Session.read_checkpoint(path)
                            except (OSError, ValueError):
                                continue
                            if not data.get('completed') and data.get('infos') == infos:
                                if data['phase'] != 0:
                                    self.require_saved_inputs(inputs)
                                    self.close_clean_input_edits(inputs)
                                self.session = Session.restore(path)
                                if self.session.phase == 0:
                                    self.open_geometry_review()
                                else:
                                    self.activate(inputs)
                                return
                            break
            if not project.fileName() or (project.isDirty() and restart_inputs is None):
                choice = QMessageBox.choose(self.iface.mainWindow(), 'Збереження проєкту',
                    'Зберегти проєкт QGIS і продовжити міграцію?', (('save', 'Зберегти'),),
                    cancel_label='Скасувати')
                if choice != 'save':
                    return
                self.iface.actionSaveProject().trigger()
                if not project.fileName() or project.isDirty():
                    return
            project_path = Path(project.fileName())
            if restart_inputs is None:
                choice = QMessageBox.choose(self.iface.mainWindow(), 'Перед початком міграції',
                    'Щоб під час міграції коректно об’єднати функціональні зони зі зміною функціонального '
                    'призначення та без такої зміни, потрібно перевірити геометрію й топологію шару '
                    '«Функціональне призначення».\n\n'
                    'Чи перевірити перед цим також шар «Функціональне використання»?',
                    (('both', 'Перевірити обидва шари'), ('purpose', 'Лише призначення')), cancel_label='Скасувати')
                if choice is None:
                    return
                check_land_use = choice == 'both'
            if not check_land_use:
                self.require_saved_inputs({NAMES[0]: inputs[NAMES[0]]})
            backup = self.create_backup(project_path, infos, status='pending' if check_land_use else 'preparing')
            self.session = Session(backup.folder)
            self.session.phase = 0
            self.session.check_land_use = check_land_use
            self.session.topology_layer = NAMES[0] if check_land_use else NAMES[1]
            self.session.infos = infos
            self.session.baselines = {name: fingerprint(fresh(info)) for name, info in infos.items()}
            self.open_geometry_review()
        except SourceChangedError as e:
            self.offer_restart(e)
        except Exception as e:
            QMessageBox.warning(self.iface.mainWindow(), 'Мігратор функціонального зонування', str(e))

    def offer_restart(self, error):
        parent = self.iface.mainWindow()
        previous = error.session
        if previous.writing:
            QMessageBox.warning(parent, 'Міграцію не завершено',
                str(error) + '\n\nПеревірте дані й резервну копію перед продовженням.\n' + str(previous.folder))
            return
        choice = QMessageBox.choose(parent, 'Вихідні дані змінилися',
            f'Шар «{error.name}» змінився після початку міграції.\n\n'
            'Якщо ви внесли ці зміни, повторіть міграцію з актуальних даних. '
            'Попереднє узгодження буде відкинуто. Його резервні копії збережуться.',
            (('restart', 'Повторити міграцію'),))
        if choice != 'restart':
            return
        try:
            project = QgsProject.instance()
            inputs = {name: project.mapLayer(info['id']) for name, info in previous.infos.items()}
            if set(inputs) != set(NAMES) or any(layer is None or source(layer) != previous.infos[name]
                                               for name, layer in inputs.items()):
                raise ValueError('Поверніть до проєкту вихідні шари цієї сесії та запустіть мігратор повторно.')
            if any(layer.isModified() for layer in inputs.values()):
                raise ValueError('Збережіть зміни вихідних шарів і запустіть мігратор повторно.')
            if any(layer.subsetString() for layer in inputs.values()):
                raise ValueError('Зніміть фільтри вихідних шарів і запустіть мігратор повторно.')
            if self.session is previous:
                self.cancel_migration(preserve_backup=True)
            else:
                previous.cleanup_service_json()
            self.close_review(previous)
            for layer in inputs.values():
                layer.reload()
            self.run(restart_inputs=inputs, check_land_use=previous.check_land_use)
        except Exception as e:
            QMessageBox.warning(parent, 'Не вдалося повторити міграцію', str(e))

    def create_backup(self, project_path, infos, *, status='pending'):
        for info in infos.values():
            self.preflight(info)
        stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
        backup = MigrationBackup(project_path, infos, stamp)
        backup.folder.mkdir(parents=True)
        backup.record(status)
        for path, copy in backup.copies.items():
            copy.parent.mkdir(parents=True, exist_ok=True)
            backup_file(path, copy)
        backup_file(project_path, backup.project_copy)
        for folder in {copy.parent for copy in backup.copies.values()}:
            (folder / 'README.txt').write_text(README, encoding='utf-8')
        return backup

    def session_inputs(self):
        project = QgsProject.instance()
        inputs = {name: project.mapLayer(info['id']) for name, info in self.session.infos.items()}
        if any(layer is None or source(layer) != self.session.infos[name] for name, layer in inputs.items()):
            raise ValueError('Поверніть вихідні шари цієї сесії до проєкту перед продовженням.')
        return inputs

    def focus_functional_layer(self, layer):
        session = self.session
        root = QgsProject.instance().layerTreeRoot()
        input_ids = {info['id'] for info in session.infos.values()}
        work_ids = {work.id() for work in session.layers.values() if not sip.isdeleted(work)}
        for layer_id in input_ids | work_ids:
            node = root.findLayer(layer_id)
            if node is None:
                continue
            if layer_id in input_ids:
                session.original_visibility.setdefault(layer_id, node.itemVisibilityChecked())
            if layer_id != layer.id():
                node.setItemVisibilityChecked(False)
        node = root.findLayer(layer.id())
        if node is not None:
            node.setItemVisibilityChecked(True)
        if hasattr(self.iface, 'setActiveLayer'):
            self.iface.setActiveLayer(layer)

    def restore_input_visibility(self, session):
        root = QgsProject.instance().layerTreeRoot()
        for layer_id, checked in session.original_visibility.items():
            node = root.findLayer(layer_id)
            if node is not None:
                node.setItemVisibilityChecked(checked)

    def detach_previews(self, layers, *, keep=False):
        project = QgsProject.instance()
        previews = {layer.id(): layer for layer in layers if not sip.isdeleted(layer)
                    and project.mapLayer(layer.id()) is layer}
        active = self.iface.activeLayer() if hasattr(self.iface, 'activeLayer') else None
        if active is not None and not sip.isdeleted(active) and active.id() in previews:
            for name in reversed(NAMES):
                info = self.session.infos.get(name)
                original = project.mapLayer(info['id']) if info is not None else None
                if original is not None:
                    self.iface.setActiveLayer(original)
                    break
        detached = [project.takeMapLayer(layer) for layer in previews.values()]
        if detached and not keep:
            # QGIS plugins may still have a queued callback from the edit-mode toggle.
            def dispose():
                for layer in detached:
                    if layer is not None and not sip.isdeleted(layer):
                        layer.deleteLater()

            QTimer.singleShot(0, dispose)

    def require_saved_inputs(self, inputs):
        modified = [layer.name() for layer in inputs.values() if layer.isModified()]
        if modified:
            raise ValueError('Спочатку збережіть правки у QGIS: ' + ', '.join(modified))

    def check_transaction_edits(self, layer):
        project = QgsProject.instance()
        mode = project.transactionMode()
        if mode == Qgis.TransactionMode.BufferedGroups:
            other_layers = project.editBufferGroup().modifiedLayers()
        elif mode == Qgis.TransactionMode.AutomaticGroups:
            transaction = layer.dataProvider().transaction()
            other_layers = [other for other in project.mapLayers().values()
                            if transaction is not None and isinstance(other, QgsVectorLayer)
                            and other.isModified() and other.dataProvider().transaction() == transaction]
        else:
            return
        names = sorted(other.name() for other in other_layers if other.id() != layer.id())
        if names:
            raise ValueError('У спільній транзакції є правки інших шарів. Збережіть їх у QGIS та повторіть перевірку.\n'
                             + ', '.join(names))

    def close_clean_input_edits(self, inputs):
        self.require_saved_inputs(inputs)
        for layer in inputs.values():
            if layer.isEditable():
                self.check_transaction_edits(layer)
                if not layer.rollBack():
                    raise ValueError('Не вдалося закрити порожню сесію редагування шару «' + layer.name() + '».')

    def open_geometry_review(self):
        self.session.phase = 0
        self.dialog = ReviewDialog(self)
        self.dialog.show()
        self.check_geometry(initial=True)

    def start_topology_check(self, name):
        self.session.topology_layer = name
        self.dialog.refresh()
        self.check_geometry(initial=True)

    def run_geometry_task(self, title, message, operation, on_finished, *, initial=False):
        s, review = self.session, self.dialog
        if s is None or review is None or s.phase != 0 or review.geometry_task is not None:
            return
        name = s.topology_layer
        review.stop_waiting_for_projected_save()
        review.set_geometry_busy(message, hide_defects=initial)
        try:
            layer = self.geometry_inputs()[name]
            # The feature source snapshots the provider and edit buffer on the GUI thread.
            features = QgsVectorLayerFeatureSource(layer)
            feature_count = layer.featureCount()
            layer_name, grid_size = layer.name(), s.topology_grids[name].size
        except Exception as error:
            review.set_geometry_busy()
            on_finished(None, error, None)
            return

        changed = False
        signals = (layer.layerModified, layer.dataChanged, layer.crsChanged,
                   layer.subsetStringChanged, layer.dataSourceChanged, layer.editingStopped)
        progress = GeometryCheckProgress()
        progress.changed.connect(review.update_geometry_progress, Qt.QueuedConnection)

        def source_changed():
            nonlocal changed
            changed = True

        def scan(_task):
            # QgsTask.fromFunction omits falsey return values from its completion callback.
            return (operation(features, grid_size, layer_name, feature_count, progress.changed.emit),)

        def finished(error, result=None):
            if not sip.isdeleted(layer):
                for signal in signals:
                    signal.disconnect(source_changed)
            if (self.session is not s or self.dialog is not review or sip.isdeleted(review)
                    or review.geometry_task is not task):
                return
            review.geometry_task = None
            review.set_geometry_busy()
            try:
                inputs = self.geometry_inputs()
                if changed or s.topology_layer != name or inputs[name] is not layer:
                    raise ValueError('Поточний шар змінився під час перевірки. Натисніть «Перевірити», щоб почати знову.')
            except Exception as invalid_input:
                on_finished(None, invalid_input, None)
                return
            if error is None and result is None:
                error = ValueError('Операцію зупинено. Натисніть «Перевірити», щоб почати знову.')
            on_finished(inputs, error, result[0] if result is not None else None)

        for signal in signals:
            signal.connect(source_changed)
        task = QgsTask.fromFunction(title, scan, on_finished=finished)
        review.geometry_task = task
        task.setDependentLayers([layer])
        QgsApplication.taskManager().addTask(task)

    def geometry_inputs(self):
        inputs = self.session_inputs()
        for layer in inputs.values():
            if layer.subsetString():
                raise ValueError('Зніміть фільтр вихідного шару «' + layer.name() + '» перед перевіркою.')
        name = self.session.topology_layer
        if not inputs[name].crs().isValid():
            raise ValueError('Не визначено CRS: ' + name)
        return inputs

    def check_geometry(self, *, initial=False, repair_error=None):
        s, review = self.session, self.dialog

        def scan(features, grid_size, layer_name, feature_count, progress):
            return check_projected(features, grid_size=grid_size, layer_name=layer_name,
                                   feature_count=feature_count, progress=progress)

        def finished(inputs, error, result):
            if error is not None:
                review.geometry_status.setText(str(error))
            elif repair_error is not None and not result[0]:
                review.show_defects([], 'Натисніть «Перевірити», щоб продовжити.')
            else:
                self.apply_geometry_check(inputs, result)
            if repair_error is not None and self.session is s and self.dialog is review:
                review.geometry_status.setText(f'Автовиправлення не виконано. {repair_error}\n{review.geometry_status.text()}')

        self.run_geometry_task('Перевірка топології функціонального зонування',
                               'Виконується перевірка топології. Зачекайте, будь ласка…',
                               scan, finished, initial=initial)

    def auto_repair(self, defects):
        review = self.dialog
        name = self.session.topology_layer

        def plan(features, grid_size, layer_name, feature_count, progress):
            return plan_automatic_repairs(features, defects, grid_size, layer_name=layer_name,
                                          feature_count=feature_count, progress=progress)

        def finished(inputs, error, result):
            changes, deleted = result if error is None else ({}, ())
            if changes or deleted:
                review.set_geometry_busy('Застосовуємо виправлення…')
                review.geometry_progress.repaint()
                try:
                    edit_geometries(inputs[name], changes, 'Автовиправлення', delete_ids=deleted)
                except Exception as failure:
                    error = failure
            self.check_geometry(repair_error=error)

        self.run_geometry_task('Автовиправлення топології функціонального зонування',
                               'Виконуємо автовиправлення…', plan, finished)

    def apply_geometry_check(self, inputs, checked):
        s, dialog = self.session, self.dialog
        name = s.topology_layer
        grid = s.topology_grids[name]
        dialog.ready.setEnabled(False)
        dialog.auto_repair_button.setEnabled(False)
        try:
            layer = inputs[name]
            defects, changes, incomplete = checked
            if defects:
                message = 'Виявлено помилки топології, через які неможливо виконати міграцію. Виправте їх і натисніть «Перевірити».'
                if incomplete:
                    message += ' Перевірку проміжків буде виконано після виправлення геометрій.'
                dialog.show_defects(defects, message)
                if not layer.isEditable() and not layer.readOnly():
                    layer.startEditing()
                return
            dialog.show_defects([], 'Геометрія й топологія пройшли перевірку.')
            save_source = layer.isModified() or bool(changes)
            if name == NAMES[1]:
                if not s.check_land_use:
                    self.require_saved_inputs({NAMES[0]: inputs[NAMES[0]]})
                originals = {key: fresh(info) for key, info in s.infos.items()}
                baselines = {key: fingerprint(original) for key, original in originals.items()}
                if s.check_land_use and (inputs[NAMES[0]].isModified()
                                         or s.checked_use_fingerprint != baselines[NAMES[0]]):
                    self.start_topology_check(NAMES[0])
                    return
                rebuild = not s.layers or baselines != s.baselines or save_source or grid.pending
                if s.layers and rebuild:
                    text = ('Вихідні дані змінилися після узгодження. Почати узгодження заново з перевіреною геометрією? '
                            'Попередні правки узгодження буде відкинуто.')
                    if QMessageBox.question(dialog, 'Вихідні дані змінилися', text) != QMessageBox.Yes:
                        return
                if save_source:
                    originals.clear()
            if save_source:
                self.check_transaction_edits(layer)
            if changes:
                apply_grid(layer, changes, grid.size)
                grid.pending = True
            if layer.isModified():
                s.sources_changed = True
                dialog.geometry_status.setText('Зберігаємо правки поточного шару…')
                dialog.geometry_status.repaint()
                if not layer.commitChanges():
                    dialog.wait_for_projected_save(layer)
                    errors = '\n'.join(layer.commitErrors())
                    if errors:
                        message = ('QGIS не зберіг поточний шар. Усуньте причину помилки й повторіть збереження або '
                                   'натисніть «Перевірити».\n\n' + errors)
                    else:
                        message = ('QGIS ще не підтвердив збереження поточного шару. Дочекайтеся завершення '
                                   'вбудованої перевірки геометрії. Після збереження плагін повторить перевірку автоматично.')
                    dialog.geometry_status.setText(message)
                    return
            if grid.pending:
                grid.pending = False
                grid.applied = True
                dialog.update_grid_notice()
            if name == NAMES[0]:
                self.close_clean_input_edits({name: layer})
                s.checked_use_fingerprint = fingerprint(fresh(s.infos[name]))
                self.start_topology_check(NAMES[1])
                return
            if save_source:
                originals = {key: fresh(info) for key, info in s.infos.items()}
                baselines[name] = fingerprint(originals[name])
            self.close_clean_input_edits(inputs)
            if rebuild:
                work, pending, extras = {}, {}, {}
                for name, original in originals.items():
                    if not original.crs().isValid():
                        raise ValueError('Не визначено CRS: ' + name)
                    work[name], pending[name], extras[name] = migrate(original, name)
                s.layers, s.pending, s.extras = work, pending, extras
                s.initial_review_ids = {name: list(pending[name]) for name in NAMES}
                s.review_previous = False
            s.baselines = baselines
            s.geometry_checked = True
            s.phase = 2 if ZONES in s.layers else 1
            self.activate(inputs)
        except Exception as error:
            if self.session is s:
                dialog.geometry_status.setText(str(error))
            else:
                QMessageBox.warning(self.iface.mainWindow(), 'Міграцію не завершено', str(error))
        finally:
            if self.session is s and s.phase == 0 and dialog.geometry_task is None:
                dialog.ready.setEnabled(True)
                dialog.auto_repair_button.setEnabled(True)

    def choose_restoration_point(self, points, *, can_stop=False):
        options = ([None] if can_stop else []) + points
        if len(options) == 1:
            return True, options[0]
        labels = ['Завершити поточну підготовку або узгодження'] if can_stop else []
        for number, (backup, status, completed) in enumerate(points, 1):
            path = Path(backup.infos[NAMES[1]]['path'])
            scope = ', '.join(restore_names(status, completed))
            labels.append(f'{number}. {backup.date} · {scope} · {path.name}')
        selected, accepted = QInputDialog.getItem(self.iface.mainWindow(), 'Відкат міграції',
                                                  'Виберіть точку відновлення:', labels, 0, False)
        return accepted, options[labels.index(selected)] if accepted else None

    def choose_backups_to_delete(self, matches, title):
        dialog = QDialog(self.iface.mainWindow())
        dialog.setWindowTitle(title)
        dialog.setWindowIcon(QIcon(str(ROOT / 'icon.svg')))
        dialog.resize(580, 300)
        layout = QVBoxLayout(dialog)
        prompt = QLabel('Позначте резервні копії, які потрібно видалити.')
        layout.addWidget(prompt)
        backups = QListWidget()
        backups.setAccessibleName(prompt.text())
        layout.addWidget(backups, 1)
        items = []
        for number, (backup, _) in enumerate(matches, 1):
            path = Path(backup.infos[NAMES[1]]['path'])
            item = QListWidgetItem(f'{number}. {backup.date} · {path.name}', backups)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Unchecked)
            item.setToolTip(str(backup.folder))
            items.append(item)

        buttons = QDialogButtonBox()
        delete = buttons.addButton('Видалити…', QDialogButtonBox.AcceptRole)
        cancel = buttons.addButton('Скасувати', QDialogButtonBox.RejectRole)
        cancel.setDefault(True)
        delete.setEnabled(False)
        backups.itemChanged.connect(lambda _: delete.setEnabled(any(item.checkState() == Qt.Checked for item in items)))
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec_() != QDialog.Accepted:
            return []
        return [match for item, match in zip(items, matches) if item.checkState() == Qt.Checked]

    def delete_backup_from_menu(self):
        parent = self.iface.mainWindow()
        title = 'Видалення резервних копій'
        project = QgsProject.instance()
        layers = {name: [] for name in NAMES}
        for layer in project.mapLayers().values():
            if not isinstance(layer, QgsVectorLayer):
                continue
            try:
                info = source(layer)
            except ValueError:
                continue
            if info['name'] in layers:
                layers[info['name']].append(info)
        session = self.session
        active_folder = session.folder.resolve() if session is not None and not session.completed else None
        matches = restoration_points(project.fileName(), layers)
        available = [(backup, status) for backup, status in matches if backup.folder != active_folder]
        if not available:
            message = ('Резервна копія поточної сесії доступна для видалення після завершення або скасування міграції.'
                       if matches else 'Для відкритих вихідних шарів не знайдено резервної копії мігратора.')
            QMessageBox.information(parent, title, message)
            return
        selected = self.choose_backups_to_delete(available, title)
        if not selected:
            return
        if len(selected) == 1:
            backup, _ = selected[0]
            text = (f'Видалити резервну копію від {backup.date}?\n\n'
                    'Після видалення відкат із цієї копії стане недоступним.')
        else:
            text = (f'Видалити позначені резервні копії ({len(selected)})?\n\n'
                    'Після видалення відкат із цих копій стане недоступним.')
        if any(Session.checkpoint_files(backup.folder) for backup, _ in selected):
            text += '\nЗбережені сесії в позначених копіях також буде видалено.'
        if QMessageBox.question(parent, title, text) != QMessageBox.Yes:
            return
        deleted = 0
        failures = []
        for backup, status in selected:
            try:
                if not backup.verify(status=status):
                    raise ValueError('Резервна копія більше не відповідає проєкту.')
                backup.delete()
            except Exception as error:
                failures.append(f'{backup.date} · {backup.folder}\n{error}')
            else:
                deleted += 1
        result = f'Видалено резервних копій: {deleted}.'
        if failures:
            QMessageBox.warning(parent, title, result + '\n\nНе вдалося видалити:\n' + '\n\n'.join(failures))
        else:
            self.iface.messageBar().pushSuccess('Готово', result)

    def show_completed_migration(self, points):
        parent = self.iface.mainWindow()
        completed = ('Шари функціональних зон проєкту відповідають структурі, оновленій '
                     f'<a href="{STRUCTURE_ORDER}">наказом № 1776 від 25.08.2026</a> - міграція не потрібна.')
        if not points:
            QMessageBox.information(parent, 'Готово', completed + '<br>Резервну копію для цього проєкту не знайдено.')
            return
        backup = next((saved for saved, status, _ in points if status == 'completed'), points[0][0])
        restored = False
        while True:
            box = QtMessageBox(parent)
            box.setWindowTitle('Готово')
            box.setWindowIcon(QIcon(str(ROOT / 'icon.svg')))
            box.setIcon(QtMessageBox.Information)
            link = escape(QUrl.fromLocalFile(str(backup.folder)).toString(), quote=True)
            details = f'<br>Резервна копія від {backup.date}. <a href="{link}">Відкрити папку</a>.'
            box.setText(('Міграцію відкочено. Вихідні шари відновлено.' if restored else completed) + details)
            box.setTextInteractionFlags(Qt.TextBrowserInteraction)
            rollback = None if restored else box.addButton('Відкотити міграцію', QtMessageBox.ActionRole)
            delete = box.addButton('Видалити резервну копію', QtMessageBox.ActionRole)
            close = box.addButton('Закрити', QtMessageBox.RejectRole)
            box.setDefaultButton(close)
            box.setEscapeButton(close)
            box.exec_()
            clicked = box.clickedButton()
            if clicked is None or clicked == close:
                return
            try:
                if clicked == rollback:
                    accepted, point = self.choose_restoration_point(points)
                    if not accepted:
                        continue
                    selected, status, _ = point
                    text = (f'Відкотити міграцію з резервної копії від {selected.date}?\n\n'
                            'Буде відновлено вихідні шари, а створений шар «Функціональні зони» буде вилучено. '
                            'Зміни в цих шарах після міграції буде втрачено.\n\n' + str(selected.folder))
                    if QMessageBox.question(parent, 'Відкат міграції', text) == QMessageBox.Yes:
                        self.restore_migration(selected, status=status)
                        backup = selected
                        restored = True
                elif clicked == delete:
                    directories = '\n'.join(str(path) for path in sorted({backup.folder, *(p.parent for p in backup.copies.values())}))
                    text = (f'Видалити резервну копію від {backup.date}?\n\n{directories}\n\n'
                            'Після видалення відкат із цієї копії стане недоступним.')
                    if QMessageBox.question(parent, 'Видалення резервної копії', text) == QMessageBox.Yes:
                        backup.delete()
                        QMessageBox.information(parent, 'Готово', 'Резервну копію видалено.')
                        return
            except Exception as error:
                QMessageBox.warning(parent, 'Операцію не виконано', str(error))

    def rollback_from_menu(self):
        parent = self.iface.mainWindow()
        project = QgsProject.instance()
        session = self.session if self.session is not None and not self.session.completed else None
        try:
            if session is not None and session.writing:
                raise ValueError('Запис не завершився. Перевірте дані й резервні копії: ' + str(session.folder))
            active_ids = {info['id'] for info in session.infos.values()} if session is not None else None
            updated = {name: [] for name in (*NAMES, ZONES)}
            original = {name: [] for name in NAMES}
            for layer in project.mapLayers().values():
                if not isinstance(layer, QgsVectorLayer):
                    continue
                try:
                    info = source(layer)
                except ValueError:
                    continue
                name = info['name']
                if active_ids is not None and info['id'] not in active_ids:
                    continue
                if name in updated and has_new_structure(layer, name):
                    updated[name].append(info)
                elif name in original:
                    original[name].append(info)
            points = [(backup, status, True)
                      for backup, status in restoration_points(project.fileName(), updated, completed=True)]
            points.extend((backup, status, False)
                          for backup, status in restoration_points(project.fileName(), original))
            points.sort(key=lambda point: (point[0].folder.name, str(point[0].folder)), reverse=True)
            cancel_only = session is not None and not session.sources_changed
            if not points and not cancel_only:
                raise ValueError('Для відкритих вихідних шарів не знайдено резервної копії мігратора.')
            accepted, selected_point = self.choose_restoration_point(points, can_stop=cancel_only)
            if not accepted:
                return
            if selected_point is None:
                text = 'Завершити поточну підготовку або узгодження? Правки у вихідних шарах залишаться доступними.'
                if QMessageBox.question(parent, 'Відкат міграції', text) != QMessageBox.Yes:
                    return
                if session is not None:
                    self.cancel_migration(preserve_backup=True)
                    self.close_review(session)
                return

            backup, status, completed = selected_point
            names = ', '.join(restore_names(status, completed))
            text = f'Відновити з резервної копії від {backup.date} шари {names}?\n\n'
            if completed:
                text += 'Створений шар «Функціональні зони» буде вилучено. '
            text += 'Правки в цих шарах після створення резерву буде втрачено.\n\n' + str(backup.folder)
            if QMessageBox.question(parent, 'Відкат міграції', text) != QMessageBox.Yes:
                return
            if session is not None:
                self.cancel_migration(preserve_backup=True)
                self.close_review(session)
            self.restore_migration(backup, status=status, completed=completed)
            for saved, _, _ in points:
                if saved.infos == backup.infos:
                    old_session = Session(saved.folder)
                    old_session.infos = saved.infos
                    self.cleanup_completed_session(old_session)
            self.iface.messageBar().pushSuccess('Міграцію відкочено', 'Вихідні шари відновлено з резервної копії.')
        except Exception as error:
            QMessageBox.warning(parent, 'Відкат міграції', str(error))

    def close_review(self, session):
        if self.dialog is not None and self.dialog.session is session:
            self.dialog.cancel_geometry_task()
            self.dialog.stop_waiting_for_projected_save()
            self.dialog.clear_marker()
            self.dialog.hide()
            self.dialog.deleteLater()
            self.dialog = None

    def restore_migration(self, backup, *, status='completed', completed=True):
        project = QgsProject.instance()
        names = restore_names(status, completed)
        sources = {name: backup.infos[name] for name in names}
        if completed:
            sources[ZONES] = zone_source(backup.infos[NAMES[1]])
        targets = {name: [] for name in sources}
        for layer in project.mapLayers().values():
            if not isinstance(layer, QgsVectorLayer):
                continue
            try:
                info = source(layer)
            except ValueError:
                continue
            name = info['name']
            if name in sources and info['path'] == sources[name]['path']:
                if layer.isEditable() and (completed or info['id'] != sources[name]['id']):
                    raise ValueError('Завершіть редагування шару перед відкатом: ' + layer.name())
                targets[name].append((layer, info))
        if ((completed and not targets[ZONES]) or
                any(not any(info['id'] == backup.infos[name]['id'] for _, info in targets[name]) for name in names)):
            raise ValueError('Потрібні для відкату шари відсутні в проєкті.')
        for name in names:
            self.preflight(backup.infos[name], restoring=True)
        if not completed:
            if not backup.verify(status=status):
                raise ValueError('Резервна копія більше не відповідає поточній підготовці.')
            for name in names:
                for layer, _ in targets[name]:
                    if layer.isEditable() and not layer.rollBack():
                        raise ValueError('Не вдалося завершити редагування шару: ' + layer.name())

        released = []

        def release_geojson_zones():
            for layer, info in targets[ZONES]:
                style = QgsMapLayerStyle()
                style.readFromLayer(layer)
                released.append((layer, info, style))
                layer.setDataSource('MultiPolygon?crs=' + layer.crs().authid(), layer.name(), 'memory')

        try:
            backup.restore(release_geojson_zones, status=status, completed=completed)
        except Exception:
            for layer, info, style in released:
                layer.setDataSource(info['uri'], layer.name(), 'ogr')
                style.writeToLayer(layer)
            raise

        context = QgsReadWriteContext()
        context.setPathResolver(project.pathResolver())
        warnings = []
        for name in names:
            original = backup.original[name]
            for layer, info in targets[name]:
                subset = layer.subsetString()
                try:
                    original_name = original.firstChildElement('layername').text()
                    layer.setDataSource(info['uri'], original_name if info['id'] == backup.infos[name]['id'] else layer.name(), 'ogr')
                    if not layer.isValid():
                        raise ValueError('Шар не відкрився після відновлення.')
                    result = layer.readSymbology(original, '', context)
                    if not (result[0] if isinstance(result, tuple) else result):
                        raise ValueError('Не вдалося відновити оформлення шару.')
                    layer.setReadOnly(original.attribute('readOnly') == '1')
                    if subset and not layer.setSubsetString(subset):
                        layer.setSubsetString('')
                        warnings.append(layer.name() + ' - фільтр не підходить до відновлених полів.')
                    layer.triggerRepaint()
                except Exception as error:
                    warnings.append(layer.name() + ' - ' + str(error))
        removed = {info['id'] for _, info in targets.get(ZONES, ())}
        count = project.readNumEntry('Topol', '/testCount', 0)[0]
        for i in range(count):
            if any(project.readEntry('Topol', f'/layer{side}_{i}', '')[0] in removed for side in (1, 2)):
                project.writeEntry('Topol', f'/enabled_{i}', False)
        project.removeMapLayers(list(removed))
        project.setDirty(True)
        self.session = None
        if warnings:
            QMessageBox.warning(self.iface.mainWindow(), 'Шари відновлено',
                                'Перевірте налаштування шарів у проєкті.\n\n' + '\n'.join(warnings))

    def preflight(self, info, restoring=False):
        path = Path(info['path'])
        if not os.access(str(path), os.W_OK):
            raise ValueError('Немає доступу до запису: ' + str(path))
        if info['format'] == 'gpkg':
            with sqlite3.connect(path.as_uri() + '?mode=ro', uri=True) as db:
                if not restoring and db.execute('select 1 from sqlite_master where name=\'function_zones\'').fetchone():
                    raise ValueError('function_zones уже існує. Автоматичний перезапис вимкнено.')
                names = (*NAMES, ZONES) if restoring else NAMES
                for typ, name, table, sql in db.execute('select type,name,tbl_name,sql from sqlite_master where sql is not null'):
                    if not any(n in sql for n in names):
                        continue
                    standard = name.startswith(('rtree_', 'trigger_insert_feature_count_', 'trigger_delete_feature_count_'))
                    if typ in ('trigger', 'view') and not standard:
                        raise ValueError('Потрібне окреме узгодження нестандартної залежності: ' + name)
                for n in names:
                    for row in db.execute('pragma foreign_key_list("' + n + '")'):
                        raise ValueError('Знайдено зовнішній ключ цільового шару: ' + str(row))
                    indices = db.execute('select name from sqlite_master where type=\'index\' and tbl_name=?', (n,)).fetchall()
                    if indices:
                        raise ValueError('Потрібне узгодження додаткових індексів шару: ' + str(indices))
                for (table,) in db.execute('select name from sqlite_master where type=\'table\'').fetchall():
                    safe = table.replace('"', '""')
                    for row in db.execute('pragma foreign_key_list("' + safe + '")'):
                        if row[2] in names:
                            raise ValueError('Знайдено зовнішній ключ до цільового шару: ' + table)
        elif not restoring and (path.parent / 'function_zones.geojson').exists():
            raise ValueError('Файл function_zones.geojson уже існує.')

    def activate(self, inputs):
        project = QgsProject.instance()
        s = self.session
        dialog = self.dialog if self.dialog is not None and self.dialog.session is s else None
        self.detach_previews(layer for layer in project.mapLayers().values()
                             if layer.customProperty('fz_migrator/session', '') == str(s.folder))
        if not s.geometry_checked:
            # Старі сесії могли зберігатися до появи перевірки всього покриття.
            for layer in inputs.values():
                layer.setReadOnly(s.original_readonly.get(layer.id(), layer.readOnly()))
            self.open_geometry_review()
            return
        try:
            for layer in inputs.values():
                previous = s.original_readonly.setdefault(layer.id(), layer.readOnly())
                self.locked[layer.id()] = (layer, previous)
                if not layer.setReadOnly(True):
                    raise ValueError('Не вдалося заблокувати вихідний шар: ' + layer.name())
            for name, layer in s.layers.items():
                self.prepare_preview(name, layer)
            if not s.review_previous and not any(s.pending.get(n) for n in NAMES) and s.phase == 1:
                self.finish_phase()
            if s.phase == 2 and not s.pending.get('function_zones'):
                self.finish_phase()
                self.close_review(s)
                return
        except Exception:
            if not s.completed and not s.writing:
                if dialog is not None:
                    dialog.discard_view()
                self.detach_previews(s.layers.values())
                for layer, previous in self.locked.values():
                    if not sip.isdeleted(layer):
                        layer.setReadOnly(previous)
                self.locked.clear()
                self.restore_input_visibility(s)
                self.close_review(s)
                self.session = None
            raise
        if s.phase == 1:
            s.first_stage_seen = True
        if dialog is None:
            self.dialog = ReviewDialog(self)
            self.dialog.show()
        else:
            dialog.refresh()

    def prepare_preview(self, name, layer):
        apply_layer_style(layer, name)
        layer.setName('Узгодження: ' + SCHEMA['classes'][name]['alias'])
        layer.setCustomProperty('fz_migrator/session', str(self.session.folder))
        QgsProject.instance().addMapLayer(layer)
        if not layer.isEditable():
            layer.startEditing()

    def cancel_migration(self, *, preserve_backup=False):
        """Прибрати робочу сесію та зберегти резерви, якщо вони ще потрібні."""
        session = self.session
        if session is None or session.completed:
            return
        if session.writing:
            raise ValueError('Триває запис. Скасування зараз недоступне.')
        if preserve_backup:
            session.cleanup_service_json()
        session.cancelling = True
        if self.dialog is not None and self.dialog.session is session:
            self.dialog.cancel_geometry_task()
            self.dialog.stop_waiting_for_projected_save()
            self.dialog.clear_marker()
            self.dialog.discard_view()
        self.detach_previews(session.layers.values())
        session.layers.clear()
        for layer, previous in self.locked.values():
            if not sip.isdeleted(layer):
                layer.setReadOnly(previous)
        self.locked.clear()
        self.restore_input_visibility(session)
        if not preserve_backup:
            session.cleanup_cancelled_session()
        session.completed = True
        self.session = None

    def previous_stage(self):
        s = self.session
        if s.phase == 1:
            self.detach_previews(s.layers.values(), keep=True)
            for layer, previous in self.locked.values():
                if not sip.isdeleted(layer):
                    layer.setReadOnly(previous)
            self.locked.clear()
            s.phase = 0
            s.geometry_checked = False
            s.topology_layer = NAMES[0] if s.check_land_use else NAMES[1]
            return
        s.recover_initial_review_ids()
        layer = s.layers.pop('function_zones')
        self.detach_previews([layer])
        s.pending.pop('function_zones', None)
        s.extras.pop('function_zones', None)
        s.phase = 1
        s.review_previous = True
        for name in NAMES:
            s.layers[name].setReadOnly(False)
            if not s.layers[name].isEditable():
                s.layers[name].startEditing()

    def finish_phase(self):
        s = self.session
        s.verify_sources()
        for name, info in s.infos.items():
            if QgsProject.instance().mapLayer(info['id']) is None:
                raise ValueError('Вихідний шар вилучено з проєкту: ' + name + '. Поверніть його перед завершенням.')
        if s.phase == 1:
            for name in NAMES:
                if s.layers[name].isEditable() and not s.layers[name].commitChanges():
                    raise ValueError('Не вдалося завершити редагування робочого шару')
            try:
                built = zones(s.layers[NAMES[1]], s.extras[NAMES[1]])
            except Exception:
                for name in NAMES:
                    s.layers[name].startEditing()
                raise
            s.phase = 2
            s.review_previous = False
            s.layers['function_zones'], s.pending['function_zones'], s.extras['function_zones'] = built
            self.prepare_preview('function_zones', s.layers['function_zones'])
            for name in NAMES:
                s.layers[name].setReadOnly(True)
            return
        names = (*NAMES, 'function_zones')
        editing = [name for name in names if s.layers[name].isEditable()]
        for name in names:
            synchronize_classes(s.layers[name])
            configure_metric_fields(s.layers[name])
            if s.layers[name].isEditable() and not s.layers[name].commitChanges():
                raise ValueError('Не вдалося завершити редагування робочого шару')
        outputs = {}
        for name in names:
            info = s.infos.get(name, s.infos[NAMES[1]])
            path = info['path'] if info['format'] == 'gpkg' or name != 'function_zones' else str(Path(info['path']).parent / 'function_zones.geojson')
            outputs.setdefault(path, []).append(name)
        rollback = []
        sources_already_changed = s.sources_changed
        s.writing = True
        try:
            for path, group in outputs.items():
                gpkg = Path(path).suffix.lower() == '.gpkg'
                import uuid
                stage = s.folder / ('stage_' + uuid.uuid4().hex + ('.gpkg' if gpkg else '.geojson'))
                for name in group:
                    write_layer(s.layers[name], stage, name, 'GPKG' if gpkg else 'GeoJSON')
                previous = s.folder / ('before_phase%d_' % s.phase + str(len(rollback)) + Path(path).suffix)
                existed = Path(path).exists()
                if existed:
                    backup_file(path, previous)
                rollback.append((path, previous, existed, gpkg))
                if gpkg:
                    s.sources_changed = True
                    import_gpkg(path, stage, group)
                else:
                    s.sources_changed = True
                    replace_json(stage, path)
            project_path = QgsProject.instance().fileName()
            if project_path and BACKUP_STAMP.fullmatch(s.folder.name):
                backup = MigrationBackup(project_path, s.infos, s.folder.name)
                if backup.folder == s.folder.resolve() and backup.project_copy.is_file():
                    backup.record('completed')
        except Exception:
            for path, previous, existed, gpkg in reversed(rollback):
                if existed:
                    if gpkg:
                        with sqlite3.connect(str(previous)) as src, sqlite3.connect(path) as dst:
                            src.backup(dst)
                    else:
                        replace_json(previous, path)
                elif Path(path).exists():
                    Path(path).unlink()
            for name in editing:
                s.layers[name].startEditing()
            s.verify_sources()
            s.sources_changed = sources_already_changed
            s.writing = False
            raise
        # Після запису даних жодна помилка налаштування не запускає їх повторний запис.
        s.completed = True
        s.writing = False
        if self.dialog is not None and self.dialog.session is s:
            self.dialog.discard_view()
            self.dialog.accept()
        warnings = []
        project = QgsProject.instance()
        for name in names:
            path = next(p for p, group in outputs.items() if name in group)
            try:
                if name in s.infos:
                    info = s.infos[name]
                    original = project.mapLayer(info['id'])
                    original.setDataSource(info['uri'], SCHEMA['classes'][name]['alias'], 'ogr')
                    original.setReadOnly(True)
                else:
                    uri = path + '|layername=' + name if Path(path).suffix.lower() == '.gpkg' else path
                    original = QgsVectorLayer(uri, SCHEMA['classes'][name]['alias'], 'ogr')
                    project.addMapLayer(original)
                    self.position_zones(original)
                apply_layer_style(original, name)
                original.triggerRepaint()
            except Exception as error:
                warnings.append(name + ': ' + str(error))
        self.detach_previews(s.layers.values())
        for layer, previous in self.locked.values():
            if not sip.isdeleted(layer):
                layer.setReadOnly(previous)
        self.locked.clear()
        self.restore_input_visibility(s)
        try:
            self.topology()
        except Exception as error:
            warnings.append('Налаштування топології: ' + str(error))
        self.cleanup_completed_session(s)
        text = ('Перевірте результати міграції.<br>Резервні копії знаходяться '
                '<a href="' + escape(QUrl.fromLocalFile(str(s.folder)).toString(), quote=True) + '"><b>в папці</b></a>.')
        if warnings:
            text += '<br><br>Дані збережені, але не всі налаштування застосовані:<br>' + '<br>'.join(escape(w) for w in warnings)
            QMessageBox.warning(self.iface.mainWindow(), 'Дані міграції збережено', text)
        else:
            QMessageBox.information(self.iface.mainWindow(), 'Міграцію завершено', text)

    def position_zones(self, layer):
        root = QgsProject.instance().layerTreeRoot()
        nodes = [n for n in root.findLayers() if n.layerId() in {i['id'] for i in self.session.infos.values()}]
        target = root.findLayer(layer.id())
        if not nodes or target is None:
            return
        anchor = nodes[0]
        parent = anchor.parent()
        clone = target.clone()
        parent.insertChildNode(parent.children().index(anchor), clone)
        target.parent().removeChildNode(target)

    def cleanup_completed_session(self, session, attempt=0):
        try:
            session.cleanup_service_json()
        except OSError as error:
            if attempt < 5:
                QTimer.singleShot(500 * (attempt + 1), lambda: self.cleanup_completed_session(session, attempt + 1))
            else:
                from qgis.core import QgsMessageLog, Qgis
                QgsMessageLog.logMessage('Дані міграції збережено - службовий файл поки зайнятий: ' + str(error), 'Мігратор функціонального зонування', Qgis.Warning)

    def topology(self):
        from qgis.core import QgsGeometryOptions
        project = QgsProject.instance()
        for layer in project.mapLayers().values():
            if not isinstance(layer, QgsVectorLayer):
                continue
            try:
                name = source(layer)['name']
            except ValueError:
                continue
            if name not in (NAMES[1], ZONES):
                continue
            layer.geometryOptions().setGeometryChecks(['QgsIsValidCheck', 'QgsGeometryOverlapCheck', 'QgsGeometryGapCheck', 'QgsGeometryMissingVertexCheck'])
        # Правила Topology Checker прив’язуємо до чинних ID, зберігаючи сторонні записи.
        count = project.readNumEntry('Topol', '/testCount', 0)[0]
        targets = {}
        for layer in project.mapLayers().values():
            if isinstance(layer, QgsVectorLayer):
                try:
                    n = source(layer)['name']
                    if n in (NAMES[1], ZONES):
                        targets[n] = layer.id()
                except ValueError:
                    pass
        existing = set()
        for i in range(count):
            old = project.readEntry('Topol', '/layer1_' + str(i), '')[0]
            for name, actual in targets.items():
                if old.startswith(name + '_'):
                    project.writeEntry('Topol', '/layer1_' + str(i), actual)
                    existing.add((actual, project.readEntry('Topol', '/testname_' + str(i), '')[0]))
        for name, actual in targets.items():
            for rule in ('must not overlap', 'must not have gaps'):
                if (actual, rule) in existing:
                    continue
                project.writeEntry('Topol', '/layer1_' + str(count), actual)
                project.writeEntry('Topol', '/layer2_' + str(count), 'No layer')
                project.writeEntry('Topol', '/testname_' + str(count), rule)
                project.writeEntry('Topol', '/enabled_' + str(count), True)
                count += 1
        project.writeEntry('Topol', '/testCount', count)
