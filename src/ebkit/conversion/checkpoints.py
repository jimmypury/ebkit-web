"""Task-local, immutable-on-publication checkpoints for the expensive conversion passes."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from ebkit.infra.jsonio import atomic_write_text

from . import formula_model, layout_model, ocr_model

# Increment when the page geometry, inference prompts, or recognition policies change.
SCHEMA = 1
NAMES = re.compile(r'(?:(?:ocr|layout|native)-(\d{1,4})|decision|formula-[0-9a-f]{64})\.json')


def _encode(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def digest(data):
    return hashlib.sha256(_encode(data).encode('utf-8')).hexdigest()


def _source_key(source):
    checksum = hashlib.sha256()
    with source.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            checksum.update(chunk)
    return checksum.hexdigest()


def _version(package):
    try:
        return version(package)
    except PackageNotFoundError:
        return None


def _route(spec):
    # Only the route and model affect results. Never persist a credential or its digest.
    return [spec.get('api_url'), spec.get('model')]


def ocr_key(engine, config):
    policy = config.get('ocr', {})
    specialist = engine
    policy_version = None
    if engine == 'hybrid' or engine in ocr_model.BUNDLES:
        from .ocr import HYBRID_POLICY_VERSION, hybrid_engine
        policy_version = HYBRID_POLICY_VERSION
        if engine == 'hybrid':
            specialist = hybrid_engine()
    model = ocr_model.BUNDLES.get(specialist)
    return digest([engine, policy_version, policy.get('fallback', True), _version('rapidocr-onnxruntime'),
                   _route(config.get('vision', {})) if engine == 'remote' else None,
                   [specialist, model.revision, model.files] if model else None])


def copy_checkpoints(old: Path, new: Path, refresh: set[int]):
    """Clone only published entries. Atomic replacement in either job breaks the hard link."""
    if not old.is_dir() or old.is_symlink():
        return
    new.mkdir(mode=0o700)
    for path in old.iterdir():
        match = NAMES.fullmatch(path.name)
        if not match or path.is_symlink() or not path.is_file():
            continue
        if match[1] and int(match[1]) in refresh:
            continue
        dest = new / path.name
        try:
            dest.hardlink_to(path)
        except OSError:
            shutil.copyfile(path, dest)


class Checkpoints:
    def __init__(self, folder: Path | None, source: Path, config: dict, engine: str):
        self.folder = folder
        self.hits = dict(native=0, ocr=0, layout=0, formula=0, decision=0)
        self.misses = dict.fromkeys(self.hits, 0)
        self.invalid = 0
        self.source = None
        if folder is None:
            return
        if folder.is_symlink():
            raise ValueError('无效的检查点目录')
        folder.mkdir(mode=0o700, exist_ok=True)
        self.source = _source_key(source)
        self.dependencies = {
            'native': _version('pymupdf'),
            'ocr': ocr_key(engine, config),
            'layout': layout_model.MODELS,
            'decision': _route(config.get('decision', {})),
            'formula': [formula_model.REVISION, formula_model.FILES, _version('ziamath')],
        }

    def _key(self, stage, index, params):
        return digest([SCHEMA, self.source, stage, index, self.dependencies[stage], params])

    def _path(self, stage, index):
        filename = f'{stage}-{index}.json' if index is not None else f'{stage}.json'
        if not NAMES.fullmatch(filename):
            raise ValueError('无效的检查点标识')
        return self.folder / filename

    def get(self, stage, index=None, params=None):
        if self.folder is None:
            return None
        path = self._path(stage, index)
        self.misses[stage] += 1
        if path.is_symlink() or not path.is_file():
            return None
        try:
            record = json.loads(path.read_bytes())
            if record['key'] != self._key(stage, index, params):
                return None
            if digest([record['key'], record['data']]) != record['digest']:
                raise ValueError('检查点内容不完整')
        except (OSError, KeyError, TypeError, ValueError, RecursionError):
            self.invalid += 1
            return None
        self.misses[stage] -= 1
        self.hits[stage] += 1
        return record['data']

    def put(self, stage, data, index=None, params=None):
        if self.folder is None:
            return
        key = self._key(stage, index, params)
        record = dict(key=key, data=data, digest=digest([key, data]))
        atomic_write_text(self._path(stage, index), _encode(record))

    def report(self):
        return dict(schema=SCHEMA, enabled=self.folder is not None, reused=self.hits,
                    computed=self.misses, invalid=self.invalid)
