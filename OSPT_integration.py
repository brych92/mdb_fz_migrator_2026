# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 Stepan Brych

"""Embeddable OSPT integration. API 1, implementation 12.

Copy this file and the adjacent OSPT_integration media directory into a
plugin. See docs/OSPT_integration.md. Only qgis.PyQt is required.

The main-window state is deliberately made of plain dictionaries: separately
imported copies share it without class-identity checks. Facades always resolve
the current controller. Qt originals remain owned by their plugins.
"""

import math
import random
import time
from pathlib import Path
from urllib.parse import quote

from qgis.PyQt import sip
from qgis.PyQt.QtCore import (
    QObject, QEvent, Qt, QSettings, QTimer, QUrl, QRect, QVariantAnimation, pyqtSignal,
)
from qgis.PyQt.QtGui import QIcon, QDesktopServices, QCursor, QPainter, QColor, QPen
from qgis.PyQt.QtWidgets import (
    QApplication, QMenu, QToolBar, QToolButton, QWidgetAction, QWidget,
    QDialog, QVBoxLayout, QHBoxLayout, QGridLayout, QScrollArea, QLabel, QCheckBox,
    QPushButton, QStyle, QStyleOptionToolButton,
)
from qgis.core import QgsApplication, QgsMessageLog, Qgis

try:
    from qgis.PyQt.QtGui import QAction
except ImportError:
    from qgis.PyQt.QtWidgets import QAction


API_VERSION = 1
IMPLEMENTATION_VERSION = 12
CAPABILITIES = frozenset((
    "actions", "menus", "lazy_menus", "widgets", "widget_adapter",
    "visibility", "settings", "handover_v1", "legacy_mirrors",
))
MENU_OBJECT_NAME = "ospt_menu"
TOOLBAR_OBJECT_NAME = "ospt_toolbar"
LEGACY_MENU_OBJECT_NAME = "ua_spt_menu"
LEGACY_TOOLBAR_OBJECT_NAME = "ua_spt_panel"
ASSET_DIRECTORY = Path(__file__).resolve().parent / "OSPT_integration"
STATE_ATTRIBUTE = "_ospt_integration_state_v1"
SETTINGS_PREFIX = "OSPT/toolbar/v1/"


def _alive(obj):
    return obj is not None and not sip.isdeleted(obj)


def _uk():
    return str(QgsApplication.locale()).strip().lower().startswith("uk")


def _text(uk, en):
    return uk if _uk() else en


def _full_name():
    return _text("Відкриті інструменти просторового планування в Україні",
                 "Open Spatial Planning Tools in Ukraine")


def _menu_title():
    return _text("Плагіни OSPT", "OSPT Plugins")


def _toolbar_title():
    return _text("🚀 Панель OSPT", "🚀 OSPT Toolbar")


def _url(support=False):
    language = "" if _uk() else "en/"
    page = "support-us/" if support else ""
    return f"https://ospt.in.ua/{language}{page}?utm_source=qgis_ospt_plugin"


def _log(message):
    QgsMessageLog.logMessage(str(message), "OSPT", Qgis.Warning)


def _bool(value):
    return str(value).lower() not in ("false", "0", "no", "none", "")


def _key(plugin_id, item_id):
    return "items/" + quote(plugin_id, safe="") + "/" + quote(item_id, safe="")


class _SharedState:
    """Keep a Python object in a C++ QVariant without dict/list conversion."""

    def __init__(self, state):
        self.state = state


def _state(iface):
    window = iface.mainWindow()
    shared = window.property(STATE_ATTRIBUTE)
    if shared is not None:
        if not hasattr(shared, "state") or not isinstance(shared.state, dict):
            _log("Unrecognized OSPT window state; existing interface retained.")
            raise RuntimeError("Incompatible OSPT window state")
        return shared.state
    state = getattr(window, STATE_ATTRIBUTE, None)
    if state is None:
        state = dict(api_version=API_VERSION, controller=None, clients={},
                     items={}, serial=0, support_count=0, support_last=None,
                     support_inside=False, session_visibility={})
    # Real QgisInterface may return a transient SIP wrapper. A Python attribute
    # alone can disappear when that wrapper is collected between calls.
    # QVariant holds _SharedState as PyQt_PyObject on the actual C++ main window.
    window.setProperty(STATE_ATTRIBUTE, _SharedState(state))
    setattr(window, STATE_ATTRIBUTE, state)  # introspection/older API-1 copies
    return state


def _controller(iface):
    """Resolve, reuse, upgrade, or fail closed without touching unknown UI."""
    state = _state(iface)
    if state.get("api_version") != API_VERSION:
        message = "Incompatible OSPT controller API; existing interface retained."
        _log(message)
        raise RuntimeError(message)
    old = state.get("controller")
    if old is None:
        containers = [a.menu() for a in iface.pluginMenu().actions()
                      if a.menu() and a.menu().objectName() in (MENU_OBJECT_NAME, LEGACY_MENU_OBJECT_NAME)]
        containers += [t for t in iface.mainWindow().findChildren(QToolBar)
                       if t.objectName() in (TOOLBAR_OBJECT_NAME, LEGACY_TOOLBAR_OBJECT_NAME)]
        for container in containers:
            contract = container.property("ospt_api_version")
            if contract is not None:
                # Versioned containers without their controller cannot be safely
                # adopted as legacy UI, regardless of their visible title.
                _log("OSPT versioned UI has no reachable controller; interface retained.")
                raise RuntimeError("OSPT controller unavailable for versioned interface")
    if old is not None:
        if getattr(old, "api_version", None) != API_VERSION:
            _log("Unknown OSPT controller contract; existing interface retained.")
            raise RuntimeError("Incompatible OSPT controller contract")
        if old.implementation_version >= IMPLEMENTATION_VERSION:
            return old
        # This explicitly versioned handover is the only supported upgrade path.
        if "handover_v1" not in old.capabilities:
            _log("OSPT controller cannot transfer its registry; upgrade skipped.")
            return old
        candidate = _Controller(iface, state)
        toolbar_hidden = old.toolbar.isHidden() if _alive(old.toolbar) else True
        menu_visible = old.menu.menuAction().isVisible() if _alive(old.menu) else True
        old.suspend()
        try:
            candidate._restore_legacy_sources(old)
            candidate.activate()
        except Exception:
            candidate.suspend()
            candidate.discard_created_ui()
            candidate.dispose()
            old.activate()
            old.toolbar.setVisible(not toolbar_hidden)
            old.menu.menuAction().setVisible(menu_visible)
            _log("OSPT upgrade failed; previous controller restored.")
            raise
        state["controller"] = candidate
        old.dispose()
        candidate.availabilityChanged.emit()
        return candidate
    candidate = _Controller(iface, state)
    try:
        candidate.activate()
    except Exception:
        candidate.suspend()
        candidate.discard_created_ui()
        candidate.dispose()
        raise
    state["controller"] = candidate
    return candidate


