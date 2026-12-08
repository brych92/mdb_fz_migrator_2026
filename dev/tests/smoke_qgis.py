import json
import sys
import tempfile
import types
import uuid
from pathlib import Path
from qgis.core import *

ROOT = Path(__file__).resolve().parents[2]
package = types.ModuleType('fz_test')
package.__path__ = [str(ROOT)]
sys.modules['fz_test'] = package
from fz_test.engine import *
from fz_test.rules import *
app = QgsApplication([], False)
app.initQgis()
from qgis.PyQt.QtGui import QFontDatabase, QFont
QFontDatabase.addApplicationFont('C:/Windows/Fonts/segoeui.ttf')
app.setFont(QFont('Segoe UI', 10))
from qgis.gui import QgsGui
QgsGui.editorWidgetRegistry().initEditors()
print('QGIS', Qgis.QGIS_VERSION)
import fz_test.plugin
print('plugin import OK')
assert len(mappings()) == 77
assert len(CLASS_MAPPING)==66
assert class_for_type('00000.0')=='0000000000'
assert class_for_type('10207.0')=='1001020700'
assert class_for_type('20601.5')=='1002060105'
assert class_for_type('not-a-zone') is None
assert choices('10204.3')[0][0] == '10207.0'
assert choices('20300.0')[:2][1][0] == '40700.0'
assert convert('1.5', {'data_type': 'SmallInteger'})[1]
assert convert('abcd', {'data_type': 'String', 'length': 3})[1]
original = QgsVectorLayer('Polygon?crs=EPSG:5562', 'original', 'memory')
fields = [QgsField(k, STRING_TYPE) for k in ('guid','class','katotth','source','type','precise','pr_st','bld_coef','pop_dens','height','stores','gr_per','note','label')]
original.dataProvider().addAttributes(fields)
original.updateFields()
for i, wkt in enumerate(('POLYGON((0 0,10 0,10 10,0 10,0 0))','POLYGON((10 0,20 0,20 10,10 10,10 0))','POLYGON((20 10,30 10,30 20,20 20,20 10))')):
    guid=('{'+str(uuid.uuid4()).upper()+'}') if i==0 else str(uuid.uuid4())
    f=QgsFeature(original.fields());f.setGeometry(QgsGeometry.fromWkt(wkt));f.setAttributes([guid,'0000000000','UA12345678901234567','джерело'+str(i),'10204.3','0',str(i % 2),'20','0','10','2','30',None,None]);original.dataProvider().addFeatures([f])
work, pending, extra=migrate(original,'function_zoning_pr')
assert not has_new_structure(original,'function_zoning_pr')
assert has_new_structure(work,'function_zoning_pr')
assert not pending, pending
assert convert(None, SCHEMA['classes']['function_zoning_pr']['fields']['source'])[1]
assert all(f['type']=='10207.0' for f in work.getFeatures())
assert all(f['class']=='1001020700' for f in work.getFeatures())
assert work.getFeature(1)['guid']==original.getFeature(1)['guid']
assert convert(original.getFeature(1)['guid'],SCHEMA['classes']['function_zoning_pr']['fields']['guid'])[1] is None
class_idx=original.fields().indexFromName('class')
for raw_class in (None,'','00000','відсутній','1002030000'):
    original.dataProvider().changeAttributeValues({1:{class_idx:raw_class}})
    fixed, fixed_pending, _=migrate(original,'function_zoning_in')
    assert fixed.getFeature(1)['class']=='1001020700'
    assert 'class' not in fixed_pending.get('1',{})
