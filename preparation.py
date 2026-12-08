# SPDX-License-Identifier: GPL-3.0-or-later

"""Перевірка проєктного покриття та геометрії для підсвічування помилок."""
import re
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass
from itertools import combinations
from math import floor, fsum, hypot, radians, tan
from typing import Optional

from qgis.core import (QgsFeature, QgsFeatureRequest, QgsGeometry, QgsGeometryParameters, QgsPoint,
                       QgsPointXY, QgsRectangle, QgsSpatialIndex, QgsUnitTypes, QgsVertexId, QgsWkbTypes)


GRID_SIZE = 0.0005
COVERAGE_PRECISION = 0.000001
SPIKE_ANGLE_TAN = tan(radians(0.0001))
DUPLICATE_VERTEX = 'Повторена вершина'
SPIKE = 'Шип'
OVERLAP = 'Перекриття'
GAP = 'Проміжок'
MISSING_VERTEX = 'Бракує вершини на спільній межі'
TOPOLOGY_REPAIRS = (OVERLAP, GAP, MISSING_VERTEX)
OVERLAP_SHIFT = 0.001
GAP_SHIFT = 0.001
DEGENERATE_RING_WIDTH = 0.0005


def grid_size_mm(grid_size):
    return f'{grid_size * 1000:g}'.replace('.', ',') + ' мм'


def geometry_error_details(message):
    match = re.fullmatch(r'segments (\d+) and (\d+) of line (\d+) intersect at .+', message)
    if match is None:
        return message
    first, second, ring = map(int, match.groups())
    if ring == 0:
        reason = 'Межа полігона перетинає сама себе'
    else:
        reason = f'Внутрішній контур №{ring} перетинає сам себе'
    return f'{reason} (відрізки №{first + 1} і №{second + 1}).'


@dataclass
class Defect:
    kind: str
    ids: tuple
    geometry: QgsGeometry
    details: str = ''
    removal: Optional['VertexRemoval'] = None


@dataclass(frozen=True)
class VertexRemoval:
    source_wkb: bytes
    source_vertex: tuple
    preview_vertex: Optional[tuple]


@dataclass(frozen=True)
class GapSide:
    fid: int
    nodes: tuple
    edges: tuple
    forward: bool


@dataclass(frozen=True)
class GapEdit:
    fid: int
    address: tuple
    point: tuple
    fraction: Optional[float] = None


class ContourCollapseError(ValueError):
    pass


def polygons(geometry):
    return geometry.asMultiPolygon() if geometry.isMultipart() else [geometry.asPolygon()]


def surface_area(geometry):
    if geometry.isEmpty():
        return 0.0
    if geometry.isMultipart() or QgsWkbTypes.flatType(geometry.wkbType()) == QgsWkbTypes.GeometryCollection:
        return fsum(surface_area(part) for part in geometry.asGeometryCollection())
    if geometry.type() != QgsWkbTypes.PolygonGeometry:
        return 0.0
    # На великих координатах прямий розрахунок може втратити площу вузького полігона.
    local = QgsGeometry(geometry)
    center = geometry.boundingBox().center()
    local.translate(-center.x(), -center.y())
    return local.area()


def closed_gaps(coverage, parameters, *, bounds=None):
    for polygon in polygons(coverage):
        for ring in polygon[1:]:
            hole = QgsGeometry.fromPolygonXY([ring])
            if bounds is not None and not bounds.intersects(hole.boundingBox()):
                continue
            # Вирізаємо острови, що займають частину внутрішньої щілини.
            gap = hole.difference(coverage, parameters)
            if gap.lastError():
                raise ValueError('Не вдалося визначити контур проміжку: ' + gap.lastError())
            for part in gap.asGeometryCollection() or [gap]:
                area = surface_area(part)
                if area > 0:
                    yield part, area


def ring_is_flat_on_grid(ring, grid_size):
    points = ((round(p.x() / grid_size), round(p.y() / grid_size)) for p in ring)
    x0, y0 = next(points, (0, 0))
    x1, y1 = next((point for point in points if point != (x0, y0)), (x0, y0))
    # Цілочисельні координати сітки зберігають точну колінеарність.
    return all((x1 - x0) * (y - y0) == (y1 - y0) * (x - x0) for x, y in points)


def grid_loss(original, snapped, grid_size):
    if snapped.isEmpty():
        return 'Полігон схлопнувся'
    if snapped.constGet().partCount() < original.constGet().partCount():
        return 'Втрачено частину мультиполігона'
    for before, after in zip(polygons(original), polygons(snapped)):
        if len(after) < len(before):
            return 'Втрачено внутрішнє кільце'
        for index, (before_ring, after_ring) in enumerate(zip(before, after)):
            if (before_ring and ring_is_flat_on_grid(after_ring, grid_size)
                    and QgsGeometry.fromPolygonXY([before_ring]).isGeosValid()):
                if index:
                    return 'Внутрішнє кільце схлопнулося'
                return 'Частина мультиполігона схлопнулася' if snapped.isMultipart() else 'Полігон схлопнувся'
    return ''


def checked_items(items, count, stage, progress):
    if progress is None or count <= 0:
        yield from items
        return
    previous = 0
    for checked, item in enumerate(items, 1):
        yield item
        percent = 100 * min(checked, count) // count
        if percent != previous:
            progress(stage, percent)
            previous = percent


def check_projected(layer, *, grid_size=None, layer_name=None, feature_count=0, progress=None):
    if layer_name is None:
        layer_name = layer.name()
    metric = layer.crs().mapUnits() == QgsUnitTypes.DistanceMeters
    if grid_size is not None and not metric:
        raise ValueError('Для округлення потрібна система координат у метрах: ' + layer_name)
    defects, changes, valid = [], {}, {}
    coverage_incomplete = False
    stage = 'Перевіряємо геометрію…'
    if progress is not None:
        progress(stage, 0 if feature_count > 0 else None)
    features = layer.getFeatures(QgsFeatureRequest().setNoAttributes())
    for feature in checked_items(features, feature_count, stage, progress):
        fid = feature.id()
        original = feature.geometry()
        if original.isEmpty():
            defects.append(Defect('Відсутня геометрія', (fid,), original))
            coverage_incomplete = True
            continue
        if original.type() != QgsWkbTypes.PolygonGeometry:
            defects.append(Defect('Некоректний тип геометрії', (fid,), original, 'Очікується полігон'))
            coverage_incomplete = True
            continue
        geometry = original
        if grid_size is not None:
            geometry = original.snappedToGrid(grid_size, grid_size)
            details = grid_loss(original, geometry, grid_size)
            if details:
                defects.append(Defect('Втрата геометрії після округлення', (fid,), original, details))
                coverage_incomplete = True
                continue
            if geometry.asWkb() != original.asWkb():
                changes[fid] = geometry
        found = list(vertex_defects(fid, geometry, original, grid_size))
        defects.extend(found)
        if geometry.isGeosValid():
            valid[fid] = geometry
            continue
        coverage_incomplete = True
        if any(defect.kind == SPIKE for defect in found):
            continue
        errors = geometry.validateGeometry()
        if not errors:
            defects.append(Defect('Некоректна геометрія', (fid,), geometry))
        for error in errors:
            location = QgsGeometry.fromPointXY(error.where()) if error.hasWhere() else geometry
            defects.append(Defect('Некоректна геометрія', (fid,), location, geometry_error_details(error.what())))

    parameters = geometry_parameters(grid_size)
    area_unit = 'м²' if metric else 'кв. од. шару'
    defects.extend(overlaps_and_vertices(valid, parameters, area_unit, progress=progress))
    if valid and not coverage_incomplete:
        if progress is not None:
            progress('Шукаємо замкнені проміжки…', None)
        coverage = QgsGeometry.unaryUnion(list(valid.values()), parameters)
        if coverage.isEmpty():
            raise ValueError('Не вдалося перевірити проміжки: ' + (coverage.lastError() or layer_name))
        for gap, area in closed_gaps(coverage, parameters):
            defects.append(Defect(GAP, (), gap, f'Площа: {area:.8g} {area_unit}'))
    return defects, changes, coverage_incomplete


