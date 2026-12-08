"""Оновити довідкові таблиці за схемою та словниками плагіна."""
import html
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EXISTING = 'function_zoning_in'
PLANNED = 'function_zoning_pr'
ZONES = 'function_zones'
TRANSFERS = (
    (EXISTING, EXISTING, 'Існуюче використання територій'),
    (PLANNED, PLANNED, 'Перспективне призначення територій'),
    (PLANNED, ZONES, 'Функціональні зони з перспективних територій'),
)


def read_json(name):
    path = ROOT / 'dev/data' / name
    if not path.exists():
        path = ROOT / 'data' / name
    return json.loads(path.read_text(encoding='utf-8-sig'))


def attribute_rule(key, spec, target, old_fields):
    if key == 'guid':
        if target == ZONES:
            return 'Створюється новий GUID.'
        return 'Заповнене значення переноситься. Для порожнього створюється GUID.'
    if key == 'type':
        if target == ZONES:
            return 'Береться узгоджений код перспективної території.'
        return 'Підставляється новий відповідник. Спірні коди потребують узгодження.'
    if key == 'class':
        return 'Визначається автоматично за узгодженим кодом type.'
    if key == 'pr_st':
        return 'Старе 0 зберігається. Старе 1 відповідає короткостроковому періоду.'
    if key == 'co_guid':
        return 'За наявності зв’язку вкажіть GUID комплексного об’єкта містобудування.'
    if key in ('area', 'length'):
        unit = 'Площа в гектарах' if key == 'area' else 'Периметр у метрах'
        return unit + ' розраховується за геометрією.'
    if spec['data_type'] == 'Geometry':
        return 'Геометрія перетворюється на мультиполігон.'
    if target == ZONES and key in ('source', 'label', 'note'):
        return 'Різні значення показуються разом для узгодження.'
    if target == ZONES and key in old_fields:
        return 'Переноситься з перспективних територій. Розбіжності потребують узгодження.'
    if key not in old_fields:
        return 'Можна залишити порожнім за відсутності даних.'
    return 'Переноситься з перевіркою формату.'


def render_table(summary, headers, rows, note=''):
    def cell(value):
        return html.escape(value).replace('\n', '<br>')

    heading = ''.join(f'<th scope="col">{cell(label)}</th>' for label in headers)
    body = '\n'.join('            <tr>' + ''.join(f'<td>{cell(value)}</td>' for value in row) + '</tr>'
                     for row in rows)
    title = html.escape(summary)
    footer = f'\n      <p>{cell(note)}</p>' if note else ''
    return (
        f'      <details>\n        <summary>{title}</summary>\n'
        f'        <div class="table-scroll" tabindex="0" role="region" aria-label="{title}">\n'
        f'          <table><thead><tr>{heading}</tr></thead><tbody>\n{body}\n'
        f'          </tbody></table>\n        </div>{footer}\n      </details>'
    )


def update_section(page, marker, content):
    start = f'<!-- {marker} BEGIN -->'
    end = f'<!-- {marker} END -->'
    head, section = page.split(start, 1)
    _, tail = section.split(end, 1)
    return head + start + '\n' + content + '\n      ' + end + tail


def build():
    schema = read_json('zones.json')
    legacy = read_json('legacy_fields.json')
    mapping = read_json('code_mapping.json')
    current = read_json('classifier_2026.json')
    code_rows = [
        (code, row['old_label'], '\n'.join(f"{candidate} – {current[candidate]['name']}"
                                          for candidate in row['candidates']))
        for code, row in mapping.items()
    ]
    code_table = render_table('Таблиця відповідників кодів',
                              ('Старий код', 'Стара назва', 'Нові коди за пріоритетом'), code_rows)

    attribute_tables = []
    markdown = ['# Перенесення атрибутів\n']
    for old, new, title in TRANSFERS:
        old_fields = {field['name'] for field in legacy[old]}
        fields = schema['classes'][new]['fields']
        removed = ', '.join(sorted(old_fields - set(fields) - {'shape'}))
        rows = [
            (spec['alias'], key, attribute_rule(key, spec, new, old_fields),
             'так' if not spec['nullable'] else 'ні')
            for key, spec in fields.items()
        ]
        note = f'Поля старої структури, що відсутні в цьому шарі після міграції: {removed}.'
        attribute_tables.append(render_table(title, ('Поле у формі', 'Код', 'Перенесення', 'Обов’язкове'), rows, note))
        markdown.append(f'\n## {old} → {new}\n\n| Атрибут | Правило | Обов’язковий |\n|---|---|---|\n')
        markdown.extend(f'| {key} | {rule} | {required} |\n' for _, key, rule, required in rows)
        markdown.append(f'\n{note} Значення залишаються в резервній копії.\n')

    path = ROOT / 'docs/help.html'
    page = path.read_text(encoding='utf-8')
    page = update_section(page, 'CODE TABLE', code_table)
    page = update_section(page, 'ATTRIBUTE TABLES', '\n'.join(attribute_tables))
    path.write_text(page, encoding='utf-8')
    (ROOT / 'dev/docs/attribute_mapping.md').write_text(''.join(markdown), encoding='utf-8')

    class_mapping = read_json('class_mapping.json')
    class_rows = [f"| {code} | {row['class']} | {row['label']} |\n" for code, row in class_mapping.items()]
    class_headers = (
        '# Відповідники type та class\n\n'
        '[Класифікатор об’єктів містобудування](https://mininfra.gov.ua/npas/pro-zatverdzhennia-klasyfikatora-obiektiv-mistobuduvannia-2). '
        'Для 00000.0 застосовано погоджений код 0000000000.\n\n'
        '| type | class | Назва |\n|---|---|---|\n'
    )
    (ROOT / 'dev/docs/class_mapping.md').write_text(class_headers + ''.join(class_rows), encoding='utf-8')


if __name__ == '__main__':
    build()
