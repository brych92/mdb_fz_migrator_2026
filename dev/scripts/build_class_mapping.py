"""Відповідники class за назвами з class.txt та нового домену function_zone."""
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
entries, current = {}, None
for line in (ROOT / 'dev/data/class.txt').read_text(encoding='utf-8-sig').splitlines():
    match = re.match(r'^(\d+)\s+(.+)', line.strip())
    if match:
        current = match[1]
        if current in entries:
            raise ValueError('Повторний код class: ' + current)
        entries[current] = match[2]
    elif current and line.strip():
        entries[current] += ' ' + line.strip()

def normalize(text):
    return re.sub(r'\s+', ' ', text.lower().replace('’', "'").replace('ʼ', "'")).strip()

schema = json.loads((ROOT / 'data/zones.json').read_text(encoding='utf-8-sig'))
result = {}
for zone in schema['domains']['function_zone']['values']:
    matches = [code for code, label in entries.items() if len(code) == 10 and normalize(label) == normalize(zone['label'])]
    if len(matches) != 1:
        raise ValueError('Неоднозначний відповідник для ' + zone['code'] + ': ' + str(matches))
    result[zone['code']] = {'class': matches[0], 'label': entries[matches[0]]}
if {v['class'] for v in result.values()} != {code for code in entries if len(code) == 10}:
    raise ValueError('Не всі коди class зіставлено з функціональними зонами')
result['00000.0'] = {'class': '0000000000', 'label': 'території без визначеної функції використання'}
(ROOT / 'data/class_mapping.json').write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
print('Відповідників:', len(result))