def snapped_vertex_indices(source, part, ring, grid_size):
    indices = {}
    for index in range(source.vertexCount(part, ring) - 1):
        point = source.vertexAt(QgsVertexId(part, ring, index)).snappedToGrid(grid_size, grid_size)
        key = (point.x(), point.y())
        indices[key] = None if key in indices else index
    return indices


def ring_vertex_defects(vertices):
    for i, point in enumerate(vertices):
        previous = vertices[i - 1]
        next_index = (i + 1) % len(vertices)
        following = vertices[next_index]
        if point == following:
            # У кінці кільця залишаємо першу вершину, яка замикає контур.
            yield i, DUPLICATE_VERTEX, next_index if next_index else i, ''
        else:
            ax, ay = previous.x() - point.x(), previous.y() - point.y()
            bx, by = following.x() - point.x(), following.y() - point.y()
            dot = ax * bx + ay * by
            if dot > 0 and abs(ax * by - ay * bx) < dot * SPIKE_ANGLE_TAN:
                yield i, SPIKE, i, 'Кут у вершині менше 0,0001°'


def vertex_defects(fid, geometry, original, grid_size):
    source = original.constGet()
    linear = QgsWkbTypes.flatType(original.wkbType()) in (QgsWkbTypes.Polygon, QgsWkbTypes.MultiPolygon)
    source_wkb = None
    for part_index, polygon in enumerate(polygons(geometry)):
        for ring_index, ring in enumerate(polygon):
            # Округлення може прибрати збіжні вершини та зсунути індекси в кільці.
            same_indices = linear and source.vertexCount(part_index, ring_index) == len(ring)
            snapped_indices = None
            vertices = ring[:-1] if ring and ring[0] == ring[-1] else ring
            for i, kind, target, details in ring_vertex_defects(vertices):
                source_index = target if same_indices else None
                if not same_indices and linear and grid_size is not None:
                    if snapped_indices is None:
                        snapped_indices = snapped_vertex_indices(source, part_index, ring_index, grid_size)
                    target_point = vertices[target]
                    source_index = snapped_indices.get((target_point.x(), target_point.y()))
                removal = None
                if source_index is not None:
                    if source_wkb is None:
                        source_wkb = bytes(original.asWkb())
                    removal = VertexRemoval(source_wkb, (part_index, ring_index, source_index),
                                            (part_index, ring_index, target))
                yield Defect(kind, (fid,), QgsGeometry.fromPointXY(vertices[i]), details, removal)


def replacement_crosses_boundary(parts, part_index, ring_index, vertices, index):
    point = vertices[index]
    previous = vertices[index - 1]
    following = vertices[(index + 1) % len(vertices)]
    if previous == following or point in (previous, following):
        return False
    replacement = QgsGeometry.fromPolylineXY([previous, following])
    old_edges = QgsGeometry.fromPolylineXY([previous, point, following])
    added = replacement.difference(old_edges)
    if added.lastError():
        raise ValueError('Не вдалося перевірити новий відрізок межі.')
    if added.isEmpty():
        return False
    remaining = [ring for p, polygon in enumerate(parts) for r, ring in enumerate(polygon)
                 if (p, r) != (part_index, ring_index)]
    remaining.append(vertices[index + 1:] + vertices[:index])
    hits = added.intersection(QgsGeometry.fromMultiPolylineXY(remaining))
    if hits.lastError():
        raise ValueError('Не вдалося перевірити новий відрізок межі.')
    return hits.length() > 0 or any(QgsPointXY(v) not in (previous, following) for v in hits.vertices())


def without_vertex(geometry, vertex):
    part_index, ring_index, index = vertex
    parts = polygons(geometry)
    ring = parts[part_index][ring_index]
    vertices = ring[:-1]
    remaining = vertices[:index] + vertices[index + 1:]
    hull = QgsGeometry.fromMultiPointXY(remaining).convexHull()
    if hull.type() != QgsWkbTypes.PolygonGeometry:
        message = 'Після видалення вершини контур схлопнеться.'
        if ring_index == 0:
            message = ('Зовнішній контур схлопнеться після видалення вершини. '
                       'Повністю перекриті вироджені полігони перевіряє «Автовиправлення».')
        raise ContourCollapseError(message)

    candidate = QgsGeometry(geometry)
    vertex_number = candidate.vertexNrFromVertexId(QgsVertexId(*vertex))
    if vertex_number < 0 or not candidate.deleteVertex(vertex_number) or candidate.isEmpty():
        raise ValueError('Не вдалося видалити вершину.')
    edited = candidate.constGet()
    original = geometry.constGet()
    if (edited.partCount() != original.partCount()
            or edited.ringCount(part_index) != original.ringCount(part_index)
            or edited.vertexCount(part_index, ring_index) != len(ring) - 1):
        raise ValueError('Після видалення вершини не вдалося зберегти контур.')
    if not candidate.isGeosValid() and (geometry.isGeosValid()
                                       or replacement_crosses_boundary(parts, part_index, ring_index, vertices, index)):
        raise ValueError('Видалення вершини створить помилку геометрії.')
    return candidate