original.dataProvider().changeAttributeValues({1:{class_idx:'0000000000',original.fields().indexFromName('type'):'00000.0'}})
unknown, unknown_pending, _=migrate(original,'function_zoning_in')
assert unknown.getFeature(1)['type']=='00000.0' and unknown.getFeature(1)['class']=='0000000000'
original.dataProvider().changeAttributeValues({1:{original.fields().indexFromName('type'):'10204.3'}})
z, pending, provenance=zones(work,extra)
assert z.featureCount()==2, z.featureCount()
assert all(f['class']==class_for_type(f['type']) for f in z.getFeatures())
assert all(f['guid'].startswith('{') and f['guid'].endswith('}') for f in z.getFeatures())
assert pending
cleanup_options = {'ignore_cleanup_errors': True} if sys.version_info >= (3, 10) else {}
with tempfile.TemporaryDirectory(**cleanup_options) as directory:
    d=Path(directory)
    s=Session(d);s.layers={'function_zoning_pr':work};s.pending={'function_zoning_pr':{}};s.extras={'function_zoning_pr':extra};s.checkpoint();restored=Session.restore(d/'session.json');assert snapshot(work)==snapshot(restored.layers['function_zoning_pr'])
    write_layer(work,d/'original.gpkg','function_zoning_pr','GPKG')
    write_layer(z,d/'staged.gpkg','function_zones','GPKG')
    import_gpkg(d/'original.gpkg',d/'staged.gpkg',['function_zones'])
    check=QgsVectorLayer(str(d/'original.gpkg')+'|layername=function_zones','check','ogr');assert check.isValid() and check.featureCount()==2
    del check
print('PASS: conversion, ranking, edge-only union, conflicts, checkpoint, transactional GeoPackage')
from qgis.gui import QgsMapCanvas, QgsAttributeForm
from qgis.PyQt.QtWidgets import QMainWindow, QLabel, QPushButton
from fz_test.plugin import QMessageBox
QMessageBox.choose = lambda *args: 'purpose'
def fail_message(*args):
    raise RuntimeError(str(args[-1]))
QMessageBox.warning = fail_message
QMessageBox.critical = fail_message
from fz_test.plugin import ReviewDialog
class Interface:
    def __init__(self):
        self.window = QMainWindow()
        self.canvas = QgsMapCanvas()
    def mainWindow(self): return self.window
    def mapCanvas(self): return self.canvas
class Plugin:
    def help(self): pass
    def finish_phase(self): pass
    def focus_functional_layer(self, layer): pass
p = Plugin();p.iface = Interface()
p.session = Session(Path(tempfile.mkdtemp()))
p.session.layers = {n: migrate(original,n)[0] for n in NAMES}
p.session.pending = {n: {'1': {'type':'Перевірте відповідник'}} for n in NAMES}
p.session.extras = {n: migrate(original,n)[2] for n in NAMES}
p.session.pending[NAMES[0]]['1']['note'] = 'Порожній атрибут вихідного об’єкта'
p.session.pending[NAMES[0]]['2'] = {'label': 'Порожній атрибут вихідного об’єкта'}
for n,l in p.session.layers.items():
    l.loadNamedStyle(str(ROOT/'styles'/(n+'.qml')))
    l.startEditing()
print('opening dialog')
def report_error(typ, error, tb):
    import traceback
    traceback.print_exception(typ, error, tb)
sys.excepthook = report_error
dialog = ReviewDialog(p)
dialog.show();app.processEvents()
assert dialog.selector.count()==2 and not dialog.selector.isHidden()
buttons={b.text():b for b in dialog.findChildren(QPushButton)}
assert buttons['Довідка'].x()<buttons['Скасувати міграцію'].x()
assert not buttons['Довідка'].icon().isNull()
from qgis.PyQt.QtCore import QTimer
seen_message=[]
def close_message():
    box=app.activeModalWidget()
    seen_message.append(not box.windowIcon().isNull())
    box.accept()
