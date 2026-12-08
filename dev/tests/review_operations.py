"""Перевірки ручного збереження, групових операцій і запуску на тимчасових БГД."""
import json
import os
import stat
import sys
import tempfile
import types
import uuid
from pathlib import Path
from threading import Event
from time import monotonic
from unittest.mock import patch

from qgis.core import *
from qgis.PyQt.QtCore import Qt, QTimer
from qgis.PyQt.QtGui import QContextMenuEvent
from qgis.PyQt.QtTest import QTest
from qgis.PyQt.QtWidgets import (QMainWindow, QComboBox, QDialog, QDialogButtonBox, QListWidget,
                                QMenu, QSplitter, QStyle, QStyleOptionComboBox)
from qgis.gui import QgsMapCanvas, QgsGui, QgsMessageBar, QgsFeatureListView, QgsAttributeForm, QgsAttributeEditorContext

ROOT = Path(__file__).resolve().parents[2]
pkg = types.ModuleType('fz_operations')
pkg.__path__ = [str(ROOT)]
sys.modules[pkg.__name__] = pkg
from fz_operations.engine import *
from fz_operations.preparation import (delete_defect_vertices, plan_automatic_repairs, repair_topology,
                                       surface_area, vertex_defects)
from fz_operations.rules import convert
import fz_operations.plugin as ui

app = QgsApplication([], False)
app.initQgis()
from qgis.PyQt.QtGui import QFontDatabase, QFont
QFontDatabase.addApplicationFont('C:/Windows/Fonts/segoeui.ttf')
app.setFont(QFont('Segoe UI', 10))
QgsGui.editorWidgetRegistry().initEditors()
errors = []
def exception_hook(typ, error, tb):
    errors.append(error)
    sys.__excepthook__(typ, error, tb)
sys.excepthook = exception_hook
messages = []
native_question = ui.QMessageBox.question
native_warning = ui.QMessageBox.warning
ui.QMessageBox.question = lambda *args: ui.QMessageBox.Yes
ui.QMessageBox.choose = lambda *args, **kwargs: 'purpose'
def information(*args):
    active = globals().get('plugin')
    if active and active.session and active.session.completed and active.dialog is not None:
        assert not active.dialog.isVisible(), 'Review window must close before the final message'
    messages.append(('info', args[-1]))
ui.QMessageBox.information = information
ui.QMessageBox.warning = lambda *args: messages.append(('warning', args[-1]))
ui.QMessageBox.critical = lambda *args: messages.append(('critical', args[-1]))


class Interface:
    def __init__(self):
        self.window = QMainWindow()
        self.canvas = QgsMapCanvas()
        self.message_bar = QgsMessageBar(self.window)
        self.selection = []

    def mainWindow(self): return self.window
    def mapCanvas(self): return self.canvas
    def messageBar(self): return self.message_bar
    def layerTreeView(self): return self
    def selectedLayers(self): return self.selection
    def activeLayer(self): return getattr(self, 'active_layer', None)
    def setActiveLayer(self, layer): self.active_layer = layer


iface = Interface()
project = QgsProject.instance()
directory = Path(tempfile.mkdtemp(prefix='fz_operations_'))


def wait_until(condition, message):
    deadline = monotonic() + 10
    while not condition():
        assert monotonic() < deadline, message
        QTest.qWait(10)


def wait_for_geometry(plugin):
    wait_until(lambda: plugin.dialog is None or plugin.dialog.geometry_task is None,
               'Geometry operation timed out')


def original_layer(same=False):
    layer = QgsVectorLayer('Polygon?crs=EPSG:5562', 'original', 'memory')
    names = ('guid', 'class', 'katotth', 'source', 'type', 'precise', 'pr_st',
             'bld_coef', 'pop_dens', 'height', 'stores', 'gr_per', 'res_un', 'res_ar', 'pub_ar')
    layer.dataProvider().addAttributes([QgsField(k, STRING_TYPE) for k in names])
    layer.updateFields()
    for i, x in enumerate((0, 10, 30, 40)):
        feature = QgsFeature(layer.fields())
        feature.setGeometry(QgsGeometry.fromWkt('POLYGON((%d 0,%d 0,%d 10,%d 10,%d 0))' % (x, x+10, x+10, x, x)))
        guid = None if i == 0 else 'некоректний-але-переносимо' if i == 1 else '{' + str(uuid.uuid4()) + '}'
        feature.setAttributes([guid, '0000000000', 'UA12345678901234567', 'source', '10204.3', '0', '1',
                               '20', '0', '10', '2' if same else str(i+2), '30', None if same or i % 2 == 0 else '1', None, None])
        layer.dataProvider().addFeatures([feature])
    return layer


original = original_layer()
work, pending, extras = migrate(original, NAMES[1])
assert not pending, pending
assert value(work.getFeature(1)['guid'])
assert work.getFeature(2)['guid'] == 'некоректний-але-переносимо'
assert convert('не UUID', SCHEMA['classes'][NAMES[0]]['fields']['guid'])[1] is None
zone, pending, provenance = zones(work, extras)
assert zone.featureCount() == 4 and set(pending) == set(provenance)
assert all(not problems for problems in pending.values())
assert all(len(p['parts']) == 1 for p in provenance.values())
equivalent = original_layer(same=True)
equivalent.dataProvider().changeAttributeValues({2: {equivalent.fields().indexFromName('stores'): '2.0',
                                                   equivalent.fields().indexFromName('pr_st'): '0'}})
eq_work, _, eq_extra = migrate(equivalent, NAMES[1])
eq_zone, eq_pending, _ = zones(eq_work, eq_extra)
assert eq_zone.featureCount() == 2 and not eq_pending
chain_source = original_layer(same=True)
assert chain_source.dataProvider().changeGeometryValues({3: QgsGeometry.fromWkt(
    'POLYGON((20 0,30 0,30 10,20 10,20 0))')})
assert chain_source.dataProvider().changeAttributeValues({3: {chain_source.fields().indexFromName('stores'): '5'}})
chain_work, _, chain_extra = migrate(chain_source, NAMES[1])
chain_zones, chain_pending, chain_origins = zones(chain_work, chain_extra)
assert chain_zones.featureCount() == 3 and len(chain_pending) == 2
auto_joined, = (int(fid) for fid, origin in chain_origins.items() if len(origin['parts']) > 1)
assert auto_joined in zone_merge_candidates(chain_zones) and str(auto_joined) in chain_pending
for key in ('bld_coef', 'pop_dens', 'height', 'stores', 'gr_per', 'res_un', 'res_ar', 'pub_ar'):
    original_attrs = eq_extra['2']['original']
    previous = original_attrs[key]
    original_attrs[key] = '5' if previous is not None else '0'
    different, different_pending, _ = zones(eq_work, eq_extra)
    assert different.featureCount() == 3 and len(different_pending) == 2, key
    assert all(not problems for problems in different_pending.values()), key
    original_attrs[key] = previous

katotth_idx = eq_work.fields().indexFromName('katotth')
leftmost = min(eq_work.getFeatures(), key=lambda feature: feature.geometry().boundingBox().xMinimum())
assert eq_work.dataProvider().changeAttributeValues({leftmost.id(): {katotth_idx: 'UA12345678901234568'}})
separate, separate_pending, separate_provenance = zones(eq_work, eq_extra)
assert separate.featureCount() == 3
neighbors = [feature for feature in separate.getFeatures() if feature.geometry().boundingBox().xMinimum() < 20]
assert {feature['katotth'] for feature in neighbors} == {'UA12345678901234567', 'UA12345678901234568'}
assert not separate_pending and not zone_merge_candidates(separate)
assert separate.startEditing()
try:
    reshape_zones(separate, [feature.id() for feature in neighbors], separate_pending, separate_provenance)
except ValueError as error:
    assert 'katotth' in str(error)
else:
    raise AssertionError('Different community codes must block manual merges')
assert len(list(separate.getFeatures())) == 3 and not separate_pending

assert eq_work.dataProvider().changeAttributeValues({leftmost.id(): {katotth_idx: None}})
separate, separate_pending, _ = zones(eq_work, eq_extra)
assert separate.featureCount() == 3 and len(separate_pending) == 1
assert sum('katotth' in problems for problems in separate_pending.values()) == 1
print('PASS: different or missing KATOTTG codes prevent merge candidacy and manual merges')

zone.startEditing()
merged, = reshape_zones(zone, [1, 2], pending, provenance)
assert zone.featureCount() == 3
assert len(provenance[str(merged)]['parts']) == 2
assert {'stores', 'res_un'} <= pending[str(merged)].keys()
zone.changeAttributeValue(merged, zone.fields().indexFromName('stores'), 99)
old_guids = {f['guid'] for f in zone.getFeatures()}
created = reshape_zones(zone, [merged], pending, provenance, split=True)
assert len(created) == 2 and zone.featureCount() == 4
assert sorted(zone.getFeature(fid)['stores'] for fid in created) == [2, 3]
assert not ({zone.getFeature(fid)['guid'] for fid in created} & old_guids)
assert all(str(fid) in pending for fid in created)
print('PASS: equal regulations merge automatically, differences stay available for manual merge, split restores source attributes and GUIDs are regenerated')

def merge_feature(wkt):
    feature = QgsFeature(zone.fields())
    feature['type'] = '10204.3'
    feature['katotth'] = 'UA12345678901234567'
    feature.setGeometry(QgsGeometry.fromWkt(wkt))
    return feature

a = merge_feature('POLYGON((0 0,10 0,10 10,0 10,0 0))')
b = merge_feature('POLYGON((10 0,20 0,20 10,10 10,10 0))')
c = merge_feature('POLYGON((20 0,30 0,30 10,20 10,20 0))')
validate_merge([a, c, b])
for feature in (c, merge_feature('POLYGON((10 10,20 10,20 20,10 20,10 10))'),
                merge_feature('POLYGON((5 0,15 0,15 10,5 10,5 0))')):
    try:
        validate_merge([a, feature])
    except ValueError:
        pass
    else:
        raise AssertionError('A gap, point contact, or overlap must block the merge')
print('PASS: linked chain can merge; point contact, gap, and overlap are rejected')


def session_from_sources(folder, source_data=None):
    project.clear()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / 'source.gpkg'
    source_data = source_data or original_layer()
    inputs = {}
    for name in NAMES:
        write_layer(source_data, path, name, 'GPKG')
        inputs[name] = QgsVectorLayer(str(path) + '|layername=' + name, name, 'ogr')
        project.addMapLayer(inputs[name])
    plugin = ui.MigratorPlugin(iface)
    s = Session(folder)
    s.infos = {name: source(layer) for name, layer in inputs.items()}
    for name, info in s.infos.items():
        s.baselines[name] = fingerprint(fresh(info))
        s.layers[name], s.pending[name], s.extras[name] = migrate(fresh(info), name)
        ui.apply_layer_style(s.layers[name], name)
        s.layers[name].startEditing()
        project.addMapLayer(s.layers[name])
        plugin.locked[inputs[name].id()] = (inputs[name], False)
    plugin.session = s
    return plugin, inputs


def zone_review_state(session):
    name = 'function_zones'
    pending = session.pending[name]
    provenance = session.extras[name]
    return {row['attributes']['guid']: (row['attributes'], row['wkb'], pending.get(str(row['fid'])),
                                       provenance[str(row['fid'])])
            for row in snapshot(session.layers[name])}


def badge_painted(view, fid, slot, fill):
    index = view.featureListModel().fidToIdx(fid)
    view.scrollTo(index, ui.QAbstractItemView.EnsureVisible)
    app.processEvents()
    rect = view.visualRect(index)
    pixmap = view.viewport().grab()
    image, scale = pixmap.toImage(), pixmap.devicePixelRatio()
    left = rect.right() - 40 + slot * 18
    top = rect.center().y() - 8
    return any(image.pixelColor(round(x * scale), round(y * scale)).name() == fill
               for x in range(left + 2, left + 16) for y in range(top + 2, top + 15))


plugin, _ = session_from_sources(directory / 'review_list_order')
s = plugin.session
plugin.finish_phase()
layer = s.layers['function_zones']
fids = sorted(layer.allFeatureIds())
for fid, label in zip(fids, ('C', 'B', 'A', 'B')):
    assert layer.changeAttributeValue(fid, layer.fields().indexFromName('label'), label)
review = plugin.dialog = ui.ReviewDialog(plugin)
review.show()
app.processEvents()
dual = review.dual
view = review.child(QgsFeatureListView)
model = view.featureListModel()
assert [model.index(row, 0).data(Qt.DisplayRole) for row in range(model.rowCount())] == ['A', 'B', 'B', 'C']
assert review.current_feature().id() == fids[2]
assert view.verticalScrollBar().value() == view.verticalScrollBar().minimum()
assert badge_painted(view, fids[2], 0, '#e9dfb2')
model.setSortByDisplayExpression(True, Qt.DescendingOrder)
before = [model.idxToFid(model.index(row, 0)) for row in range(model.rowCount())]
dual.setCurrentEditSelection([before[1]])
review.ready.click()
app.processEvents()
assert review.dual is dual and model.sortOrder() == Qt.DescendingOrder
assert [model.idxToFid(model.index(row, 0)) for row in range(model.rowCount())] == [before[0], *before[2:]]
assert review.current_feature().id() == before[2], (before, review.current_feature().id(), review.selected_fids(), layer.selectedFeatureIds())
view.setEditSelection([before[0], before[-1]])
review.update_selected()
app.processEvents()
review.ready.click()
app.processEvents()
assert review.dual is dual and model.rowCount() == 1
assert review.current_feature().id() == before[2] and review.selected_fids() == [before[2]]
plugin.cancel_migration(preserve_backup=True)
plugin.close_review(s)
print('PASS: review opens sorted at the first row and confirmation preserves sort order and selects the next row')


def listed_fids(review):
    model = review.child(QgsFeatureListView).featureListModel()
    return {model.idxToFid(model.index(row, 0)) for row in range(model.rowCount())}


def filter_action(review, label):
    button = review.dual.findChild(ui.QToolButton, 'mFeatureListPreviewButton')
    return next(action for action in button.actions() if action.text() == label)


def click_merge_badge(review, fid):
    view = review.child(QgsFeatureListView)
    index = view.featureListModel().fidToIdx(fid)
    view.scrollTo(index)
    app.processEvents()
    badge = review._zone_delegate.badge_rect(view.visualRect(index), 0)
    assert view.indexAt(badge.center()) == index
    QTest.mouseClick(view.viewport(), Qt.LeftButton, Qt.NoModifier, badge.center())
    app.processEvents()