def plan_vertex_removals(layer, selected, grid_size, *, starting_geometries=None,
                         allow_ring_removal=False, skip_inapplicable=False, progress=None):
    grouped = {}
    for defect in selected:
        grouped.setdefault(defect.ids[0], []).append(defect)

    changes, addresses = {}, {}
    starting_geometries = starting_geometries or {}
    stage = 'Готуємо видалення повторених вершин і шипів…'
    if progress is not None and grouped:
        progress(stage, 0)
    for fid, defects in checked_items(grouped.items(), len(grouped), stage, progress):
        geometry = starting_geometries.get(fid)
        if geometry is None:
            request = QgsFeatureRequest(fid).setNoAttributes()
            geometry = next(layer.getFeatures(request), QgsFeature()).geometry()
        source_wkb = bytes(geometry.asWkb())
        current_defects = [defect for defect in defects
                           if not geometry.isEmpty() and defect.removal.source_wkb == source_wkb]
        if len(current_defects) != len(defects) and not skip_inapplicable:
            raise ValueError(f'Геометрія об’єкта {fid} змінилася. Натисніть «Перевірити», щоб оновити список помилок.')
        if not current_defects:
            continue
        removals = [defect.removal for defect in current_defects]
        preview = geometry.snappedToGrid(grid_size, grid_size) if grid_size is not None else geometry
        if any(removal.preview_vertex is None for removal in removals):
            # Після попередньої правки звіряємо лише вершини цього об’єкта перед наступним видаленням.
            current = {(issue.kind, issue.removal.source_vertex): issue.removal
                       for issue in vertex_defects(fid, preview, geometry, grid_size) if issue.removal is not None}
            removals = [current.get((defect.kind, defect.removal.source_vertex)) for defect in current_defects]
            if None in removals and not skip_inapplicable:
                raise ValueError(f'Помилка в об’єкті {fid} змінилася. Натисніть «Перевірити», щоб оновити список помилок.')

        locations = {removal.source_vertex: removal.preview_vertex for removal in removals if removal is not None}
        removed = []
        removed_rings = set()
        candidate = geometry
        for vertex in sorted(locations, reverse=True):
            part, ring, _ = vertex
            if (part, ring) in removed_rings:
                continue
            try:
                after = without_vertex(candidate, vertex)
                if grid_size is not None:
                    preview = without_vertex(preview, locations[vertex])
            except ValueError as error:
                if allow_ring_removal and ring and isinstance(error, ContourCollapseError):
                    points = polygons(candidate)[part][ring]
                    reason = (ring_removal_problem(layer, fid, candidate, part, points, changes)
                              if metric_layer(layer) else 'Для видалення кільця потрібна система координат у метрах.')
                    if reason:
                        raise ValueError(f'Об’єкт {fid}. {reason}') from error
                    after = QgsGeometry(candidate)
                    if not after.deleteRing(ring, part) or not after.isGeosValid():
                        raise ValueError(f'Об’єкт {fid}. Після видалення кільця геометрія некоректна.') from error
                    if grid_size is not None:
                        preview_part, preview_ring, _ = locations[vertex]
                        if not preview.deleteRing(preview_ring, preview_part):
                            raise ValueError(f'Не вдалося видалити кільце на пробній сітці об’єкта {fid}.') from error
                    candidate = after
                    removed_rings.add((part, ring))
                    continue
                if skip_inapplicable:
                    continue
                raise ValueError(f'Об’єкт {fid}. {error}') from error
            candidate = after
            removed.append(vertex)
        if removed or removed_rings:
            changes[fid] = candidate
            addresses[fid] = (source_wkb, bytes(candidate.asWkb()), list(reversed(removed)), removed_rings)
    return changes, addresses


def delete_defect_vertices(layer, selected, pending, grid_size):
    changes, addresses = plan_vertex_removals(layer, selected, grid_size, allow_ring_removal=True)
    updates = []
    ring_repairs = []
    for defect in pending:
        removal = defect.removal
        if removal is None or defect.ids[0] not in addresses:
            continue
        before, after, vertices, rings = addresses[defect.ids[0]]
        if removal.source_wkb != before:
            continue
        part, ring, index = removal.source_vertex
        if (part, ring) in rings:
            updates.append((defect, None))
            ring_repairs.append(defect)
            continue
        first = bisect_left(vertices, (part, ring, 0))
        position = bisect_left(vertices, removal.source_vertex, lo=first)
        if position < len(vertices) and vertices[position] == removal.source_vertex:
            updates.append((defect, None))
        else:
            shifted_ring = ring - sum(p == part and r < ring for p, r in rings)
            updates.append((defect, VertexRemoval(after, (part, shifted_ring, index - (position - first)), None)))

    name = 'Видалити вершини' if len(selected) > 1 else 'Видалити вершину'
    removed_rings = any(rings for _, _, _, rings in addresses.values())
    if removed_rings:
        name = 'Видалити вироджені внутрішні кільця'
    edit_geometries(layer, changes, name)
    for defect, removal in updates:
        defect.removal = removal
    return ring_repairs, removed_rings


def edit_geometries(layer, changes, name, *, delete_ids=()):
    if layer.readOnly() or (not layer.isEditable() and not layer.startEditing()):
        raise ValueError('Не вдалося відкрити шар для редагування: ' + layer.name())
    if layer.isEditCommandActive():
        raise ValueError('Завершіть поточну дію редагування шару й повторіть виправлення.')
    layer.beginEditCommand(name)
    try:
        for fid in delete_ids:
            if not layer.deleteFeature(fid):
                raise ValueError(f'Не вдалося видалити об’єкт {fid}: {layer.name()}')
        for fid, candidate in changes.items():
            if not layer.changeGeometry(fid, candidate, True):
                raise ValueError(f'Не вдалося змінити геометрію об’єкта {fid}: {layer.name()}')
    except Exception:
        layer.destroyEditCommand()
        raise
    layer.endEditCommand()
    layer.triggerRepaint()


def overlaps_and_vertices(geometries, parameters, area_unit, *, progress=None):
    stage = 'Перевіряємо перекриття та спільні межі…'
    if progress is not None:
        progress(stage, 0 if geometries else None)
    index = QgsSpatialIndex()
    for fid, geometry in geometries.items():
        feature = QgsFeature(fid)
        feature.setGeometry(geometry)
        index.addFeature(feature)
    boundaries = {fid: QgsGeometry(g.constGet().boundary()) for fid, g in geometries.items()}
    vertices = {fid: {(v.x(), v.y()) for v in g.vertices()} for fid, g in geometries.items()}
    for fid, geometry in checked_items(geometries.items(), len(geometries), stage, progress):
        candidates = [other for other in index.intersects(geometry.boundingBox()) if other > fid]
        if not candidates:
            continue
        engine = QgsGeometry.createGeometryEngine(geometry.constGet())
        engine.prepareGeometry()
        for other in sorted(candidates):
            neighbor = geometries[other]
            if not engine.intersects(neighbor.constGet()):
                continue
            if not engine.touches(neighbor.constGet()):
                overlap = geometry.intersection(neighbor, parameters)
                if overlap.lastError():
                    raise ValueError(f'Не вдалося перевірити перекриття об’єктів {fid}, {other}: {overlap.lastError()}')
                area = surface_area(overlap)
                if area > 0:
                    yield Defect(OVERLAP, (fid, other), overlap, f'Площа: {area:.8g} {area_unit}')
                continue
            common = boundaries[fid].intersection(boundaries[other], parameters)
            if common.length() <= 0:
                continue
            bounds = common.boundingBox()
            for x, y in sorted(vertices[fid] ^ vertices[other]):
                point = QgsPointXY(x, y)
                if bounds.contains(point) and common.intersects(QgsGeometry.fromPointXY(point)):
                    yield Defect(MISSING_VERTEX, (fid, other), QgsGeometry.fromPointXY(point))