QTimer.singleShot(0,close_message)
QMessageBox._show(dialog,'Перевірка значка','Повідомлення мігратора',QMessageBox.Information)
assert seen_message==[True]
dialog.grab().save(str(p.session.folder/'review_preview.png'))
assert dialog.current_feature().isValid()
assert 'note' not in p.session.pending[NAMES[0]]['1']
assert '2' not in p.session.pending[NAMES[0]]
assert dialog.ready.parentWidget() is dialog
assert dialog.ready.accessibleName() == 'Підтвердити об’єкт'
assert not any(b.text() == 'Наблизити до об’єкта' for b in dialog.findChildren(QPushButton))
from qgis.PyQt.QtWidgets import QTabWidget, QLineEdit
tabs=dialog.child(QgsAttributeForm).findChildren(QTabWidget)
assert any([t.tabText(i) for i in range(t.count())]==['тематичні','базові'] for t in tabs)
guid_widget=dialog.child(QgsAttributeForm).findChild(QLineEdit,'guid')
assert guid_widget.isReadOnly() or not guid_widget.isEnabled()
assert all(value(f['guid'])==extra[str(f.id())]['original']['guid'] for f in work.getFeatures())
assert not ({f['guid'] for f in z.getFeatures()} & {f['guid'] for f in work.getFeatures()})
assert dialog.session.layers[dialog.name].selectedFeatureCount() == 1
from qgis.PyQt.QtWidgets import QComboBox
combo = dialog.child(QgsAttributeForm).findChild(QComboBox,'type')
assert combo.count()==66 and combo.itemData(0)=='10207.0'
class_combo=dialog.child(QgsAttributeForm).findChild(QComboBox,'class')
assert class_combo.count()==66 and not class_combo.isEnabled()
assert combo.toolTip()=='Перевірте відповідник'
note_widget=dialog.child(QgsAttributeForm).findChild(__import__('qgis.PyQt.QtWidgets',fromlist=['QPlainTextEdit']).QPlainTextEdit,'note')
assert note_widget.styleSheet()=='' and note_widget.toolTip()==''
combo.setCurrentIndex(combo.count()-1)
chosen = combo.currentData()
dialog.save_form()
assert dialog.session.layers[dialog.name].getFeature(1)['type']==chosen
assert dialog.session.layers[dialog.name].getFeature(1)['class']==class_for_type(chosen)
combo.setCurrentIndex(0)
dialog.save_form()
from qgis.gui import QgsAttributeEditorContext
dialog.dual.setMultiEditEnabled(True)
multi_form=dialog.child(QgsAttributeForm)
multi_form.setMode(QgsAttributeEditorContext.MultiEditMode)
app.processEvents()
dialog.hide_saved()
dialog.show()
multi_form.setMode(QgsAttributeEditorContext.SingleEditMode)
dialog.dual.setMultiEditEnabled(False)
# Мультиформа може змінювати Qt-батька: зберігаємо живу форму без пошуку лише в dual.
from qgis.PyQt.QtWidgets import QDialog
old_parent=multi_form.parentWidget()
external=QDialog()
multi_form.setParent(external)
dialog.save_form()
multi_form.setParent(old_parent)
if old_parent.layout(): old_parent.layout().addWidget(multi_form)
dialog.hide_saved()
dialog.ready.click()
app.processEvents()
assert '1' not in p.session.pending[NAMES[0]]
# Під час узгодження доступні обидва шари, навіть якщо черга одного порожня.
assert dialog.selector.count()==2 and not dialog.selector.isHidden()
assert dialog.selector.currentData()==NAMES[1]
# Коли обидві черги порожні, форма не створюється.
remaining=p.session.pending[NAMES[1]]
p.session.pending[NAMES[1]]={}
dialog.refresh()
app.processEvents()
assert dialog.current_feature() is None or not dialog.current_feature().isValid()
dialog.save_form()
dialog.close()
app.processEvents()
assert not dialog.isVisible()
p.session.pending[NAMES[1]]=remaining
dialog.refresh()
app.processEvents()
dialog.hide_saved()
print('PASS: native dual view, selection, hide preserves in-memory form values')
print('CRS', QgsCoordinateReferenceSystem('EPSG:5562').description(), QgsCoordinateReferenceSystem('EPSG:5562').mapUnits())
from fz_test.plugin import MigratorPlugin
QMessageBox.information = lambda *args: None
directory = Path(tempfile.mkdtemp())
source_path = directory/'source.gpkg'
for n in NAMES:
    write_layer(original, source_path, n, 'GPKG')