pending_label = 'Відображати всі до узгодження'
all_label = 'Відображати всі'
merged_label = 'Відображати тільки об’єднані'
mergeable_label = 'Відображати тільки ті, що можна об’єднати'
group_source = original_layer()
assert group_source.dataProvider().changeGeometryValues({3: c.geometry()})
for x in (50, 70):
    feature = QgsFeature(group_source.getFeature(4))
    feature.setGeometry(QgsGeometry.fromWkt(
        f'POLYGON(({x} 0,{x+10} 0,{x+10} 10,{x} 10,{x} 0))'))
    feature['stores'] = str(x)
    assert group_source.dataProvider().addFeatures([feature])[0]
plugin, _ = session_from_sources(directory / 'review_filters', group_source)
s = plugin.session
s.pending[NAMES[0]]['1'] = {}
review = plugin.dialog = ui.ReviewDialog(plugin)
review.show()
app.processEvents()
for name in NAMES:
    review.selector.setCurrentIndex(review.selector.findData(name))
    assert review.name == name
    assert filter_action(review, pending_label).isChecked()
    assert listed_fids(review) == {int(fid) for fid in s.pending[name]}
    filter_action(review, all_label).trigger()
    assert listed_fids(review) == set(s.layers[name].allFeatureIds())
    assert sum(action.text().startswith('Відображати') for action in
               review.dual.findChild(ui.QToolButton, 'mFeatureListPreviewButton').actions()) == 2
review.selector.setCurrentIndex(review.selector.findData(NAMES[0]))
review.child(QgsFeatureListView).setEditSelection([1])
review.update_selected()
review.ready.click()
app.processEvents()
assert s.phase == 2
layer = s.layers['function_zones']
ids = {f.geometry().boundingBox().xMinimum(): f.id() for f in layer.getFeatures()}
assert set(ids) == {0, 10, 20, 40, 50, 70}
a_id, b_id, c_id = (ids[x] for x in (0, 10, 20))
assert filter_action(review, pending_label).isChecked()
assert listed_fids(review) == set(ids.values()) - {ids[70]}
preview = review.dual.findChild(ui.QToolButton, 'mFeatureListPreviewButton')
popup_actions = []


def inspect_preview_menu():
    popup = app.activePopupWidget()
    if isinstance(popup, QMenu):
        popup_actions.extend(action.text() for action in popup.actions())
        popup.close()


QTimer.singleShot(0, inspect_preview_menu)
preview.showMenu()
assert all(label in popup_actions for label in (merged_label, mergeable_label, pending_label, all_label))
click_merge_badge(review, a_id)
assert set(review.selected_fids()) == set(layer.selectedFeatureIds()) == {a_id, b_id, c_id}
assert review.merge_button.isEnabled() and layer.featureCount() == 6

layer.selectByIds([a_id, b_id, ids[70]])
app.processEvents()
assert set(review.selected_fids()) == {a_id, b_id}
assert set(layer.selectedFeatureIds()) == {a_id, b_id, ids[70]}
layer.deselect(b_id)
app.processEvents()
assert review.selected_fids() == [a_id] and review.current_feature().id() == a_id
layer.removeSelection()
app.processEvents()
assert not review.selected_fids() and not layer.selectedFeatureIds(), (review.selected_fids(), layer.selectedFeatureIds())
assert not review.ready.isEnabled() and not review.merge_button.isEnabled()
filter_action(review, all_label).trigger()
assert listed_fids(review) == set(ids.values())
layer.selectByIds([ids[70]])
app.processEvents()
assert review.selected_fids() == [ids[70]] and not review.ready.isEnabled()

filter_action(review, mergeable_label).trigger()
assert listed_fids(review) == set(ids.values()) - {ids[70]}
layer.selectByIds([a_id, b_id])
app.processEvents()
review.merge_button.click()
app.processEvents()
assert layer.featureCount() == 5
filter_action(review, merged_label).trigger()
merged_id, = listed_fids(review)
view = review.child(QgsFeatureListView)
splitter = next(widget for widget in review.dual.findChildren(QSplitter)
                if widget.count() == 2 and widget.isAncestorOf(view))
original_sizes = splitter.sizes()
label_field = layer.fields().indexFromName('label')
previous_label = layer.getFeature(merged_id)['label']
long_label = 'Довга назва об’єднаної функціональної зони для перевірки ширини списку'
assert layer.changeAttributeValue(merged_id, label_field, long_label)
splitter.setSizes([160, sum(original_sizes) - 160])
for label in (all_label, merged_label, mergeable_label, pending_label, merged_label):
    filter_action(review, label).trigger()
    app.processEvents()
    index = view.featureListModel().fidToIdx(merged_id)
    assert index.data(Qt.DisplayRole) == long_label
    row = view.visualRect(index)
    assert view.horizontalScrollBar().maximum() == 0 and row.width() == view.viewport().width()
    for slot in range(2):
        badge = review._zone_delegate.badge_rect(row, slot)
        assert view.viewport().rect().contains(badge) and view.indexAt(badge.center()) == index
assert layer.changeAttributeValue(merged_id, label_field, previous_label)
splitter.setSizes(original_sizes)
app.processEvents()
click_merge_badge(review, merged_id)
assert filter_action(review, mergeable_label).isChecked()
assert set(review.selected_fids()) == set(layer.selectedFeatureIds()) == {merged_id, c_id}

filter_action(review, pending_label).trigger()
layer.selectByIds([ids[40]])
app.processEvents()
review.ready.click()
app.processEvents()
assert ids[40] not in listed_fids(review)
filter_action(review, all_label).trigger()
assert ids[40] in listed_fids(review)
filter_action(review, mergeable_label).trigger()
assert listed_fids(review) == {merged_id, c_id}
assert not messages and not errors, (messages, errors)
plugin.cancel_migration(preserve_backup=True)
plugin.close_review(s)
print('PASS: menu filters keep both badges visible with long names, merge badges select a group, map and list sync')


plugin, inputs = session_from_sources(directory / 'manual')
s = plugin.session
s.first_stage_seen = True
s.initial_review_ids = {NAMES[0]: ['1'], NAMES[1]: ['2', '3']}
plugin.finish_phase()
review = ui.ReviewDialog(plugin)
plugin.dialog = review
review.show()
app.processEvents()
assert not review.back.isHidden()
assert review.windowTitle() == 'Узгодження функціонального зонування'
assert review.selector.isHidden() and review.layer_label.isVisible()
assert review.layer_label.text() == SCHEMA['classes']['function_zones']['alias'] + ' (function_zones)'
assert review.layer_label.geometry().bottom() < review.dual.geometry().top()
assert review.ready.text() == 'Підтвердити об’єкт'
assert review.ready.parentWidget() is review
assert not review.child(QgsAttributeForm).findChild(QComboBox, 'type').isEnabled()
assert not Session.checkpoint_files(s.folder)
review.hide_saved()
review.reopen()
app.processEvents()
assert not Session.checkpoint_files(s.folder)
review.save_session_button.click()
first_checkpoint, = Session.checkpoint_files(s.folder)
saved = Session.read_checkpoint(first_checkpoint)
assert saved['phase'] == 2
assert Session.restore(first_checkpoint).initial_review_ids == s.initial_review_ids
assert not review.split_button.isHidden() and not review.split_button.isEnabled()

# Справжні кліки Ctrl у штатному списку, а не лише програмна установка форми.
view = review.child(QgsFeatureListView)
layer = s.layers['function_zones']
ordered = sorted(layer.getFeatures(), key=lambda feature: feature.geometry().boundingBox().xMinimum())
for feature, modifier in ((ordered[0], Qt.NoModifier), (ordered[2], Qt.ControlModifier)):
    rect = view.visualRect(view.featureListModel().fidToIdx(feature.id()))
    QTest.mouseClick(view.viewport(), Qt.LeftButton, modifier, rect.center())
    app.processEvents()
print('NATIVE_SELECTION', view.currentEditSelection(), 'MAP', s.layers['function_zones'].selectedFeatureIds(), 'MODE', review.child(QgsAttributeForm).mode())
assert len(review.selected_fids()) == 2, review.selected_fids()
assert review.child(QgsAttributeForm).mode() == QgsAttributeEditorContext.MultiEditMode
assert review.ready.text() == 'Підтвердити об’єкти'
assert review.merge_button.isEnabled() and not review.split_button.isEnabled()
review.child(QgsAttributeForm).changeAttribute('height', 42)
review.save_form()
assert all(s.layers['function_zones'].getFeature(fid)['height'] == 42 for fid in review.selected_fids())
assert len(Session.checkpoint_files(s.folder)) == 1
assert Session.read_checkpoint(first_checkpoint) == saved
if os.name == 'nt':
    first_checkpoint.chmod(stat.S_IREAD)
    s.folder.chmod(stat.S_IREAD)
try:
    review.save_session_button.click()
    latest_checkpoint, previous_checkpoint = Session.checkpoint_files(s.folder)
    assert previous_checkpoint == first_checkpoint
    assert Session.read_checkpoint(previous_checkpoint) == saved
    restored = Session.restore(latest_checkpoint)
    assert snapshot(restored.layers['function_zones']) == snapshot(s.layers['function_zones'])
finally:
    if os.name == 'nt':
        first_checkpoint.chmod(stat.S_IWRITE)
        s.folder.chmod(stat.S_IWRITE)
print('PASS: repeated save restores the latest edits with the previous checkpoint and its folder read-only')
review.grab().save(str(directory / 'review_operations_preview.png'))

# Перевірка відмови й підтвердження групового об’єднання.
before = s.layers['function_zones'].featureCount()
with patch.object(ui.QMessageBox, 'question', return_value=ui.QMessageBox.No):
    review.merge_button.click()
assert s.layers['function_zones'].featureCount() == before
review.merge_button.click()
app.processEvents()
assert s.layers['function_zones'].featureCount() == before
assert 'спільними відрізками меж' in messages.pop()[1]
adjacent = [f.id() for f in layer.getFeatures() if f.geometry().boundingBox().xMinimum() < 20]
assert len(adjacent) == 2
review.child(QgsFeatureListView).setEditSelection(adjacent)
review.update_selected()
review.merge_button.click()
app.processEvents()
assert layer.featureCount() == 3, messages[-2:]
assert len(review.selected_fids()) == 1 and review.split_button.isEnabled()
assert 'stores' in s.pending['function_zones'][str(review.selected_fids()[0])]
assert badge_painted(review.child(QgsFeatureListView), review.selected_fids()[0], 1, '#d9e7f7')
review.save_session_button.click()
latest_checkpoint = Session.checkpoint_files(s.folder)[0]
saved = Session.read_checkpoint(latest_checkpoint)
assert saved['version'] == 1
assert any(row['fid'] < 0 for row in saved['layers']['function_zones']['features'])
assert zone_review_state(Session.restore(latest_checkpoint)) == zone_review_state(s)
review.split_button.click()
app.processEvents()
assert s.layers['function_zones'].featureCount() == 4
assert len(review.selected_fids()) == 2
assert not review.split_button.isEnabled() and review.merge_button.isEnabled()
review.save_session_button.click()
latest_checkpoint = Session.checkpoint_files(s.folder)[0]
assert zone_review_state(Session.restore(latest_checkpoint)) == zone_review_state(s)
print('PASS: saved sessions restore merged and split zones with their matching queue and provenance')
assert not messages, messages
# Клік без модифікатора повертає одну форму; Shift вибирає діапазон.
view = review.child(QgsFeatureListView)
for row, modifier in ((0, Qt.NoModifier), (2, Qt.ShiftModifier)):
    QTest.mouseClick(view.viewport(), Qt.LeftButton, modifier, view.visualRect(view.model().index(row, 0)).center())
    app.processEvents()
assert len(review.selected_fids()) == 3
assert review.child(QgsAttributeForm).mode() == QgsAttributeEditorContext.MultiEditMode
# Неповна група не підтверджується частково.
ids = review.selected_fids()
layer = s.layers['function_zones']
layer.changeAttributeValue(ids[0], layer.fields().indexFromName('height'), None)
review.dual.setMultiEditEnabled(False)
review.child(QgsFeatureListView).setEditSelection(ids)
review.update_selected()
before_pending = set(s.pending['function_zones'])
review.ready.click()
assert set(s.pending['function_zones']) == before_pending
assert messages[-1][0] == 'warning' and 'height' not in messages[-1][1]  # повідомлення має український псевдонім
review.child(QgsAttributeForm).changeAttribute('height', 10)
review.save_form()
assert not errors, errors

print('PASS: native Ctrl selection, multi edit, locked type, icon enablement, confirmation, merge/split, manual-only JSON')

# Повернення показує початкову чергу та відкидає правки похідних зон.
review.back.click()
app.processEvents()
assert s.phase == 1 and s.review_previous
assert review.selector.isVisible() and review.layer_label.isHidden()
assert 'function_zones' not in s.layers
assert all(l.isEditable() for l in s.layers.values())
assert review.selector.currentData() == NAMES[1]
assert review.selector.currentText() == f"{SCHEMA['classes'][NAMES[1]]['alias']} ({NAMES[1]})"
view = review.child(QgsFeatureListView)
assert {view.featureListModel().idxToFid(view.model().index(row, 0)) for row in range(view.model().rowCount())} == {2, 3}
review.selector.setCurrentIndex(review.selector.findData(NAMES[0]))
view = review.child(QgsFeatureListView)
assert review.selector.currentText() == f"{SCHEMA['classes'][NAMES[0]]['alias']} ({NAMES[0]})"
assert view.model().rowCount() == 1
assert view.featureListModel().idxToFid(view.model().index(0, 0)) == 1
review.ready.click()
app.processEvents()
assert s.phase == 2 and s.layers['function_zones'].featureCount() == 4
assert all(f['height'] == 10 for f in s.layers['function_zones'].getFeatures())
assert len(Session.checkpoint_files(s.folder)) == 2
review.hide()
print('PASS: previous stage drops derived edits and regenerates zones from projected source')

# Групова галочка підтверджує всі виділені, фінальний шар розташований над джерелами.
queued_checks = []


def check_compatibility_later(layer):
    def check():
        try:
            queued_checks.append(layer.type())
        except RuntimeError as error:
            queued_checks.append(str(error))
    QTimer.singleShot(0, check)


