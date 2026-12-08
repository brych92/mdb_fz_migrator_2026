"""Перевірка мінімальної схеми та явного складу дистрибутива."""
import importlib.util
import json
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[2]
full = json.loads((ROOT / 'dev/data/bgd.json').read_text(encoding='utf-8-sig'))
zones = json.loads((ROOT / 'data/zones.json').read_text(encoding='utf-8-sig'))
names = {'function_zoning_in', 'function_zoning_pr', 'function_zones'}
assert set(zones) == {'classes', 'domains'}
assert set(zones['classes']) == names
assert set(zones['domains']) == {'function_in', 'function_pr', 'function_zone', 'precise'}
for name, fields in zones['classes'].items():
    assert fields == full['classes'][name]
for name, domain in zones['domains'].items():
    assert domain == full['domains'][name]
for fields in zones['classes'].values():
    for spec in fields['fields'].values():
        assert not spec.get('domain') or spec['domain'] in zones['domains']
spec = importlib.util.spec_from_file_location('build_package', ROOT / 'dev/scripts/build_package.py')
build_package = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build_package)
path = build_package.build()
with ZipFile(path) as archive:
    entries = archive.namelist()
    assert set(entries) == {build_package.PACKAGE + '/' + name for name in build_package.RUNTIME_FILES}
    assert all('/dev/' not in name and '__pycache__' not in name and not name.endswith('.md') for name in entries)
    assert not any(name.endswith(('bgd.json', 'class.txt', 'classifier_2022.json', 'classifier_2026.json', '.db')) for name in entries)
    for name in build_package.RUNTIME_FILES:
        assert archive.read(build_package.PACKAGE + '/' + name) == (ROOT / name).read_bytes()
print('PASS: unchanged used schema, complete domain dependencies, exact runtime-only ZIP')