class _HeartButton(QToolButton):
    """Paint a double heartbeat inside the button's unchanged layout bounds."""

    def __init__(self, parent):
        super().__init__(parent)
        self.pulse = 0.0

    def paintEvent(self, event):
        if not self.pulse:
            super().paintEvent(event)
            return
        option = QStyleOptionToolButton()
        self.initStyleOption(option)
        icon = QIcon(option.icon)
        icon_only = option.toolButtonStyle == Qt.ToolButtonIconOnly
        if not icon_only:
            super().paintEvent(event)
        option.icon = QIcon()
        option.text = ""
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        if icon_only:
            self.style().drawComplexControl(QStyle.CC_ToolButton, option, painter, self)
        color = QColor("#ed5674")
        color.setAlphaF(0.42 * self.pulse)
        painter.setBrush(color)
        border = QColor("#ed5674")
        border.setAlphaF(0.85 * self.pulse)
        painter.setPen(QPen(border, 1.4))
        painter.drawRoundedRect(self.rect().adjusted(1, 1, -2, -2), 5, 5)
        if not icon_only:
            return
        # Transform only the painting, never the widget/action or toolbar layout.
        angle = 10 * math.sin(self.pulse * 2 * math.pi)
        rotation_extent = abs(math.cos(math.radians(angle))) + abs(math.sin(math.radians(angle)))
        size = min(option.iconSize.width(), option.iconSize.height()) * (1 + 0.22 * self.pulse)
        size = max(1, int(min(size, (min(self.width(), self.height()) - 2) / rotation_extent)))
        painter.translate(self.width() / 2, self.height() / 2)
        painter.rotate(angle)
        icon.paint(painter, QRect(-size // 2, -size // 2, size, size),
                   Qt.AlignCenter, QIcon.Normal if self.isEnabled() else QIcon.Disabled)


class _WidgetPresentation(QWidgetAction):
    """Retain widgets when hidden; release originals only on final removal."""

    def __init__(self, controller, record):
        super().__init__(controller)
        self.record = record
        self.instances = []

    def createWidget(self, parent):
        record = self.record
        adapter = record.get("adapter")
        if adapter:
            widget = adapter.create(parent)
            if "widget_state" in record:
                adapter.restore(widget, record["widget_state"])
        else:
            original = record["widget_action"]
            widget = original.defaultWidget()
            if widget is not None:
                # PyQt5 requestWidget() invalidates the caller's Python wrapper
                # even for a retained defaultWidget. Borrow it directly instead.
                widget.setParent(parent)
                record["borrowed_default"] = True
            else:
                widget = original.requestWidget(parent)
        if widget is not None:
            self.instances.append(widget)
        return widget

    def deleteWidget(self, widget):
        if widget in self.instances:
            self.instances.remove(widget)
        if not _alive(widget):
            return
        record = self.record
        adapter = record.get("adapter")
        if adapter:
            record["widget_state"] = adapter.save(widget)
            adapter.release(widget)
        elif record.get("borrowed_default"):
            widget.hide()
            widget.setParent(None)
        elif _alive(record.get("widget_action")):
            record["widget_action"].releaseWidget(widget)


class _SettingsDialog(QDialog):
    def __init__(self, controller):
        super().__init__(controller.window)
        self.controller = controller
        self.setObjectName("ospt_toolbar_settings")
        self.setWindowTitle(_text("Налаштування панелі OSPT", "OSPT toolbar settings"))
        self.resize(620, 420)
        layout = QVBoxLayout(self)
        label = QLabel(_text(
            "Налаштуйте видимість елементів панелі OSPT",
            "Set visibility of OSPT toolbar elements"))
        label.setWordWrap(True)
        layout.addWidget(label)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        layout.addWidget(self.scroll)
        buttons = QHBoxLayout()
        for text, callback in (
            (_text("Показати всі", "Show all"), lambda: controller.reset_visibility(False)),
            (_text("Відновити стандартну видимість", "Restore default visibility"),
             lambda: controller.reset_visibility(True)),
            (_text("Закрити", "Close"), self.close),
        ):
            button = QPushButton(text)
            button.clicked.connect(callback)
            buttons.addWidget(button)
        layout.addLayout(buttons)
        self.rebuild()

    def rebuild(self):
        entries = []
        for record in self.controller.toolbar_records():
            action = self.controller._display_action(record)
            label = action.text().replace("&", "") or action.toolTip()
            if not label and record["kind"] == "widget":
                source = record.get("widget_action")
                widget = source.defaultWidget() if _alive(source) else None
                if _alive(widget):
                    label = widget.accessibleName() or widget.toolTip() or widget.objectName()
                    if not label and isinstance(widget, QToolButton):
                        label = widget.text()
                label = label or _text("Віджет", "Widget")
            if record["kind"] == "separator":
                label = _text("Розділювач", "Separator")
            entries.append((record, action, label, self.controller.user_visible(record)))
        signature = tuple((r["key"], r["kind"], label, a.toolTip(), a.icon().cacheKey(), checked)
                          for r, a, label, checked in entries)
        if signature == getattr(self, "_signature", None):
            return
        self._signature = signature
        # Preserve keyboard focus across coalesced updates.
        focus = QApplication.focusWidget()
        focus_id = focus.objectName() if focus is not None else ""
        scroll_position = self.scroll.verticalScrollBar().value()
        contents = QWidget()
        rows = QGridLayout(contents)
        rows.setColumnStretch(1, 1)
        rows.setHorizontalSpacing(12)
        rows.setVerticalSpacing(8)
        for index, (record, action, label, checked) in enumerate(entries):
            preview = QLabel()
            preview.setAlignment(Qt.AlignCenter)
            preview.setFixedSize(28, 28)
            if not action.icon().isNull():
                preview.setPixmap(action.icon().pixmap(24, 24))
            else:
                fallback = QStyle.SP_FileDialogDetailedView if record["kind"] == "widget" else QStyle.SP_FileIcon
                if record["kind"] == "separator":
                    preview.setText("│")
                else:
                    preview.setPixmap(self.style().standardIcon(fallback).pixmap(24, 24))
            preview.setToolTip(action.toolTip() or label)
            name = QLabel(label)
            name.setWordWrap(True)
            name.setTextFormat(Qt.PlainText)
            name.setToolTip(action.toolTip() or label)
            checkbox = QCheckBox()
            checkbox.setObjectName("visible:" + record["key"])
            checkbox.setAccessibleName(label)
            checkbox.setToolTip(_text("Показувати на панелі: ", "Show on toolbar: ") + label)
            checkbox.setChecked(checked)
            checkbox.toggled.connect(
                lambda checked, r=record: self.controller.set_visible(r, checked))
            name.setBuddy(checkbox)
            rows.addWidget(preview, index, 0)
            rows.addWidget(name, index, 1)
            rows.addWidget(checkbox, index, 2, Qt.AlignCenter)
        rows.setRowStretch(rows.rowCount(), 1)
        previous = self.scroll.takeWidget()
        self.scroll.setWidget(contents)
        if previous:
            previous.deleteLater()
        self.scroll.verticalScrollBar().setValue(scroll_position)
        if focus_id:
            replacement = contents.findChild(QCheckBox, focus_id)
            if replacement:
                replacement.setFocus()


class _Controller(QObject):
    api_version = API_VERSION
    implementation_version = IMPLEMENTATION_VERSION
    capabilities = CAPABILITIES
    registryChanged = pyqtSignal()
    settingsChanged = pyqtSignal()
    availabilityChanged = pyqtSignal()

    def __init__(self, iface, state):
        super().__init__(iface.mainWindow())
        self.iface, self.window, self.state = iface, iface.mainWindow(), state
        self.menu = self.toolbar = self.dialog = None
        self.created_menu = self.created_toolbar = False
        self.active = False
        self.rebuilding = False
        self.connections = []
        self.record_connections = {}
        self.watched = []
        self.views = {}
        self.groups = {}
        self.services = []
        self.managed_menu_actions = []
        self.managed_toolbar_actions = []
        self.settings = QSettings()
        self.random = random.random
        self.clock = time.monotonic
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.refresh)
        self.animation = QVariantAnimation(self)
        self.animation.setDuration(3000)
        self.animation.setStartValue(0.0)
        self.animation.setKeyValueAt(0.18, 1.0)
        self.animation.setKeyValueAt(0.36, 0.12)
        self.animation.setKeyValueAt(0.54, 0.9)
        self.animation.setEndValue(0.0)
        self.animation.valueChanged.connect(self._pulse)
        self.animation.finished.connect(self.stop_effect)
        self.heart_button = None

    def _connect(self, signal, slot, owner=None):
        signal.connect(slot)
        self.connections.append((signal, slot, owner))

    def _watch(self, obj):
        if _alive(obj) and obj not in self.watched:
            obj.installEventFilter(self)
            self.watched.append(obj)
            self._connect(obj.objectNameChanged, self.schedule, obj)
            self._connect(obj.destroyed, self.schedule, obj)

    def activate(self):
        if self.active:
            return
        self.active = True
        completed = getattr(self.iface, "initializationCompleted", None)
        # QGIS restores toolbar visibility during its first showEvent, after
        # plugins initialize. Keep readiness in the shared state so a controller
        # handover during that first show cannot mistake it for completed startup.
        if "initialization_completed" not in self.state:
            self.state["initialization_completed"] = (
                completed is None or self.window.isVisible())
        if completed is not None and not self.state["initialization_completed"]:
            self._connect(completed, self._initialization_completed,
                          self.iface if isinstance(self.iface, QObject) else None)
        # Use actual plugin root menuActions as well as objectName lookup.
        root = self.iface.pluginMenu()
        self.root_menu = root
        candidates = [a.menu() for a in root.actions()
                      if a.menu() and a.menu().objectName() == MENU_OBJECT_NAME]
        self.menu = next((m for m in candidates if m.property("ospt_api_version") == API_VERSION),
                         candidates[0] if candidates else None)
        if self.menu is None:
            self.menu = self.window.findChild(QMenu, MENU_OBJECT_NAME)
        if self.menu is None:
            self.menu = QMenu(_menu_title(), self.window)
            self.menu.setObjectName(MENU_OBJECT_NAME)
            self.created_menu = True
        if self.menu.menuAction() not in root.actions():
            root.addMenu(self.menu)
        self.managed_menu_actions = list(self.menu.actions())
        self.menu.setTitle(_menu_title())
        self.menu.setToolTip(_full_name())
        self.menu.setToolTipsVisible(True)
        icon_path = ASSET_DIRECTORY / "OSPT_icon.png"
        if icon_path.exists():
            self.menu.setIcon(QIcon(str(icon_path)))
        self.toolbar = self.window.findChild(QToolBar, TOOLBAR_OBJECT_NAME)
        if self.toolbar is None:
            self.toolbar = self.iface.addToolBar(_toolbar_title())
            self.toolbar.setObjectName(TOOLBAR_OBJECT_NAME)
            self.created_toolbar = True
        self.toolbar.setWindowTitle(_toolbar_title())
        self.toolbar.setToolTip(_full_name())
        migrated_toolbar = getattr(self, "migrated_toolbar", None)
        if migrated_toolbar:
            area, icon_size, button_style = migrated_toolbar
            self.window.addToolBar(area, self.toolbar)
            self.toolbar.setIconSize(icon_size)
            self.toolbar.setToolButtonStyle(button_style)
        self._create_services()
        self._connect(self.menu.aboutToShow, self.refresh, self.menu)
        self._watch(root)
        self._watch(self.menu)
        self._watch(self.toolbar)
        self._watch(self.window)
        for record in list(self.state["items"].values()):
            self._bind(record)
        self.refresh()
        for container in (self.menu, self.toolbar):
            container.setProperty("ospt_api_version", self.api_version)
            container.setProperty("ospt_implementation_version", self.implementation_version)

    def _initialization_completed(self):
        if self.state["initialization_completed"]:
            return
        self.state["initialization_completed"] = True
        # Older copies may have marked a toolbar before QGIS restored its state.
        # At this startup boundary hide all sources once, including those marks.
        for toolbar in self._legacy_containers()[1]:
            toolbar.hide()
        self.refresh()

    def _restore_legacy_sources(self, old):
        """Return implementation 1-7's borrowed actions to native containers."""
        if getattr(old, "implementation_version", 0) >= 8:
            return
        root = self.iface.pluginMenu()
        menu, toolbar = old.menu, old.toolbar
        if not _alive(menu) or menu.objectName() != LEGACY_MENU_OBJECT_NAME:
            return
        if _alive(toolbar):
            self.migrated_toolbar = (self.window.toolBarArea(toolbar), toolbar.iconSize(),
                                     toolbar.toolButtonStyle())
            toolbar.setProperty("ospt_mirror_hidden_once", None)
        aliases = [a.menu() for a in root.actions() if a.menu()
                   and a.menu().property("ospt_legacy_direct_alias")]
        if aliases:
            menu.setTitle(aliases[0].title())
        for container in (menu, toolbar):
            if _alive(container):
                container.setProperty("ospt_api_version", None)
                container.setProperty("ospt_implementation_version", None)
        # The old direct alias was a synthetic duplicate. Consolidate it into
        # the original menu, whose identity old direct callers still retain.
        for alias in aliases:
            for action in alias.actions():
                menu.addAction(action)
            root.removeAction(alias.menuAction())
        records = sorted(self.state["items"].values(), key=lambda r: r["order"])
        for record in records:
            if not record.get("external") or not _alive(record["action"]):
                continue
            if record.get("in_menu"):
                sources = record.get("legacy_sources", [])
                if not any(_alive(s) and s not in aliases and s.menuAction() in root.actions()
                           for s in sources):
                    menu.addAction(record["action"])
            record.pop("legacy_owners", None)
        if _alive(toolbar):
            for record in sorted(records, key=lambda r: r.get("toolbar_order", r["order"])):
                if record.get("external") and record["toolbar"]:
                    original = record.get("widget_action") or record["action"]
                    if _alive(original):
                        toolbar.addAction(original)

    @staticmethod
    def _record_menu(record):
        menu = record.get("source_menu")
        return menu if _alive(menu) else record["action"].menu()

    @staticmethod
    def _display_action(record):
        action = record.get("presentation_action")
        return action if _alive(action) else record["action"]

    def _legacy_containers(self):
        """Discover sources even when they are created after this controller."""
        menus, toolbars = [], []
        for root_action in self.root_menu.actions():
            menu = root_action.menu()
            if menu is None or menu is self.menu:
                continue
            self._watch(menu)
            if (menu.objectName() == LEGACY_MENU_OBJECT_NAME
                    or menu.property("ospt_legacy_alias")):
                if menu.property("ospt_api_version") is not None:
                    continue
                menus.append(menu)
                # Keep the native name, parent, contents, and menuAction intact.
                root_action.setVisible(False)
        for toolbar in self.window.findChildren(QToolBar):
            if toolbar is self.toolbar:
                continue
            self._watch(toolbar)
            if toolbar.objectName() != LEGACY_TOOLBAR_OBJECT_NAME:
                continue
            if toolbar.property("ospt_api_version") is not None:
                continue
            toolbars.append(toolbar)
            if (self.state["initialization_completed"]
                    and not toolbar.property("ospt_mirror_hidden_once")):
                toolbar.setProperty("ospt_mirror_hidden_once", True)
                toolbar.hide()
        return menus, toolbars

    def _adopt_legacy(self):
        """Mirror native source membership; never detach originals from it."""
        menus, toolbars = self._legacy_containers()
        menu_sources, toolbar_sources = {}, {}
        for menu in menus:
            for action in menu.actions():
                if action.objectName() != "ua_spt_menu_anchor":
                    menu_sources.setdefault(action, []).append(menu)
        for toolbar in toolbars:
            for action in toolbar.actions():
                toolbar_sources.setdefault(action, []).append(toolbar)
        originals = {r["action"]: r for r in self.state["items"].values() if r.get("external")}
        candidates = list(menu_sources) + [a for a in toolbar_sources if a not in menu_sources]
        changed = False
        for action in candidates:
            if not _alive(action):
                continue
            record = originals.get(action)
            if record is None:
                self.state["serial"] += 1
                item_id = "legacy:%s" % self.state["serial"]
                key = _key("__legacy__", item_id)
                record = dict(key=key, plugin_id="__legacy__", item_id=item_id,
                              parent=None, action=action, kind="action", toolbar=False,
                              default_visible=action.isVisible(), persistent=False,
                              order=self.state["serial"], lazy=False, external=True)
                self.state["items"][key] = record
                originals[action] = record
                changed = True
            menu = action.menu()
            kind = "separator" if action.isSeparator() else (
                "menu" if menu is not None and action.parent() is menu else "action")
            if isinstance(action, QWidgetAction):
                widget = action.defaultWidget()
                record["widget_action"] = action
                if isinstance(widget, QToolButton) and widget.menu() is not None:
                    # Source list needs its menu, not a second copy of its widget.
                    # The original button stays owned by the original toolbar.
                    kind = "menu"
                    record["source_menu"] = widget.menu()
                    record["presentation_action"] = widget.menu().menuAction()
                    record["legacy_widget"] = widget
                else:
                    kind = "widget"
                    record.setdefault("adapter", None)
            if record["kind"] != kind:
                self._drop_proxy(record)
                record["kind"] = kind
            previous_membership = (record.get("in_menu"), record["toolbar"])
            record["legacy_sources"] = menu_sources.get(action, [])
            record["legacy_toolbars"] = toolbar_sources.get(action, [])
            record["in_menu"] = action in menu_sources
            record["toolbar"] = action in toolbar_sources
            if previous_membership != (record["in_menu"], record["toolbar"]):
                changed = True
            if record["key"] not in self.record_connections:
                self._bind(record)
        # Membership of each container is independent, including toolbar-only
        # actions. A live original is not proof of a loaded registration.
        for record in list(originals.values()):
            if record["action"] not in menu_sources and record["action"] not in toolbar_sources:
                self.remove(record["plugin_id"], record["item_id"])
                changed = True
        # Preserve each source's actual order, including subsequent insertions.
        for source, field, anchor_name in ((menu_sources, "menu_order", "legacy_menu_anchor"),
                                           (toolbar_sources, "toolbar_order", "legacy_toolbar_anchor")):
            ordered = [originals[a] for a in source if a in originals]
            if ordered:
                anchor = self.state.setdefault(anchor_name, min(r["order"] for r in ordered))
                for index, record in enumerate(ordered):
                    record[field] = anchor + index / (len(ordered) + 1)
        if changed:
            self.registryChanged.emit()

    def _create_services(self):
        separator = QAction(self)
        separator.setSeparator(True)
        separator.setObjectName("ospt.services.separator")
        customize = QAction(_text("Налаштувати панель…", "Customize toolbar…"), self)
        customize.setObjectName("ospt.customize")
        resources = ASSET_DIRECTORY
        customize.setIcon(QIcon(str(resources / "ospt_settings.svg")))
        customize.triggered.connect(self.open_settings)
        about = QAction(_text("Про нас", "About us"), self)
        about.setObjectName("ospt.about")
        about.setIcon(QIcon(str(resources / "ospt_about.svg")))
        about.setToolTip(_full_name())
        about.triggered.connect(lambda: QDesktopServices.openUrl(QUrl(_url())))
        support = QAction(_text("Підтримати ініціативу", "Support the initiative"), self)
        support.setObjectName("ospt.support")
        support.setToolTip(_text("Підтримати ініціативу", "Support the initiative"))
        heart_path = resources / "ospt_heart.svg"
        support.setIcon(QIcon(str(heart_path)))
        support.triggered.connect(lambda: QDesktopServices.openUrl(QUrl(_url(True))))
        self.services = [separator, customize, about, support]
        self.support = dict(key="ospt.support", action=support, kind="support",
                            toolbar=True, default_visible=True, persistent=True)
        proxy = QWidgetAction(self)
        proxy.setObjectName("ospt.support.toolbar")
        self.heart_button = _HeartButton(self.toolbar)
        self._watch(self.heart_button)
        self.heart_button.setDefaultAction(support)
        proxy.setDefaultWidget(self.heart_button)
        self.support["proxy"] = proxy

    def _bind(self, record):
        self._unbind(record["key"])
        start = len(self.connections)
        action = record["action"]
        if not _alive(action):
            self.state["items"].pop(record["key"], None)
            return
        self._connect(action.changed, self.schedule, action)
        self._connect(action.destroyed, lambda obj=None, key=record["key"]: self.destroyed(key), action)
        widget_action = record.get("widget_action")
        if widget_action is not None and widget_action is not action:
            self._connect(widget_action.changed, self.schedule, widget_action)
            self._connect(widget_action.destroyed,
                          lambda obj=None, key=record["key"]: self.destroyed(key), widget_action)
        if widget_action is not None and _alive(widget_action.defaultWidget()):
            self._connect(widget_action.defaultWidget().destroyed,
                          lambda obj=None, key=record["key"]: self.destroyed(key), widget_action.defaultWidget())
        presentation = record.get("presentation_action")
        if _alive(presentation) and presentation is not action:
            self._connect(presentation.changed, self.schedule, presentation)
        menu = self._record_menu(record)
        if menu:
            self._watch(menu)
        self.record_connections[record["key"]] = self.connections[start:]

    def _unbind(self, key):
        for connection in self.record_connections.pop(key, []):
            signal, slot, owner = connection
            # A bound PyQt signal can point at freed native memory. Qt has
            # already disconnected a destroyed sender; never touch it again.
            if owner is None or _alive(owner):
                try:
                    signal.disconnect(slot)
                except (TypeError, RuntimeError):
                    pass
            self.connections = [c for c in self.connections if c is not connection]

    def destroyed(self, key):
        if not self.active:
            return
        record = self.state["items"].get(key)
        if record:
            # Never reparent/release a QWidget from inside its C++ destructor.
            # Keep the identity as well as the key, in case that ID is reused.
            self.state.setdefault("destroyed_items", {})[key] = record
            self.schedule()

    def schedule(self, *args):
        if self.active and not self.rebuilding:
            self.timer.start(0)

    def user_visible(self, record):
        if record["persistent"]:
            return _bool(self.settings.value(SETTINGS_PREFIX + record["key"],
                                             record["default_visible"]))
        return self.state["session_visibility"].get(record["key"], record["default_visible"])

    def set_visible(self, record, visible):
        if record["persistent"]:
            self.settings.setValue(SETTINGS_PREFIX + record["key"], bool(visible))
        else:
            self.state["session_visibility"][record["key"]] = bool(visible)
        self.schedule()
        self.settingsChanged.emit()

    def reset_visibility(self, defaults):
        for record in self.toolbar_records():
            self.set_visible(record, record["default_visible"] if defaults else True)

    def toolbar_records(self):
        return sorted((r for r in self.state["items"].values() if r["toolbar"]),
                      key=lambda r: r.get("toolbar_order", r["order"])) + [self.support]

    def register(self, client, item_id, action, kind, parent, toolbar,
                 default_visible, lazy=False, **extra):
        if not isinstance(item_id, str) or not item_id.strip():
            raise ValueError("OSPT item_id must be a nonempty stable string")
        key = _key(client["plugin_id"], item_id)
        previous = self.state["items"].get(key)
        if previous:
            if previous["action"] is action and previous["kind"] == kind:
                return previous
            raise ValueError("OSPT ID conflict: %s / %s" % (client["plugin_id"], item_id))
        if parent is not None and _key(client["plugin_id"], parent) not in self.state["items"]:
            raise ValueError("OSPT parent submenu no longer exists")
        self.state["serial"] += 1
        record = dict(key=key, plugin_id=client["plugin_id"], item_id=item_id,
                      parent=parent, action=action, kind=kind, toolbar=bool(toolbar),
                      default_visible=bool(default_visible), persistent=client["persistent"],
                      order=self.state["serial"], lazy=bool(lazy))
        record.update(extra)
        self.state["items"][key] = record
        self._bind(record)
        self.refresh()
        self.registryChanged.emit()
        return record

    def update(self, plugin_id, item_id, changes):
        allowed = {"toolbar", "default_visible", "parent_id", "lazy"}
        unknown = set(changes) - allowed
        if unknown:
            raise TypeError("Unsupported OSPT update: " + ", ".join(sorted(unknown)))
        record = self.state["items"][_key(plugin_id, item_id)]
        parent = changes.pop("parent_id", record["parent"])
        if parent is not None:
            ancestor = self.state["items"].get(_key(plugin_id, parent))
            if ancestor is None or ancestor["kind"] != "submenu":
                raise ValueError("parent_id must identify a managed submenu")
            while ancestor:
                if ancestor is record:
                    raise ValueError("OSPT submenu cycle")
                ancestor = self.state["items"].get(_key(plugin_id, ancestor["parent"])) if ancestor["parent"] else None
        record["parent"] = parent
        for name, value in changes.items():
            record[name] = bool(value)
        self.refresh()
        self.registryChanged.emit()

    def remove(self, plugin_id, item_id):
        record = self.state["items"].get(_key(plugin_id, item_id))
        if record is None and plugin_id == "__legacy__":
            # Implementations 1/2 stored session-only legacy keys without the
            # plugin prefix. Keep destruction/removal working after handover.
            record = self.state["items"].get(item_id)
        if record is None:
            return
        for child in list(self.state["items"].values()):
            if child["plugin_id"] == plugin_id and child["parent"] == item_id:
                self.remove(plugin_id, child["item_id"])
        self.state["items"].pop(record["key"], None)
        self._unbind(record["key"])
        self._drop_proxy(record)
        if _alive(record["action"]):
            self.menu.removeAction(record["action"])
        for view_key in (record["key"], (record["key"], "toolbar")):
            view = self.views.pop(view_key, None)
            if _alive(view):
                self.menu.removeAction(view.menuAction())
                view.deleteLater()
        for owned in (record.get("owned_menu"), record.get("owned_action")):
            if _alive(owned):
                owned.deleteLater()
        # Original QAction/QMenu remain alive and owned by their plugin.
        self.refresh()
        self.registryChanged.emit()

    def unload(self, plugin_id, token):
        client = self.state["clients"].get(plugin_id)
        if client is None or client["token"] is not token:
            return
        for record in list(self.state["items"].values()):
            if record["plugin_id"] == plugin_id:
                self.remove(plugin_id, record["item_id"])
        self.state["clients"].pop(plugin_id, None)
        self.refresh()

    def _drop_proxy(self, record):
        proxy = record.pop("proxy", None)
        if _alive(proxy):
            self.toolbar.removeAction(proxy)
            proxy.deleteLater()

    def _contains(self, menu, action, visited=None):
        visited = set() if visited is None else visited
        if menu in visited or not _alive(menu):
            return False
        visited.add(menu)
        return any(a is action or (a.menu() and self._contains(a.menu(), action, visited))
                   for a in menu.actions())

    def _sync_menu(self, record, opening=False, context="menu"):
        original = self._record_menu(record)
        self._watch(original)
        view_key = record["key"] if context == "menu" else (record["key"], context)
        view = self.views.get(view_key)
        if view is None:
            view = QMenu(self.window)
            self.views[view_key] = view
            start = len(self.connections)
            self._connect(view.aboutToShow,
                          lambda r=record, ctx=context: self._sync_menu(r, opening=True, context=ctx), view)
            self._connect(view.aboutToHide, lambda r=record: self._menu_hidden(r), view)
            self.record_connections.setdefault(record["key"], []).extend(self.connections[start:])
        if opening:
            original.aboutToShow.emit()
        actions = original.actions()
        if record["kind"] == "action":
            # The original has a menu, so inserting it here would make another
            # submenu (or a cycle). A menu-less presentation triggers it once.
            primary = view.findChild(QAction, "ospt.menu.primary")
            if primary is None:
                primary = QAction(view)
                primary.setObjectName("ospt.menu.primary")
                primary.triggered.connect(
                    lambda checked=False, a=record["action"]: a.trigger() if _alive(a) else None)
                separator = QAction(view)
                separator.setObjectName("ospt.menu.primary.separator")
                separator.setSeparator(True)
            self._copy_action(record["action"], primary)
            primary.setVisible(record["action"].isVisible())
            separator = view.findChild(QAction, "ospt.menu.primary.separator")
            actions = [primary, separator] + [a for a in actions if a is not record["action"]]
        self._place(view, actions)
        view.setTitle(record["action"].text() if record["kind"] == "action" else original.title())
        view.setIcon(record["action"].icon() if record["kind"] == "action" else original.icon())
        view.setToolTip(original.toolTip())
        view.setToolTipsVisible(original.toolTipsVisible())
        # Do not disable an explicitly lazy menu before its first opening.
        has_commands = any(a.isVisible() and not a.isSeparator() for a in actions)
        view.menuAction().setVisible(original.menuAction().isVisible())
        view.setEnabled(original.isEnabled() and record["action"].isEnabled()
                        and (has_commands or record["lazy"]))
        return view

    @staticmethod
    def _menu_hidden(record):
        action = record["action"]
        menu = _Controller._record_menu(record) if _alive(action) else None
        if _alive(menu):
            menu.aboutToHide.emit()

    @staticmethod
    def _place(container, actions, owned=None):
        # Only detach presentation actions, never QMenu.clear() (which can delete).
        current = container.actions()
        for action in current:
            if action not in actions and (owned is None or action in owned):
                container.removeAction(action)
        for index, action in enumerate(actions):
            current = container.actions()
            if index < len(current) and current[index] is action:
                continue
            container.insertAction(current[index] if index < len(current) else None, action)

    def refresh(self):
        if not self.active or self.rebuilding:
            return
        self.rebuilding = True
        try:
            pending = self.state.pop("destroyed_items", {})
            for key, record in pending.items():
                if self.state["items"].get(key) is record:
                    self.remove(record["plugin_id"], record["item_id"])
            self._adopt_legacy()
            records = sorted(list(self.state["items"].values()), key=lambda r: r["order"])
            for record in records:
                if not _alive(record["action"]):
                    self.state["items"].pop(record["key"], None)
            records = [r for r in records if r["key"] in self.state["items"]]
            # Children are constructed before parent views, keeping empty detection accurate.
            def presented(record):
                if record["kind"] in ("menu", "submenu") or (
                        record["kind"] == "action" and self._record_menu(record)):
                    if record["kind"] == "submenu":
                        children = [r for r in records if r["plugin_id"] == record["plugin_id"]
                                    and r["parent"] == record["item_id"]]
                        self._place(record["action"].menu(), [presented(c) for c in children])
                    return self._sync_menu(record).menuAction()
                return record["action"]

            # Rebuild managed contents before testing duplicate action membership.
            for record in records:
                if record["kind"] == "submenu":
                    presented(record)
            menu_entries = []
            plugin_ids = list(self.state["clients"])
            if any(r["plugin_id"] == "__legacy__" for r in records):
                plugin_ids.append("__legacy__")
            for plugin_id in plugin_ids:
                own = [r for r in records if r["plugin_id"] == plugin_id]
                top = [r for r in own if r["parent"] is None and r.get("in_menu", True)]
                if plugin_id == "__legacy__":
                    top.sort(key=lambda r: r.get("menu_order", r["order"]))
                else:
                    menus = [self._record_menu(r) for r in own if self._record_menu(r)]
                    top = [r for r in top if r["kind"] not in ("action", "widget") or
                           not any(self._contains(m, r["action"]) for m in menus)]
                actions = [presented(r) for r in top]
                if not actions:
                    continue
                client = self.state["clients"].get(plugin_id, {})
                if plugin_id == "__legacy__":
                    menu_entries.extend((r.get("menu_order", r["order"]), a) for r, a in zip(top, actions))
                elif len(actions) == 1:
                    menu_entries.append((top[0]["order"], actions[0]))
                else:
                    group = self.groups.get(plugin_id)
                    if group is None:
                        group = QMenu(self.window)
                        self.groups[plugin_id] = group
                    group.setTitle(client.get("name", "OSPT"))
                    group.setIcon(client.get("icon") or QIcon())
                    self._place(group, actions)
                    group.setEnabled(any(a.isVisible() and not a.isSeparator() for a in actions))
                    menu_entries.append((min(r["order"] for r in top), group.menuAction()))
            menu_actions = [a for _, a in sorted(menu_entries, key=lambda entry: entry[0])]
            desired_menu = menu_actions + self.services
            self._place(self.menu, desired_menu, owned=self.managed_menu_actions)
            self.managed_menu_actions = desired_menu
            toolbar_actions = []
            for record in sorted(records, key=lambda r: r.get("toolbar_order", r["order"])):
                if not record["toolbar"]:
                    self._drop_proxy(record)
                    continue
                proxy = self._toolbar_proxy(record)
                toolbar_actions.append(proxy)
            toolbar_actions.append(self.support["proxy"])
            self._place(self.toolbar, toolbar_actions, owned=self.managed_toolbar_actions)
            self.managed_toolbar_actions = toolbar_actions
            for record in self.toolbar_records():
                self._sync_proxy(record)
            self.heart_button.setIconSize(self.toolbar.iconSize())
            self.heart_button.setToolButtonStyle(self.toolbar.toolButtonStyle())
            if not self.support["proxy"].isVisible():
                self.stop_effect()
            if _alive(self.dialog) and self.dialog.isVisible():
                self.dialog.rebuild()
        finally:
            self.rebuilding = False

    def _toolbar_proxy(self, record):
        proxy = record.get("proxy")
        if _alive(proxy):
            return proxy
        if record["kind"] == "widget":
            proxy = _WidgetPresentation(self, record)
        else:
            proxy = QAction(self)
            proxy.setSeparator(record["kind"] == "separator")
            # QAction.trigger() preserves original business signals/checked state.
            proxy.triggered.connect(lambda checked=False, a=record["action"]: a.trigger()
                                    if _alive(a) else None)
        proxy.setObjectName("ospt.toolbar." + record["key"])
        record["proxy"] = proxy
        return proxy

    def _sync_proxy(self, record):
        action, proxy = self._display_action(record), record["proxy"]
        self._copy_action(action, proxy)
        menu = self._record_menu(record)
        if menu:
            # QMenu.setMenuAction override in Qt means sharing one QMenu between
            # a toolbar proxy and the root menu can couple their visibility.
            # Separate views share only original command actions.
            view = self._sync_menu(record, context="toolbar")
            proxy.setMenu(view)
            menu_only = record["kind"] in ("menu", "submenu")
            proxy.setEnabled(action.isEnabled() and (view.isEnabled() if menu_only else True))
            button = self.toolbar.widgetForAction(proxy)
            if isinstance(button, QToolButton) and record["kind"] != "widget":
                button.setPopupMode(QToolButton.InstantPopup if menu_only else QToolButton.MenuButtonPopup)
        else:
            proxy.setMenu(None)
            button = self.toolbar.widgetForAction(proxy)
            if isinstance(button, QToolButton) and record["kind"] != "widget":
                button.setPopupMode(QToolButton.DelayedPopup)
        visible = self.user_visible(record) and action.isVisible()
        widget_action = record.get("widget_action")
        if _alive(widget_action):
            visible = visible and widget_action.isVisible()
            proxy.setEnabled(proxy.isEnabled() and widget_action.isEnabled())
        widget = record.get("legacy_widget")
        if _alive(widget):
            proxy.setEnabled(proxy.isEnabled() and widget.isEnabled())
        proxy.setVisible(visible)

    @staticmethod
    def _copy_action(action, proxy):
        proxy.setText(action.text())
        proxy.setIcon(action.icon())
        proxy.setToolTip(action.toolTip())
        proxy.setStatusTip(action.statusTip())
        proxy.setWhatsThis(action.whatsThis())
        proxy.setEnabled(action.isEnabled())
        proxy.setCheckable(action.isCheckable())
        proxy.setChecked(action.isChecked())

    def open_settings(self):
        if not _alive(self.dialog):
            self.dialog = _SettingsDialog(self)
        self.stop_effect()
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()

    def _pulse(self, value):
        if _alive(self.heart_button):
            self.heart_button.pulse = float(value)
            self.heart_button.update()

    def stop_effect(self):
        self.animation.stop()
        self._pulse(0.0)

    def _eligible(self):
        button = self.heart_button
        now = self.clock()
        # Qt5 has no portable reduced-motion query. Respect the reliable Qt
        # style animation-duration hint where the platform reports zero.
        hint = getattr(QStyle, "SH_Widget_Animation_Duration", None)
        reduced = hint is not None and self.toolbar.style().styleHint(hint, None, self.toolbar) == 0
        return (self.active and not reduced
                and self.toolbar.isVisible() and self.window.isActiveWindow()
                and self.user_visible(self.support) and button.isVisible()
                and button.isEnabled() and not button.isDown()
                and self.toolbar.rect().contains(button.geometry())
                and self.toolbar.childAt(button.geometry().center()) is button
                and QApplication.mouseButtons() == Qt.NoButton
                and QApplication.activePopupWidget() is None
                and QApplication.activeModalWidget() is None
                and not (_alive(self.dialog) and self.dialog.isVisible())
                and self.animation.state() != self.animation.Running
                and self.state["support_count"] < 3
                and (self.state["support_last"] is None or now - self.state["support_last"] >= 120))

    def toolbar_entry(self):
        """One Bernoulli trial per eligible physical entry; injectable clock/RNG."""
        if self.state["support_inside"]:
            return False
        self.state["support_inside"] = True
        if not self._eligible() or self.random() >= 0.2:
            return False
        self.state["support_count"] += 1
        self.state["support_last"] = self.clock()
        self.animation.start()
        return True

    def eventFilter(self, obj, event):
        if not self.active:
            return False
        kind = event.type()
        if (obj is self.window and kind == QEvent.ChildAdded) or (
                isinstance(obj, QToolBar) and obj.objectName() == LEGACY_TOOLBAR_OBJECT_NAME and kind in (
                    QEvent.ActionAdded, QEvent.ActionRemoved, QEvent.ActionChanged)):
            self.schedule()
        if obj is self.heart_button and kind == QEvent.Hide:
            self.stop_effect()
        elif obj is self.toolbar:
            if kind == QEvent.Enter:
                # Popup dismissal may synthesize Enter; preserve the inside latch
                # throughout popup interaction and verify real global position.
                if self.toolbar.rect().contains(self.toolbar.mapFromGlobal(QCursor.pos())):
                    self.toolbar_entry()
            elif kind == QEvent.Leave:
                if QApplication.activePopupWidget() is None and not self.toolbar.rect().contains(
                        self.toolbar.mapFromGlobal(QCursor.pos())):
                    self.state["support_inside"] = False
            elif kind == QEvent.Hide:
                self.stop_effect()
                self.state["support_inside"] = False
            elif kind in (QEvent.ActionAdded, QEvent.ActionRemoved, QEvent.ActionChanged):
                self.schedule()
        elif obj is self.window and kind == QEvent.WindowDeactivate:
            self.stop_effect()
        elif isinstance(obj, QMenu) and kind in (
                QEvent.ActionAdded, QEvent.ActionRemoved, QEvent.ActionChanged):
            self.schedule()
        return False

    def suspend(self):
        self.active = False
        self.stop_effect()
        self.timer.stop()
        if _alive(self.dialog):
            self.dialog.close()
            self.dialog.deleteLater()
        self.dialog = None
        for signal, slot, owner in self.connections:
            if owner is None or _alive(owner):
                try:
                    signal.disconnect(slot)
                except (TypeError, RuntimeError):
                    pass
        self.connections = []
        self.record_connections = {}
        for obj in self.watched:
            if _alive(obj):
                obj.removeEventFilter(self)
        self.watched = []
        if self.toolbar is not None:
            for record in list(self.state["items"].values()):
                self._drop_proxy(record)
        if self.menu is not None:
            self._place(self.menu, [], owned=self.managed_menu_actions)
        support = getattr(self, "support", None)
        if support and _alive(support.get("proxy")):
            self.toolbar.removeAction(support["proxy"])
            support["proxy"].deleteLater()
        for view in list(self.views.values()) + list(self.groups.values()):
            if _alive(view):
                view.deleteLater()
        self.views, self.groups = {}, {}
        for action in self.services:
            action.deleteLater()
        self.services = []

    def dispose(self):
        self.deleteLater()

    def discard_created_ui(self):
        """Remove only fresh containers when activation is rolled back."""
        if self.created_menu and _alive(self.menu):
            self.iface.pluginMenu().removeAction(self.menu.menuAction())
            self.menu.deleteLater()
        if self.created_toolbar and _alive(self.toolbar):
            self.window.removeToolBar(self.toolbar)
            self.toolbar.deleteLater()


