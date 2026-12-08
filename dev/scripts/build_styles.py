"""Збирання переносних QML зі старого шаблону. Запуск через python-qgis-ltr.bat."""
import importlib.util
import json
import sys
import types
from pathlib import Path
from lxml import etree
from qgis.core import *
from qgis.PyQt.QtXml import QDomDocument

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT.parent))
package = types.ModuleType('fz_build')
package.__path__ = [str(ROOT)]
sys.modules['fz_build'] = package
from fz_build.rules import SCHEMA, mappings, CLASS_MAPPING, class_expression
from fz_build.engine import make_layer, metric_precision, configure_metric_fields

app = QgsApplication([], False)
app.initQgis()
template = Path(sys.argv[1])
tree = etree.parse(str(template), etree.XMLParser(recover=True))
legacy = {}
for item in tree.findall('.//projectlayers/maplayer'):
    uri = item.findtext('datasource') or ''
    for name in ('function_zoning_in', 'function_zoning_pr'):
        if uri.endswith('layername=' + name):
            dom = QDomDocument()
            dom.setContent(etree.tostring(item, encoding='unicode'))
            renderer = QgsFeatureRenderer.load(dom.documentElement().firstChildElement('renderer-v2'), QgsReadWriteContext())
            legacy[name] = renderer
mapping = mappings()
for name in ('function_zoning_in', 'function_zoning_pr', 'function_zones'):
    layer = make_layer(name, QgsCoordinateReferenceSystem('EPSG:5562'))
    base = legacy['function_zoning_pr' if name == 'function_zoning_pr' else 'function_zoning_in']
    root = QgsRuleBasedRenderer.Rule(None)
    domain = 'function_in' if name == 'function_zoning_in' else 'function_zone'
    for entry in SCHEMA['domains'][domain]['values']:
        code = entry['code']
        candidates = [old for old, row in mapping.items() if code in row['candidates']]
        # Прямий старий аналог має пріоритет перед укрупненими підвидами.
        candidates.sort(key=lambda old: (mapping[old]['old_label'] != entry['label'], old != code))
        old = candidates[0] if candidates else None
        for status in ((0, 1, 2, 3) if name == 'function_zoning_pr' else (None,)):
            matches = [r for r in base.rootRule().children() if old and "'" + old + "'" in r.filterExpression() and (status is None or ('pr_st=0' in r.filterExpression().replace(' ', '')) == (status == 0))]
            symbol = matches[0].symbol().clone() if matches and matches[0].symbol() else QgsFillSymbol.createSimple({'color': '210,210,210,255', 'outline_color': '80,80,80,255'})
            expression = '"type" = \'' + code + '\''
            if status is not None:
                expression += ' AND "pr_st" = ' + str(status)
            root.appendChild(QgsRuleBasedRenderer.Rule(symbol, 0, 0, expression, entry['label'] + ('' if status is None else ' / ' + str(status))))
    layer.setRenderer(QgsRuleBasedRenderer(root))
    form = layer.editFormConfig()
    form.setLayout(Qgis.AttributeFormLayout.TabLayout)
    form.clearTabs()
    thematic = QgsAttributeEditorContainer('тематичні', None)
    basic = QgsAttributeEditorContainer('базові', None)
    thematic.setType(Qgis.AttributeEditorContainerType.Tab)
    basic.setType(Qgis.AttributeEditorContainerType.Tab)
    for idx, field in enumerate(layer.fields()):
        if field.name() == 'fid':
            layer.setEditorWidgetSetup(idx, QgsEditorWidgetSetup('Hidden', {}))
            continue
        spec = SCHEMA['classes'][name]['fields'][field.name()]
        layer.setFieldAlias(idx, spec['alias'])
        if field.name() == 'class':
            layer.setEditorWidgetSetup(idx, QgsEditorWidgetSetup('ValueMap', {'map': [{row['class'] + ' – ' + row['label']: row['class']} for row in CLASS_MAPPING.values()]}))
            form.setReadOnly(idx, True)
            layer.setConstraintExpression(idx, '"class" = (' + class_expression() + ')', 'Класифікаційний код має відповідати функціональному призначенню')
            layer.setFieldConstraint(idx, QgsFieldConstraints.ConstraintExpression, QgsFieldConstraints.ConstraintStrengthHard)
        elif spec.get('domain'):
            values = SCHEMA['domains'][spec['domain']]['values']
            layer.setEditorWidgetSetup(idx, QgsEditorWidgetSetup('ValueMap', {'map': [{str(v['code']) + ' – ' + v['label']: int(v['code']) if spec['data_type'] in ('SmallInteger', 'LongInteger') else v['code']} for v in values]}))
        elif field.name() == 'guid':
            layer.setEditorWidgetSetup(idx, QgsEditorWidgetSetup('UuidGenerator', {}))
            form.setReadOnly(idx, True)
        else:
            layer.setEditorWidgetSetup(idx, QgsEditorWidgetSetup('TextEdit', {'IsMultiline': field.name() in ('note', 'source')}))
        if not spec.get('nullable', True):
            layer.setFieldConstraint(idx, QgsFieldConstraints.ConstraintNotNull, QgsFieldConstraints.ConstraintStrengthSoft)
        metric_crs = "'EPSG:' || (5562 + clamp(4, floor(x(centroid(transform($geometry, @layer_crs, 'EPSG:4326'))) / 6) + 1, 7) - 4)"
        metric_geom = 'transform($geometry, @layer_crs, ' + metric_crs + ')'
        default = {'guid': 'uuid()', 'class': class_expression(), 'katotth': '@katotth', 'source': '@source', 'precise': '0', 'length': 'perimeter(' + metric_geom + ')', 'area': 'area(' + metric_geom + ') / 10000'}.get(field.name())
        if spec.get('default') is not None and default is None:
            default = str(spec['default'])
        if default:
            if field.name() in ('area', 'length'):
                default = 'round(' + default + ', ' + str(metric_precision()) + ')'
            layer.setDefaultValueDefinition(idx, QgsDefaultValue(default, field.name() in ('area', 'length', 'class')))
        parent = thematic if field.name() in ('type', 'pr_st', 'co_guid', 'bld_coef', 'height', 'stores', 'pop_dens', 'gr_per', 'res_un', 'res_ar', 'pub_ar') else basic
        parent.addChildElement(QgsAttributeEditorField(field.name(), idx, parent))
    form.addTab(thematic)
    form.addTab(basic)
    layer.setEditFormConfig(form)
    configure_metric_fields(layer)
    settings = QgsPalLayerSettings()
    settings.isExpression = True
    settings.fieldName = 'coalesce("label", "type")'
    fmt = QgsTextFormat()
    fmt.setSize(9)
    settings.setFormat(fmt)
    layer.setLabeling(QgsVectorLayerSimpleLabeling(settings))
    layer.setLabelsEnabled(True)
    layer.setDisplayExpression('coalesce("label", "type")')
    layer.geometryOptions().setGeometryChecks(['QgsIsValidCheck', 'QgsGeometryOverlapCheck', 'QgsGeometryGapCheck', 'QgsGeometryMissingVertexCheck'])
    layer.saveNamedStyle(str(ROOT / 'styles' / (name + '.qml')))
    print(name, 'rules', len(root.children()))