project = QgsProject.instance()
project.clear()
real_inputs = {n: QgsVectorLayer(str(source_path)+'|layername='+n,n,'ogr') for n in NAMES}
for layer in real_inputs.values(): project.addMapLayer(layer)
plugin = MigratorPlugin(p.iface)
s = Session(directory)
s.infos = {n: source(l) for n,l in real_inputs.items()}
for n,info in s.infos.items():
    s.baselines[n] = fingerprint(fresh(info))
    s.layers[n],s.pending[n],s.extras[n] = migrate(fresh(info),n)
    s.pending[n] = {}
    s.layers[n].startEditing()
    project.addMapLayer(s.layers[n])
plugin.session = s
for l in real_inputs.values(): plugin.locked[l.id()] = (l,False)
before_sources={n:fingerprint(fresh(info)) for n,info in s.infos.items()}
plugin.finish_phase()
assert s.phase == 2 and 'function_zones' in s.layers
assert all(fingerprint(fresh(info))==before_sources[n] for n,info in s.infos.items())
assert set(f['fid'] for f in fresh(s.infos[NAMES[1]]).getFeatures()) == {1,2,3}
assert s.pending['function_zones']
zone_layer=s.layers['function_zones']
for fid,fields in ((1,('stores','gr_per')),(2,('stores',))):
    for field in fields:
        zone_layer.changeAttributeValue(fid,zone_layer.fields().indexFromName(field),None)
        s.pending['function_zones'].setdefault(str(fid),{})[field]='Не заповнено обов’язковий атрибут'
review=ReviewDialog(plugin)
review.show();app.processEvents()
from qgis.gui import QgsEditorWidgetWrapper
def visit_feature(fid):
    # У тестовому offscreen-вікні встановлюємо запис форми явно.
    review.child(__import__('qgis.gui',fromlist=['QgsFeatureListView']).QgsFeatureListView).setEditSelection([fid])
    review.child(QgsAttributeForm).setFeature(zone_layer.getFeature(fid))
    review.update_selected()
    app.processEvents()
    assert review.current_feature().id()==fid
visit_feature(1)
form=review.child(QgsAttributeForm)
form.changeAttribute('stores',5)
form.changeAttribute('gr_per',25)
review.save_form()
visit_feature(2)
assert 'stores' in s.pending['function_zones']['2']
visit_feature(1)
assert zone_layer.getFeature(1)['stores']==5 and zone_layer.getFeature(1)['gr_per']==25
assert 'stores' not in s.pending['function_zones']['1'] and 'gr_per' not in s.pending['function_zones']['1']
assert 'source' in s.pending['function_zones']['1']
for field in ('stores','gr_per'):
    editor=review.child(QgsAttributeForm).findChild(QLineEdit,field)
    assert QgsEditorWidgetWrapper.fromWidget(editor).constraintResult()==QgsEditorWidgetWrapper.ConstraintResultPass
    assert editor.toolTip()==''
visit_feature(2)
review.child(QgsAttributeForm).changeAttribute('stores',0)
review.save_form()
visit_feature(1)
visit_feature(2)
assert s.pending['function_zones']['2']=={}, (s.pending['function_zones']['2'], zone_layer.getFeature(2)['stores'], review.current_feature().id())
assert review.ready.isEnabled() and s.pending['function_zones']
s.checkpoint()
restored=Session.restore(directory/'session.json')
assert '2' in restored.pending['function_zones'] and restored.pending['function_zones']['2']=={}
visit_feature(1)
print('PASS: corrected required fields stay valid on revisit; zero accepted; manual conflicts and unconfirmed objects preserved across restore')
for attempt in range(2):
    form=review.child(QgsAttributeForm)
    editor=form.findChild(QLineEdit,'stores')
    assert s.layers['function_zones'].isEditable() and not s.layers['function_zones'].readOnly()
    assert editor.isEnabled() and not editor.isReadOnly()
    review.hide_saved()
    if attempt==0:
        # Імітація завершення редагування стандартною формою QGIS під час приховування.
        assert s.layers['function_zones'].commitChanges()
    review.reopen();app.processEvents()
