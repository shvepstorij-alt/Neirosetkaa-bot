"""What each plan includes. The live shop description comes first, this dated guide only fills the gaps.

Prices never live here. `keep` in the guide lists plans whose shop text is known to be wrong or too general.
"""
import os
import re

import yaml
from .knowledge import read_yaml

_PATH = os.path.join(os.path.dirname(__file__), 'data', 'service_guide.yaml')
_YEAR = re.compile(r'(?i)\s*(?:на\s+(?:1\s+)?год|годов\w*|на\s+месяц)\b')
_PLACEHOLDER = re.compile(r'(?i)^помощь с (?:оформлением подписки на выбранный сервис|оплатой зарубежных подписок)')
_NO_LIVE = {'grok', 'telegram_premium', 'openrouter'}  # not offered, or every row is just a top-up amount


def load_guide():
    try:
        data = read_yaml(_PATH) or {}
    except (OSError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def for_context(facts=None):
    data = load_guide()
    services = data.get('services') or {}
    if facts:
        services = with_live(services, facts)
    return {'checked': str(data.get('checked') or ''),
            'choose': data.get('choose') or {},
            'services': services}


def _flat(value):
    return re.sub(r'[^a-zа-яё0-9+]+', '', str(value or '').casefold().replace('×', 'x'))


def _plan(value):
    text = re.sub(r'\([^)]*\)', '', _YEAR.sub('', str(value or '')))
    return re.sub(r'^(?:googleai|ai)(?=.)', '', _flat(text) or _flat(value))


def _rows(key, facts):
    flat = _flat(key.replace('_', ''))
    return [row for row in (facts or {}).get('catalog') or [] if isinstance(row, dict)
            and flat in _flat(str(row.get('service') or '') + str(row.get('service_key') or ''))
            and 'кредит' not in str(row.get('service') or '').casefold()]


def with_live(services, facts):
    """Guide services with the shop's own plan descriptions; plans the shop does not sell are kept apart."""
    if not (facts or {}).get('catalog'):
        return services
    result = {}
    for key, guide in services.items():
        guide = guide if isinstance(guide, dict) else {}
        own = guide.get('plans') or {}
        out = {name: value for name, value in guide.items() if name not in ('plans', 'keep', 'source')}
        rows = _rows(key, facts)
        if not rows:
            result[key] = dict(out, plans={}, not_in_catalog=own)
            continue
        if key in _NO_LIVE:
            result[key] = dict(out, plans=own)
            continue
        keep = {_plan(name) for name in guide.get('keep') or ()}
        texts = [str(row.get('description') or '').strip() for row in rows]
        plans, seen = {}, {}
        for row, text in sorted(zip(rows, texts), key=lambda pair: bool(_YEAR.search(str(pair[0].get('plan') or '')))):
            name = str(row.get('plan') or '')
            ours = next((str(value) for label, value in own.items() if _plan(label) == _plan(name)), '')
            others = {_plan(r.get('plan')) for r, t in zip(rows, texts) if t == text}
            general = not text or bool(_PLACEHOLDER.search(text)) or text == str(row.get('service_description') or '').strip() \
                or len(others) > 1
            value = ours if ours and (general or _plan(name) in keep) else ('' if _PLACEHOLDER.search(text) else text)
            if _YEAR.search(name) and seen.get(_plan(name)) and (value == ours or value[:30] == seen[_plan(name)][:30]):
                continue  # the yearly plan is the same set for 12 months
            seen.setdefault(_plan(name), value)
            if value:
                plans[name] = value
        sold = {_plan(row.get('plan')) for row in rows}
        rest = {name: value for name, value in own.items() if _plan(name) not in sold}
        result[key] = dict(out, plans=plans, **({'not_in_catalog': rest} if rest else {}))
    return result
