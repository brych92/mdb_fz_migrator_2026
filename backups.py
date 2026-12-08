# SPDX-License-Identifier: GPL-3.0-or-later

"""Резерви міграції та вибіркове відновлення її шарів."""
import json
import os
import re
import shutil
import sqlite3
import stat
import tempfile
from contextlib import closing
from datetime import datetime
from itertools import zip_longest
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from qgis.PyQt.QtXml import QDomDocument
from qgis.core import QgsPathResolver, QgsProviderRegistry

from .engine import NAMES, backup_file, fresh, has_new_fields, has_new_structure, import_gpkg, replace_json


ZONES = 'function_zones'
BACKUP_ROOT = 'fz_migrator_backup'
BACKUP_STAMP = re.compile(r'\d{8}_\d{6}_\d{6}')
BACKUP_INFO = 'backup.json'
RESTORE_STATUSES = ('preparing', 'pending', 'completed', 'restored_preparing', 'restored')
README = (
    'Резервні копії мігратора функціонального зонування QGIS\n\n'
    'Ця папка містить копії вихідних файлів, створені перед міграцією. '
    'Вони потрібні для відновлення шарів і, за потреби, попередньої версії проєкту QGIS. '
    'Якщо джерела розміщені в різних каталогах, копії одного запуску мають однакову дату в назві папки.\n\n'
    'Після завершення міграції перевірте, що проєкт відкривається і дані коректні. '
    'Якщо відновлення не потрібне, цю папку резервної копії можна видалити.\n'
)


def zone_source(info):
    if info['format'] == 'gpkg':
        path = info['path']
        uri = path + '|layername=' + ZONES
    else:
        path = str(Path(info['path']).parent / (ZONES + '.geojson'))
        uri = path
    return {'path': path, 'uri': uri, 'name': ZONES, 'format': info['format']}


def restore_names(status, completed=False):
    return NAMES if completed or status not in ('preparing', 'restored_preparing') else (NAMES[1],)


def file_layer(info, path):
    uri = str(path) + ('|layername=' + info['name'] if info['format'] == 'gpkg' else '')
    return fresh({**info, 'uri': uri})


def gpkg_layers_match(path, copy, name):
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('ATTACH DATABASE ? AS archived', (copy.as_uri() + '?mode=ro',))
        obtained = db.execute(f'PRAGMA main.table_info("{name}")').fetchall()
        expected = db.execute(f'PRAGMA archived.table_info("{name}")').fetchall()
        if obtained != expected:
            return False
        rows = db.execute(f'SELECT * FROM main."{name}" ORDER BY rowid')
        original = db.execute(f'SELECT * FROM archived."{name}" ORDER BY rowid')
        return all(actual == previous for actual, previous in zip_longest(rows, original))


def backup_directory(path, stamp):
    root = Path(path).resolve().parent / BACKUP_ROOT
    directory = root / stamp
    if not BACKUP_STAMP.fullmatch(stamp) or directory.resolve() != directory:
        raise ValueError('Не вдалося перевірити шлях до резервної копії.')
    return directory


def backup_project_document(path):
    if path.suffix.lower() == '.qgz':
        with ZipFile(path) as archive:
            project = [name for name in archive.namelist() if name.endswith('.qgs')]
            if len(project) != 1:
                raise ValueError('Не вдалося знайти файл проєкту в резервній копії.')
            xml = archive.read(project[0])
    else:
        xml = path.read_bytes()
    document = QDomDocument()
    result = document.setContent(xml)
    if not (result[0] if isinstance(result, tuple) else result):
        raise ValueError('Не вдалося прочитати резервну копію проєкту.')
    return document