assert not review.windowIcon().isNull()
from qgis.PyQt.QtWidgets import QDoubleSpinBox
metric_widget=review.child(QgsAttributeForm).findChild(QDoubleSpinBox,'length')
assert metric_widget is not None
print('METRIC DECIMALS',metric_widget.decimals(),'setting',metric_precision())
assert metric_widget.decimals()==metric_precision()
for f in s.layers['function_zones'].getFeatures():
    assert f['area']==round(f['area'],metric_precision())
assert review.selector.isHidden()
review.grab().save(str(p.session.folder/'review_zones_preview.png'))
review.hide_saved()
s.pending['function_zones'] = {'1': {}}
review.refresh()
from unittest.mock import patch
with patch('fz_test.engine.os.replace', side_effect=PermissionError('session.json is locked')):
    review.ready.click()
assert s.completed
assert not review.isVisible()
assert all(not l.readOnly() for l in real_inputs.values())
for n,info in s.infos.items():
    assert all(f['class']==class_for_type(f['type']) for f in fresh(info).getFeatures())
    assert {'up_guid','co_guid','length','area'} <= fz_test.plugin.form_fields(real_inputs[n])
    assert not {'koatuu','name'} & fz_test.plugin.form_fields(real_inputs[n])
    original_guids={row['source_fid']:row['original']['guid'] for row in s.extras[n].values()}
    assert all(f['guid']==original_guids[f.id()] for f in fresh(info).getFeatures())
assert not (directory/'session.json').exists()
print('PASS: two-phase migration on open GeoPackage, FID preservation, final save')
messages=[]
QMessageBox.information=lambda *args: messages.append(args[-1])
plugin.run()
assert messages and 'міграція не потрібна' in messages[-1] and 'наказом № 1776' in messages[-1]
victim=real_inputs[NAMES[0]]
custom=QgsFillSymbol.createSimple({'color':'18,52,86,255'})
victim.setRenderer(QgsSingleSymbolRenderer(custom))
victim.setEditorWidgetSetup(victim.fields().indexFromName('type'),QgsEditorWidgetSetup('ValueMap',{'map':[{'старий спортивний код':'10204.3'}]}))
assert fz_test.plugin.form_needs_update(victim,NAMES[0])
before_repair={n:fingerprint(fresh(info)) for n,info in s.infos.items()}
from qgis.PyQt.QtXml import QDomDocument
victim.setFieldAlias(victim.fields().indexFromName('label'),'Мій підпис')
victim.setDefaultValueDefinition(victim.fields().indexFromName('label'),QgsDefaultValue("'Моє значення'"))
before_settings=QDomDocument()
victim.exportNamedStyle(before_settings)
plugin.run()
after_settings=QDomDocument()
victim.exportNamedStyle(after_settings)
assert before_settings.toString()==after_settings.toString()
assert fz_test.plugin.form_needs_update(victim,NAMES[0])
assert victim.renderer().type()=='singleSymbol' and victim.renderer().symbol().color().name()=='#123456'
assert all(fingerprint(fresh(info))==before_repair[n] for n,info in s.infos.items())
assert 'оновлено' not in messages[-1]
print('PASS: repeated launch preserves all layer settings, including custom classifiers, aliases, defaults and symbols')
before_final={n:fingerprint(fresh(info)) for n,info in s.infos.items()}
plugin.cancel_migration()
assert all(fingerprint(fresh(info))==before_final[n] for n,info in s.infos.items())
print('PASS: detected complete new schema; cancellation after final save has no effect')
project.clear()
directory = Path(tempfile.mkdtemp())
real_inputs = {}
for n in NAMES:
    path = directory/(n+'.json')
    write_layer(original,path,n,'GeoJSON')
    real_inputs[n] = QgsVectorLayer(str(path),n,'ogr')
    project.addMapLayer(real_inputs[n])
plugin = MigratorPlugin(p.iface)
s = Session(directory)
s.infos = {n: source(l) for n,l in real_inputs.items()}
for n,info in s.infos.items():
    s.baselines[n] = fingerprint(fresh(info))
    s.layers[n],s.pending[n],s.extras[n] = migrate(fresh(info),n)
    s.pending[n] = {}
    s.layers[n].startEditing()
    project.addMapLayer(s.layers[n])
