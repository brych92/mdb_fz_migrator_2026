# SPDX-License-Identifier: GPL-3.0-or-later

"""Робочі шари, узгодження, об’єднання та контрольні точки."""
import hashlib
import json
import os
import sqlite3
import re
import time
import secrets
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from qgis.PyQt.QtCore import QUuid
from qgis.core import (Qgis, QgsFeature, QgsFeatureRequest, QgsField, QgsGeometry, QgsProject, QgsSpatialIndex,
                       QgsVectorLayer, QgsVectorFileWriter, QgsWkbTypes, QgsSettings)
from .rules import LEGACY_TYPE_PROMPT, ROOT, SCHEMA, choices, combine, convert, empty, mappings, class_for_type

NAMES = ('function_zoning_in', 'function_zoning_pr')
REGULATIONS = ('bld_coef', 'pop_dens', 'height', 'stores', 'gr_per', 'res_un', 'res_ar', 'pub_ar')

if Qgis.QGIS_VERSION_INT >= 33800:
    from qgis.PyQt.QtCore import QMetaType

    FID_TYPE = QMetaType.Type.LongLong
    INTEGER_TYPE = QMetaType.Type.Int
    DOUBLE_TYPE = QMetaType.Type.Double
    STRING_TYPE = QMetaType.Type.QString
else:
    from qgis.PyQt.QtCore import QVariant

    FID_TYPE = QVariant.LongLong
    INTEGER_TYPE = QVariant.Int
    DOUBLE_TYPE = QVariant.Double
    STRING_TYPE = QVariant.String


def metric_precision():
    return max(0, min(12, int(QgsSettings().value('qgis/measure/decimalplaces', 3))))


def configure_metric_fields(layer):
    from qgis.core import QgsEditorWidgetSetup
    precision = metric_precision()
    for name in ('length', 'area'):
        idx = layer.fields().indexFromName(name)
        if idx >= 0:
            layer.setEditorWidgetSetup(idx, QgsEditorWidgetSetup('Range', {
                'Style': 'SpinBox', 'Min': 0.0, 'Max': 1e15, 'Step': 10 ** -precision,
                'Precision': precision, 'AllowNull': False,
                'Suffix': ' м' if name == 'length' else ' га'}))
    if layer.providerType() == 'memory':
        changes = {}
        for feature in layer.getFeatures():
            for name in ('length', 'area'):
                idx = layer.fields().indexFromName(name)
                if idx < 0:
                    continue
                raw = value(feature[idx])
                if raw is not None:
                    rounded = round(float(raw), precision)
                    if rounded != raw:
                        changes.setdefault(feature.id(), {})[idx] = rounded
        if layer.isEditable():
            for fid, fields in changes.items():
                for idx, rounded in fields.items():
                    layer.changeAttributeValue(fid, idx, rounded)
        elif changes:
            layer.dataProvider().changeAttributeValues(changes)


def synchronize_classes(layer):
    idx = layer.fields().indexFromName('class')
    changes = {f.id(): {idx: class_for_type(value(f['type']))} for f in layer.getFeatures()
               if value(f['class']) != class_for_type(value(f['type']))}
    if layer.isEditable():
        for fid, fields in changes.items():
            layer.changeAttributeValue(fid, idx, fields[idx])
    elif changes:
        layer.dataProvider().changeAttributeValues(changes)


def value(v):
    from qgis.core import QgsVariantUtils
    return None if QgsVariantUtils.isNull(v) else v


def snapshot(layer):
    return [{'fid': int(f.id()), 'attributes': {k.name(): value(f[k.name()]) for k in layer.fields()},
             'wkb': bytes(f.geometry().asWkb()).hex()} for f in layer.getFeatures()]


def fingerprint(layer):
    return hashlib.sha256(json.dumps(snapshot(layer), sort_keys=True, ensure_ascii=False,
                                    default=str).encode('utf-8')).hexdigest()


def source(layer):
    from qgis.core import QgsProviderRegistry
    info = QgsProviderRegistry.instance().decodeUri(layer.providerType(), layer.source())
    path = Path(info.get('path', layer.source().split('|')[0]))
    ext = path.suffix.lower()
    if ext == '.gpkg':
        name = info.get('layerName') or info.get('layername')
    elif ext in ('.json', '.geojson'):
        name = path.stem
    else:
        raise ValueError('Підтримуються файли .gpkg, .json та .geojson')
    try:
        path = path.resolve()
    except (OSError, RuntimeError) as error:
        raise ValueError('Не вдалося прочитати шлях до шару «' + layer.name() + '».') from error
    return {'path': str(path), 'name': name, 'uri': layer.source(), 'id': layer.id(),
            'format': 'gpkg' if ext == '.gpkg' else 'json'}


