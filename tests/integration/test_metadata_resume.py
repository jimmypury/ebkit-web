"""增量、失败恢复、候选证据和显式模型配置均在临时目录内测试。"""

import json
import sqlite3

import pytest

from ebkit.adapters.ai_http.client import AiVisionModel
from ebkit.adapters.ai_http.transport import HttpTransport
from ebkit.app.metadata import MetadataOptions, metadata_digest
from ebkit.cli.metadata import main
from ebkit.infra.aiconfig import ConfigError, model_config
from ebkit.infra.store import MetadataStore


def _run(capsys, root, db, *extra):
    code = main(['metadata', '--root', str(root), '--db', str(db), '--format', 'json', *extra])
    result = capsys.readouterr()
    assert code in (0, 3, 4), result.err
    return code, json.loads(result.out)['records']


def test_same_bytes_reuse_and_config_invalidation(tmp_path, samples, capsys):
    db = tmp_path / 'books.sqlite'
    src = samples['native_plain'][0]
    alias = tmp_path / 'alias.pdf'
    alias.write_bytes(src.read_bytes())
    first = _run(capsys, src, db, '--no-ai')[1][0]
    again = _run(capsys, alias, db, '--no-ai')[1][0]
    assert not first['cache_hit'] and again['cache_hit']
    assert again['file_name'] == alias.name and again['path'] == str(alias)
    assert again['fields'] == first['fields'] and again['review_status'] == first['review_status']
    assert again['ai']['budget']['calls_used'] == 0
    with MetadataStore(db, read_only=True) as store:
        assert store.counts()['locations'] == 2 and store.counts()['runs'] == 1
        assert store.conn.execute('SELECT record_version FROM resources').fetchone()[0] == 1
    opts = ['--no-ai', '--front-pages', '2']
    assert not _run(capsys, alias, db, *opts)[1][0]['cache_hit']
    assert _run(capsys, alias, db, *opts)[1][0]['cache_hit']
    assert not _run(capsys, alias, db, *opts, '--force')[1][0]['cache_hit']
    alias.write_bytes(samples['scan_plain'][0].read_bytes())
    changed = _run(capsys, alias, db, *opts)[1][0]
    assert not changed['cache_hit'] and changed['resource_id'] != first['resource_id']


def test_errors_and_page_texts_are_never_cached(tmp_path, samples, capsys):
    db = tmp_path / 'retry.sqlite'
    for _ in range(2):
        code, records = _run(capsys, samples['corrupt'][0], db, '--no-ai')
        assert code == 4 and records[0]['errors'] and not records[0]['cache_hit']
        _, records = _run(capsys, samples['native_plain'][0], db, '--no-ai', '--page-texts')
        assert records[0]['page_texts'] and not records[0]['cache_hit']
    with sqlite3.connect(db) as conn:
        assert conn.execute('SELECT COUNT(*) FROM stage_results').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM metadata_cache').fetchone()[0] == 0


def test_no_hash_rejected_before_database_creation(tmp_path, samples):
    db = tmp_path / 'unused.db'
    assert main(['metadata', '--db', str(db), '--root', str(samples['native_plain'][0]),
                 '--no-hash']) == 2
    assert not db.exists()


def test_failed_refresh_preserves_catalog_and_locked_fields(tmp_path):
    rec = {'resource_id': 'id', 'sha256': 'sha', 'file_name': 'test.pdf',
           'fields': {'book_name': 'Reviewed book'}, 'isbn_status': 'resolved',
           'isbn': '9780306406157', 'isbn_reason': 'confirmed',
           'provenance': {'book_name': {'value': 'Reviewed book'},
                          'isbn': {'value': '9780306406157'}}}
    with MetadataStore(tmp_path / 'catalog.db') as store:
        def save(record, run):
            store.upsert_record(record, run_id=run, canonical_path='test.pdf', config_digest='cfg')

        save(rec, 'initial')
        before = store.export_rows()
        assert store.cached_metadata('id', 'sha', 'cfg')
        updated = dict(rec, fields={'book_name': 'Replacement'}, isbn='9787115390592')
        save(dict(updated, errors=[{'code': 'ai_timeout'}]), 'failed')
        assert store.export_rows() == before
        assert store.cached_metadata('id', 'sha', 'cfg') is None
        assert store.counts()['runs'] == 2
        store.conn.execute('UPDATE field_provenance SET locked_by_human=1')
        save(dict(updated, ai_pages=[1]), 'retry')
        row = store.export_rows()[0]
        assert row['book_name'] == 'Reviewed book' and row['isbn'] == rec['isbn']


