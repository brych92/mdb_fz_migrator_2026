"""Зібрати ZIP лише з явно перелічених робочих файлів плагіну."""
import configparser
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = 'mdb_fz_migrator_2026'
RUNTIME_FILES = (
    '__init__.py', 'metadata.txt', 'LICENSE', 'plugin.py', 'engine.py', 'backups.py', 'rules.py', 'preparation.py',
    'OSPT_integration.py', 'icon.svg', 'confirm.svg', 'split.svg', 'merge.svg', 'merged.svg',
    'data/zones.json', 'data/code_mapping.json', 'data/class_mapping.json',
    'data/legacy_fields.json', 'docs/help.html',
    'docs/images/geometry-mode.png', 'docs/images/geometry-review.png', 'docs/images/geometry-menu.png',
    'docs/images/zones-review.png',
    'styles/function_zoning_in.qml', 'styles/function_zoning_pr.qml',
    'styles/function_zones.qml', 'OSPT_integration/ospt_about.svg',
    'OSPT_integration/ospt_heart.svg', 'OSPT_integration/OSPT_icon.png',
    'OSPT_integration/ospt_settings.svg',
)


def build():
    metadata = configparser.ConfigParser(interpolation=None)
    metadata.read(ROOT / 'metadata.txt', encoding='utf-8')
    version = metadata['general']['version']
    if not version or any(c not in '0123456789.' for c in version):
        raise ValueError('Некоректна версія в metadata.txt')
    for name in RUNTIME_FILES:
        path = (ROOT / name).resolve()
        path.relative_to(ROOT)
        if not path.is_file():
            raise FileNotFoundError(path)
    output = ROOT / 'dist' / (PACKAGE + '-' + version + '.zip')
    output.parent.mkdir(exist_ok=True)
    temporary = output.with_suffix('.zip.tmp')
    with ZipFile(temporary, 'w', ZIP_DEFLATED) as archive:
        for name in RUNTIME_FILES:
            archive.write(ROOT / name, PACKAGE + '/' + name)
    with ZipFile(temporary) as archive:
        if archive.testzip() is not None:
            raise ValueError('Пошкоджений ZIP дистрибутива')
    temporary.replace(output)
    print('Дистрибутив:', output)
    print('Файлів:', len(RUNTIME_FILES), 'Розмір:', output.stat().st_size, 'байтів')
    return output


if __name__ == '__main__':
    build()