def fresh(info):
    layer = QgsVectorLayer(info['uri'], info['name'], 'ogr')
    if not layer.isValid():
        raise ValueError('Не вдалося прочитати шар: ' + info['uri'])
    return layer


def has_new_structure(layer, name):
    """Ознаки нового класу в даних, незалежно від відображуваної назви."""
    return (name in (*NAMES, 'function_zones') and layer.isValid()
            and QgsWkbTypes.geometryType(layer.wkbType()) == QgsWkbTypes.PolygonGeometry
            and has_new_fields(layer.fields().names(), name))


def has_new_fields(fields, name):
    expected = {key for key, spec in SCHEMA['classes'][name]['fields'].items() if spec['data_type'] != 'Geometry'}
    actual = set(fields) - {'fid'}
    if not expected.issubset(actual):
        return False
    legacy = json.loads((ROOT / 'data/legacy_fields.json').read_text(encoding='utf-8'))
    removed = {field['name'] for field in legacy.get(name, [])} - expected - {'shape'}
    return not (removed & actual)


def make_layer(name, crs):
    layer = QgsVectorLayer('MultiPolygon?crs=' + crs.authid(), name, 'memory')
    layer.setCrs(crs)
    fields = [QgsField('fid', FID_TYPE)]
    numeric_types = {'SmallInteger': INTEGER_TYPE, 'LongInteger': INTEGER_TYPE, 'Double': DOUBLE_TYPE}
    for key, spec in SCHEMA['classes'][name]['fields'].items():
        if spec['data_type'] == 'Geometry':
            continue
        typ = numeric_types.get(spec['data_type'], STRING_TYPE)
        fields.append(QgsField(key, typ, len=spec.get('length') or 0))
    layer.dataProvider().addAttributes(fields)
    layer.updateFields()
    return layer