removed = project.addMapLayer(QgsVectorLayer('Polygon?crs=EPSG:5562', 'reproduce immediate removal', 'memory'))
check_compatibility_later(removed)
project.removeMapLayer(removed.id())
app.processEvents()
assert 'QgsVectorLayer has been deleted' in queued_checks.pop()
preview = s.layers['function_zones']
preview_id = preview.id()
review.child(QgsFeatureListView).setEditSelection([f.id() for f in preview.getFeatures()])
review.update_selected()
check_compatibility_later(iface.activeLayer())
preview.editingStopped.connect(lambda: check_compatibility_later(iface.activeLayer()))
review.ready.click()
app.processEvents()
assert s.completed and not s.writing
assert queued_checks == [QgsMapLayer.VectorLayer, QgsMapLayer.VectorLayer]
assert iface.activeLayer() == inputs[NAMES[1]] and project.mapLayer(preview_id) is None
wait_until(lambda: ui.sip.isdeleted(preview), 'Detached preview was not deleted after the queued checks')
assert not review.isVisible()
assert not Session.checkpoint_files(s.folder)
assert messages[-1][0] == 'info' and '<a href=' in messages[-1][1] and '<b>в папці</b>' in messages[-1][1]
nodes = project.layerTreeRoot().findLayers()
zone_node = next(n for n in nodes if n.layer() and source(n.layer())['name'] == 'function_zones')
assert nodes.index(zone_node) < min(nodes.index(project.layerTreeRoot().findLayer(l.id())) for l in inputs.values())
print('PASS: bulk green check, final layer order, backup link, service JSON cleanup')
print('PASS: Cartography Tools-style queued layer inspection survives migration cleanup')

# Помилка оформлення після запису: дані завершені, повторного запису немає.
plugin, inputs = session_from_sources(directory / 'style_failure')
plugin.finish_phase()
plugin.session.pending['function_zones'] = {}
with patch.object(ui, 'apply_layer_style', side_effect=ValueError('INJECTED_STYLE_ERROR')):
    plugin.finish_phase()
assert plugin.session.completed and not plugin.session.writing
assert all(has_new_structure(fresh(source(l)), name) for name, l in inputs.items())
assert messages[-1][0] == 'warning' and 'INJECTED_STYLE_ERROR' in messages[-1][1]
print('PASS: post-write style failure leaves completed state and retained data')

# Запуск поряд із мігрованими шарами; фільтр зупиняє запуск до резервування.
plugin, inputs = session_from_sources(directory / 'startup')
for layer in list(plugin.session.layers.values()): project.removeMapLayer(layer.id())
plugin = ui.MigratorPlugin(iface)
newpath = directory / 'already_new.gpkg'
for name in (*NAMES, 'function_zones'):
    write_layer(make_layer(name, QgsCoordinateReferenceSystem('EPSG:5562')), newpath, name, 'GPKG')
    project.addMapLayer(QgsVectorLayer(str(newpath) + '|layername=' + name, name, 'ogr'))
project.write(str(directory / 'project.qgz'))
inputs[NAMES[0]].setSubsetString('"fid" = 1')
project.write()
plugin.run()
assert plugin.session is None and 'фільтр' in messages[-1][1]
assert not (directory / 'startup/fz_migrator_backup').exists()
inputs[NAMES[0]].setSubsetString('')
project.write()
inputs[NAMES[0]].startEditing()
assert not inputs[NAMES[0]].isModified()
plugin.run()
wait_for_geometry(plugin)
assert plugin.session is not None, messages[-1]
assert not inputs[NAMES[0]].isEditable()
assert plugin.session.phase == 2 and not plugin.session.first_stage_seen
assert not plugin.dialog.back.isHidden()
assert not Session.checkpoint_files(plugin.session.folder)
plugin.dialog.back.click()
assert plugin.session.phase == 1 and plugin.session.review_previous
assert plugin.dialog.selector.isHidden() and plugin.dialog.dual is None
assert plugin.dialog.layer_label.text() == 'На цьому етапі немає об’єктів для узгодження.'
assert plugin.dialog.ready.isEnabled() and plugin.dialog.ready.text() == 'Продовжити'
plugin.dialog.ready.click()
assert plugin.session.phase == 2
plugin.dialog.hide()
print('PASS: filtered input rejected before backup, clean editing stopped, migrated other data ignored, empty first stage skipped')

# За відсутності невідповідностей вікно закривається після перевірки, службовий JSON не створюється.
project.clear()
source_data = original_layer(same=True)
plugin, inputs = session_from_sources(directory / 'no_review', source_data)
for layer in list(plugin.session.layers.values()): project.removeMapLayer(layer.id())
plugin = ui.MigratorPlugin(iface)
project.write(str(directory / 'no_review.qgz'))
plugin.run()
wait_for_geometry(plugin)
assert plugin.session.completed and plugin.dialog is None
assert not Session.checkpoint_files(plugin.session.folder)
assert not any(p.name.startswith('session') for p in plugin.session.folder.iterdir())
assert project.mapLayersByName(SCHEMA['classes']['function_zones']['alias'])
print('PASS: both empty queues skip review and save automatically without session JSON')

# Стандартне повідомлення справді дозволяє відкривати посилання на каталог.
from qgis.PyQt.QtCore import QTimer
from qgis.PyQt.QtWidgets import QLabel
link_checks = []
def inspect_link():
    box = app.activeModalWidget()
    label = box.findChild(QLabel, 'qt_msgbox_label')
    link_checks.append(label is not None and label.openExternalLinks())
    box.accept()
QTimer.singleShot(0, inspect_link)
ui.QMessageBox._show(iface.mainWindow(), 'Резервні копії', '<a href="file:///C:/">в папці</a>', ui.QMessageBox.Information)
assert link_checks == [True]

plugin, inputs = session_from_sources(directory / 'failed_automatic_build')
plugin.session.geometry_checked = True
with patch.object(ui, 'zones', side_effect=ValueError('INJECTED_BUILD_ERROR')):
    try:
        plugin.activate(inputs)
    except ValueError as error:
        assert str(error) == 'INJECTED_BUILD_ERROR'
    else:
        raise AssertionError('Expected zone build failure')
assert plugin.session is None
assert all(not layer.readOnly() for layer in inputs.values())
assert all(layer.isValid() for layer in inputs.values())
print('PASS: failed automatic phase unlocks inputs and releases previews for a new launch')

# Скасування: Windows ReadOnly каталог/файли й справжнє блокування видалення.
import ctypes
logs = []
QgsApplication.messageLog().messageReceived.connect(lambda message, tag, level: logs.append(message))
def cancel_review(name, invalid_form=False):
    plugin, inputs = session_from_sources(directory / name)
    s = plugin.session
    s.folder = directory / name / 'fz_migrator_backup' / '20261118_151303_522790'
    s.folder.mkdir(parents=True)
    backup_file(s.infos[NAMES[0]]['path'], s.folder / 'source.gpkg')
    s.pending[NAMES[0]] = {'1': {'type': 'Тест узгодження'}}
    for original in inputs.values(): original.setReadOnly(True)
    if invalid_form:
        layer = s.layers[NAMES[0]]
        idx = layer.fields().indexFromName('source')
        layer.setConstraintExpression(idx, 'FALSE', 'Тестове обмеження')
        layer.setFieldConstraint(idx, QgsFieldConstraints.ConstraintExpression, QgsFieldConstraints.ConstraintStrengthHard)
    dialog = ui.ReviewDialog(plugin)
    plugin.dialog = dialog
    dialog.show()
    app.processEvents()
    assert dialog.windowTitle() == 'Узгодження функціонального зонування'
    assert dialog.selector.isVisible() and dialog.selector.count() == 2
    assert dialog.selector.currentText() == SCHEMA['classes'][NAMES[0]]['alias'] + ' (' + NAMES[0] + ')'
    return plugin, inputs, dialog

plugin, inputs, review = cancel_review('cancel_readonly', invalid_form=True)
s = plugin.session
review.child(QgsAttributeForm).changeAttribute('source', 'Незбережена зміна')
app.processEvents()
before_cancel_logs = len(logs)
before_originals = {name: fingerprint(fresh(info)) for name, info in s.infos.items()}
folder = s.folder
if os.name == 'nt':
    for path in (folder / 'source.gpkg', folder, folder.parent): os.chmod(path, stat.S_IREAD)
with patch.object(ui.QMessageBox, 'question', return_value=ui.QMessageBox.No):
    review.cancel_migration()
assert plugin.session is s and folder.exists() and review.dual is not None
with patch.object(review, 'save_form', side_effect=AssertionError('Cancellation must not save the form')):
    review.cancel_migration()
assert plugin.session is None and s.completed
assert not folder.parent.exists()
assert not review.isVisible()
assert len(logs) == before_cancel_logs, logs[before_cancel_logs:]
assert all(fingerprint(fresh(source(layer))) == before_originals[name] and not layer.readOnly() for name, layer in inputs.items())
print('PASS: cancellation discards the form without saving or new warnings, removes Windows ReadOnly backups and empty parent')

if os.name == 'nt':
    plugin, inputs, review = cancel_review('cancel_locked')
    s = plugin.session
    folder = s.folder
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    kernel.CreateFileW.restype = ctypes.c_void_p
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.CreateFileW(str(folder / 'source.gpkg'), 0x80000000, 1, None, 3, 0x80, None)
    assert handle not in (None, ctypes.c_void_p(-1).value)
    try:
        review.cancel_migration()
        assert plugin.session is s and s.cancelling and not s.completed
        assert review.isVisible() and folder.exists()
        assert messages[-1][0] == 'critical'
        plugin.run()
        assert plugin.session is s and review.isVisible()
    finally:
        kernel.CloseHandle(handle)
    review.cancel_migration()
    assert plugin.session is None and s.completed and not folder.parent.exists()
    print('PASS: actual Windows file lock keeps cancellation retryable; second attempt removes session and parent')
assert not errors, errors


def migrated_with_backup(folder, gpkg):
    project.clear()
    folder.mkdir()
    original = original_layer(same=True)
    column = original.fields().indexFromName('res_un')
    original.dataProvider().changeAttributeValues({f.id(): {column: None} for f in original.getFeatures()})
    inputs = {}
    for name in NAMES:
        source_dir = folder if gpkg or name == NAMES[1] else folder / 'existing'
        source_dir.mkdir(exist_ok=True)
        path = source_dir / ('sources.gpkg' if gpkg else name + '.geojson')
        write_layer(original, path, name, 'GPKG' if gpkg else 'GeoJSON')
        inputs[name] = QgsVectorLayer(str(path) + ('|layername=' + name if gpkg else ''), 'Вихідний ' + name, 'ogr')
        project.addMapLayer(inputs[name])
    unexpected_path = folder / 'sources.gpkg'
    if gpkg:
        write_layer(original, unexpected_path, 'unrelated', 'GPKG')
    inputs[NAMES[0]].setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol.createSimple({'color': '18,52,86,255'})))
    original_fps = {name: fingerprint(fresh(source(layer))) for name, layer in inputs.items()}
    assert project.write(str(folder / 'project.qgz'))
    plugin = ui.MigratorPlugin(iface)
    plugin.run()
    wait_for_geometry(plugin)
    assert plugin.session is not None and plugin.session.completed, messages[-4:]
    assert project.write()
    updated = {}
    for layer in project.mapLayers().values():
        info = source(layer)
        updated.setdefault(info['name'], []).append(info)
    backup = backups.find_backup(project.fileName(), updated)
    assert backup is not None, (project.fileName(), updated)
    assert all('можна видалити' in (copy.parent / 'README.txt').read_text(encoding='utf-8') for copy in backup.copies.values())
    return plugin, inputs, original_fps, updated, backup


def click_completed(text):
    box = app.activeModalWidget()
    assert box.windowTitle() == 'Готово'
    assert 'наказом № 1776' in box.text() or 'відкочено' in box.text()
    button = next(button for button in box.buttons() if button.text() == text)
    button.click()


from qgis.PyQt.QtCore import QTimer
from fz_operations import backups
plugin, inputs, original_fps, updated, backup = migrated_with_backup(directory / 'restore_gpkg', gpkg=True)
with sqlite3.connect(str(backup.folder.parent.parent / 'sources.gpkg')) as db:
    db.execute("CREATE TABLE user_notes (text TEXT)")
    db.execute("INSERT INTO user_notes VALUES ('після міграції')")
    db.execute('DELETE FROM unrelated WHERE fid = 1')
QTimer.singleShot(0, lambda: click_completed('Відкотити міграцію'))

def confirm_restore(*args):
    assert 'після міграції буде втрачено' in args[-1]
    QTimer.singleShot(0, lambda: click_completed('Закрити'))
    return ui.QMessageBox.Yes

warning_count = sum(kind == 'warning' for kind, _ in messages)
with patch.object(ui.QMessageBox, 'question', side_effect=confirm_restore):
    plugin.run()
assert sum(kind == 'warning' for kind, _ in messages) == warning_count, messages[-3:]
assert all(fingerprint(fresh(source(layer))) == original_fps[name] for name, layer in inputs.items())
assert all(layer.name() == 'Вихідний ' + name for name, layer in inputs.items())
assert inputs[NAMES[0]].renderer().symbol().color().name() == '#123456'
with sqlite3.connect(source(inputs[NAMES[1]])['path']) as db:
    assert db.execute('SELECT text FROM user_notes').fetchall() == [('після міграції',)]
    assert db.execute('SELECT COUNT(*) FROM unrelated').fetchone() == (3,)
    assert not db.execute("SELECT 1 FROM gpkg_contents WHERE table_name='function_zones'").fetchone()
    assert db.execute('PRAGMA integrity_check').fetchone() == ('ok',)
assert backup.project_copy.is_file() and not backups.find_backup(project.fileName(), updated)
backup.delete()
assert not backup.folder.exists()
print('PASS: dialog rollback restores GeoPackage layers and style, preserves unrelated changes and backup')

plugin, inputs, original_fps, updated, backup = migrated_with_backup(directory / 'delete_gpkg', gpkg=True)
migrated_fps = {name: fingerprint(fresh(source(layer))) for name, layer in inputs.items()}
if os.name == 'nt':
    backup.folder.chmod(stat.S_IREAD)
    backup.folder.parent.chmod(stat.S_IREAD)
QTimer.singleShot(0, lambda: click_completed('Видалити резервну копію'))
plugin.run()
assert not backup.folder.parent.exists()
assert all(fingerprint(fresh(source(layer))) == migrated_fps[name] for name, layer in inputs.items())
plugin.run()
assert 'Резервну копію для цього проєкту не знайдено' in messages[-1][1]
print('PASS: dialog removal deletes only the backup; migrated layers stay available')

plugin, inputs, original_fps, updated, backup = migrated_with_backup(directory / 'restore_json', gpkg=False)
(backup.folder / backups.BACKUP_INFO).unlink()
backup = backups.find_backup(project.fileName(), updated)
assert backup is not None, 'Legacy backup must match its archived project and sources'
geojson_zone = Path(updated[backups.ZONES][0]['path'])
migrated_fps = {name: fingerprint(fresh(source(layer))) for name, layer in inputs.items()}
original_replace = backups.replace_json
failed = False

def fail_second_write(staged, path):
    global failed
    if path.name == NAMES[1] + '.geojson' and not failed:
        failed = True
        raise OSError('injected write failure')
    original_replace(staged, path)

with patch.object(backups, 'replace_json', side_effect=fail_second_write):
    try:
        plugin.restore_migration(backup)
    except OSError:
        pass
    else:
        raise AssertionError('Injected write must fail')
