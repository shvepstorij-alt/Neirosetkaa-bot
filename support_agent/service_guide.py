"""Plan differences from official pages, checked on a known date. Prices never live here."""
import os

import yaml
from .knowledge import read_yaml

_PATH = os.path.join(os.path.dirname(__file__), 'data', 'service_guide.yaml')


def load_guide():
    try:
        data = read_yaml(_PATH) or {}
    except (OSError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


def for_context():
    data = load_guide()
    return {'checked': str(data.get('checked') or ''),
            'choose': data.get('choose') or {},
            'services': data.get('services') or {}}