def polygon_rings(geometry):
    if QgsWkbTypes.flatType(geometry.wkbType()) in (QgsWkbTypes.Polygon, QgsWkbTypes.MultiPolygon):
        for part, polygon in enumerate(polygons(geometry)):
            for ring, points in enumerate(polygon):
                if len(points) >= 4 and points[0] == points[-1]:
                    yield (part, ring), points


def xy(point, grid_size=None):
    if grid_size is not None:
        point = QgsPoint(point.x(), point.y()).snappedToGrid(grid_size, grid_size)
    return point.x(), point.y()


def on_grid(geometry, grid_size):
    return geometry.snappedToGrid(grid_size, grid_size) if grid_size is not None else geometry


def geometry_parameters(grid_size):
    parameters = QgsGeometryParameters()
    if grid_size is not None:
        parameters.setGridSize(grid_size)
    return parameters


def same_coverage(expected, candidates, grid_size=None):
    parameters = geometry_parameters(grid_size)
    before = QgsGeometry.unaryUnion(expected, parameters)
    after = QgsGeometry.unaryUnion(candidates, parameters)
    if before.isEmpty() or after.isEmpty() or before.lastError() or after.lastError():
        return False
    if before.isGeosEqual(after):
        return True
    if grid_size is not None:
        return False

    # Службова сітка лише для порівняння. У шар записуються вихідні координати парних вершин.
    parameters = geometry_parameters(COVERAGE_PRECISION)
    before = QgsGeometry.unaryUnion([on_grid(g, COVERAGE_PRECISION) for g in expected], parameters)
    after = QgsGeometry.unaryUnion([on_grid(g, COVERAGE_PRECISION) for g in candidates], parameters)
    return (not before.isEmpty() and not after.isEmpty() and not before.lastError() and not after.lastError()
            and before.isGeosEqual(after))


def insert_on_edge(geometry, ring, index, point, *, validate=True):
    candidate = QgsGeometry(geometry)
    source = geometry.constGet()
    previous = source.vertexAt(QgsVertexId(*ring, index - 1))
    following = source.vertexAt(QgsVertexId(*ring, index))
    vertex = previous.clone()
    dx, dy = following.x() - previous.x(), following.y() - previous.y()
    length_squared = dx * dx + dy * dy
    if not length_squared:
        return None
    fraction = ((point.x() - previous.x()) * dx + (point.y() - previous.y()) * dy) / length_squared
    fraction = min(1.0, max(0.0, fraction))
    vertex.setX(point.x())
    vertex.setY(point.y())
    if vertex.is3D():
        vertex.setZ(previous.z() + fraction * (following.z() - previous.z()))
    if vertex.isMeasure():
        vertex.setM(previous.m() + fraction * (following.m() - previous.m()))
    number = geometry.vertexNrFromVertexId(QgsVertexId(*ring, index))
    if number < 0 or not candidate.insertVertex(vertex, number):
        return None
    return candidate if not validate or candidate.isGeosValid() else None


def missing_vertex_repair(defect, geometries, grid_size):
    points = {}
    location = xy(defect.geometry.asPoint())
    for fid in defect.ids:
        points[fid] = {xy(point): point for _, ring in polygon_rings(geometries[fid])
                       for point in ring[:-1] if xy(point, grid_size) == location}
    anchors = [fid for fid, vertices in points.items() if vertices]
    if len(anchors) != 1 or len(points[anchors[0]]) != 1:
        return {}
    anchor, = anchors
    target, = set(defect.ids) - {anchor}
    point, = points[anchor].values()
    marker = QgsGeometry.fromPointXY(point)
    geometry = geometries[target]
    common = QgsGeometry(geometry.constGet().boundary()).intersection(
        QgsGeometry(geometries[anchor].constGet().boundary()))
    if not any(part.length() > 0 and part.intersects(marker)
               for part in common.asGeometryCollection() or [common]):
        return {}
    candidates = [(ring, index) for ring, vertices in polygon_rings(geometry)
                  for index, (start, end) in enumerate(zip(vertices, vertices[1:]), 1)
                  if point not in (start, end) and QgsGeometry.fromPolylineXY([start, end]).intersects(marker)]
    if len(candidates) != 1:
        return {}
    ring, index = candidates[0]
    candidate = insert_on_edge(geometry, ring, index, point)
    if (candidate is not None and candidate.isGeosEqual(geometry)
            and (grid_size is None or on_grid(candidate, grid_size).isGeosEqual(on_grid(geometry, grid_size)))):
        return {target: candidate}
    return {}


def gap_insert_repair(defect, geometries, grid_size):
    gap = defect.geometry
    rings = list(polygon_rings(gap))
    if len(rings) != 1 or len(rings[0][1]) != 4:
        return {}
    corners = {xy(point) for point in rings[0][1][:-1]}
    edges, wedges = [], []
    for fid, geometry in geometries.items():
        for ring, vertices in polygon_rings(geometry):
            keys = [xy(point, grid_size) for point in vertices]
            for index in range(1, len(vertices)):
                start, end = keys[index - 1], keys[index]
                if start != end and {start, end} <= corners:
                    ends = {start: vertices[index - 1], end: vertices[index]}
                    edges.append((fid, ring, index, ends))
            for index in range(len(vertices) - 1):
                before = index - 1 if index else len(vertices) - 2
                if {keys[before], keys[index], keys[index + 1]} == corners:
                    ends = {keys[before]: vertices[before], keys[index + 1]: vertices[index + 1]}
                    wedges.append((fid, ends, vertices[index]))

    candidates = []
    for fid, ring, index, ends in edges:
        for other, wedge_ends, apex in wedges:
            if fid == other or ends != wedge_ends:
                continue
            a, b = ends.values()
            base = QgsGeometry.fromPolylineXY([a, b])
            distance = base.distance(QgsGeometry.fromPointXY(apex))
            if not 0 < round(distance, 9) <= GAP_SHIFT:
                continue
            triangle = QgsGeometry.fromPolygonXY([[a, apex, b, a]])
            if not triangle.isGeosValid() or not on_grid(triangle, grid_size).isGeosEqual(gap):
                continue
            intersections = {key: g.intersection(triangle) for key, g in geometries.items()
                             if g.boundingBox().intersects(triangle.boundingBox())}
            if any(part.lastError() or surface_area(part) > 0 or (key not in (fid, other) and part.length() > 0)
                   for key, part in intersections.items()):
                continue
            candidate = insert_on_edge(geometries[fid], ring, index, apex)
            if candidate is None or not same_coverage([geometries[fid], triangle], [candidate]):
                continue
            if grid_size is not None:
                before, after = on_grid(geometries[fid], grid_size), on_grid(candidate, grid_size)
                if (not after.isGeosValid() or grid_loss(candidate, after, grid_size)
                        or not same_coverage([before, gap], [after], grid_size)):
                    continue
            candidates.append({fid: candidate})
    return candidates[0] if len(candidates) == 1 else {}