class uaSPT:
    """Public plugin facade. Three steps: construct, add items, unload.

    Stable plugin_id + item_id persist visibility. Omit plugin_id only for
    legacy session-only registration. update_item accepts only toolbar,
    default_visible, parent_id, lazy. Text/icon/state follow the original Qt
    action. add_menu/add_submenu accept lazy=True for aboutToShow menus.
    """

    api_version = API_VERSION
    capabilities = CAPABILITIES

    def __init__(self, iface, toolbar_action=None, menu_actions=None,
                 plugin_menu_name=None, plugin_menu_icon=None, *, plugin_id=None,
                 version=None, documentation_url=None, settings_action=None):
        self.iface = iface
        self._token = object()
        self._unloaded = False
        self._parent = None
        self._root = self
        self._session_serial = 0
        self._client = dict(plugin_id=plugin_id or "session:%s" % id(self._token),
                            name=plugin_menu_name or "OSPT", icon=plugin_menu_icon,
                            persistent=plugin_id is not None, token=self._token,
                            version=version, documentation_url=documentation_url,
                            settings_action=settings_action)
        if plugin_id is not None and (not isinstance(plugin_id, str) or not plugin_id.strip()):
            raise ValueError("plugin_id must be a nonempty stable string")
        if menu_actions and len(menu_actions) > 1 and not plugin_menu_name:
            raise ValueError("plugin_menu_name is required for multiple legacy actions")
        if plugin_menu_icon is not None and not isinstance(plugin_menu_icon, QIcon):
            raise TypeError("plugin_menu_icon must be QIcon")
        # No controller/UI allocation until registration or explicit container request.
        actions = list(menu_actions or [])
        if toolbar_action is not None and toolbar_action not in actions:
            actions.append(toolbar_action)
        for index, action in enumerate(actions):
            self.add_action("legacy:%s" % index, action, toolbar=action is toolbar_action)

    def _get_controller(self):
        if self._root._unloaded:
            raise RuntimeError("OSPT registration has been unloaded")
        controller = _controller(self.iface)
        client = self._client
        existing = controller.state["clients"].get(client["plugin_id"])
        if existing is not None and existing["token"] is not client["token"]:
            raise ValueError("OSPT plugin_id already registered: " + client["plugin_id"])
        controller.state["clients"][client["plugin_id"]] = client
        return controller

    def add_action(self, item_id, action, *, toolbar=False, default_visible=True):
        if not isinstance(action, QAction):
            raise TypeError("add_action requires QAction; use add_menu for QMenu")
        if isinstance(action, QWidgetAction):
            raise TypeError("Use add_widget_action with a meaningful menu_action")
        self._get_controller().register(self._client, item_id, action, "action",
                                        self._parent, toolbar, default_visible)
        return action

    def add_menu(self, item_id, menu, *, toolbar=False, default_visible=True, lazy=False):
        if not isinstance(menu, QMenu):
            raise TypeError("add_menu requires QMenu")
        self._get_controller().register(self._client, item_id, menu.menuAction(), "menu",
                                        self._parent, toolbar, default_visible, lazy)
        return menu

    def add_submenu(self, item_id, title, *, icon=None, toolbar=False,
                    default_visible=True, lazy=False):
        controller = self._get_controller()
        if _key(self._client["plugin_id"], item_id) in controller.state["items"]:
            raise ValueError("OSPT submenu ID already registered: " + item_id)
        menu = QMenu(title, self.iface.mainWindow())
        if icon is not None:
            menu.setIcon(icon)
        controller.register(self._client, item_id, menu.menuAction(), "submenu",
                            self._parent, toolbar, default_visible, lazy, owned_menu=menu)
        submenu = object.__new__(uaSPT)
        submenu.__dict__.update(self.__dict__)
        submenu._root = self._root
        submenu._parent = item_id
        submenu.menu = menu
        return submenu

    def add_separator(self, item_id=None, *, toolbar=False, default_visible=True):
        if toolbar and item_id is None:
            raise ValueError("A toolbar separator needs a stable item_id")
        if item_id is None:
            self._root._session_serial += 1
            item_id = "__menu_separator:%s" % self._root._session_serial
        controller = self._get_controller()
        existing = controller.state["items"].get(_key(self._client["plugin_id"], item_id))
        if existing and existing["kind"] == "separator":
            return existing["action"]
        action = QAction(self.iface.mainWindow())
        action.setSeparator(True)
        controller.register(self._client, item_id, action, "separator", self._parent,
                            toolbar, default_visible, owned_action=action)
        return action

    def add_widget_action(self, item_id, widget_action, *, menu_action,
                          default_visible=True):
        """Advanced: QWidgetAction/defaultWidget; hiding retains the live widget.

        Factory actions that destroy/recreate state must use add_widget_adapter.
        Original widget_action must not already be installed on this toolbar.
        """
        if not isinstance(widget_action, QWidgetAction) or not isinstance(menu_action, QAction):
            raise TypeError("Expected QWidgetAction and meaningful menu QAction")
        controller = self._get_controller()
        existing = controller.state["items"].get(_key(self._client["plugin_id"], item_id))
        if existing:
            if existing["action"] is menu_action and existing.get("widget_action") is widget_action:
                return
            raise ValueError("OSPT ID conflict: " + item_id)
        default = widget_action.defaultWidget()
        if default is None:
            raise ValueError("Factory QWidgetAction requires add_widget_adapter for state preservation")
        # Upgrade an adopted addWidget() registration to the explicit stable key.
        for record in list(controller.state["items"].values()):
            if record.get("external") and record.get("widget_action") is widget_action:
                controller.remove(record["plugin_id"], record["item_id"])
        if default.parent() is controller.toolbar and widget_action in controller.toolbar.actions():
            controller.toolbar.removeAction(widget_action)
        if isinstance(default.parent(), QToolBar):
            raise ValueError("defaultWidget is already in another toolbar; use a widget adapter")
        controller.register(self._client, item_id, menu_action, "widget", self._parent,
                            True, default_visible, widget_action=widget_action, adapter=None)

    def add_widget_adapter(self, item_id, adapter, *, menu_action, default_visible=True):
        """Advanced adapter: create(parent), save(widget), restore(widget, state),
        release(widget). release must release Qt resources (usually deleteLater).
        """
        if not isinstance(menu_action, QAction):
            raise TypeError("A meaningful menu_action is required")
        for method in ("create", "save", "restore", "release"):
            if not callable(getattr(adapter, method, None)):
                raise TypeError("Widget adapter must implement " + method)
        self._get_controller().register(self._client, item_id, menu_action, "widget",
                                        self._parent, True, default_visible, adapter=adapter)

    def update_item(self, item_id, **supported_changes):
        self._get_controller().update(self._client["plugin_id"], item_id, supported_changes)

    def remove_item(self, item_id):
        if not self._root._unloaded:
            self._get_controller().remove(self._client["plugin_id"], item_id)

    def unload(self):
        if self is not self._root:
            self.remove_item(self._parent)
            return
        if self._unloaded:
            return
        state = _state(self.iface)
        if state.get("controller") is not None:
            _controller(self.iface).unload(self._client["plugin_id"], self._token)
        self._unloaded = True

    @staticmethod
    def getMenu(iface):
        return _controller(iface).menu

    @staticmethod
    def getToolbar(iface):
        return _controller(iface).toolbar

    def _getMenu(self):
        return self.getMenu(self.iface)

    def _getToolbar(self):
        return self.getToolbar(self.iface)