class MigrationBackup:
    def __init__(self, project_path, infos, stamp):
        self.project_path = Path(project_path).resolve()
        self.infos = infos
        self.folder = backup_directory(infos[NAMES[1]]['path'], stamp)
        self.project_copy = self.folder / self.project_path.name
        self.copies = {Path(info['path']): backup_directory(info['path'], stamp) / Path(info['path']).name
                       for info in infos.values()}
        self.document = None
        self.original = {}

    @property
    def date(self):
        return datetime.strptime(self.folder.name, '%Y%m%d_%H%M%S_%f').strftime('%d.%m.%Y %H:%M:%S')

    def record(self, status):
        state = {'version': 1, 'status': status, 'project': str(self.project_path),
                 'sources': {name: [info['id'], info['path']] for name, info in self.infos.items()}}
        temporary = self.folder / 'backup.json.tmp'
        temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')
        temporary.replace(self.folder / BACKUP_INFO)

    def verify(self, *, status='completed'):
        marker = self.folder / BACKUP_INFO
        if marker.exists():
            if marker.is_symlink():
                return False
            state = json.loads(marker.read_text(encoding='utf-8'))
            sources = {name: [info['id'], info['path']] for name, info in self.infos.items()}
            if state != {'version': 1, 'status': status, 'project': str(self.project_path), 'sources': sources}:
                return False
        else:
            # Старі версії залишали контрольні копії файлів перед фінальним записом.
            if status != 'completed' or not any(path.is_file() and not path.is_symlink()
                                                for path in self.folder.glob('before_phase2_0.*')):
                return False
        for path in [self.project_copy, *self.copies.values()]:
            if path.is_symlink() or not path.is_file():
                return False
        self.document = backup_project_document(self.project_copy)
        nodes = self.document.documentElement().firstChildElement('projectlayers').elementsByTagName('maplayer')
        resolver = QgsPathResolver(str(self.project_path))
        registry = QgsProviderRegistry.instance()
        by_id = {node.firstChildElement('id').text(): node
                 for node in (nodes.item(i).toElement() for i in range(nodes.count()))}
        for name, info in self.infos.items():
            node = by_id.get(info['id'])
            if node is None or node.firstChildElement('provider').text() != 'ogr':
                return False
            uri = registry.decodeUri('ogr', node.firstChildElement('datasource').text())
            path = Path(resolver.readPath(uri.get('path', ''))).resolve()
            if path != Path(info['path']) or (info['format'] == 'gpkg' and uri.get('layerName') != name):
                return False
            copy = self.copies[path]
            if info['format'] == 'gpkg':
                with closing(sqlite3.connect(copy.as_uri() + '?mode=ro', uri=True)) as db:
                    fields = db.execute(f'PRAGMA table_info("{name}")').fetchall()
                    geometry = db.execute('SELECT column_name FROM gpkg_geometry_columns WHERE table_name=?', (name,)).fetchone()
                if not fields or not geometry or has_new_fields((field[1] for field in fields), name):
                    return False
            elif not isinstance(json.loads(copy.read_bytes()), dict):
                return False
            self.original[name] = node
        return True

    def delete(self):
        files = {self.project_copy, *self.copies.values()}
        for copy in self.copies.values():
            if copy.suffix.lower() == '.gpkg':
                files.update(copy.with_name(copy.name + suffix) for suffix in ('-wal', '-shm', '-journal'))
        for directory in {path.parent for path in files}:
            if directory.resolve() != directory:
                raise ValueError('Не вдалося перевірити шлях до резервної копії.')
            if not directory.exists():
                continue
            for path in directory.iterdir():
                if path.name in ('README.txt', BACKUP_INFO, 'backup.json.tmp', 'session.json', 'session.tmp') or re.fullmatch(
                        r'(?:before_phase2_\d+\.(?:gpkg|geojson|json)|stage_[0-9a-f]{32}\.(?:gpkg|geojson)|session_\d{20}_[0-9a-f]{8}\.json)', path.name, re.I):
                    files.add(path)
        directories = {path.parent for path in files}
        for path in files:
            if path.is_symlink() or (path.exists() and not path.is_file()):
                raise ValueError('Не вдалося перевірити резервний файл: ' + str(path))
        for path in sorted(files, key=lambda path: (path == self.project_copy or path.name == BACKUP_INFO, path.name == BACKUP_INFO, path)):
            if path.is_file() and os.name == 'nt' and path.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY:
                path.chmod(stat.S_IWRITE)
            path.unlink(missing_ok=True)
        roots = {directory.parent for directory in directories}
        for directory in (*directories, *roots):
            if directory.exists() and not any(directory.iterdir()):
                if os.name == 'nt' and directory.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY:
                    directory.chmod(stat.S_IWRITE)
                directory.rmdir()

    def restore(self, release_zones, *, status='completed', completed=True):
        if not self.verify(status=status):
            raise ValueError('Резервна копія більше не відповідає поточній міграції.')
        restored_names = restore_names(status, completed)
        sources = {name: self.infos[name] for name in restored_names}
        if completed:
            sources[ZONES] = zone_source(self.infos[NAMES[1]])
        groups = {}
        for name, info in sources.items():
            layer = file_layer(info, info['path'])
            matches = layer.isValid() and has_new_structure(layer, name) == completed
            del layer  # OGR має закрити дескриптор перед заміною або видаленням GeoJSON.
            if not matches:
                raise ValueError('Структура шару змінилася: ' + name)
            groups.setdefault(Path(info['path']), []).append(name)
        recovery = Path(tempfile.mkdtemp(prefix='fz_migrator_rollback_'))
        current, changed = {}, []
        keep_recovery = False
        try:
            for i, path in enumerate(groups):
                current[path] = recovery / (str(i) + path.suffix)
                backup_file(path, current[path])
            for path, names in groups.items():
                if path.suffix.lower() == '.gpkg':
                    restore = tuple(name for name in names if name != ZONES)
                    remove = (ZONES,) if ZONES in names else ()
                    import_gpkg(path, self.copies[path], restore, remove)
                    changed.append(path)
                elif names == [ZONES]:
                    release_zones()
                    path.unlink()
                    changed.append(path)
                else:
                    changed.append(path)
                    replace_json(self.copies[path], path)
            for name in restored_names:
                info = self.infos[name]
                path = Path(info['path'])
                # replace_json вже перевіряє збіг байтів. Для GeoPackage
                # перевіряємо цільові таблиці, не відкриваючи резерв через OGR.
                if info['format'] == 'gpkg' and not gpkg_layers_match(path, self.copies[path], name):
                    raise ValueError('Не вдалося відновити шар: ' + name)
            self.record('restored_preparing' if status in ('preparing', 'restored_preparing') else 'restored')
        except Exception:
            failures = []
            for path in reversed(changed):
                try:
                    if path.suffix.lower() == '.gpkg':
                        import_gpkg(path, current[path], groups[path])
                    else:
                        replace_json(current[path], path)
                except Exception as error:
                    failures.append(str(error))
            if failures:
                keep_recovery = True
                raise ValueError('Не вдалося повернути всі файли після збою. Копії перед відкатом: '
                                 + str(recovery) + '\n' + '\n'.join(failures))
            raise
        finally:
            if not keep_recovery:
                shutil.rmtree(recovery, ignore_errors=True)