def vertex_pairs(geometries, region, limit, *, include_limit=False):
    bounds = QgsRectangle(region.boundingBox())
    bounds.grow(limit + 1e-9)
    vertices, bins = [], []
    bin_size = limit + 1e-9
    for geometry in geometries:
        locations, positions = {}, {}
        for ring, points in polygon_rings(geometry):
            for index, point in enumerate(points[:-1]):
                if bounds.contains(point):
                    locations.setdefault(xy(point), []).append((*ring, index))
        for x, y in locations:
            positions.setdefault((floor(x / bin_size), floor(y / bin_size)), []).append((x, y))
        vertices.append(locations)
        bins.append(positions)

    engine = QgsGeometry.createGeometryEngine(region.constGet())
    engine.prepareGeometry()
    partners = [{}, {}]
    for side, locations in enumerate(vertices):
        for point, addresses in locations.items():
            marker = QgsGeometry.fromPointXY(QgsPointXY(*point))
            if not engine.intersects(marker.constGet()):
                continue
            bx, by = floor(point[0] / bin_size), floor(point[1] / bin_size)
            distances = [(round(hypot(point[0] - x, point[1] - y), 9), (x, y))
                         for i in range(bx - 1, bx + 2) for j in range(by - 1, by + 2)
                         for x, y in bins[1 - side].get((i, j), ())]
            nearby = sorted((distance, target) for distance, target in distances
                            if distance < limit or (include_limit and distance == limit))
            if len(addresses) != 1 or not nearby or (len(nearby) > 1 and nearby[0][0] == nearby[1][0]):
                return []
            other = nearby[0][1]
            if (len(vertices[1 - side][other]) != 1 or point in partners[side] and partners[side][point] != other
                    or other in partners[1 - side] and partners[1 - side][other] != point):
                return []
            partners[side][point] = other
            partners[1 - side][other] = point
    return [(point, other, vertices[0][point][0], vertices[1][other][0]) for point, other in partners[0].items()
            if point != other]


def move_paired_vertices(ids, geometries, region, limit, *, include_limit=False):
    original = [geometries[fid] for fid in ids]
    if any(not geometry.isGeosValid() for geometry in original):
        return {}
    pairs = vertex_pairs(original, region, limit, include_limit=include_limit)
    if not pairs:
        return {}

    locations = {location for pair in pairs for location in pair[:2]}
    contacts = Counter()
    for fid, geometry in geometries.items():
        if fid not in ids:
            contacts.update({xy(vertex) for vertex in geometry.vertices()} & locations)
    candidates = [QgsGeometry(geometry) for geometry in original]
    edited = set()
    for first, second, first_id, second_id in pairs:
        side = 0 if contacts[first] <= contacts[second] else 1
        address, target = (first_id, second) if side == 0 else (second_id, first)
        number = original[side].vertexNrFromVertexId(QgsVertexId(*address))
        if number < 0:
            return {}
        vertex = original[side].vertexAt(number)
        vertex.setX(target[0])
        vertex.setY(target[1])
        if not candidates[side].moveVertex(vertex, number):
            return {}
        edited.add(side)
    if any(not candidate.isGeosValid() for candidate in candidates) or not candidates[0].touches(candidates[1]):
        return {}
    return {ids[side]: candidates[side] for side in edited}


def checked_pair(original, candidates, grid_size, *, added=None):
    expected = original + ([added] if added is not None else [])
    if not same_coverage(expected, candidates):
        return False
    if grid_size is not None:
        after = [on_grid(candidate, grid_size) for candidate in candidates]
        return (all(geometry.isGeosValid() and not grid_loss(candidate, geometry, grid_size)
                    for candidate, geometry in zip(candidates, after))
                and after[0].touches(after[1])
                and same_coverage([on_grid(g, grid_size) for g in expected], after, grid_size))
    return True


def overlap_repair(defect, geometries, grid_size):
    original = [geometries[fid] for fid in defect.ids]
    if any(not geometry.isGeosValid() for geometry in original):
        return {}
    inspected = [on_grid(geometry, grid_size) for geometry in original]
    parameters = geometry_parameters(grid_size)
    if not inspected[0].intersection(inspected[1], parameters).isGeosEqual(defect.geometry):
        return {}
    overlap = original[0].intersection(original[1])
    if surface_area(overlap) <= 0:
        return {}
    changes = move_paired_vertices(defect.ids, geometries, overlap, OVERLAP_SHIFT, include_limit=True)
    if changes and checked_pair(original, [changes.get(fid, geometries[fid]) for fid in defect.ids], grid_size):
        return changes
    return {}


def gap_sides(geometries, border):
    bounds = border.boundingBox()
    for fid, geometry in sorted(geometries.items()):
        for ring, points in polygon_rings(geometry):
            count = len(points) - 1
            edges = []
            for start, end in zip(points, points[1:]):
                edge = QgsGeometry.fromPolylineXY([start, end])
                edges.append(bounds.intersects(edge.boundingBox()) and border.intersection(edge).length() > 0)
            for start in range(count):
                if not edges[start] or edges[start - 1]:
                    continue
                nodes, addresses = [(xy(points[start]), (*ring, start))], []
                index = start
                while edges[index]:
                    addresses.append((*ring, index + 1))
                    index = (index + 1) % count
                    nodes.append((xy(points[index]), (*ring, index)))
                yield GapSide(fid, tuple(nodes), tuple(addresses), True)
                yield GapSide(fid, tuple(reversed(nodes)), tuple(reversed(addresses)), False)


def project_to_edge(point, start, end, passed):
    dx, dy = end[0] - start[0], end[1] - start[1]
    px, py = point[0] - start[0], point[1] - start[1]
    square = dx * dx + dy * dy
    if square:
        fraction = (px * dx + py * dy) / square
        if passed < fraction < 1 and round(abs(dx * py - dy * px) / square**0.5, 9) <= GAP_SHIFT:
            return (start[0] + fraction * dx, start[1] + fraction * dy), fraction
    return None


def stitch_walk(sides, contacts):
    cursor, passed = [0, 0], [0.0, 0.0]
    steps = []
    while all(index + 1 < len(side.nodes) for side, index in zip(sides, cursor)):
        starts = [side.nodes[index][0] for side, index in zip(sides, cursor)]
        ends = [side.nodes[index + 1] for side, index in zip(sides, cursor)]
        (first, first_id), (second, second_id) = ends
        distance = round(hypot(first[0] - second[0], first[1] - second[1]), 9)
        if distance <= GAP_SHIFT:
            if first != second:
                if (contacts[first], sides[0].fid) <= (contacts[second], sides[1].fid):
                    steps.append((GapEdit(sides[0].fid, first_id, second),))
                else:
                    steps.append((GapEdit(sides[1].fid, second_id, first),))
            cursor = [index + 1 for index in cursor]
            passed = [0.0, 0.0]
            continue

        projections = [project_to_edge(ends[1 - side][0], starts[side], ends[side][0], passed[side])
                       for side in range(2)]
        if sum(projection is not None for projection in projections) != 1:
            break
        edge_side = 0 if projections[0] is not None else 1
        side = sides[edge_side]
        point_side = sides[1 - edge_side]
        point, address = ends[1 - edge_side]
        target, fraction = projections[edge_side]
        candidate = []
        if (point != target
                and (contacts[point], point_side.fid) <= (contacts[target], side.fid)):
            candidate.append(GapEdit(point_side.fid, address, target))
        else:
            target = point
        order = fraction if side.forward else 1 - fraction
        candidate.append(GapEdit(side.fid, side.edges[cursor[edge_side]], target, round(order, 12)))
        steps.append(tuple(candidate))
        passed[edge_side] = fraction
        cursor[1 - edge_side] += 1
        passed[1 - edge_side] = 0
    return tuple(steps)