plugin.session = s
for l in real_inputs.values(): plugin.locked[l.id()] = (l,False)
plugin.finish_phase()
s.pending['function_zones'] = {}
plugin.finish_phase()
assert s.completed and (directory/'function_zones.geojson').exists()
assert QgsVectorLayer(str(directory/'function_zones.geojson'),'check','ogr').featureCount()==2
print('PASS: two-phase migration of open GeoJSON sources')

# Скасування до запису очищує лише власну сесію; після запису резерви лишаються.
for cancel_phase in (1,2,3):
    project.clear()
    directory=Path(tempfile.mkdtemp())
    path=directory/'source.gpkg'
    for n in NAMES: write_layer(original,path,n,'GPKG')
    with sqlite3.connect(str(path)) as db:
        db.execute('create table unrelated (value text)')
        db.execute("insert into unrelated values ('before')")
    inputs={n:QgsVectorLayer(str(path)+'|layername='+n,n,'ogr') for n in NAMES}
    for layer in inputs.values(): project.addMapLayer(layer)
    folder=directory/'fz_migrator_backup'/'20261117_120000_123456'
    folder.mkdir(parents=True)
    other=folder.parent/'other_session';other.mkdir();(other/'keep.txt').write_text('keep')
    backup_file(path,folder/path.name)
    session=Session(folder)
    session.infos={n:source(layer) for n,layer in inputs.items()}
    original_hash={n:fingerprint(layer) for n,layer in inputs.items()}
    for n,layer in inputs.items():
        session.baselines[n]=fingerprint(fresh(session.infos[n]))
        session.layers[n],session.pending[n],session.extras[n]=migrate(layer,n)
        session.layers[n].loadNamedStyle(str(ROOT/'styles'/(n+'.qml')))
        session.layers[n].startEditing();project.addMapLayer(session.layers[n])
        session.pending[n]={}
    plugin=MigratorPlugin(p.iface);plugin.session=session
    plugin.locked={l.id():(l,False) for l in inputs.values()}
    session.checkpoint()
    if cancel_phase in (2,3): plugin.finish_phase()
    if cancel_phase==3:
        stage=directory/'legacy_write.gpkg'
        write_layer(session.layers[NAMES[0]],stage,NAMES[0],'GPKG')
        import_gpkg(path,stage,[NAMES[0]])
        session.sources_changed=True
        original_hash={n:fingerprint(fresh(info)) for n,info in session.infos.items()}
    with sqlite3.connect(str(path)) as db:
        db.execute("update unrelated set value='after'")
    plugin.cancel_migration()
    assert (other/'keep.txt').exists()
    assert folder.exists()==(cancel_phase==3)
    if cancel_phase==3: assert (folder/path.name).is_file()
    assert not (folder/'session.json').exists()
    assert plugin.session is None
    for n,layer in inputs.items():
        assert fingerprint(fresh(source(layer)))==original_hash[n]
        assert not layer.readOnly()
    with sqlite3.connect(str(path)) as db:
        assert db.execute('select value from unrelated').fetchone()[0]=='after'
    print('PASS: cancellation',cancel_phase,'sources preserved; full cleanup before writes, backups kept after writes')

directory=Path(tempfile.mkdtemp())
stamp='20261118_090000_123456'
infos={}
for n in NAMES:
    parent=directory/n;parent.mkdir()
    session_folder=parent/'fz_migrator_backup'/stamp;session_folder.mkdir(parents=True)
    (session_folder/'backup.json').write_text('{}')
    infos[n]={'path':str(parent/(n+'.geojson'))}
session=Session(Path(infos[NAMES[1]]['path']).parent/'fz_migrator_backup'/stamp)
session.infos=infos
session.cleanup_cancelled_session()
assert all(not (Path(info['path']).parent/'fz_migrator_backup').exists() for info in infos.values())
print('PASS: cancellation cleans both source directories and empty backup roots')

