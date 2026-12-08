"""Лише читання реальної БГД; міграція й запис виключно у тимчасовій копії."""
import sys
import tempfile
import types
from pathlib import Path
from qgis.core import QgsApplication, QgsVectorLayer
ROOT=Path(__file__).resolve().parents[2]
p=types.ModuleType('fz_real');p.__path__=[str(ROOT)];sys.modules['fz_real']=p
from fz_real.engine import *
from fz_real.plugin import apply_layer_style, form_fields
app=QgsApplication([],False);app.initQgis()
original=Path(sys.argv[1])
folder=Path(tempfile.mkdtemp())
copy=folder/'mbd.gpkg'
backup_file(original,copy)
before={}
with sqlite3.connect(str(copy)) as db:
    before['tables']={r[0] for r in db.execute("select name from sqlite_master where type='table'")}
for name in NAMES:
    source_layer=QgsVectorLayer(str(copy)+'|layername='+name,name,'ogr')
    layer,issues,extra=migrate(source_layer,name)
    assert layer.featureCount()==source_layer.featureCount()
    assert {f['fid'] for f in layer.getFeatures()}=={f.id() for f in source_layer.getFeatures()}
    stage=folder/(name+'.gpkg')
    write_layer(layer,stage,name,'GPKG')
    import_gpkg(copy,stage,[name])
    result=QgsVectorLayer(str(copy)+'|layername='+name,name,'ogr')
    assert result.featureCount()==source_layer.featureCount()
    assert 'koatuu' not in result.fields().names()
    assert all(f['type']!='20606.0' for f in result.getFeatures())
    result.loadDefaultStyle()
    print('FORM BEFORE',name,sorted(form_fields(result)))
    apply_layer_style(result,name)
    assert 'name' not in form_fields(result) and 'koatuu' not in form_fields(result)
    assert {'up_guid','co_guid','length','area'} <= form_fields(result)
    assert result.editorWidgetSetup(result.fields().indexFromName('guid')).type()=='UuidGenerator'
    print(name,'objects',result.featureCount(),'review',len(issues))
with sqlite3.connect(str(copy)) as db:
    assert db.execute('pragma integrity_check').fetchone()[0]=='ok'
    assert db.execute("select count(*) from layer_styles").fetchone()[0]>0
print('PASS: real BGD copy, fields, FID, recoding, existing layer_styles, integrity_check')