def measurements(geom, crs):
    from qgis.core import QgsCoordinateReferenceSystem, QgsCoordinateTransform
    g = QgsGeometry(geom)
    # EPSG:5561 є географічною УСК-2000, тому для метрик потрібна
    # проєкція Гаусса-Крюгера або вже задана метрична УСК/МСК.
    if crs.isGeographic() or 'UCS-2000' not in crs.toWkt() or int(crs.mapUnits()) != 0:
        center = geom.centroid()
        center.transform(QgsCoordinateTransform(crs, QgsCoordinateReferenceSystem('EPSG:4326'), QgsProject.instance()))
        zone = min(7, max(4, int(center.asPoint().x() // 6) + 1))
        g.transform(QgsCoordinateTransform(crs, QgsCoordinateReferenceSystem('EPSG:' + str(5562 + zone - 4)), QgsProject.instance()))
    precision = metric_precision()
    return round(g.length(), precision), round(g.area() / 10000, precision)


def migrate_attributes(original, name, code_mapping):
    attrs, problems = {}, {}
    for key, spec in SCHEMA['classes'][name]['fields'].items():
        if spec['data_type'] == 'Geometry' or key in ('guid', 'area', 'length', 'class'):
            continue
        raw = original.get(key)
        if key == 'type':
            ranked = code_mapping.get(str(raw), {}).get('candidates', [])
            if name == 'function_zoning_in' and str(raw) == '00000.0':
                ranked = ['00000.0']
            attrs[key] = ranked[0] if ranked else None
            if len(ranked) != 1:
                problems[key] = LEGACY_TYPE_PROMPT + str(raw)
        else:
            attrs[key], error = convert(raw, spec)
            if error:
                problems[key] = error
    return attrs, problems


def migrate(original, name):
    target = make_layer(name, original.crs())
    issues, extras = {}, {}
    code_mapping = mappings()
    for old in original.getFeatures():
        geom = QgsGeometry(old.geometry())
        if geom.isEmpty() or (name == NAMES[1] and not geom.isGeosValid()):
            raise ValueError('Спочатку виправте геометрію: %s, FID %s' % (name, old.id()))
        geom.convertToMultiType()
        original_attrs = {field.name(): value(old[field.name()]) for field in original.fields()}
        converted, problems = migrate_attributes(original_attrs, name, code_mapping)
        attrs = {'fid': old.id(), **converted}
        raw_guid = original_attrs.get('guid')
        attrs['guid'] = QUuid.createUuid().toString() if empty(raw_guid) else raw_guid
        attrs['class'] = class_for_type(attrs.get('type'))
        attrs['length'], attrs['area'] = measurements(geom, original.crs())
        f = QgsFeature(target.fields())
        f.setId(old.id())
        f.setGeometry(geom)
        f.setAttributes([attrs.get(k.name()) for k in target.fields()])
        ok, added = target.dataProvider().addFeatures([f])
        if not ok:
            raise ValueError('Не вдалося створити робочий об’єкт')
        fid = str(added[0].id())
        if problems:
            issues[fid] = problems
        extras[fid] = {'original': original_attrs, 'old_type': original_attrs.get('type'), 'source_fid': old.id()}
    return target, issues, extras


def shared_edge(a, b):
    boundary_a = a.constGet().boundary()
    boundary_b = b.constGet().boundary()
    return (boundary_a is not None and boundary_b is not None
            and QgsGeometry(boundary_a).intersection(QgsGeometry(boundary_b)).length() > 0)


def zone_attribute_value(raw, spec):
    normalized, error = convert(raw, spec)
    return raw if error and not empty(raw) else normalized


def zone_merge_key(feature):
    key = value(feature['type']), value(feature['katotth'])
    return None if any(empty(v) for v in key) else key


def zone_merge_candidates(layer, fids=None, *, involving=None):
    return set(zone_merge_neighbors(layer, fids, involving=involving))


def zone_merge_neighbors(layer, fids=None, *, involving=None):
    request = QgsFeatureRequest().setSubsetOfAttributes(['type', 'katotth'], layer.fields())
    if fids is not None:
        if len(fids) < 2:
            return {}
        request.setFilterFids(list(fids))
    features = {feature.id(): feature for feature in layer.getFeatures(request)}
    index = QgsSpatialIndex()
    for feature in features.values():
        index.addFeature(feature)
    neighbors = {}
    for fid in features if involving is None else features.keys() & involving:
        feature = features[fid]
        key = zone_merge_key(feature)
        if key is None:
            continue
        geometry = feature.geometry()
        for other in index.intersects(geometry.boundingBox()):
            if other == fid or (involving is None and other < fid):
                continue
            neighbor = features[other]
            if zone_merge_key(neighbor) != key:
                continue
            adjacent = neighbor.geometry()
            if shared_edge(geometry, adjacent) and geometry.intersection(adjacent).area() <= 0:
                neighbors.setdefault(fid, set()).add(other)
                neighbors.setdefault(other, set()).add(fid)
    return neighbors


def zones(projected, extras):
    target = make_layer('function_zones', projected.crs())
    features = list(projected.getFeatures())
    fields = SCHEMA['classes']['function_zones']['fields']
    projected_fields = set(projected.fields().names())
    merge_fields = ('katotth', *REGULATIONS)
    attributes, merge_values = [], []
    for f in features:
        old = extras[str(f.id())]['original']
        attrs = {key: value(f[key]) if key in projected_fields else old.get(key)
                 for key, spec in fields.items() if spec['data_type'] != 'Geometry'}
        attributes.append(attrs)
        merge_values.append(tuple(zone_attribute_value(attrs[key], fields[key]) for key in merge_fields))
    parent = list(range(len(features)))
    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    index = QgsSpatialIndex()
    positions = {f.id(): i for i, f in enumerate(features)}
    for f in features:
        index.addFeature(f)
    for i, f in enumerate(features):
        for other_id in index.intersects(f.geometry().boundingBox()):
            j = positions[other_id]
            if j <= i or f['type'] != features[j]['type']:
                continue
            a, b = f.geometry(), features[j].geometry()
            if not empty(value(f['type'])) and not empty(merge_values[i][0]) and merge_values[i] == merge_values[j]:
                if shared_edge(a, b) and a.intersection(b).area() <= 0:
                    parent[find(j)] = find(i)
    groups = {}
    for i in range(len(features)):
        groups.setdefault(find(i), []).append(i)
    pending, provenance = {}, {}
    for group in groups.values():
        parts = [{'attributes': attributes[i], 'wkb': bytes(features[i].geometry().asWkb()).hex()}
                 for i in group]
        fid, problems, origin = insert_zone(target, parts, parts)
        if problems:
            pending[fid] = problems
        provenance[fid] = origin
    for fid in zone_merge_candidates(target):
        pending.setdefault(str(fid), {})
    return target, pending, provenance


def insert_zone(layer, rows, parts):
    """Створити зону; parts зберігає незмінні вихідні території для розбиття."""
    geometries = []
    for row in rows:
        geom = QgsGeometry()
        geom.fromWkb(bytes.fromhex(row['wkb']))
        geometries.append(geom)
    geom = QgsGeometry.unaryUnion(geometries)
    if geom.isNull() or geom.isEmpty() or not geom.isGeosValid():
        raise ValueError('Не вдалося отримати коректну геометрію функціональної зони')
    geom.convertToMultiType()
    attrs, problems = {}, {}
    for key, spec in SCHEMA['classes']['function_zones']['fields'].items():
        if key == 'guid':
            attrs[key] = QUuid.createUuid().toString()
        elif key == 'class':
            attrs[key] = class_for_type(rows[0]['attributes']['type'])
        elif key in ('area', 'length') or spec['data_type'] == 'Geometry':
            continue
        else:
            vals = [zone_attribute_value(row['attributes'].get(key), spec) for row in rows]
            unique = combine(vals)
            distinct = []
            for v in vals:
                if v not in distinct:
                    distinct.append(v)
            raw = unique[0] if unique else None
            conflict = distinct if key in REGULATIONS else unique
            if len(conflict) > 1:
                if key in ('source', 'label', 'note'):
                    raw = ' | '.join(map(str, unique))
                problems[key] = 'Різні значення вихідних територій: ' + ' | '.join('NULL' if v is None else str(v) for v in conflict)
            attrs[key], error = convert(raw, spec)
            if error:
                problems[key] = (problems[key] + ' - ' + error) if key in problems else error
    attrs['length'], attrs['area'] = measurements(geom, layer.crs())
    feature = QgsFeature(layer.fields())
    feature.setGeometry(geom)
    feature.setAttributes([attrs.get(k.name()) for k in layer.fields()])
    if layer.isEditable():
        if not layer.addFeature(feature):
            raise ValueError('Помилка створення функціональної зони')
    else:
        ok, added = layer.dataProvider().addFeatures([feature])
        if not ok:
            raise ValueError('Помилка створення функціональної зони')
        feature = added[0]
    return str(feature.id()), problems, {'parts': parts, 'source_guids': [p['attributes'].get('guid') for p in parts]}


def validate_merge(features):
    if len(features) < 2:
        raise ValueError('Для об’єднання виберіть принаймні дві зони')
    keys = {zone_merge_key(f) for f in features}
    if len(keys) != 1 or None in keys:
        raise ValueError('Для об’єднання зони мають мати однакові заповнені type і katotth')
    geometries = [feature.geometry() for feature in features]
    neighbors = [set() for _ in geometries]
    for i, a in enumerate(geometries):
        for j in range(i + 1, len(geometries)):
            b = geometries[j]
            if not a.boundingBox().intersects(b.boundingBox()):
                continue
            if a.intersection(b).area() > 0:
                raise ValueError('Виділені зони перекриваються.')
            if shared_edge(a, b):
                neighbors[i].add(j)
                neighbors[j].add(i)
    visited, remaining = {0}, [0]
    while remaining:
        adjacent = neighbors[remaining.pop()] - visited
        visited.update(adjacent)
        remaining.extend(adjacent)
    if len(visited) != len(features):
        raise ValueError('Виділені зони мають утворювати одну групу зі спільними відрізками меж.')


def reshape_zones(layer, fids, pending, provenance, split=False):
    """Одна операція undo: замінити вибрані зони та оновити чергу після успіху."""
    fids = sorted(set(fids))
    features = [layer.getFeature(fid) for fid in fids]
    if not features or any(not f.isValid() for f in features):
        raise ValueError('Виберіть об’єкти зі списку узгодження')
    parts = [provenance.get(str(fid), {}).get('parts', []) for fid in fids]
    if split and any(len(p) < 2 for p in parts):
        raise ValueError('Розбити можна лише зони з кількох вихідних територій')
    if not split:
        validate_merge(features)
    if any(not p for p in parts):
        raise ValueError('У цій сесії немає вихідних територій для операції')
    created = []
    layer.beginEditCommand('Розбиття зон' if split else 'Об’єднання зон')
    try:
        if split:
            for group in parts:
                for part in group:
                    created.append(insert_zone(layer, [part], [part]))
        else:
            rows = [{'attributes': {field.name(): value(f[field.name()]) for field in layer.fields()},
                     'wkb': bytes(f.geometry().asWkb()).hex()} for f in features]
            created.append(insert_zone(layer, rows, [p for group in parts for p in group]))
        if not layer.deleteFeatures(fids):
            raise ValueError('Не вдалося замінити вихідні об’єкти')
    except Exception:
        layer.destroyEditCommand()
        raise
    layer.endEditCommand()
    for fid in fids:
        pending.pop(str(fid), None)
        provenance.pop(str(fid), None)
    for fid, problems, origin in created:
        pending[fid] = problems
        provenance[fid] = origin
    created_ids = [int(fid) for fid, _, _ in created]
    for fid in zone_merge_candidates(layer, involving=set(created_ids)):
        pending.setdefault(str(fid), {})
    return created_ids


class SourceChangedError(ValueError):
    def __init__(self, session, name):
        super().__init__('Вихідний шар змінився після початку сесії: ' + name)
        self.session = session
        self.name = name


@dataclass
class TopologyGrid:
    size: float = None
    applied: bool = False
    pending: bool = False


class Session:
    def __init__(self, folder):
        self.folder = Path(folder)
        self.layers, self.pending, self.extras, self.infos, self.baselines = {}, {}, {}, {}, {}
        self.phase = 1
        self.completed = False
        self.writing = False
        self.original_readonly = {}
        self.original_visibility = {}
        self.sources_changed = False
        self.check_land_use = False
        self.topology_layer = NAMES[1]
        self.topology_grids = {name: TopologyGrid() for name in NAMES}
        self.checked_use_fingerprint = None
        self.geometry_checked = False
        self.first_stage_seen = False
        self.review_previous = False
        self.initial_review_ids = {}
        self.cancelling = False

    def recover_initial_review_ids(self):
        missing = [name for name in NAMES if name in self.layers and name not in self.initial_review_ids]
        if not missing:
            return
        code_mapping = mappings()
        for name in missing:
            self.initial_review_ids[name] = [
                fid for fid, row in self.extras.get(name, {}).items()
                if 'original' in row and migrate_attributes(row['original'], name, code_mapping)[1]]

    def review_ids(self, name):
        pending = self.pending.get(name, {})
        if self.phase == 1 and self.review_previous:
            return list(dict.fromkeys((*self.initial_review_ids.get(name, ()), *pending)))
        return list(pending)

    def prune_optional_empty_notes(self):
        """Прибрати хибні повідомлення версії 0.1.0 зі збережених сесій."""
        for name, features in self.pending.items():
            specs = SCHEMA['classes'][name]['fields']
            for fid, problems in list(features.items()):
                had_problems = bool(problems)
                for key, message in list(problems.items()):
                    if message == 'Порожній атрибут вихідного об’єкта' and specs.get(key, {}).get('nullable', False):
                        del problems[key]
                if had_problems and not problems:
                    del features[fid]

    def checkpoint(self):
        state = {'version': 1, 'phase': self.phase, 'completed': self.completed,
                 'writing': self.writing, 'original_readonly': self.original_readonly,
                 'original_visibility': self.original_visibility,
                 'sources_changed': self.sources_changed, 'geometry_checked': self.geometry_checked,
                 'check_land_use': self.check_land_use, 'topology_layer': self.topology_layer,
                 'topology_grids': {name: {'size': grid.size, 'applied': grid.applied}
                                    for name, grid in self.topology_grids.items()},
                 'checked_use_fingerprint': self.checked_use_fingerprint,
                 'first_stage_seen': self.first_stage_seen, 'review_previous': self.review_previous,
                 'initial_review_ids': self.initial_review_ids,
                 'infos': self.infos, 'baselines': self.baselines,
                 'pending': self.pending, 'extras': self.extras,
                 'layers': {k: {'crs': v.crs().toWkt(), 'features': snapshot(v)} for k, v in self.layers.items()}}
        # Новий файл для кожного стану: Windows може тимчасово забороняти
        # заміну session.json, навіть коли запис нових файлів дозволений.
        digest = hashlib.sha256(self.state_bytes(state)).hexdigest()
        state['_sha256'] = digest
        path = self.folder / ('session_%020d_%s.json' % (time.time_ns(), secrets.token_hex(4)))
        with path.open('x', encoding='utf-8') as stream:
            json.dump(state, stream, ensure_ascii=False, indent=2, default=str)
            stream.flush()
            os.fsync(stream.fileno())
        # Залишити попередній справний стан на випадок обірваного запису.
        for previous in self.checkpoint_files(self.folder)[2:]:
            if previous.name == 'session.json':
                continue
            try:
                previous.unlink()
            except OSError:
                pass  # Зайнятий старий файл не перешкоджає збереженню нового.
        return path

    @staticmethod
    def state_bytes(state):
        return json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str).encode('utf-8')

    @staticmethod
    def checkpoint_files(folder):
        files = [p for p in Path(folder).glob('session_*.json') if re.fullmatch(r'session_\d{20}_[0-9a-f]{8}\.json', p.name)]
        files.sort(reverse=True)
        legacy = Path(folder) / 'session.json'
        if legacy.is_file():
            files.append(legacy)
        return files

    @classmethod
    def read_checkpoint(cls, path):
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        digest = data.pop('_sha256', None)
        if digest is None and Path(path).name != 'session.json':
            raise ValueError('Запис контрольної точки не завершено')
        if digest is not None and hashlib.sha256(cls.state_bytes(data)).hexdigest() != digest:
            raise ValueError('Контрольну суму сесії не підтверджено')
        return data

    @classmethod
    def restore(cls, path):
        from qgis.core import QgsCoordinateReferenceSystem
        data = None
        for candidate in cls.checkpoint_files(Path(path).parent):
            try:
                data = cls.read_checkpoint(candidate)
                break
            except (OSError, ValueError):
                continue
        if data is None:
            raise ValueError('Не знайдено справної контрольної точки сесії')
        s = cls(Path(path).parent)
        for key in ('phase', 'completed', 'infos', 'baselines', 'pending', 'extras'):
            setattr(s, key, data[key])
        s.original_readonly = data.get('original_readonly', {})
        s.original_visibility = data.get('original_visibility', {})
        s.first_stage_seen = data.get('first_stage_seen', True)
        s.review_previous = data.get('review_previous', data.get('review_all', False))
        s.initial_review_ids = data.get('initial_review_ids', {})
        s.sources_changed = data.get('sources_changed', False)
        s.check_land_use = data.get('check_land_use', False)
        s.topology_layer = data.get('topology_layer', NAMES[1])
        grids = data.get('topology_grids', {NAMES[1]: {'size': data.get('grid_size'),
                                                        'applied': data.get('grid_applied', False)}})
        for name in NAMES:
            s.topology_grids[name] = TopologyGrid(**grids.get(name, {}))
        s.checked_use_fingerprint = data.get('checked_use_fingerprint')
        s.geometry_checked = data.get('geometry_checked', False)
        if 'sources_changed' not in data:
            # Старі сесії могли вже записати перші два класи: не видаляти їхні резерви.
            for name, info in s.infos.items():
                expected = {row.get('source_fid'): row.get('original') for row in s.extras.get(name, {}).values()}
                actual = {row['fid']: row['attributes'] for row in snapshot(fresh(info))}
                if expected != actual:
                    s.sources_changed = True
        s.prune_optional_empty_notes()
        if data.get('writing') or s.completed or s.phase not in (0, 1, 2):
            raise ValueError('Сесію завершено або запис було перервано. Перевірте резервну копію.')
        if s.phase != 0:
            s.verify_sources()
        for name, saved in data['layers'].items():
            layer = make_layer(name, QgsCoordinateReferenceSystem(saved['crs']))
            provider = layer.dataProvider()
            restored_ids = {}
            for row in saved['features']:
                f = QgsFeature(layer.fields())
                g = QgsGeometry()
                g.fromWkb(bytes.fromhex(row['wkb']))
                f.setGeometry(g)
                f.setAttributes([row['attributes'].get(k.name()) for k in layer.fields()])
                ok, added = provider.addFeatures([f])
                if not ok:
                    raise ValueError('Не вдалося відновити робочий об’єкт шару ' + name)
                restored_ids[str(row['fid'])] = str(added[0].id())
            # Провайдер заново призначає FID, зокрема для об’єктів із буфера редагування.
            for metadata in (s.pending, s.extras):
                if name in metadata:
                    if metadata[name].keys() - restored_ids.keys():
                        raise ValueError('Не вдалося відновити зв’язки робочих об’єктів шару ' + name)
                    metadata[name] = {restored_ids[fid]: values for fid, values in metadata[name].items()}
            if name in s.initial_review_ids:
                s.initial_review_ids[name] = [restored_ids[fid] for fid in s.initial_review_ids[name]
                                              if fid in restored_ids]
            s.layers[name] = layer
            synchronize_classes(layer)
            for fid, problems in list(s.pending.get(name, {}).items()):
                had_class_error = 'class' in problems
                feature = layer.getFeature(int(fid))
                if class_for_type(value(feature['type'])) is not None:
                    problems.pop('class', None)
                if had_class_error and not problems:
                    s.pending[name].pop(fid, None)
        if s.review_previous:
            s.recover_initial_review_ids()
        return s

    def verify_sources(self):
        for name, info in self.infos.items():
            if fingerprint(fresh(info)) != self.baselines[name]:
                raise SourceChangedError(self, name)

    def cleanup_service_json(self):
        """Лише відомі службові файли; оригінальні резерви не видаляються."""
        directories = {self.folder.resolve()}
        for info in self.infos.values():
            directories.add((Path(info['path']).resolve().parent / 'fz_migrator_backup' / self.folder.name).resolve())
        for directory in directories:
            if not directory.exists():
                continue
            candidates = [directory / 'session.json', directory / 'session.tmp'] + self.checkpoint_files(directory)
            import re
            candidates += [p for p in directory.glob('stage_*.geojson') if re.fullmatch(r'stage_[0-9a-f]{32}\.geojson', p.name)]
            for path in set(candidates):
                if path.is_file() and path.resolve().parent == directory:
                    path.unlink()


    def cleanup_cancelled_session(self):
        """Повне очищення лише перевірених каталогів поточної сесії до запису."""
        import shutil
        import stat
        import sys
        if self.writing or self.sources_changed:
            self.cleanup_service_json()
            return
        if not re.fullmatch(r'\d{8}_\d{6}_\d{6}', self.folder.name):
            raise ValueError('Не вдалося перевірити ім’я каталогу сесії - резерви збережено.')
        directories = {(Path(info['path']).resolve().parent / 'fz_migrator_backup' / self.folder.name).resolve() for info in self.infos.values()}
        if self.folder.resolve() not in directories:
            raise ValueError('Каталог сесії не відповідає джерелам - резерви збережено.')
        for directory in directories:
            expected_root = directory.parent
            if expected_root.name != 'fz_migrator_backup' or directory.name != self.folder.name or directory.resolve().parent != expected_root:
                raise ValueError('Небезпечний шлях очищення - резерви збережено.')
        for directory in directories:
            if directory.exists():
                def readonly_retry(function, path, error):
                    if not isinstance(error, PermissionError):
                        raise error
                    target = Path(path).resolve()
                    target.relative_to(directory)
                    attributes = Path(path).lstat().st_file_attributes if os.name == 'nt' else 0
                    if not attributes & stat.FILE_ATTRIBUTE_READONLY:
                        raise error
                    os.chmod(path, stat.S_IWRITE)
                    function(path)
                if sys.version_info >= (3, 12):
                    shutil.rmtree(str(directory), onexc=readonly_retry)
                else:
                    shutil.rmtree(str(directory), onerror=lambda fn, path, info: readonly_retry(fn, path, info[1]))
        for root in {directory.parent for directory in directories}:
            if root.exists() and not any(root.iterdir()):
                if os.name == 'nt' and root.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY:
                    os.chmod(root, stat.S_IWRITE)
                root.rmdir()


def write_layer(layer, path, name, driver):
    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = driver
    options.layerName = name
    options.fileEncoding = 'UTF-8'
    options.layerOptions = ['SPATIAL_INDEX=YES'] if driver == 'GPKG' else []
    if Path(path).exists():
        options.actionOnExistingFile = QgsVectorFileWriter.CreateOrOverwriteLayer
    result = QgsVectorFileWriter.writeAsVectorFormatV3(layer, str(path), QgsProject.instance().transformContext(), options)
    if result[0] != QgsVectorFileWriter.NoError:
        raise ValueError('Помилка запису: ' + str(result))
    if driver == 'GeoJSON' and result[2] and Path(result[2]) != Path(path):
        os.replace(result[2], str(path))


def backup_file(path, destination):
    import shutil
    path, destination = Path(path), Path(destination)
    if path.suffix.lower() == '.gpkg':
        try:
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as src:
                with closing(sqlite3.connect(str(destination))) as dst:
                    src.backup(dst)
        except sqlite3.OperationalError:
            # Деякі каталоги лише для читання не дозволяють SQLite
            # службовий доступ. Копіювання дозволене лише без журналів.
            def journals():
                return any(Path(str(path) + suffix).exists() for suffix in ('-wal', '-journal'))
            if journals():
                raise ValueError('Не вдалося зробити узгоджений резерв SQLite. Закрийте інші підключення до БГД.')
            before = path.stat()
            shutil.copy2(str(path), str(destination))
            after = path.stat()
            if journals() or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise ValueError('БГД змінилася під час резервування. Повторіть після зупинення запису.')
        with closing(sqlite3.connect(str(destination))) as dst:
            if dst.execute('pragma integrity_check').fetchone()[0] != 'ok':
                raise ValueError('Пошкоджена резервна копія')
    else:
        shutil.copy2(str(path), str(destination))


def replace_json(staged, path):
    """Windows: відкритий провайдер OGR блокує перейменування файла.

    Підготовлений JSON перевіряється до запису; повна копія джерела та
    контрольна точка writing зберігаються викликачем до відкриття на запис.
    """
    payload = Path(staged).read_bytes()
    json.loads(payload)
    if not Path(path).exists():
        with open(path, 'xb') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
    else:
        with open(path, 'r+b') as stream:
            stream.write(payload)
            stream.truncate()
            stream.flush()
            os.fsync(stream.fileno())
    if Path(path).read_bytes() != payload:
        raise ValueError('Контроль запису GeoJSON не пройдено: ' + str(path))


def import_gpkg(path, staged, names, remove=()):
    """Заміна тільки цільових таблиць однією транзакцією SQLite."""
    def quote(s):
        return '"' + s.replace('"', '""') + '"'

    def table_exists(db, schema, table):
        return db.execute(f"SELECT 1 FROM {schema}.sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()

    with closing(sqlite3.connect(str(path), timeout=10, uri=True)) as db, db:
        db.execute('ATTACH DATABASE ? AS staged', (Path(staged).resolve().as_uri() + '?mode=ro',))
        db.execute('BEGIN IMMEDIATE')
        metadata = ('gpkg_geometry_columns', 'gpkg_contents', 'gpkg_ogr_contents', 'gpkg_extensions', 'gpkg_data_columns')
        for name in (*names, *remove):
            q = quote(name)
            row = db.execute('select column_name from gpkg_geometry_columns where table_name=?', (name,)).fetchone()
            if row:
                rtree = 'rtree_' + name + '_' + row[0]
                db.execute('DROP TABLE IF EXISTS ' + quote(rtree))
                db.execute('DROP TABLE ' + q)
            for table in metadata:
                if table_exists(db, 'main', table):
                    db.execute('DELETE FROM ' + quote(table) + ' WHERE table_name=?', (name,))
            if name in remove:
                continue
            sql = db.execute('select sql from staged.sqlite_master where type=\'table\' and name=?', (name,)).fetchone()[0]
            db.execute(sql)
            db.execute('INSERT INTO ' + q + ' SELECT * FROM staged.' + q)
            for table in ('gpkg_contents', 'gpkg_geometry_columns', *metadata[2:]):
                if not table_exists(db, 'staged', table):
                    continue
                quoted = quote(table)
                if not table_exists(db, 'main', table):
                    if not db.execute('SELECT 1 FROM staged.' + quoted + ' WHERE table_name=?', (name,)).fetchone():
                        continue
                    sql = db.execute('SELECT sql FROM staged.sqlite_master WHERE name=?', (table,)).fetchone()[0]
                    db.execute(sql)
                db.execute('INSERT INTO ' + quoted + ' SELECT * FROM staged.' + quoted + ' WHERE table_name=?', (name,))
            geom = db.execute('select column_name from gpkg_geometry_columns where table_name=?', (name,)).fetchone()[0]
            rtree = 'rtree_' + name + '_' + geom
            if table_exists(db, 'staged', rtree):
                db.execute('CREATE VIRTUAL TABLE ' + quote(rtree) + ' USING rtree(id,minx,maxx,miny,maxy)')
                db.execute('INSERT INTO ' + quote(rtree) + ' SELECT * FROM staged.' + quote(rtree))
            for (sql,) in db.execute('select sql from staged.sqlite_master where type in (\'trigger\',\'index\') and tbl_name=? and sql is not null', (name,)).fetchall():
                db.execute(sql)
        if db.execute('pragma integrity_check').fetchone()[0] != 'ok':
            raise ValueError('Перевірка цілісності GeoPackage не пройдена')
        db.commit()
