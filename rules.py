# SPDX-License-Identifier: GPL-3.0-or-later

"""Перетворення значень без залежності від QGIS."""
import json
import math
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SCHEMA = json.loads((ROOT / 'data/zones.json').read_text(encoding='utf-8-sig'))
CLASS_MAPPING = json.loads((ROOT / 'data/class_mapping.json').read_text(encoding='utf-8'))
LEGACY_TYPE_PROMPT = 'Виберіть відповідник старого коду '


def class_for_type(zone_type):
    return CLASS_MAPPING.get(str(zone_type), {}).get('class')


def class_expression():
    return 'CASE ' + ' '.join('WHEN "type" = \'' + code + '\' THEN \'' + row['class'] + '\'' for code, row in CLASS_MAPPING.items()) + ' ELSE NULL END'


def mappings():
    return json.loads((ROOT / 'data/code_mapping.json').read_text(encoding='utf-8'))


def choices(old_code, domain='function_zone'):
    values = SCHEMA['domains'][domain]['values']
    ranked = mappings().get(str(old_code), {}).get('candidates', [])
    by_code = {str(v['code']): v['label'] for v in values}
    return [(c, by_code[c]) for c in ranked if c in by_code] + [
        (c, label) for c, label in by_code.items() if c not in ranked]


def empty(value):
    return value is None or (isinstance(value, str) and not value.strip())


def convert(value, spec):
    if empty(value):
        return None, None if spec.get('nullable', True) else 'Не заповнено обов’язковий атрибут'
    kind = spec['data_type']
    try:
        if kind in ('SmallInteger', 'LongInteger'):
            number = float(value)
            if not math.isfinite(number) or not number.is_integer():
                raise ValueError()
            result = int(number)
            low, high = (-32768, 32767) if kind == 'SmallInteger' else (-2147483648, 2147483647)
            if not low <= result <= high:
                raise ValueError()
        elif kind == 'Double':
            result = float(value)
            if not math.isfinite(result):
                raise ValueError()
        else:
            result = str(value)
            if spec.get('length') and len(result) > spec['length']:
                return result, 'Перевищено допустиму довжину'
    except (ValueError, TypeError, OverflowError):
        return None, 'Неможливо привести до нового типу: ' + str(value)
    pattern_value = str(result)
    if 'GUID' in kind and pattern_value.startswith('{') and pattern_value.endswith('}'):
        pattern_value = pattern_value[1:-1]
    if 'GUID' not in kind and spec.get('pattern') and not re.fullmatch(spec['pattern'], pattern_value):
        return result, 'Значення не відповідає формату'
    domain = spec.get('domain')
    if domain and str(result) not in {str(v['code']) for v in SCHEMA['domains'][domain]['values']}:
        return result, 'Значення відсутнє у класифікаторі'
    return result, None


def combine(values):
    unique = []
    for v in values:
        if not empty(v) and v not in unique:
            unique.append(v)
    return unique


def clear_resolved_value_errors(problems, attributes, fields):
    """Прибрати виправлені помилки значень, зберігши ручні узгодження."""
    prefixes = ('Не заповнено обов’язковий атрибут', 'Неможливо привести до нового типу',
                'Перевищено допустиму довжину', 'Значення не відповідає формату',
                'Значення відсутнє у класифікаторі')
    for key, reason in list(problems.items()):
        if reason.startswith(prefixes) and key in fields:
            _, error = convert(attributes.get(key), fields[key])
            if error is None:
                del problems[key]