assert all(fingerprint(fresh(source(layer))) == migrated_fps[name] for name, layer in inputs.items())
assert geojson_zone.is_file() and backup.verify()
plugin.restore_migration(backup)
assert not geojson_zone.exists()
assert all(fingerprint(fresh(source(layer))) == original_fps[name] for name, layer in inputs.items())
backup.delete()
assert not any(copy.parent.exists() for copy in backup.copies.values())
print('PASS: legacy backup in two directories, GeoJSON rollback, recovery from partial failure and deletion')


def preparation_sources(folder, collapse=False):
    previous, layers = session_from_sources(folder, original_layer(same=True))
    for preview in previous.session.layers.values():
        project.removeMapLayer(preview.id())
    projected = layers[NAMES[1]]
    ordered = sorted(projected.getFeatures(), key=lambda f: f.geometry().boundingBox().xMinimum())
    changes = {ordered[1].id(): QgsGeometry.fromWkt('POLYGON((5 0,20 0,20 10,5 10,5 0))')}
    if collapse:
        changes[ordered[2].id()] = QgsGeometry.fromWkt('POLYGON((30 0,30.00002 0,30.00002 10,30 10,30 0))')
    assert projected.dataProvider().changeGeometryValues(changes)
    projected.updateExtents()
    assert project.write(str(folder / 'project.qgz'))
    return layers, ordered[1].id(), ordered[2].id()


layers, overlap_fid, _ = preparation_sources(directory / 'prepare_both')
existing, projected = [layers[name] for name in NAMES]
overlap = projected.getFeature(overlap_fid).geometry()
assert existing.dataProvider().changeGeometryValues({overlap_fid: overlap})
for layer in layers.values():
    assert layer.dataProvider().changeAttributeValues({overlap_fid: {layer.fields().indexFromName('type'): '10201.1'}})
unrelated = project.addMapLayer(QgsVectorLayer('Polygon?crs=EPSG:5562', 'unrelated', 'memory'))
root = project.layerTreeRoot()
root.findLayer(existing.id()).setItemVisibilityChecked(False)
assert project.write(str(directory / 'prepare_both' / 'project.qgz'))
initial = {name: fingerprint(fresh(source(layer))) for name, layer in layers.items()}
project.setDirty(False)
plugin = ui.MigratorPlugin(iface)
with patch.object(ui.QMessageBox, 'choose', return_value='both') as choose:
    plugin.run()
    wait_for_geometry(plugin)
dialog, session = plugin.dialog, plugin.session
assert session is not None and dialog is not None, (choose.call_args_list, messages[-3:])


def assert_focused(active, hidden):
    assert iface.active_layer == active
    assert root.findLayer(active.id()).isVisible()
    assert all(not root.findLayer(layer.id()).isVisible() for layer in hidden)
    assert root.findLayer(unrelated.id()).isVisible()


assert session.topology_layer == NAMES[0] and dialog.tabs.currentIndex() == 0
assert dialog.tabs.tabText(0) == 'Топологія функціонального використання'
assert dialog.tabs.tabText(1) == 'Топологія функціонального призначення'
assert dialog.defects and not session.layers
assert_focused(existing, [projected])
assert dialog.save_session_button.isHidden() and dialog.cancel_button.isHidden()
backup = ui.MigrationBackup(Path(project.fileName()), session.infos, session.folder.name)
assert backup.verify(status='pending')
assert ui.restore_names('pending') == NAMES
clean = QgsGeometry.fromWkt('MULTIPOLYGON(((10 0,20 0,20 10,10 10,10 0)))')
assert existing.changeGeometry(overlap_fid, clean)
dialog.ready.click()
wait_for_geometry(plugin)
assert session.topology_layer == NAMES[1] and dialog.tabs.currentIndex() == 1 and dialog.defects
assert_focused(projected, [existing])
assert fresh(source(existing)).getFeature(overlap_fid).geometry().isGeosEqual(clean)
assert fingerprint(fresh(source(projected))) == initial[NAMES[1]] and not session.layers
assert projected.changeGeometry(overlap_fid, clean)
dialog.ready.click()
wait_for_geometry(plugin)
assert session.phase == 1 and dialog.tabs.currentIndex() == 2
assert dialog.cancel_button.isVisible() and dialog.save_session_button.isVisible()
assert not dialog.cancel_button.icon().isNull()
assert dialog.selector.count() == 2
first = session.layers[dialog.name]
second = next(layer for layer in session.layers.values() if layer != first)
assert_focused(first, [existing, projected, second])
root.findLayer(first.id()).setItemVisibilityChecked(False)
dialog.refresh()
assert not root.findLayer(first.id()).isVisible()
dialog.selector.setCurrentIndex(1 - dialog.selector.currentIndex())
assert_focused(second, [existing, projected, first])
type_combo = dialog.child(QgsAttributeForm).findChild(QComboBox, 'type')
type_combo.setCurrentIndex(0)
dialog.ready.click()
assert dialog.name == next(name for name, layer in session.layers.items() if layer == first)
assert_focused(first, [existing, projected, second])
dialog.save_session_button.click()
assert Session.restore(Session.checkpoint_files(session.folder)[0]).check_land_use
plugin.cancel_migration(preserve_backup=True)
plugin.close_review(session)
assert not root.findLayer(existing.id()).isVisible() and root.findLayer(projected.id()).isVisible()
plugin.restore_migration(backup, status='pending', completed=False)
assert all(fingerprint(fresh(source(layer))) == initial[name] for name, layer in layers.items())
print('PASS: optional topology use then purpose, preflight backup restores both, and review focuses only session layers')


layers, overlap_fid, narrow_fid = preparation_sources(directory / 'prepare_grid', collapse=True)
plugin = ui.MigratorPlugin(iface)
projected, existing = layers[NAMES[1]], layers[NAMES[0]]
existing_narrow = QgsGeometry.fromWkt('POLYGON((30 0,30.00002 0,30.00002 10,30 10,30 0))')
assert existing.dataProvider().changeGeometryValues({narrow_fid: existing_narrow})
allow_scan = Event()
scan_started = Event()
check_projected = ui.check_projected
reported_progress = []


def wait_before_scan(layer, **options):
    scan_started.set()
    assert allow_scan.wait(10), 'GUI did not release the initial check'
    emit = options['progress']

    def report(stage, percent):
        reported_progress.append((stage, percent))
        emit(stage, percent)

    options['progress'] = report
    return check_projected(layer, **options)


with patch.object(ui.QMessageBox, 'choose', return_value='purpose') as choose_topology, \
     patch.object(ui.QMessageBox, 'question') as confirmation, \
     patch.object(ui, 'check_projected', side_effect=wait_before_scan) as scan:
    try:
        plugin.run()
        wait_until(scan_started.is_set, 'Initial check did not start')
        QTest.qWait(30)
        dialog = plugin.dialog
        assert dialog.isVisible() and dialog.tabs.currentIndex() == 0
        bar = dialog.geometry_progress
        assert bar.isVisible() and dialog.defect_table.isHidden()
        assert dialog.geometry_progress_text.parentWidget() is bar
        assert 'Виконується перевірка топології' in dialog.geometry_progress_text.text()
        page = dialog.geometry_panel
        assert bar.geometry().bottom() == page.height() - page.layout().contentsMargins().bottom() - 1
        plugin.run()
        assert plugin.dialog is dialog and scan.call_count == 1
        assert not dialog.ready.isEnabled() and not dialog.auto_repair_button.isEnabled()
        assert choose_topology.call_count == 1 and not confirmation.called
        assert 'Функціональне використання' in choose_topology.call_args.args[2]
    finally:
        allow_scan.set()
    wait_for_geometry(plugin)
assert plugin.session.phase == 0 and plugin.dialog.tabs.currentIndex() == 0
dialog = plugin.dialog
assert dialog.geometry_progress.isHidden() and dialog.defect_table.isVisible()
assert reported_progress[0] == ('Перевіряємо геометрію…', 0)
assert ('Перевіряємо геометрію…', 100) in reported_progress
assert ('Перевіряємо перекриття та спільні межі…', 100) in reported_progress
print('PASS: first tab stays responsive with progress at the bottom until the background scan completes')
assert dialog.ready.text() == 'Перевірити'
assert dialog.grid_notice.isHidden()
assert not dialog.try_grid.isHidden()
dialog.try_grid.click()
wait_for_geometry(plugin)
assert {d.kind for d in dialog.defects} == {'Втрата геометрії після округлення', 'Перекриття'}
combo = dialog.defect_filter
combo.setCurrentText('Втрата геометрії після округлення')
app.processEvents()
option = QStyleOptionComboBox()
combo.initStyleOption(option)
text_area = combo.style().subControlRect(QStyle.CC_ComboBox, option, QStyle.SC_ComboBoxEditField, combo)
assert text_area.width() >= combo.fontMetrics().horizontalAdvance(combo.currentText())
combo.setCurrentIndex(0)
row = next(i for i, d in enumerate(dialog.defects) if d.kind == 'Перекриття')
iface.canvas.setDestinationCrs(projected.crs())
dialog.defect_table.setCurrentCell(row, 0)
assert dialog.marker is not None and dialog.marker.numberOfVertices() > 0
assert iface.canvas.extent().contains(dialog.defects[row].geometry.boundingBox().center())
assert not projected.readOnly() and not existing.isEditable()
assert dialog.save_session_button.isHidden() and dialog.cancel_button.isHidden()
dialog.save_session()
assert not Session.checkpoint_files(plugin.session.folder)
assert projected.changeGeometry(narrow_fid, QgsGeometry.fromWkt('POLYGON((30.00028 0,40 0,40 10,30.00028 10,30.00028 0))'))
dialog.ready.click()
assert dialog.defect_table.isVisible() and dialog.geometry_progress.isVisible()
assert dialog.geometry_progress.geometry().top() > dialog.defect_table.geometry().bottom()
wait_for_geometry(plugin)
assert dialog.geometry_progress.isHidden()
assert [d.kind for d in dialog.defects] == ['Перекриття']
assert projected.isModified()
assert abs(fresh(source(projected)).getFeature(narrow_fid).geometry().boundingBox().width() - 0.00002) < 1e-8
assert abs(projected.getFeature(narrow_fid).geometry().boundingBox().xMinimum() - 30.00028) < 1e-8
assert dialog.grid_notice.isHidden()

# Неоднозначний старий код залишає другу вкладку відкритою для перевірки повернення.
assert existing.dataProvider().changeAttributeValues({narrow_fid: {existing.fields().indexFromName('type'): '10201.1'}})
assert projected.changeGeometry(overlap_fid, QgsGeometry.fromWkt('POLYGON((10 0,20 0,20 10,10 10,10 0))'))
dialog.ready.click()
wait_for_geometry(plugin)
assert plugin.session.phase == 1 and dialog.tabs.currentIndex() == 1, dialog.geometry_status.text()
pending_type = next(iter(plugin.session.pending[NAMES[0]].values()))['type']
assert pending_type == 'Виберіть відповідник старого коду 10201.1'
first_review = dict(plugin.session.initial_review_ids)
assert first_review == {NAMES[0]: list(plugin.session.pending[NAMES[0]]), NAMES[1]: []}
with patch.object(plugin.session, 'pending', {}), patch.object(plugin.session, 'initial_review_ids', {}):
    plugin.session.recover_initial_review_ids()
    assert plugin.session.initial_review_ids == first_review
type_combo = dialog.child(QgsAttributeForm).findChild(QComboBox, 'type')
assert type_combo.toolTip() == pending_type + ' – території адміністративно-управлінських закладів'
assert dialog.grid_notice.text() == 'Геометрію округлено до точності 0,5 мм'
assert projected.readOnly() and existing.readOnly()
assert not projected.isEditable()
assert abs(projected.getFeature(narrow_fid).geometry().boundingBox().xMinimum() - 30.0005) < 1e-8
assert abs(existing.getFeature(narrow_fid).geometry().boundingBox().width() - 0.00002) < 1e-8
cached_layers = dict(plugin.session.layers)
dialog.previous_stage()
assert plugin.session.phase == 0 and dialog.tabs.currentIndex() == 0
assert not projected.readOnly() and not existing.readOnly()
assert dialog.grid_notice.isVisible() and dialog.grid_notice.text() == 'Геометрію округлено до точності 0,5 мм'
dialog.ready.click()
wait_for_geometry(plugin)
assert plugin.session.phase == 1 and plugin.session.layers == cached_layers
assert projected.readOnly() and plugin.dialog is dialog
plugin.cancel_migration(preserve_backup=True)
dialog.hide()
print('PASS: grid probe, map marker, no topology checkpoint, persisted precision label and back/forward with one dialog')


layers, overlap_fid, narrow_fid = preparation_sources(directory / 'standard_overlap', collapse=True)
plugin = ui.MigratorPlugin(iface)
projected = layers[NAMES[1]]
kind_index = projected.fields().indexFromName('type')
assert projected.dataProvider().changeAttributeValues({overlap_fid: {kind_index: 'інший тип'}})
gap_search_started = Event()
allow_gap_search = Event()


def pause_at_gap_search(layer, **options):
    emit = options['progress']

    def report(stage, percent):
        emit(stage, percent)
        if stage == 'Шукаємо замкнені проміжки…':
            gap_search_started.set()
            assert allow_gap_search.wait(10), 'GUI did not release the gap search'

    options['progress'] = report
    return check_projected(layer, **options)


with patch.object(ui.QMessageBox, 'choose', return_value='purpose') as choose, \
     patch.object(ui, 'check_projected', side_effect=pause_at_gap_search):
    try:
        plugin.run()
        wait_until(gap_search_started.is_set, 'Gap search did not start')
        wait_until(lambda: plugin.dialog.geometry_progress_text.text() == 'Шукаємо замкнені проміжки…',
                   'Gap search was not shown')
        bar = plugin.dialog.geometry_progress
        assert bar.isVisible() and bar.minimum() == bar.maximum() == 0
    finally:
        allow_gap_search.set()
    wait_for_geometry(plugin)
assert choose.call_count == 1 and plugin.session.phase == 0 and plugin.session.topology_grids[NAMES[1]].size is None
assert plugin.dialog.grid_notice.isHidden()
assert [d.kind for d in plugin.dialog.defects] == ['Перекриття']
assert overlap_fid in plugin.dialog.defects[0].ids and plugin.dialog.defects[0].geometry.area() > 0
assert abs(projected.getFeature(narrow_fid).geometry().boundingBox().width() - 0.00002) < 1e-8
assert not plugin.dialog.try_grid.isHidden()
plugin.dialog.try_grid.click()
wait_for_geometry(plugin)
grid = plugin.session.topology_grids[NAMES[1]]
assert plugin.session.phase == 0 and grid.size == 0.0005 and not grid.applied
assert plugin.dialog.try_grid.isHidden()
assert plugin.dialog.grid_notice.isHidden()
assert any(d.kind == 'Втрата геометрії після округлення' for d in plugin.dialog.defects)
print('PASS: skipping snap checks all original-coordinate polygons across codes without a loss or precision notice')


