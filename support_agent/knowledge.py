"""Reuse parsed YAML across turns while isolating each caller's data."""
from copy import deepcopy
from functools import lru_cache
from pathlib import Path

import yaml


@lru_cache(maxsize=8)
def _parse(source):
    return yaml.safe_load(source)


def read_yaml(path):
    return deepcopy(_parse(Path(path).read_text(encoding='utf-8')))