def apply_gap_edits(geometries, edits):
    changes = {}
    for edit in sorted(edits, key=lambda item: (item.fraction is not None, item.fid,
                                                tuple(-i for i in item.address), -(item.fraction or 0))):
        if edit.fid not in changes:
            changes[edit.fid] = QgsGeometry(geometries[edit.fid])
        geometry = changes[edit.fid]
        if edit.fraction is not None:
            candidate = insert_on_edge(geometry, edit.address[:2], edit.address[2], QgsPointXY(*edit.point),
                                       validate=False)
            if candidate is None:
                return {}
            changes[edit.fid] = candidate
        else:
            number = geometry.vertexNrFromVertexId(QgsVertexId(*edit.address))
            if number < 0:
                return {}
            point = geometry.vertexAt(number)
            point.setX(edit.point[0])
            point.setY(edit.point[1])
            if not geometry.moveVertex(point, number):
                return {}
    return changes


def stitch_remainder(gap, geometries, changes, before, parameters, grid_size):
    for fid, candidate in changes.items():
        original = geometries[fid]
        for other, geometry in geometries.items():
            if other == fid or (other in changes and other < fid):
                continue
            neighbor = changes.get(other, geometry)
            if not candidate.boundingBox().intersects(neighbor.boundingBox()):
                continue
            overlap = candidate.intersection(neighbor, parameters)
            if overlap.lastError():
                return None
            if surface_area(overlap) > 0:
                previous = original.intersection(geometry, parameters)
                added = overlap.difference(previous, parameters)
                if previous.lastError() or added.lastError() or surface_area(added) > 0:
                    return None
    after = QgsGeometry.unaryUnion([changes.get(fid, geometry) for fid, geometry in geometries.items()], parameters)
    if after.isEmpty() or after.lastError():
        return None
    filled = gap.intersection(after, parameters)
    if filled.lastError() or surface_area(filled) <= 0 or not same_coverage([before, filled], [after], grid_size):
        return None
    remainder = gap.difference(after, parameters)
    area = surface_area(remainder)
    if remainder.lastError() or area >= surface_area(gap):
        return None
    if area == 0:
        return QgsGeometry()
    holes = [part for part, _ in closed_gaps(after, parameters, bounds=gap.boundingBox())
             if surface_area(part.intersection(remainder, parameters)) > 0]
    if not holes or not same_coverage([remainder], holes, grid_size):
        return None
    return QgsGeometry.collectGeometry(holes) if len(holes) > 1 else holes[0]


def check_gap_stitch(gap, defect, geometries, changes, coverage, grid_size, nearby):
    if not changes or any(not geometry.isGeosValid() for geometry in changes.values()):
        return None
    parameters = geometry_parameters(None)
    # Зсув вузла змінює обидва прилеглі сегменти, включно з ділянками поза рамкою щілини.
    surroundings = dict(geometries)
    for fid, geometry in changes.items():
        added = geometry.difference(geometries[fid])
        if added.lastError():
            return None
        if not added.isEmpty():
            for other, neighbor in nearby(added.boundingBox()).items():
                surroundings.setdefault(other, neighbor)
    if len(surroundings) != len(geometries):
        coverage = QgsGeometry.unaryUnion(list(surroundings.values()), parameters)
        if coverage.isEmpty() or coverage.lastError():
            return None
    remainder = stitch_remainder(gap, surroundings, changes, coverage, parameters, None)
    if remainder is None or grid_size is None:
        return remainder
    inspected = {fid: on_grid(geometry, grid_size) for fid, geometry in surroundings.items()}
    after = {fid: on_grid(geometry, grid_size) for fid, geometry in changes.items()}
    if any(not geometry.isGeosValid() or grid_loss(changes[fid], geometry, grid_size)
           for fid, geometry in after.items()):
        return None
    parameters = geometry_parameters(grid_size)
    return stitch_remainder(defect.geometry, inspected, after, QgsGeometry.unaryUnion(list(inspected.values()), parameters),
                            parameters, grid_size)


def stitch_gap(gap, defect, geometries, coverage, border, grid_size, nearby):
    anchors, owners = {}, {}
    for side in gap_sides(geometries, border):
        anchors.setdefault(side.nodes[0][0], []).append(side)
    bounds = QgsRectangle(gap.boundingBox())
    bounds.grow(GAP_SHIFT + 1e-9)
    for fid, geometry in geometries.items():
        for point in geometry.vertices():
            if bounds.contains(QgsPointXY(point)):
                owners.setdefault(xy(point), set()).add(fid)
    accepted, changes, remainder = {}, {}, None
    for sides in anchors.values():
        walks = set()
        for first, second in combinations(sides, 2):
            if first.fid == second.fid:
                continue
            contacts = Counter({point: len(ids - {first.fid, second.fid}) for point, ids in owners.items()})
            steps = stitch_walk((first, second), contacts)
            if steps:
                walks.add(steps)
        if len(walks) != 1:
            continue
        trial = dict(accepted)
        prefixes = []
        for step in next(iter(walks)):
            additions = {(edit.fid, edit.address, edit.fraction): edit for edit in step}
            if any(key in trial and trial[key] != edit for key, edit in additions.items()):
                break
            new_keys = additions.keys() - trial.keys()
            if not new_keys:
                continue
            trial.update(additions)
            prefixes.append(new_keys)
        while prefixes:
            candidate = apply_gap_edits(geometries, trial.values())
            leftover = check_gap_stitch(gap, defect, geometries, candidate, coverage, grid_size, nearby)
            if leftover is not None:
                accepted, changes, remainder = trial, candidate, leftover
                if remainder.isEmpty():
                    return changes, None
                break
            for key in prefixes.pop():
                trial.pop(key)
    return changes, remainder


def same_gap_boundary(first, second, grid_size):
    if grid_size is None:
        # Локальне об'єднання може створити вузол перетину в сусідньому значенні double.
        first_border = QgsGeometry(first.constGet().boundary())
        second_border = QgsGeometry(second.constGet().boundary())
        distance = first_border.hausdorffDistance(second_border)
        if 0 <= distance <= COVERAGE_PRECISION:
            return True
        # Об'єднання всього шару іноді відсікає частину проміжку, вужчого за службову точність.
        inner_first = first.buffer(-COVERAGE_PRECISION, 4)
        inner_second = second.buffer(-COVERAGE_PRECISION, 4)
        return (inner_first.isEmpty() and not inner_first.lastError()
                and inner_second.isEmpty() and not inner_second.lastError()
                and first.buffer(COVERAGE_PRECISION, 4).contains(second))
    difference = first.symDifference(second, geometry_parameters(grid_size))
    return not difference.lastError() and difference.isEmpty()