for recovery in ('retry', 'deferred', 'save_while_hidden'):
    layers, overlap_fid, _ = preparation_sources(directory / ('autosave_' + recovery))
    projected, existing = layers[NAMES[1]], layers[NAMES[0]]
    assert existing.dataProvider().changeAttributeValues({overlap_fid: {existing.fields().indexFromName('type'): 'невідомий'}})
    assert projected.startEditing()
    corrected = QgsGeometry.fromWkt('POLYGON((10.00003 0,20 0,20 10,10.00003 10,10.00003 0))')
    assert projected.changeGeometry(overlap_fid, corrected)
    source_info = source(projected)
    before = fresh(source_info).getFeature(overlap_fid).geometry()
    assert project.write()
    plugin = ui.MigratorPlugin(iface)
    errors_on_commit = ['Test provider error'] if recovery == 'retry' else []
    commit = projected.commitChanges

    with patch.object(projected, 'commitChanges', return_value=False), \
         patch.object(projected, 'commitErrors', return_value=errors_on_commit):
        plugin.run()
        wait_for_geometry(plugin)
    dialog = plugin.dialog
    assert plugin.session.phase == 0 and projected.isModified() and not projected.readOnly()
    assert (errors_on_commit or ['QGIS ще не підтвердив збереження'])[0] in dialog.geometry_status.text()
    assert fresh(source_info).getFeature(overlap_fid).geometry().asWkb() == before.asWkb()
    if recovery == 'retry':
        dialog.ready.click()
    elif recovery == 'deferred':
        QTimer.singleShot(0, commit)
    elif recovery == 'save_while_hidden':
        app.processEvents()
        assert plugin.session.phase == 0 and projected.isModified()
        dialog.hide_saved()
        assert projected.commitChanges(False) and projected.isEditable()
    wait_until(lambda: plugin.session.phase == 1, f'{recovery}: recheck did not resume the migration')
    assert not projected.isModified(), recovery
    assert plugin.session.phase == 1 and dialog.tabs.currentIndex() == 1, (recovery, dialog.geometry_status.text())
    assert not projected.isEditable() and projected.readOnly()
    assert fresh(source_info).getFeature(overlap_fid).geometry().asWkb() == corrected.asWkb()
    assert dialog.grid_notice.isHidden()
    assert dialog.isVisible() == (recovery != 'save_while_hidden')
    assert plugin.session.sources_changed
    plugin.cancel_migration(preserve_backup=True)
    plugin.close_review(dialog.session)
print('PASS: commit failure preserves edits, manual retry works, deferred and QGIS saves resume the same review')


def geometry_example_layer(wkts, geometry_type='Polygon'):
    layer = QgsVectorLayer(geometry_type + '?crs=EPSG:5562', 'topology', 'memory')
    features = []
    for wkt in wkts:
        feature = QgsFeature()
        feature.setGeometry(QgsGeometry.fromWkt(wkt))
        features.append(feature)
    assert layer.dataProvider().addFeatures(features)[0]
    return layer


def check_geometry_examples(wkts, grid_size=None, geometry_type='Polygon'):
    return ui.check_projected(geometry_example_layer(wkts, geometry_type), grid_size=grid_size)


base = 'POLYGON((0 0,10 0,10 10,0 10,0 0))'
neighbor = 'POLYGON((10 0,20 0,20 10,10 10,10 5,10 0))'
for grid in (None, 0.0001):
    results, _, _ = check_geometry_examples([base, neighbor], grid)
    assert [d.kind for d in results] == ['Бракує вершини на спільній межі']
    assert results[0].geometry.asPoint() == QgsPointXY(10, 5)
results, _, _ = check_geometry_examples([base, 'POLYGON((1 1,2 1,2 2,1 2,1 1))'])
assert [d.kind for d in results] == ['Перекриття'] and results[0].geometry.area() == 1
hole = 'POLYGON((0 0,10 0,10 10,0 10,0 0),(3 3,3 7,7 7,7 3,3 3))'
results, _, _ = check_geometry_examples([hole, 'POLYGON((4 4,5 4,5 5,4 5,4 4))'])
assert [d.kind for d in results] == ['Проміжок'] and results[0].geometry.area() == 15
invalid = 'POLYGON((0 0,10 10,0 10,10 0,0 0))'
invalid_with_spike = invalid.replace('0 0,10 10', '0 0,2 2,2 3,2 2,10 10')
for grid in (None, 0.0001):
    results, _, incomplete = check_geometry_examples([invalid_with_spike, hole], grid)
    assert incomplete and [d.kind for d in results] == ['Шип']
    results, _, incomplete = check_geometry_examples([invalid, hole], grid)
    assert incomplete and results and all(d.kind == 'Некоректна геометрія' for d in results)
    assert all(not d.geometry.isEmpty() for d in results)
    assert any(d.details == 'Межа полігона перетинає сама себе (відрізки №1 і №3).'
               and d.geometry.asPoint() == QgsPointXY(5, 5) for d in results)
invalid_hole = 'POLYGON((0 0,10 0,10 10,0 10,0 0),(3 3,7 7,3 7,7 3,3 3))'
results, _, incomplete = check_geometry_examples([invalid_hole])
assert incomplete and any(d.details == 'Внутрішній контур №1 перетинає сам себе (відрізки №1 і №3).'
                          and d.geometry.asPoint() == QgsPointXY(5, 5) for d in results)
duplicate = 'POLYGON((0 0,10 0,10 0,10 10,0 10,0 0))'
results, _, _ = check_geometry_examples([duplicate])
assert any(d.kind == 'Повторена вершина' for d in results)
spike = 'POLYGON((0 0,10 0,10 10,6 10,6 12,6 10,0 10,0 0))'
results, _, _ = check_geometry_examples([spike])
assert any(d.kind == 'Шип' for d in results)
near_spike = 'POLYGON((0 0,10 0,10 10,6.0000505 10,6.0000505 12,6.0000495 11,0 10,0 0))'
above_limit = near_spike.replace('6.0000495 11', '6.0000485 11')
results, _, _ = check_geometry_examples([near_spike])
assert len(results) == 1 and results[0].kind == 'Шип'
assert results[0].geometry.asPoint() == QgsPointXY(6.0000505, 12)
results, changes, incomplete = check_geometry_examples([near_spike], 0.0001)
assert not results and changes and not incomplete
for grid in (None, 0.0001):
    results, _, _ = check_geometry_examples([above_limit], grid)
    assert not any(d.kind == 'Шип' for d in results)
results, _, _ = check_geometry_examples([spike.replace('6 12', '6 12.00003')], 0.0001)
assert [d.kind for d in results] == ['Шип']

# Кільце може лишитися у WKB після округлення, хоча всі його точки вже на одній прямій.
for wkt, geometry_type, details in (
    ('POLYGON((0 0,1 1,2 2.00002,0 0))', 'Polygon', 'Полігон схлопнувся'),
    ('MULTIPOLYGON(((10 10,20 10,20 20,10 20,10 10)),((0 0,1 1,2 2.00002,0 0)))',
     'MultiPolygon', 'Частина мультиполігона схлопнулася'),
    ('POLYGON((0 0,10 0,10 10,0 10,0 0),(2 2,4 4.00002,3 3,2 2))',
     'Polygon', 'Внутрішнє кільце схлопнулося'),
):
    results, changes, incomplete = check_geometry_examples([wkt], 0.0001, geometry_type)
    assert incomplete and not changes
    assert [(d.kind, d.details) for d in results] == [('Втрата геометрії після округлення', details)]
print('PASS: shared vertices in both modes, containment, gaps, spikes, invalid polygons and grid collapse')


def choose_defect_action(dialog, row, label, *, remove_label=None, topology=False):
    table = dialog.defect_table
    item = table.item(row, 1)
    table.scrollToItem(item)
    pos = table.visualItemRect(item).center()
    choices = []

    def click_action():
        menu = app.activePopupWidget()
        assert isinstance(menu, QMenu)
        try:
            actions = {action.text(): action for action in menu.actions()}
            expected = {'Виділити об’єкти'}
            if remove_label:
                expected.add(remove_label)
            if topology:
                expected.add('Виправити автоматично')
            assert set(actions) == expected
            action = actions[label]
            assert action.isEnabled()
            choices.append(label)
            QTest.mouseClick(menu, Qt.LeftButton, pos=menu.actionGeometry(action).center())
        finally:
            menu.close()

    QTimer.singleShot(0, click_action)
    QTest.mouseClick(table.viewport(), Qt.RightButton, pos=pos)
    event = QContextMenuEvent(QContextMenuEvent.Mouse, pos, table.viewport().mapToGlobal(pos))
    if not choices:
        app.sendEvent(table.viewport(), event)
    assert choices == [label]


layers, overlap_fid, spike_fid = preparation_sources(directory / 'defect_menu')
projected = layers[NAMES[1]]
tiny = 'POLYGON((9.9999 9.9999,20 9.9999,20 20,9.9999 20,9.9999 9.9999))'
original_spike = QgsGeometry.fromWkt('POLYGON((30 0,40 0,40 10,36 10,36 12,36 10,30 10,30 0))')
assert projected.dataProvider().changeGeometryValues({overlap_fid: QgsGeometry.fromWkt(tiny), spike_fid: original_spike})
assert project.write(str(directory / 'defect_menu' / 'project.qgz'))
plugin = ui.MigratorPlugin(iface)
with patch.object(ui.QMessageBox, 'choose', return_value='purpose'):
    plugin.run()
    wait_for_geometry(plugin)
dialog = plugin.dialog
assert {d.kind for d in dialog.defects} == {'Перекриття', 'Шип'}
iface.canvas.setDestinationCrs(projected.crs())
iface.canvas.resize(640, 480)
iface.canvas.show()
app.processEvents()
overlap = next(d for d in dialog.defects if d.kind == 'Перекриття')
choose_defect_action(dialog, dialog.defects.index(overlap), 'Виділити об’єкти', topology=True)
assert set(projected.selectedFeatureIds()) == set(overlap.ids)
assert overlap.geometry.area() < 1e-7
assert overlap.geometry.boundingBox().width() < iface.canvas.mapUnitsPerPixel()
assert dialog.marker.numberOfVertices() > 0 and dialog.overlap_marker.numberOfVertices() == 1
spot = QgsGeometry.fromPointXY(dialog.overlap_marker.getPoint(0))
assert overlap.geometry.contains(spot)
pixel = iface.canvas.mapSettings().mapToPixel().transform(spot.asPoint())
with_marker = iface.canvas.grab().toImage()
dialog.overlap_marker.hide()
without_marker = iface.canvas.grab().toImage()
dialog.overlap_marker.show()
ring_pixels = sum(with_marker.pixelColor(x, y).name() == '#da1046'
                  and without_marker.pixelColor(x, y).name() != '#da1046'
                  for x in range(round(pixel.x()) - 10, round(pixel.x()) + 11)
                  for y in range(round(pixel.y()) - 10, round(pixel.y()) + 11))
assert ring_pixels > 20, ring_pixels

dialog.defect_filter.setCurrentText('Шип')
with patch.object(plugin, 'check_geometry') as recheck:
    choose_defect_action(dialog, 0, 'Видалити вершину', remove_label='Видалити вершину')
    recheck.assert_not_called()
assert dialog.overlap_marker is None and plugin.session.phase == 0
assert {d.kind for d in dialog.defects} == {'Перекриття', 'Шип'}
assert not dialog.defect_table.item(0, 0).flags() & Qt.ItemIsEnabled
with patch.object(ui, 'QMenu') as menu:
    dialog.defect_menu(dialog.defect_table.visualItemRect(dialog.defect_table.item(0, 0)).center())
    menu.assert_not_called()
assert len(list(projected.getFeature(spike_fid).geometry().vertices())) == len(list(original_spike.vertices())) - 1
assert fresh(source(projected)).getFeature(spike_fid).geometry().asWkb() == original_spike.asWkb()
assert projected.changeGeometry(overlap_fid, QgsGeometry.fromWkt('POLYGON((10 0,20 0,20 10,10 10,10 0))'))
dialog.ready.click()
wait_for_geometry(plugin)
assert [d.kind for d in dialog.defects] == ['Повторена вершина']
choose_defect_action(dialog, 0, 'Видалити вершину', remove_label='Видалити вершину')
assert len(dialog.defects) == 1 and plugin.session.phase == 0 and projected.isModified()
assert not dialog.defect_table.item(0, 0).flags() & Qt.ItemIsEnabled
assert fresh(source(projected)).getFeature(spike_fid).geometry().asWkb() == original_spike.asWkb()
projected.undoStack().undo()
assert len(list(projected.getFeature(spike_fid).geometry().vertices())) == len(list(original_spike.vertices())) - 1
projected.undoStack().undo()
projected.undoStack().undo()
assert projected.getFeature(spike_fid).geometry().asWkb() == original_spike.asWkb()
iface.canvas.hide()
plugin.cancel_migration(preserve_backup=True)
dialog.hide()
print('PASS: defect menus select the listed features, remove one vertex per click with undo, and mark subpixel overlaps')


layers, overlap_fid, first_fid = preparation_sources(directory / 'defect_batch')
projected = layers[NAMES[1]]
second_fid = max(projected.allFeatureIds())
first_wkt = 'POLYGON((30 0,40 0,40 0,40 10,38 10,38 10,35 10,35 10,30 10,30 0))'
second_wkt = 'POLYGON((40 0,50 0,50 0,50 10,40 10,40 0))'
originals = {first_fid: QgsGeometry.fromWkt(first_wkt), second_fid: QgsGeometry.fromWkt(second_wkt)}
assert projected.dataProvider().changeGeometryValues(originals)
assert project.write(str(directory / 'defect_batch' / 'project.qgz'))
plugin = ui.MigratorPlugin(iface)
with patch.object(ui.QMessageBox, 'choose', return_value='purpose'):
    plugin.run()
    wait_for_geometry(plugin)
dialog = plugin.dialog
table = dialog.defect_table
overlap_row = next(i for i, defect in enumerate(dialog.defects) if defect.kind == 'Перекриття')
pending_row = next(i for i, defect in enumerate(dialog.defects)
                   if defect.ids == (first_fid,) and defect.removal.source_vertex[-1] == 7)
batch_rows = [i for i in range(table.rowCount()) if i != pending_row]
for index, row in enumerate(batch_rows):
    item = table.item(row, 0)
    table.scrollToItem(item)
    QTest.mouseClick(table.viewport(), Qt.LeftButton, Qt.ControlModifier if index else Qt.NoModifier,
                     pos=table.visualItemRect(item).center())