def test_resume_after_interruption(tmp_path, samples, capsys, monkeypatch):
    from ebkit.cli import metadata

    for name in ('native_plain', 'scan_plain'):
        (tmp_path / f'{name}.pdf').write_bytes(samples[name][0].read_bytes())
    db = tmp_path / 'resume.sqlite'
    extract = metadata.extract_metadata

    def stop_on_second(path, **kw):
        if path.name == 'scan_plain.pdf':
            raise KeyboardInterrupt
        return extract(path, **kw)

    with monkeypatch.context() as m:
        m.setattr(metadata, 'extract_metadata', stop_on_second)
        assert main(['metadata', '--root', str(tmp_path), '--no-ai', '--db', str(db)]) == 130
    capsys.readouterr()
    _, records = _run(capsys, tmp_path, db, '--no-ai')
    assert [r['cache_hit'] for r in records] == [True, False]


def test_env_model_and_secret_redaction(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv('API_URL', raising=False)
    monkeypatch.delenv('API_KEY', raising=False)
    key = 'test-only-secret'
    (tmp_path / '.env').write_text(f'API_URL=https://example.org/v1/chat/completions\nAPI_KEY={key}\n')
    assert main(['doctor', '--model', 'model-a']) == 0
    text = capsys.readouterr().out
    assert key not in text
    provider = json.loads(text)['ai']['config']['providers'][0]
    assert provider['model'] == 'model-a' and provider['api_url'] == 'https://example.org/v1'
    a = model_config('model-a')
    exc = HttpTransport(a.providers[0])._map_status(403, {'message': key})
    assert key not in str(exc)
    opts = MetadataOptions()
    assert metadata_digest(opts, a) != metadata_digest(opts, model_config('model-b'))
    monkeypatch.setenv('API_KEY', 'rotated')
    assert metadata_digest(opts, a) == metadata_digest(opts, model_config('model-a'))
    for url in ('http://remote.example.org', 'https://key@example.org', 'https://example.org/?key=x'):
        monkeypatch.setenv('API_URL', url)
        with pytest.raises(ConfigError):
            model_config('model-a')


@pytest.mark.parametrize('flag', ['--no-ai', '--offline'])
def test_ai_disabled_skips_secrets_and_transport(flag, tmp_path, monkeypatch, samples, capsys):
    def unexpected(*args, **kwargs):
        pytest.fail('unexpected network call')

    monkeypatch.setattr(AiVisionModel, 'infer', unexpected)
    _, records = _run(capsys, samples['native_plain'][0], tmp_path / 'local.db',
                      '--model', 'model-a', '--env-file', str(tmp_path / 'absent'), flag)
    assert records[0]['ai']['budget']['calls_used'] == 0


def test_pending_export_includes_evidence_and_does_not_write(tmp_path, capsys):
    db = tmp_path / 'catalog.db'
    with MetadataStore(db) as store:
        for n, status in enumerate(('pending', 'not_needed')):
            rec = {'resource_id': str(n), 'sha256': str(n), 'file_name': f'{n}.pdf',
                   'review_status': status, 'identifiers': [
                       {'kind': 'isbn13', 'normalized': '9780306406157', 'valid': True, 'page': 5}]}
            store.upsert_record(rec, run_id='test', canonical_path=str(tmp_path / rec['file_name']))
    before = db.read_bytes()
    assert main(['export', '--db', str(db), '--pending-only', '--format', 'json']) == 0
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 1 and rows[0]['isbn_evidence'] == '9780306406157 (PDF p.5)'
    assert db.read_bytes() == before
    assert main(['export', '--db', str(db), '--output', str(db)]) == 2
    assert db.read_bytes() == before