def gap_repair(defect, geometries, grid_size, nearby):
    if len(geometries) < 2:
        return {}, None
    insertion = gap_insert_repair(defect, geometries, grid_size)
    if insertion:
        return insertion, None

    parameters = geometry_parameters(None)
    coverage = QgsGeometry.unaryUnion(list(geometries.values()), parameters)
    if coverage.isEmpty() or coverage.lastError():
        return {}, None
    bounds = QgsRectangle(defect.geometry.boundingBox())
    bounds.grow((grid_size or 0) + 1e-9)
    local_gaps = [gap for gap, _ in closed_gaps(coverage, parameters, bounds=bounds)]
    inspected = [on_grid(gap, grid_size) for gap in local_gaps]
    matched = set()
    for piece in defect.geometry.asGeometryCollection() or [defect.geometry]:
        options = [i for i, gap in enumerate(inspected) if gap.isGeosEqual(piece)]
        if not options:
            options = [i for i, gap in enumerate(inspected) if same_gap_boundary(gap, piece, grid_size)]
        if len(options) != 1 or options[0] in matched:
            return {}, None
        matched.add(options[0])
    gaps = [local_gaps[i] for i in sorted(matched)]
    gap = QgsGeometry.collectGeometry(gaps) if len(gaps) > 1 else gaps[0]
    gap_boundary = QgsGeometry(gap.constGet().boundary())
    ids = []
    for fid, geometry in sorted(geometries.items()):
        if geometry.boundingBox().intersects(gap.boundingBox()):
            common = QgsGeometry(geometry.constGet().boundary()).intersection(gap_boundary)
            if common.length() > 0:
                ids.append(fid)

    repair = {}
    for pair in combinations(ids, 2):
        changes = move_paired_vertices(pair, geometries, gap, GAP_SHIFT, include_limit=True)
        if not changes:
            continue
        original = [geometries[fid] for fid in pair]
        candidates = [changes.get(fid, geometries[fid]) for fid in pair]
        if not checked_pair(original, candidates, grid_size, added=gap):
            continue
        after = QgsGeometry.unaryUnion([changes.get(fid, geometry) for fid, geometry in geometries.items()], parameters)
        if after.isEmpty() or after.lastError() or any(
                surface_area(remaining.intersection(gap)) > 0
                for remaining, _ in closed_gaps(after, parameters, bounds=bounds)):
            continue
        if repair and (changes.keys() != repair.keys()
                       or any(geometry.asWkb() != repair[fid].asWkb() for fid, geometry in changes.items())):
            return stitch_gap(gap, defect, geometries, coverage, gap_boundary, grid_size, nearby)
        repair = changes
    if repair:
        return repair, None
    return stitch_gap(gap, defect, geometries, coverage, gap_boundary, grid_size, nearby)


def topology_neighborhood(layer, bounds, changes):
    request = QgsFeatureRequest().setFilterRect(bounds).setNoAttributes()
    geometries = {feature.id(): feature.geometry() for feature in layer.getFeatures(request)}
    geometries.update({fid: geometry for fid, geometry in changes.items()
                       if fid in geometries or bounds.intersects(geometry.boundingBox())})
    return geometries


def metric_layer(layer):
    crs = layer.crs()
    return crs.isValid() and not crs.isGeographic() and crs.mapUnits() == QgsUnitTypes.DistanceMeters


def ring_fits_strip(hull):
    if hull.isEmpty() or hull.lastError():
        return False
    if hull.type() in (QgsWkbTypes.PointGeometry, QgsWkbTypes.LineGeometry):
        return True

    ring = hull.asPolygon()[0]
    vertices = ring[:-1]
    # Найвужча смуга опуклої оболонки паралельна одному з її ребер.
    for a, b in zip(ring, ring[1:]):
        dx, dy = b.x() - a.x(), b.y() - a.y()
        length = hypot(dx, dy)
        distances = (abs(dx * (p.y() - a.y()) - dy * (p.x() - a.x())) / length for p in vertices)
        if all(round(distance, 9) <= DEGENERATE_RING_WIDTH for distance in distances):
            return True
    return False


def plan_redundant_polygons(layer, defects, grid_size, progress):
    if not defects or not metric_layer(layer):
        return {}

    request = QgsFeatureRequest()
    sources = {}
    if grid_size is None:
        sources = {d.ids[0]: d.removal.source_wkb for d in defects.values()
                   if d.removal is not None and d.removal.source_vertex[1] == 0}
        if not sources:
            return {}
        request.setFilterFids(list(sources))
    stage = 'Шукаємо повністю перекриті вироджені полігони…'
    if progress is not None:
        progress(stage, 0 if sources else None)
    removed = {}
    features = checked_items(layer.getFeatures(request), len(sources), stage, progress)
    for feature in features:
        fid = feature.id()
        geometry = feature.geometry()
        if sources and sources.get(fid) != bytes(geometry.asWkb()):
            continue
        if not any(next(ring_vertex_defects(points[:-1]), None) is not None
                   for (_, ring), points in polygon_rings(geometry) if ring == 0):
            continue
        if not ring_fits_strip(geometry.convexHull()) or not geometry.isGeosValid():
            continue
        indices = [index for index, name in enumerate(feature.fields().names())
                   if name.casefold() not in ('fid', 'guid')]
        bounds = geometry.boundingBox()
        for neighbor in layer.getFeatures(QgsFeatureRequest().setFilterRect(bounds)):
            other = neighbor.id()
            if fid == other or any(feature[i] != neighbor[i] for i in indices):
                continue
            cover = neighbor.geometry()
            if not cover.boundingBox().contains(bounds) or not cover.isGeosValid() or not cover.contains(geometry):
                continue
            # За однакової геометрії зберігаємо об’єкт із меншим FID.
            if other > fid and geometry.contains(cover):
                continue
            difference = geometry.difference(cover)
            if difference.isEmpty() and not difference.lastError():
                removed[fid] = (geometry, other)
                break
    return removed


class RemainingFeatures:
    def __init__(self, layer, deleted):
        self.layer = layer
        self.deleted = deleted

    def crs(self):
        return self.layer.crs()

    def getFeatures(self, request):
        return (feature for feature in self.layer.getFeatures(request) if feature.id() not in self.deleted)