assert {index.row() for index in table.selectionModel().selectedRows()} == set(batch_rows)
choose_defect_action(dialog, overlap_row, 'Виділити об’єкти', remove_label='Видалити вершини', topology=True)
assert set(projected.selectedFeatureIds()) == {fid for row in batch_rows for fid in dialog.defects[row].ids}
with patch.object(plugin, 'check_geometry') as recheck:
    choose_defect_action(dialog, batch_rows[0], 'Видалити вершини', remove_label='Видалити вершини', topology=True)
    recheck.assert_not_called()
assert table.rowCount() == len(batch_rows) + 1
assert {row for row in range(table.rowCount()) if table.item(row, 0).flags() & Qt.ItemIsEnabled} == {overlap_row, pending_row}
assert projected.getFeature(first_fid).geometry().asWkt() == QgsGeometry.fromWkt(
    'POLYGON((30 0,40 0,40 10,38 10,35 10,35 10,30 10,30 0))').asWkt()
assert projected.getFeature(second_fid).geometry().asWkt() == QgsGeometry.fromWkt(
    'POLYGON((40 0,50 0,50 10,40 10,40 0))').asWkt()
for row, modifier in ((pending_row, Qt.NoModifier), (overlap_row, Qt.ShiftModifier)):
    item = table.item(row, 0)
    table.scrollToItem(item)
    QTest.mouseClick(table.viewport(), Qt.LeftButton, modifier, pos=table.visualItemRect(item).center())
choose_defect_action(dialog, overlap_row, 'Виділити об’єкти', remove_label='Видалити вершину', topology=True)
assert set(projected.selectedFeatureIds()) == {first_fid, *dialog.defects[overlap_row].ids}
dialog.defect_filter.setCurrentText('Повторена вершина')
pending_visible = next(row for row in range(table.rowCount()) if table.item(row, 0).flags() & Qt.ItemIsEnabled)
assert table.item(pending_visible, 0).data(Qt.UserRole) == pending_row
choose_defect_action(dialog, pending_visible, 'Видалити вершину', remove_label='Видалити вершину')
assert len(list(projected.getFeature(first_fid).geometry().vertices())) == 7
projected.undoStack().undo()
assert len(list(projected.getFeature(first_fid).geometry().vertices())) == 8
projected.undoStack().undo()
assert all(projected.getFeature(fid).geometry().asWkb() == geometry.asWkb() for fid, geometry in originals.items())
dialog.ready.click()
wait_for_geometry(plugin)
assert table.rowCount() == 4 and all(table.item(row, 0).flags() & Qt.ItemIsEnabled for row in range(table.rowCount()))
plugin.cancel_migration(preserve_backup=True)
dialog.hide()
print('PASS: Ctrl and Shift selection, plural menu, atomic undo, inactive rows after filtering, and follow-up edits')


poly = 'MULTIPOLYGON Z (((30 0 10,40 0 11,40 10 12,30 10 13,30 0 10)),((0 0 0,10 0 1,10 10 2,0 10 3,0 0 0),(2 2 4,2 2.00002 5,2 8 6,5 8 7,5 9 8,5 8 9,8 8 10,8 2 11,2 2 4)))'
geometry = QgsGeometry.fromWkt(poly)
layer = QgsVectorLayer('MultiPolygonZ?crs=EPSG:5562', 'geometry_edit', 'memory')
feature = QgsFeature()
feature.setGeometry(geometry)
ok, [feature] = layer.dataProvider().addFeatures([feature])
assert ok
grid = 0.0001
checked = geometry.snappedToGrid(grid, grid)
defect, = vertex_defects(feature.id(), checked, geometry, grid)
assert defect.kind == 'Шип' and defect.removal.source_vertex == (1, 1, 4)
assert defect.removal.preview_vertex == (1, 1, 3)
delete_defect_vertices(layer, [defect], [], grid)
expected = QgsGeometry.fromWkt(poly.replace('5 9 8,', ''))
assert layer.getFeature(feature.id()).geometry().asWkb() == expected.asWkb()
try:
    delete_defect_vertices(layer, [defect], [], grid)
except ValueError as error:
    assert 'змінилася' in str(error)
else:
    raise AssertionError('An old defect must not delete another vertex')
print('PASS: grid preview maps a shifted vertex to the source and preserves the other parts, rings and Z coordinates')


layer = QgsVectorLayer('Polygon?crs=EPSG:5562', 'failed_defect_batch', 'memory')
features = []
for wkt in (duplicate, 'POLYGON((20 0,21 0,20 0,20 0))'):
    feature = QgsFeature()
    feature.setGeometry(QgsGeometry.fromWkt(wkt))
    features.append(feature)
ok, features = layer.dataProvider().addFeatures(features)
assert ok
selected = [next(issue for issue in vertex_defects(feature.id(), feature.geometry(), feature.geometry(), None)
                 if issue.kind == kind) for feature, kind in zip(features, ('Повторена вершина', 'Шип'))]
try:
    delete_defect_vertices(layer, selected, [], None)
except ValueError as error:
    assert 'контур схлопнеться' in str(error)
else:
    raise AssertionError('A vertex deletion that collapses a ring must abort the whole batch')
assert not layer.isEditable()
assert all(layer.getFeature(feature.id()).geometry().asWkb() == feature.geometry().asWkb() for feature in features)
print('PASS: a collapsing ring aborts the entire batch before any source geometry is edited')


for grid in (None, 0.0005):
    layer = geometry_example_layer([base, neighbor])
    original = {feature.id(): feature.geometry() for feature in layer.getFeatures()}
    defect, = ui.check_projected(layer, grid_size=grid)[0]
    assert repair_topology(layer, {0: defect}, grid) == ({0}, {})
    assert not ui.check_projected(layer, grid_size=grid)[0]
    assert all(feature.geometry().isGeosEqual(original[feature.id()]) for feature in layer.getFeatures())
    assert sum(g.asWkb() != layer.getFeature(fid).geometry().asWkb() for fid, g in original.items()) == 1

    gap_left = 'POLYGON((0 -1,10 -1,10 0,10 2,10 3,0 3,0 -1))'
    gap_right = 'POLYGON((10 -1,20 -1,20 3,10 3,10 2,10.0625 1,10 0,10 -1))'
    for apex, expected in (('10.0005 1', {0}), ('10.001 1', {0}), ('10.0011 1', set()), ('10.0625 1', set())):
        layer = geometry_example_layer([gap_left, gap_right.replace('10.0625 1', apex)])
        defect, = ui.check_projected(layer, grid_size=grid)[0]
        assert defect.kind == 'Проміжок'
        assert repair_topology(layer, {0: defect}, grid) == (expected, {}), (grid, apex)
        if expected:
            assert not ui.check_projected(layer, grid_size=grid)[0]
            assert len(list(next(layer.getFeatures()).geometry().vertices())) == 8
    extra_segment = gap_right.replace('10.0625 1,10 0', '10.0625 1,10.03125 0.5,10 0')
    layer = geometry_example_layer([gap_left, extra_segment])
    defect, = ui.check_projected(layer, grid_size=grid)[0]
    assert defect.kind == 'Проміжок' and repair_topology(layer, {0: defect}, grid) == (set(), {})

    left = 'POLYGON((0 -1,10 -1,10 0,10.0005 1,10.0005 2,10 3,10 4,0 4,0 -1))'
    right = 'POLYGON((10 -1,20 -1,20 4,10 4,10 3,10 2,10 1,10 0,10 -1))'
    contacts = ['POLYGON((10 1,9 0.8,9 1.2,10 1))', 'POLYGON((10 2,9 1.8,9 2.2,10 2))',
                'POLYGON((10.0005 2,11 1.8,11 2.2,10.0005 2))',
                'POLYGON((10.0005 2,11 2.3,11 2.5,10.0005 2))']
    layer = geometry_example_layer([left, right, *contacts])
    ids = sorted(layer.allFeatureIds())[:2]
    overlap = next(d for d in ui.check_projected(layer, grid_size=grid)[0] if d.ids == tuple(ids))
    assert repair_topology(layer, {0: overlap}, grid) == ({0}, {}), grid
    moved_left, moved_right = [layer.getFeature(fid).geometry() for fid in ids]
    assert moved_left.asWkb() == QgsGeometry.fromWkt(left.replace('10.0005 1', '10 1')).asWkb()
    assert moved_right.asWkb() == QgsGeometry.fromWkt(right.replace(',10 2,', ',10.0005 2,')).asWkb()
    assert not moved_left.intersection(moved_right).area()
    layer.undoStack().undo()
    assert layer.getFeature(ids[0]).geometry().asWkb() == QgsGeometry.fromWkt(left).asWkb()
    assert layer.getFeature(ids[1]).geometry().asWkb() == QgsGeometry.fromWkt(right).asWkb()

    edge_only = ['POLYGON((10.0005 0.75,11 0.75,11 1.25,10.0005 1.25,10.0005 0.75))']
    layer = geometry_example_layer([left, right, *edge_only])
    ids = sorted(layer.allFeatureIds())[:2]
    overlap = next(d for d in ui.check_projected(layer, grid_size=grid)[0] if d.ids == tuple(ids))
    assert repair_topology(layer, {0: overlap}, grid) == ({0}, {})
    assert layer.getFeature(ids[0]).geometry().asWkb() == QgsGeometry.fromWkt(left.replace('10.0005', '10')).asWkb()
    assert layer.getFeature(ids[1]).geometry().asWkb() == QgsGeometry.fromWkt(right).asWkb()
    too_far = geometry_example_layer([left.replace('10.0005', '10.0011'), right])
    overlap, = ui.check_projected(too_far, grid_size=grid)[0]
    assert repair_topology(too_far, {0: overlap}, grid) == (set(), {})
    limit = geometry_example_layer([left.replace('10.0005', '10.001'), right])
    overlap, = ui.check_projected(limit, grid_size=grid)[0]
    assert repair_topology(limit, {0: overlap}, grid) == ({0}, {})
    open_right = 'POLYGON((10 -1,20 -1,20 3,10.0625 3,10.0625 1,10 0,10 -1))'
    open_gap = geometry_example_layer([gap_left, open_right])
    assert all(defect.kind != 'Проміжок' for defect in ui.check_projected(open_gap, grid_size=grid)[0])

layer = geometry_example_layer(['POLYGON Z ((0 0 0,10 0 0,10 10 20,0 10 20,0 0 0))',
                                'POLYGON Z ((10 0 100,20 0 100,20 10 100,10 10 100,10 5 100,10 0 100))'],
                               'PolygonZ')
defect, = ui.check_projected(layer)[0]
assert repair_topology(layer, {0: defect}, None) == ({0}, {})
inserted, = [point for point in next(layer.getFeatures()).geometry().vertices() if (point.x(), point.y()) == (10, 5)]
assert inserted.z() == 10
print('PASS: insert shared vertices, close 2+1 triangular gaps up to 1 mm, and move overlapped pairs on both sides')


left_gap = 'POLYGON((0 -1,10 -1,10 0,10 1,10 2,10 3,10 4,0 4,0 -1))'
right_gap = 'POLYGON((10 -1,20 -1,20 4,10 4,10 3,10.0005 2,10.0005 1,10 0,10 -1))'
gap_contacts = ['POLYGON((10 2,9 1.8,9 2.2,10 2))', 'POLYGON((10.0005 1,11 0.8,11 1.2,10.0005 1))']
for grid in (None, 0.0005):
    layer = geometry_example_layer([left_gap, right_gap, *gap_contacts])
    first, second, *neighbors = sorted(layer.allFeatureIds())
    neighbor_wkb = [layer.getFeature(fid).geometry().asWkb() for fid in neighbors]
    gap, = (d for d in ui.check_projected(layer, grid_size=grid)[0] if d.kind == 'Проміжок')
    assert repair_topology(layer, {0: gap}, grid) == ({0}, {})
    assert layer.getFeature(first).geometry().asWkb() == QgsGeometry.fromWkt(left_gap.replace(',10 1,', ',10.0005 1,')).asWkb()
    assert layer.getFeature(second).geometry().asWkb() == QgsGeometry.fromWkt(right_gap.replace('10.0005 2', '10 2')).asWkb()
    assert neighbor_wkb == [layer.getFeature(fid).geometry().asWkb() for fid in neighbors]
    assert all(d.kind != 'Проміжок' for d in ui.check_projected(layer, grid_size=grid)[0])
    layer.undoStack().undo()
    assert any(d.kind == 'Проміжок' for d in ui.check_projected(layer, grid_size=grid)[0])

    for distance, expected in (('10.001', {0}), ('10.0011', set()), ('10.0625', set())):
        layer = geometry_example_layer([left_gap, right_gap.replace('10.0005', distance)])
        gap, = ui.check_projected(layer, grid_size=grid)[0]
        assert gap.kind == 'Проміжок' and repair_topology(layer, {0: gap}, grid) == (expected, {})
print('PASS: pair matching closes a gap by moving either side, protects other objects and enforces the 1 mm limit')


corner_sliver = 'POLYGON((9.9999 9.9999,20 9.9999,20 20,9.9999 20,9.9999 9.9999))'
layer = geometry_example_layer([base, corner_sliver])
overlap, = ui.check_projected(layer)[0]
assert overlap.kind == 'Перекриття' and repair_topology(layer, {0: overlap}, None) == (set(), {})
print('PASS: a move below 1 mm which visibly changes the exterior coverage is rejected')


left_partial = 'POLYGON((0 -1,10 -1,10 0,10 1,10 2,10 3,10 4,10 5,10 6,0 6,0 -1))'
right_partial = 'POLYGON((10 -1,20 -1,20 6,10 6,10 5,10.0005 4,10.2 3,10.2 2,10.0005 1,10 0,10 -1))'
left_segment = 'POLYGON((0 -1,10 -1,10 0,10 3,10 4,0 4,0 -1))'
right_segment = 'POLYGON((10 -1,20 -1,20 4,10 4,10 3,10.2 2,10.0005 1,10 0,10 -1))'
for grid in (None, 0.0005):
    for wkt_a, wkt_b, expected in (
            (left_partial, right_partial, left_partial.replace(',10 1,', ',10.0005 1,').replace(',10 4,', ',10.0005 4,')),
            (left_segment, right_segment, left_segment.replace(',10 0,', ',10 0,10.0005 1,')),
            (right_segment, left_segment, right_segment.replace(',10.0005 1,', ',10 1,'))):
        layer = geometry_example_layer([wkt_a, wkt_b])
        first, second = sorted(layer.allFeatureIds())
        overlap, = (d for d in ui.check_projected(layer, grid_size=grid)[0] if d.kind == 'Проміжок')
        repaired, partial = repair_topology(layer, {0: overlap}, grid)
        assert not repaired and set(partial) == {0}, (grid, wkt_a, wkt_b)
        assert 0 < surface_area(partial[0]) < surface_area(overlap.geometry)
        assert layer.getFeature(first).geometry().asWkb() == QgsGeometry.fromWkt(expected).asWkb()
        if wkt_a == right_segment:
            wkt_b = wkt_b.replace(',10 0,', ',10 0,10 1,')
        assert layer.getFeature(second).geometry().asWkb() == QgsGeometry.fromWkt(wkt_b).asWkb()
        remaining, = (d for d in ui.check_projected(layer, grid_size=grid)[0] if d.kind == 'Проміжок')
        assert remaining.geometry.isGeosEqual(partial[0])
        assert repair_topology(layer, {0: remaining}, grid) == (set(), {})
        layer.undoStack().undo()
        assert layer.getFeature(first).geometry().asWkb() == QgsGeometry.fromWkt(wkt_a).asWkb()