def matching_backups(project_path, layers, statuses, *, completed=False):
    if not project_path or Path(project_path).suffix.lower() not in ('.qgs', '.qgz'):
        return
    generated_paths = {info['path'] for info in layers[ZONES]} if completed else None
    for projected in layers[NAMES[1]]:
        if generated_paths is not None and zone_source(projected)['path'] not in generated_paths:
            continue
        root = Path(projected['path']).parent / BACKUP_ROOT
        for folder in root.glob('*'):
            if not folder.is_dir() or not BACKUP_STAMP.fullmatch(folder.name):
                continue
            for measured in layers[NAMES[0]]:
                infos = {NAMES[0]: measured, NAMES[1]: projected}
                try:
                    backup = MigrationBackup(project_path, infos, folder.name)
                    for status in statuses:
                        if backup.verify(status=status):
                            yield backup, status
                            break
                except (OSError, ValueError, TypeError, BadZipFile, sqlite3.Error):
                    continue


def find_backup(project_path, layers):
    matches = list(matching_backups(project_path, layers, ('completed',), completed=True))
    return matches[0][0] if len(matches) == 1 else None


def restoration_points(project_path, layers, *, completed=False):
    return sorted(matching_backups(project_path, layers, RESTORE_STATUSES, completed=completed),
                  key=lambda match: (match[0].folder.name, str(match[0].folder)), reverse=True)