def ring_removal_problem(layer, fid, geometry, part, points, changes):
    if next(ring_vertex_defects(points[:-1]), None) is None:
        return 'У вихідному кільці немає шипа чи повтореної вершини.'
    hull = QgsGeometry.fromMultiPointXY(points).convexHull()
    if hull.isEmpty() or hull.lastError():
        return 'Не вдалося визначити ширину внутрішнього кільця.'
    if not ring_fits_strip(hull):
        return f'Ширина внутрішнього кільця перевищує допуск {grid_size_mm(DEGENERATE_RING_WIDTH)}.'
    hole = QgsGeometry.fromPolygonXY([points])
    if not hole.isGeosValid():
        # Оболонка консервативно охоплює і схлопнуті, і самоперетинні контури.
        hole = hull
    bounds = hole.boundingBox()
    neighbors = topology_neighborhood(layer, bounds, changes)
    neighbors.pop(fid, None)
    parts = geometry.asGeometryCollection() if geometry.isMultipart() else []
    others = list(neighbors.values()) + parts[:part] + parts[part + 1:]
    exterior = None
    for other in others:
        if not bounds.intersects(other.boundingBox()):
            continue
        if not other.isGeosValid():
            return 'Поблизу кільця є некоректна геометрія. Неможливо перевірити, чи отвір вільний.'
        if other.intersects(hole):
            contact = hole.intersection(other)
            if not contact.lastError() and not contact.isEmpty() and contact.type() == QgsWkbTypes.PointGeometry:
                if exterior is None:
                    exterior = QgsGeometry.fromPolylineXY(polygons(geometry)[part][0])
                # Точковий дотик на зовнішній межі вже існує і збережеться після видалення кільця.
                outside_exterior = contact.difference(exterior)
                if outside_exterior.isEmpty() and not outside_exterior.lastError():
                    continue
            return 'В отворі або на його межі є інший полігон чи частина мультиполігона.'
    return ''


def plan_ring_removals(layer, defects, grid_size, progress):
    if not defects or not metric_layer(layer):
        return {}

    request = QgsFeatureRequest().setNoAttributes()
    sources = {}
    if grid_size is None:
        sources = {d.ids[0]: d.removal.source_wkb for d in defects.values()
                   if d.removal is not None and d.removal.source_vertex[1] > 0}
        if not sources:
            return {}
        request.setFilterFids(list(sources))
    # У режимі сітки перевіряємо вихідні кільця, бо округлення могло схлопнути їх
    # або приховати ознаки шипів і повторених вершин.
    stage = 'Перевіряємо вироджені внутрішні кільця…'
    if progress is not None:
        progress(stage, 0 if sources else None)
    changes = {}
    features = checked_items(layer.getFeatures(request), len(sources), stage, progress)
    for feature in features:
        fid = feature.id()
        geometry = feature.geometry()
        if sources and sources.get(fid) != bytes(geometry.asWkb()):
            continue
        candidate = QgsGeometry(geometry)
        removed = False
        for (part, ring), points in reversed(list(polygon_rings(geometry))):
            if ring and not ring_removal_problem(layer, fid, geometry, part, points, changes):
                removed = candidate.deleteRing(ring, part) or removed
        if removed and candidate.isGeosValid():
            changes[fid] = candidate
    return changes


def plan_topology_repairs(layer, selected, grid_size, changes, *, skip_inapplicable=False, progress=None):
    repaired, partial = set(), {}
    metric = metric_layer(layer)
    stage = 'Готуємо виправлення топології…'
    if progress is not None and selected:
        progress(stage, 0)
    for index, defect in checked_items(selected.items(), len(selected), stage, progress):
        if defect.kind not in TOPOLOGY_REPAIRS or (not metric and defect.kind != MISSING_VERTEX):
            continue
        bounds = QgsRectangle(defect.geometry.boundingBox())
        search_radius = {OVERLAP: OVERLAP_SHIFT, GAP: GAP_SHIFT}.get(defect.kind, 0)
        bounds.grow(search_radius + (grid_size or 0) + 1e-9)
        geometries = topology_neighborhood(layer, bounds, changes)
        if any(fid not in geometries for fid in defect.ids):
            continue
        remainder = None
        try:
            if defect.kind == OVERLAP:
                candidates = overlap_repair(defect, geometries, grid_size)
            elif defect.kind == GAP:
                candidates, remainder = gap_repair(defect, geometries, grid_size,
                                                   lambda region: topology_neighborhood(layer, region, changes))
            else:
                candidates = missing_vertex_repair(defect, geometries, grid_size)
        except ValueError:
            if skip_inapplicable:
                continue
            raise
        if candidates:
            changes.update(candidates)
            if remainder is None:
                repaired.add(index)
            else:
                partial[index] = remainder
    return repaired, partial


def repair_topology(layer, selected, grid_size):
    changes = {}
    repaired, partial = plan_topology_repairs(layer, selected, grid_size, changes)
    if changes:
        edit_geometries(layer, changes, 'Автоматично виправити топологію')
    return repaired, partial


def plan_geometry_repairs(layer, defects, grid_size, progress):
    changes = plan_ring_removals(layer, defects, grid_size, progress)
    removals = [defect for defect in defects.values() if defect.removal is not None and defect.ids[0] not in changes]
    for fid, geometry in changes.items():
        preview = on_grid(geometry, grid_size)
        if grid_size is None or not grid_loss(geometry, preview, grid_size):
            removals.extend(d for d in vertex_defects(fid, preview, geometry, grid_size) if d.removal is not None)
    vertex_changes, _ = plan_vertex_removals(layer, removals, grid_size, starting_geometries=changes,
                                            skip_inapplicable=True, progress=progress)
    changes.update(vertex_changes)
    topology = {index: defect for index, defect in defects.items() if defect.kind in TOPOLOGY_REPAIRS}
    plan_topology_repairs(layer, topology, grid_size, changes, skip_inapplicable=True, progress=progress)
    return changes


def plan_automatic_repairs(layer, defects, grid_size, *, layer_name='поточний шар', feature_count=0, progress=None):
    deleted = plan_redundant_polygons(layer, defects, grid_size, progress)
    if deleted:
        remaining = RemainingFeatures(layer, deleted)
        # Локальні контури проміжків у перерахованому покритті можуть змінитися.
        rescanned, _, _ = check_projected(remaining, grid_size=grid_size, layer_name=layer_name,
                                         feature_count=max(0, feature_count - len(deleted)), progress=progress)
        changes = plan_geometry_repairs(remaining, dict(enumerate(rescanned)), grid_size, progress)
        for geometry, covering_id in deleted.values():
            while covering_id in deleted:
                covering_id = deleted[covering_id][1]
            if covering_id in changes and not changes[covering_id].contains(geometry):
                break
        else:
            return changes, tuple(deleted)
    return plan_geometry_repairs(layer, defects, grid_size, progress), ()


def apply_grid(layer, changes, grid_size):
    if not changes:
        return
    if not layer.isEditable() and not layer.startEditing():
        raise ValueError('Не вдалося відкрити шар для редагування: ' + layer.name())
    layer.beginEditCommand(f'Приведення до сітки {grid_size_mm(grid_size)}')
    try:
        for fid, geometry in changes.items():
            if not layer.changeGeometry(fid, geometry, True):
                raise ValueError(f'Не вдалося округлити геометрію об’єкта {fid}: {layer.name()}')
    except Exception:
        layer.destroyEditCommand()
        raise
    layer.endEditCommand()
    layer.triggerRepaint()