print('PASS: a gap is narrowed from the junction at both ends, including both directions of vertex-to-segment matching')


layers, _, _ = preparation_sources(directory / 'topology_menu')
projected = layers[NAMES[1]]
ids = sorted(projected.allFeatureIds())
fixtures = [left, right, 'POLYGON((30 -1,40 -1,40 0,40 1,40 2,40 3,40 4,40 5,40 6,30 6,30 -1))',
            'POLYGON((40 -1,50 -1,50 6,40 6,40 5,40.0005 4,40.2 3,40.2 2,40.0005 1,40 0,40 -1))']
assert projected.dataProvider().changeGeometryValues({fid: QgsGeometry.fromWkt(wkt) for fid, wkt in zip(ids, fixtures)})
assert project.write(str(directory / 'topology_menu' / 'project.qgz'))
plugin = ui.MigratorPlugin(iface)
with patch.object(ui.QMessageBox, 'choose', return_value='purpose'):
    plugin.run()
    wait_for_geometry(plugin)
dialog = plugin.dialog
assert {d.kind for d in dialog.defects} == {'Перекриття', 'Проміжок'}
gap_row = next(i for i, d in enumerate(dialog.defects) if d.kind == 'Проміжок')
overlap_row = 1 - gap_row
area_before = surface_area(dialog.defects[gap_row].geometry)
dialog.defect_table.selectAll()
with patch.object(plugin, 'check_geometry') as recheck:
    choose_defect_action(dialog, 0, 'Виправити автоматично', topology=True)
    recheck.assert_not_called()
assert dialog.defect_table.rowCount() == 2 and dialog.repaired_defects == {overlap_row}
assert not dialog.defect_table.item(overlap_row, 0).flags() & Qt.ItemIsEnabled
assert dialog.defect_table.item(gap_row, 0).flags() & Qt.ItemIsEnabled
assert 'Частково виправлено' in dialog.defect_table.item(gap_row, 2).text()
assert 'Частково виправлено 1' in dialog.geometry_status.text()
assert dialog.marker is not None and dialog.marker.numberOfVertices() > 0
remaining, = ui.check_projected(projected)[0]
assert remaining.geometry.isGeosEqual(dialog.defects[gap_row].geometry)
assert 0 < surface_area(remaining.geometry) < area_before
projected.undoStack().undo()
assert {d.kind for d in ui.check_projected(projected)[0]} == {'Перекриття', 'Проміжок'}
plugin.cancel_migration(preserve_backup=True)
dialog.hide()
print('PASS: context-menu batch groups undo, deactivates an entirely fixed row and highlights the remaining gap')


shell = '(-10 -10,10 -10,10 10,-10 10,-10 -10)'
ordinary_ring = '(-9 2,-8 2,-8 3,-9 3,-9 2)'
thin_ring = '(-5 0,5 0,5 0,5 0.0005,-5 0.0005,-5 0)'
clean_thin_ring = thin_ring.replace('5 0,5 0,', '5 0,')
too_wide = thin_ring.replace('0.0005', '0.00051')
island = '(-1 0.0001,1 0.0001,1 0.0004,-1 0.0004,-1 0.0001)'
touching = '(-5 0,-4 0.0001,-4 0.0004,-5 0)'
for ring, other, expected_count in ((thin_ring, None, 2), (too_wide, None, 3), (clean_thin_ring, None, 3),
                                    (thin_ring, island, 3), (thin_ring, touching, 3)):
    wkts = [f'POLYGON({shell},{ring},{ordinary_ring})']
    if other is not None:
        wkts.append(f'POLYGON({other})')
    layer = geometry_example_layer(wkts)
    feature = next(layer.getFeatures())
    original = feature.geometry()
    defects = ui.check_projected(layer)[0]
    changes, deleted = plan_automatic_repairs(layer, dict(enumerate(defects)), None)
    assert not deleted
    candidate = changes.get(feature.id(), original)
    assert candidate.isGeosValid() and len(candidate.asPolygon()) == expected_count, wkts
    assert candidate.asPolygon()[0] == original.asPolygon()[0], wkts
    assert candidate.asPolygon()[-1] == original.asPolygon()[-1], wkts
    if other:
        assert candidate.intersection(QgsGeometry.fromWkt(wkts[1])).area() == 0, wkts

layer = geometry_example_layer([f'MULTIPOLYGON(({shell},{thin_ring}),({island}))'], 'MultiPolygon')
feature = next(layer.getFeatures())
defects = ui.check_projected(layer)[0]
changes, deleted = plan_automatic_repairs(layer, dict(enumerate(defects)), None)
assert not deleted
candidate = changes.get(feature.id(), feature.geometry())
assert candidate.isGeosValid() and [len(part) for part in candidate.asMultiPolygon()] == [2, 1]

collapsed_ring = '(-5 0,5 0,0 0.000001,-5 0)'
layer = geometry_example_layer([f'POLYGON({shell},{collapsed_ring},{ordinary_ring})'])
feature = next(layer.getFeatures())
defects = ui.check_projected(layer, grid_size=0.0005)[0]
assert [defect.kind for defect in defects] == ['Втрата геометрії після округлення']
changes, deleted = plan_automatic_repairs(layer, dict(enumerate(defects)), 0.0005)
assert not deleted
candidate = changes[feature.id()]
assert candidate.asWkb() == QgsGeometry.fromWkt(f'POLYGON({shell},{ordinary_ring})').asWkb()
print('PASS: automatic repair removes degenerate rings up to 0.5 mm and preserves occupied and ordinary holes')


ordinary_with_duplicate = ordinary_ring.replace('-8 2,', '-8 2,-8 2,')
layer = geometry_example_layer([f'POLYGON({shell},{collapsed_ring},{ordinary_with_duplicate})'])
feature = next(layer.getFeatures())
geometry = feature.geometry()
selected, *pending = vertex_defects(feature.id(), geometry, geometry, None)
fixed, removed_rings = delete_defect_vertices(layer, [selected], pending, None)
assert removed_rings and fixed and all(defect.removal is None for defect in fixed)
remaining, = (defect for defect in pending if defect.removal is not None)
assert remaining.removal.source_vertex[1] == 1
delete_defect_vertices(layer, [remaining], [], None)
assert layer.getFeature(feature.id()).geometry().asWkb() == QgsGeometry.fromWkt(f'POLYGON({shell},{ordinary_ring})').asWkb()

island = 'POLYGON((-1 0.0000001,1 0.0000001,0 0.0000002,-1 0.0000001))'
layer = geometry_example_layer([f'POLYGON({shell},{collapsed_ring})', island])
feature = next(layer.getFeatures())
geometry = feature.geometry()
selected = next(vertex_defects(feature.id(), geometry, geometry, None))
try:
    delete_defect_vertices(layer, [selected], [], None)
except ValueError as error:
    assert 'В отворі або на його межі є інший полігон' in str(error)
else:
    raise AssertionError('Deleting an occupied ring must fail')
assert not layer.isEditable()
print('PASS: manual vertex deletion drops an empty collapsing ring, remaps pending defects, and protects islands')


junction_shell = shell.replace('10 -10,10 10', '10 -10,10 0,10 10')
junction_ring = '(0 0,10 0,5 0.000001,0 0)'
junction_neighbor = 'POLYGON((10 -10,12 -10,12 10,10 10,10 0,10 -10))'
layer = geometry_example_layer([f'POLYGON({junction_shell},{junction_ring})', junction_neighbor])
owner_id, neighbor_id = sorted(layer.allFeatureIds())
original = layer.getFeature(owner_id).geometry()
neighbor = layer.getFeature(neighbor_id).geometry()
expected = QgsGeometry.fromWkt(f'POLYGON({junction_shell})')
defects = ui.check_projected(layer)[0]
spikes = [defect for defect in defects if defect.kind == 'Шип']
assert len(spikes) == 2 and all(defect.ids == (owner_id,) for defect in spikes)
assert original.intersection(neighbor).isGeosEqual(expected.intersection(neighbor))
changes, deleted = plan_automatic_repairs(layer, dict(enumerate(defects)), None)
assert not deleted and list(changes) == [owner_id]
assert changes[owner_id].asWkb() == expected.asWkb()
_, removed_ring = delete_defect_vertices(layer, spikes[:1], spikes[1:], None)
assert removed_ring and layer.getFeature(owner_id).geometry().asWkb() == expected.asWkb()
assert layer.getFeature(neighbor_id).geometry().asWkb() == neighbor.asWkb()
print('PASS: a collapsing ring can be removed when its only contact is a point on the exterior')


cover = 'POLYGON((-10 -10,10 -10,10 10,-10 10,-10 -10))'
duplicate_polygon = 'POLYGON((-5 0,5 0,0 0.000001,-5 0))'
outside_cover = cover.replace('10 -10,10 10', '1 -10,1 10')
wide_polygon = f'POLYGON({too_wide})'
for covering, candidate, candidate_code, should_delete in (
    (cover, duplicate_polygon, 'zone', True),
    (cover, duplicate_polygon, 'different', False),
    (outside_cover, duplicate_polygon, 'zone', False),
    (cover, wide_polygon, 'zone', False),
    (cover, f'POLYGON({clean_thin_ring})', 'zone', False),
):
    layer = geometry_example_layer([covering, candidate])
    provider = layer.dataProvider()
    assert provider.addAttributes([QgsField('guid', STRING_TYPE), QgsField('zone_code', STRING_TYPE)])
    layer.updateFields()
    cover_id, candidate_id = sorted(layer.allFeatureIds())
    assert provider.changeAttributeValues({cover_id: {0: 'cover-guid', 1: 'zone'},
                                           candidate_id: {0: 'candidate-guid', 1: candidate_code}})
    for grid_size in (None, 0.0005):
        defects = ui.check_projected(layer, grid_size=grid_size)[0]
        _, deleted = plan_automatic_repairs(layer, dict(enumerate(defects)), grid_size)
        assert deleted == ((candidate_id,) if should_delete else ()), (candidate, covering, candidate_code, grid_size)

layer = geometry_example_layer([duplicate_polygon, duplicate_polygon, duplicate_polygon])
ids = sorted(layer.allFeatureIds())
defects = ui.check_projected(layer)[0]
_, deleted = plan_automatic_repairs(layer, dict(enumerate(defects)), None)
assert set(deleted) == set(ids[1:])
print('PASS: automatic deletion requires a narrow defective polygon, complete coverage and equal attributes')


layers, _, _ = preparation_sources(directory / 'automatic_repairs')
projected = layers[NAMES[1]]
ids = sorted(projected.allFeatureIds())
duplicate_zone = 'POLYGON((30 0,40 0,40 0,40 10,30 10,30 0))'
duplicate_and_hole = duplicate_zone[:-1] + ',(32 2,38 2,35 2.00000003,32 2))'
collapsed_zone = 'POLYGON((40 0,41 0,40 0,40 0))'
geometries = {fid: QgsGeometry.fromWkt(wkt) for fid, wkt in zip(ids, [left, right, duplicate_and_hole, collapsed_zone])}
assert projected.dataProvider().changeGeometryValues(geometries)
duplicate_feature = QgsFeature(projected.fields())
duplicate_feature.setAttributes(projected.getFeature(ids[2]).attributes())
duplicate_feature.setAttribute('fid', None)
duplicate_feature.setAttribute('guid', '{00000000-0000-0000-0000-000000000888}')
duplicate_feature.setGeometry(QgsGeometry.fromWkt('POLYGON((33 5,38 5,35 5.00000003,33 5))'))
ok, [duplicate_feature] = projected.dataProvider().addFeatures([duplicate_feature])
assert ok
covered_id = duplicate_feature.id()
assert project.write(str(directory / 'automatic_repairs' / 'project.qgz'))
plugin = ui.MigratorPlugin(iface)
with patch.object(ui.QMessageBox, 'choose', return_value='purpose'):
    plugin.run()
    wait_for_geometry(plugin)
dialog = plugin.dialog
buttons = dialog.geometry_panel.layout().itemAt(0).layout()
button_position = buttons.indexOf(dialog.auto_repair_button)
assert buttons.itemAt(button_position - 1).widget() == dialog.try_grid
assert buttons.itemAt(0).widget() == dialog.defect_filter
assert all(button.text() != 'Приховати' for button in dialog.findChildren(ui.QPushButton))
assert dialog.auto_repair_button.text() == 'Автовиправлення'
assert {defect.kind for defect in dialog.defects} == {'Шип', 'Повторена вершина', 'Перекриття'}
ring_defects = {i for i, defect in enumerate(dialog.defects)
                if defect.removal is not None and defect.ids == (ids[2],) and defect.removal.source_vertex[1] == 1}
assert len(ring_defects) > 1
choose_defect_action(dialog, min(ring_defects), 'Видалити вершину', remove_label='Видалити вершину')
assert dialog.repaired_defects == ring_defects
assert 'Вироджені внутрішні кільця видалено' in dialog.geometry_status.text()
assert projected.getFeature(ids[2]).geometry().asWkb() == QgsGeometry.fromWkt(duplicate_zone).asWkb()
projected.undoStack().undo()
assert projected.getFeature(ids[2]).geometry().asWkb() == geometries[ids[2]].asWkb()
dialog.ready.click()
wait_for_geometry(plugin)
dialog.defect_filter.setCurrentText('Перекриття')
assert all(dialog.defect_table.item(row, 0).text() == 'Перекриття' for row in range(dialog.defect_table.rowCount()))


def automatic_confirmation(choice):
    seen = []

    def choose():
        box = app.activeModalWidget()
        try:
            assert isinstance(box, ui.QtMessageBox)
            assert box.icon() == ui.QtMessageBox.Warning
            assert box.standardButtons() == (ui.QtMessageBox.Ok | ui.QtMessageBox.Cancel)
            assert box.defaultButton() == box.button(ui.QtMessageBox.Cancel)
            assert 'геометрію' in box.text() and 'довідці' in box.text() and 'можуть бути видалені' in box.text()
            seen.append(True)
            QTest.mouseClick(box.button(choice), Qt.LeftButton)
        finally:
            if box and box.isVisible():
                box.close()

    QTimer.singleShot(0, choose)
    with patch.object(ui.QMessageBox, 'warning', wraps=native_warning):
        dialog.auto_repair_button.click()
    assert seen


