"""Live status follows its frozen database without touching application records."""
import json
import sqlite3

import pytest

from tests.live import suite_status


@pytest.mark.parametrize('recorded', [True, False])
def test_live_status_uses_recorded_database_and_preserves_legacy_fallback(tmp_path, monkeypatch, recorded):
    monkeypatch.setattr(suite_status, 'ROOT', tmp_path)
    instance = tmp_path / 'instance'
    instance.mkdir()
    database = instance / ('workspace-primary.db' if recorded else 'zyx-agentic-llms.db')
    sqlite3.connect(database).close()
    run = tmp_path / 'run'
    run.mkdir()
    (run / 'state.json').write_text(json.dumps({'projects': {}}))
    if recorded:
        (run / 'database.json').write_text(json.dumps({'database_path': str(database)}))
    before = database.read_bytes()
    result = suite_status.snapshot(run)
    assert result['runs'] == {} and result['projects'] == {}
    assert database.read_bytes() == before
    assert len(list(instance.iterdir())) == 1


def test_live_status_rejects_database_outside_this_repository(tmp_path, monkeypatch):
    monkeypatch.setattr(suite_status, 'ROOT', tmp_path / 'repository')
    run = tmp_path / 'run'
    run.mkdir()
    (run / 'state.json').write_text(json.dumps({'projects': {}}))
    (run / 'database.json').write_text(json.dumps({'database_path': str(tmp_path / 'other-project.db')}))
    with pytest.raises(ValueError, match='inside this repository'):
        suite_status.snapshot(run)