with patch.object(plugin, 'check_geometry', wraps=plugin.check_geometry) as recheck:
    automatic_confirmation(ui.QtMessageBox.Cancel)
    recheck.assert_not_called()
assert dialog.geometry_progress.isHidden()
assert not projected.isModified()
assert projected.getFeature(covered_id).isValid()
with patch.object(plugin, 'check_geometry', wraps=plugin.check_geometry) as recheck:
    automatic_confirmation(ui.QtMessageBox.Ok)
    assert dialog.geometry_progress.isVisible() and dialog.defect_table.isVisible()
    assert dialog.geometry_progress_text.text() == 'Виконуємо автовиправлення…'
    wait_for_geometry(plugin)
    recheck.assert_called_once_with(repair_error=None)
assert dialog.geometry_progress.isHidden()
assert {defect.kind for defect in dialog.defects} == {'Шип', 'Повторена вершина'}
assert all(defect.ids == (ids[3],) for defect in dialog.defects)
assert not projected.getFeature(covered_id).isValid()
assert projected.getFeature(ids[2]).geometry().isGeosEqual(QgsGeometry.fromWkt(duplicate_zone))
assert len(list(projected.getFeature(ids[2]).geometry().vertices())) == 5
assert projected.isModified()
automatic_confirmation(ui.QtMessageBox.Ok)
wait_for_geometry(plugin)
assert 'Автовиправлення не виконано' not in dialog.geometry_status.text()
assert all(defect.ids == (ids[3],) for defect in dialog.defects)
projected.undoStack().undo()
assert all(projected.getFeature(fid).geometry().asWkb() == geometry.asWkb() for fid, geometry in geometries.items())
assert projected.getFeature(covered_id).geometry().asWkb() == duplicate_feature.geometry().asWkb()

assert projected.changeGeometry(ids[3], QgsGeometry.fromWkt('POLYGON((50 0,60 0,60 10,50 10,50 0))'))
dialog.ready.click()
wait_for_geometry(plugin)
assert {defect.kind for defect in dialog.defects} == {'Перекриття', 'Повторена вершина', 'Шип', 'Проміжок'}
automatic_confirmation(ui.QtMessageBox.Ok)
wait_for_geometry(plugin)
assert not dialog.defects and plugin.session.phase > 0 and not projected.isModified()
if not plugin.session.completed:
    plugin.cancel_migration(preserve_backup=True)
    dialog.hide()
print('PASS: automatic repair warns, handles all rows across filters, keeps the edits undoable and refreshes once')


for active in (False, True):
    folder = directory / ('restart_active' if active else 'restart_checkpoint')
    old_plugin, layers = session_from_sources(folder, original_layer(same=True))
    old_session = old_plugin.session
    assert project.write(str(folder / 'project.qgz'))
    old_backup = old_plugin.create_backup(Path(project.fileName()), old_session.infos)
    old_session.folder = old_backup.folder
    checkpoint = old_session.checkpoint()
    if not active:
        for preview in old_session.layers.values():
            project.removeMapLayer(preview.id())
        assert project.write()
    existing = layers[NAMES[0]]
    source_index = existing.fields().indexFromName('source')
    changes = {feature.id(): {source_index: 'Оновлені вихідні дані'} for feature in existing.getFeatures()}
    assert existing.dataProvider().changeAttributeValues(changes)

    plugin = old_plugin if active else ui.MigratorPlugin(iface)
    with patch.object(ui.QMessageBox, 'choose', side_effect=[None, 'restart']) as restart, \
         patch.object(ui.QMessageBox, 'question') as second_confirmation:
        plugin.run()
        assert checkpoint.is_file()
        assert plugin.session is (old_session if active else None)
        assert restart.call_count == 1
        assert ('restart', 'Повторити міграцію') in restart.call_args.args[-1]
        action = ui.QAction(iface.window)
        action.triggered.connect(plugin.run)
        action.trigger()
        wait_for_geometry(plugin)
        assert restart.call_count == 2 and not second_confirmation.called
        assert not checkpoint.exists()
        assert old_backup.project_copy.is_file() and all(p.is_file() for p in old_backup.copies.values())
        assert plugin.session is not None and plugin.session.completed
        assert plugin.session.folder != old_backup.folder
        assert all(f['source'] == 'Оновлені вихідні дані' for f in fresh(source(existing)).getFeatures())
print('PASS: source changes can restart saved and active migrations, preserving the previous backups and using current data')


folder = directory / 'save_and_skip'
previous, layers = session_from_sources(folder, original_layer(same=True))
for preview in previous.session.layers.values():
    project.removeMapLayer(preview.id())
assert project.write(str(folder / 'project.qgz'))
projected = layers[NAMES[1]]
existing = layers[NAMES[0]]
fid = next(existing.getFeatures()).id()
invalid = QgsGeometry.fromWkt('POLYGON((0 0,10 10,0 10,10 0,0 0))')
assert not invalid.isGeosValid()
assert existing.dataProvider().changeGeometryValues({fid: invalid})
assert projected.startEditing() and not projected.isModified()
commits = []
projected.beforeCommitChanges.connect(lambda *_: commits.append(True))
project.setTitle('Змінений проєкт')
assert project.isDirty()
plugin = ui.MigratorPlugin(iface)
plugin.rollback_from_menu()
assert messages[-1] == ('warning', 'Для відкритих вихідних шарів не знайдено резервної копії мігратора.')
save_action = ui.QAction(iface.window)
saved = []
save_action.triggered.connect(lambda *_: saved.append(project.write()))
with patch.object(iface, 'actionSaveProject', return_value=save_action, create=True), \
     patch.object(ui.QMessageBox, 'choose', side_effect=[None, 'save', 'purpose']) as choose:
    plugin.run()
    assert not saved and plugin.session is None and project.isDirty()
    assert choose.call_args.kwargs['cancel_label'] == 'Скасувати'
    assert ('save', 'Зберегти') in choose.call_args.args[-1]
    plugin.run()
    wait_for_geometry(plugin)
    assert saved == [True] and choose.call_count == 3
assert not commits and not projected.isEditable()
assert plugin.session is not None and plugin.session.completed and plugin.session.topology_grids[NAMES[1]].size is None
invalid.convertToMultiType()
assert fresh(source(existing)).getFeature(fid).geometry().asWkb() == invalid.asWkb()
print('PASS: native project save continues migration, clean edit buffer exits without commit, and skip carries invalid existing polygon unchanged')


for legacy in (False, True):
    layers, fid, _ = preparation_sources(directory / ('rollback_legacy' if legacy else 'rollback_points'))
    plugin = ui.MigratorPlugin(iface)
    projected, existing = layers[NAMES[1]], layers[NAMES[0]]
    infos = {name: source(layer) for name, layer in layers.items()}
    status = 'pending' if legacy else 'preparing'
    first = plugin.create_backup(Path(project.fileName()), infos, status=status)
    original = {name: fingerprint(fresh(info)) for name, info in infos.items()}
    index = projected.fields().indexFromName('source')
    assert projected.dataProvider().changeAttributeValues({fid: {index: 'Друга точка'}})
    if not legacy:
        second = plugin.create_backup(Path(project.fileName()), infos, status=status)
    assert projected.dataProvider().changeAttributeValues({fid: {index: 'Поточний стан'}})
    assert existing.dataProvider().changeAttributeValues({fid: {existing.fields().indexFromName('source'): 'Збережена правка'}})
    existing_before = fingerprint(fresh(infos[NAMES[0]]))
    assert projected.startEditing() and projected.changeAttributeValue(fid, index, 'Незбережена правка')
    shown_messages = len(messages)
    if legacy:
        plugin.rollback_from_menu()
    else:
        def choose_older(*args):
            labels = args[3]
            assert len(labels) == 2 and all(NAMES[1] in label and NAMES[0] not in label for label in labels)
            return labels[1], True

        with patch.object(ui.QInputDialog, 'getItem', return_value=('', False)), \
             patch.object(ui.QMessageBox, 'question') as confirm:
            plugin.rollback_from_menu()
            assert not confirm.called and projected.isModified()
            assert iface.messageBar().currentItem() is None
        with patch.object(ui.QInputDialog, 'getItem', side_effect=choose_older), \
             patch.object(ui.QMessageBox, 'question', return_value=ui.QMessageBox.Yes) as confirm:
            plugin.rollback_from_menu()
            assert str(first.folder) in confirm.call_args.args[-1]
        assert second.verify(status=status)
    assert len(messages) == shown_messages, messages[-3:]
    assert iface.messageBar().currentItem().title() == 'Міграцію відкочено'
    iface.messageBar().clearWidgets()
    assert not projected.isEditable()
    assert fingerprint(fresh(infos[NAMES[1]])) == original[NAMES[1]]
    assert fingerprint(fresh(infos[NAMES[0]])) == (original[NAMES[0]] if legacy else existing_before)
    assert first.verify(status='restored' if legacy else 'restored_preparing')
print('PASS: rollback picker restores the chosen archive, cancellation preserves edits, and legacy prep restores both sources')


plugin, inputs, original_fps, updated, backup = migrated_with_backup(directory / 'restore_completed_menu', gpkg=True)
shown_messages = len(messages)
plugin.rollback_from_menu()
assert len(messages) == shown_messages, messages[-3:]
notice = iface.messageBar().currentItem()
assert notice.title() == 'Міграцію відкочено' and notice.text() == 'Вихідні шари відновлено з резервної копії.'
assert notice.level() == Qgis.Success
iface.messageBar().clearWidgets()
assert all(fingerprint(fresh(source(layer))) == original_fps[name] for name, layer in inputs.items())
assert not any(source(layer)['name'] == backups.ZONES for layer in project.mapLayers().values())
print('PASS: menu rollback restores source layers, removes the generated zones, and reports success in the message bar')


layers, _, _ = preparation_sources(directory / 'delete_from_menu')
plugin = ui.MigratorPlugin(iface)
with patch.object(ui, 'uaSPT') as ospt:
    plugin.initGui()
    ospt.return_value.add_action.assert_any_call('delete_backup', plugin.delete_backup_action)
infos = {name: source(layer) for name, layer in layers.items()}
older = plugin.create_backup(Path(project.fileName()), infos, status='preparing')
newer = plugin.create_backup(Path(project.fileName()), infos, status='preparing')
unchecked = plugin.create_backup(Path(project.fileName()), infos, status='preparing')
active = plugin.create_backup(Path(project.fileName()), infos, status='preparing')
plugin.session = Session(active.folder)
before = {name: fingerprint(fresh(info)) for name, info in infos.items()}

def backup_checklist(dialog, expected_folders):
    assert dialog.windowTitle() == 'Видалення резервних копій'
    checklist = dialog.findChild(QListWidget)
    items = [checklist.item(i) for i in range(checklist.count())]
    assert [item.toolTip() for item in items] == [str(folder) for folder in expected_folders]
    filename = Path(infos[NAMES[1]]['path']).name
    assert all(item.checkState() == Qt.Unchecked and item.text().endswith(filename) for item in items)
    buttons = dialog.findChild(QDialogButtonBox)
    delete = next(button for button in buttons.buttons() if buttons.buttonRole(button) == buttons.AcceptRole)
    assert not delete.isEnabled()
    return items, buttons, delete

def cancel_checklist(dialog):
    items, buttons, delete = backup_checklist(dialog, [unchecked.folder, newer.folder, older.folder])
    items[1].setCheckState(Qt.Checked)
    assert delete.isEnabled()
    items[1].setCheckState(Qt.Unchecked)
    assert not delete.isEnabled()
    cancel = next(button for button in buttons.buttons() if buttons.buttonRole(button) == buttons.RejectRole)
    cancel.click()
    return dialog.result()

with patch.object(QDialog, 'exec_', cancel_checklist), \
     patch.object(ui.QMessageBox, 'question') as confirmation:
    plugin.delete_backup_action.trigger()
    assert not confirmation.called
assert all(backup.folder.exists() for backup in (older, newer, unchecked, active))

def pick_two_backups(dialog):
    items, _, delete = backup_checklist(dialog, [unchecked.folder, newer.folder, older.folder])
    items[1].setCheckState(Qt.Checked)
    items[2].setCheckState(Qt.Checked)
    assert delete.isEnabled()
    delete.click()
    return dialog.result()

def cancel_confirmation(box):
    assert '(2)' in box.text()
    assert box.detailedText() == ''
    assert box.standardButtons() == ui.QMessageBox.Yes | ui.QMessageBox.No
    assert box.defaultButton() == box.button(ui.QMessageBox.No)
    return ui.QMessageBox.No

with patch.object(QDialog, 'exec_', pick_two_backups), \
     patch.object(ui.QMessageBox, 'question', wraps=native_question) as confirmation, \
     patch.object(ui.QtMessageBox, 'exec_', cancel_confirmation):
    plugin.delete_backup_action.trigger()
    assert confirmation.call_count == 1
assert all(backup.folder.exists() for backup in (older, newer, unchecked, active))
assert iface.messageBar().currentItem() is None

shown_messages = len(messages)
with patch.object(QDialog, 'exec_', pick_two_backups), \
     patch.object(ui.QMessageBox, 'question', return_value=ui.QMessageBox.Yes) as confirmation:
    plugin.delete_backup_action.trigger()
    assert confirmation.call_count == 1
assert not older.folder.exists() and not newer.folder.exists()
assert unchecked.verify(status='preparing') and active.verify(status='preparing')
notice = iface.messageBar().currentItem()
assert len(messages) == shown_messages
assert notice.title() == 'Готово' and notice.text() == 'Видалено резервних копій: 2.'
assert notice.level() == Qgis.Success

def pick_remaining_backup(dialog):
    items, _, delete = backup_checklist(dialog, [unchecked.folder])
    items[0].setCheckState(Qt.Checked)
    delete.click()
    return dialog.result()

with patch.object(QDialog, 'exec_', pick_remaining_backup), \
     patch.object(ui.QMessageBox, 'question', return_value=ui.QMessageBox.Yes):
    plugin.delete_backup_action.trigger()
assert not unchecked.folder.exists()
with patch.object(QDialog, 'exec_') as picker, patch.object(ui.QMessageBox, 'question') as confirmation:
    plugin.delete_backup_action.trigger()
    assert not picker.called and not confirmation.called
assert active.verify(status='preparing')
assert {name: fingerprint(fresh(info)) for name, info in infos.items()} == before
assert not errors, errors
print('PASS: delete menu confirms without details, reports success in the message bar, and preserves unchecked and active archives and source layers')
