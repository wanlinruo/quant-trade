import sqlite3
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from scripts.prepare_live_core_release import dump_toml, snapshot
from scripts.verify_live_core_preproduction import state_fingerprint
from scripts import prepare_live_core_release as preparation


@pytest.mark.parametrize('kind', ['missing', 'file', 'symlink', 'nested-symlink'])
def test_invalid_journal_is_rejected_before_config_state_or_acl_mutation(monkeypatch, tmp_path, kind):
    root = tmp_path / 'warehouse'
    root.mkdir()
    for name in preparation.JOURNAL_TABLES[:-1]:
        (root / name).mkdir()
    target = root / preparation.JOURNAL_TABLES[-1]
    if kind == 'file':
        target.write_bytes(b'preserve')
    elif kind == 'symlink':
        target.symlink_to(root / preparation.JOURNAL_TABLES[0], target_is_directory=True)
    elif kind == 'nested-symlink':
        target.mkdir()
        (target / 'escape').symlink_to(tmp_path, target_is_directory=True)
    monkeypatch.setattr(preparation, 'JOURNAL_ROOT', root)
    monkeypatch.setattr(preparation, 'sudo', lambda *a: pytest.fail('no ACL or identity command before path rejection'))
    monkeypatch.setattr(preparation, 'expected_config', lambda *a: pytest.fail('journal gate precedes configuration'))
    with pytest.raises(ValueError, match='journal'):
        preparation.check(tmp_path)
    with pytest.raises(ValueError, match='journal'):
        preparation.prepare_journals()
    assert not (tmp_path / 'var').exists()


def test_real_identity_permission_probe_is_read_only_and_failure_precedes_config(monkeypatch, tmp_path):
    root = tmp_path / 'warehouse'
    for name in preparation.JOURNAL_TABLES:
        (root / name).mkdir(parents=True)
    monkeypatch.setattr(preparation, 'JOURNAL_ROOT', root)
    seen = []
    def denied(*command):
        seen.append(command)
        code = command[command.index('-c') + 1]
        compile(code, 'journal-permission-probe', 'exec')
        assert 'os.access' in code and 'onerror=fail' in code
        raise subprocess.CalledProcessError(1, command, stderr='permission denied')
    monkeypatch.setattr(preparation, 'sudo', denied)
    monkeypatch.setattr(preparation, 'expected_config', lambda *a: pytest.fail('permission denial precedes config/state'))
    with pytest.raises(subprocess.CalledProcessError):
        preparation.check(tmp_path)
    assert seen[0][:3] == ('-u', 'qsys-live-core', '/usr/bin/python3')
    assert not list(root.rglob('*.sqlite3'))


def test_prepare_script_executes_directly_without_repository_on_pythonpath(tmp_path):
    repo = Path(__file__).resolve().parents[2]
    environment = dict(os.environ, PYTHONPATH=str(repo / 'src'))
    result = subprocess.run([sys.executable, str(repo / 'scripts/prepare_live_core_release.py'), '--help'],
                            cwd=tmp_path, env=environment, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert '--check-only' in result.stdout


def test_config_serializer_preserves_nested_explicit_values():
    value = {'risk': {'enabled_capital': 10000.0, 'enabled': True},
             'strategy': {'file': '/private/策略.py', 'params': {'exact.key': 0, 'symbols': ['x', 'y']}},
             'safety': {'protected_account_ids': ['validation-only']}}
    assert tomllib.loads(dump_toml(value)) == value
    with pytest.raises(ValueError):
        dump_toml({'risk': {'unsupported': None}})


def test_consistent_seed_keeps_pending_completed_and_trade_facts_in_wal(tmp_path):
    source = tmp_path / 'old.sqlite3'
    target = tmp_path / 'new.sqlite3'
    with sqlite3.connect(source) as con:
        con.execute('PRAGMA journal_mode=WAL')
        con.execute('CREATE TABLE facts (kind TEXT, payload BLOB)')
        con.executemany('INSERT INTO facts VALUES (?,?)', [('pending', b'1'), ('completed', b'2'), ('fill', b'3')])
        con.commit()
        before = state_fingerprint(source)
        assert snapshot(source, target) == before
        assert state_fingerprint(target) == before == state_fingerprint(source)
        assert target.stat().st_mode & 0o077 == 0
        with pytest.raises(ValueError, match='existing'):
            snapshot(source, target)
        assert state_fingerprint(target) == before


# ---- 11-28 live-core 发布前置核对：N-1 私有配置兼容与策略同步（#746 / #603） ----

def _source_repo(tmp_path, extra=''):
    repo = tmp_path / 'repo'
    (repo / 'config').mkdir(parents=True)
    (repo / 'strategies').mkdir()
    (repo / 'config/deploy.local.toml').write_text(
        '[safety]\nmode = "live"\norders_enabled = true\n' + extra +
        '[tushare]\ntoken = "t"\n', encoding='utf-8')
    (repo / 'strategies/structural_v1_2.py').write_text('V = 1\n', encoding='utf-8')
    return repo


def test_absent_default_off_fields_are_not_expected_in_private_config(tmp_path):
    config, _ = preparation.expected_config(_source_repo(tmp_path))
    parsed = tomllib.loads(config.decode())
    assert 'dispatch_tracking' not in parsed['safety']
    assert 'dispatch_status' not in parsed['streams']
    # 其余字段照旧完整核对
    assert parsed['safety']['mode'] == 'live' and 'orders' in parsed['streams']


def test_explicit_default_off_fields_stay_in_the_expected_config(tmp_path):
    repo = _source_repo(tmp_path, 'dispatch_tracking = true\n[streams]\ndispatch_status = "evt:x"\n')
    parsed = tomllib.loads(preparation.expected_config(repo)[0].decode())
    assert parsed['safety']['dispatch_tracking'] is True
    assert parsed['streams']['dispatch_status'] == 'evt:x'


def _git(repo, *args):
    subprocess.run(['git', *args], cwd=repo, check=True, capture_output=True,
                   env={**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@e',
                        'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@e'})


def _sha(data):
    import hashlib
    return hashlib.sha256(data).hexdigest()


def test_strategy_status_accepts_only_current_or_committed_history(tmp_path):
    repo = _source_repo(tmp_path)
    path = repo / 'strategies/structural_v1_2.py'
    _git(repo, 'init', '-q')
    _git(repo, 'add', '-A')
    _git(repo, 'commit', '-qm', 'v1')
    path.write_text('V = 2\n', encoding='utf-8')
    _git(repo, 'commit', '-qam', 'v2')
    relative = 'strategies/structural_v1_2.py'
    current = path.read_bytes()
    assert preparation.strategy_status(repo, relative, current, _sha(current)) == 'current'
    assert preparation.strategy_status(repo, relative, current, _sha(b'V = 1\n')) == 'historical'
    with pytest.raises(ValueError, match='not a committed version'):
        preparation.strategy_status(repo, relative, current, _sha(b'V = 999\n'))


class _Stub:
    def __init__(self, stdout):
        self.stdout = stdout


def test_bind_sync_replaces_a_historical_strategy_and_keeps_a_backup(monkeypatch, tmp_path):
    installed, private = [], {'bytes': b'V = 1\n'}

    def sudo(*args):
        if args[:3] == ('-u', 'qsys-live-core', 'cat'):
            return _Stub(private['bytes'].decode())
        if args[:3] == ('-u', 'qsys-live-core', 'sha256sum'):
            return _Stub(_sha(private['bytes']) + '  x\n')
        raise AssertionError(args)

    def install(value, target, mode='0640', group='qsys-live-core'):
        installed.append((target, mode, group))
        private['bytes'] = value

    monkeypatch.setattr(preparation, 'sudo', sudo)
    monkeypatch.setattr(preparation, '_install_bytes', install)
    audit = tmp_path / 'audit'
    audit.mkdir()

    evidence = preparation.sync_strategy(b'V = 2\n', audit)

    assert evidence == {'before_sha256': _sha(b'V = 1\n'), 'after_sha256': _sha(b'V = 2\n'),
                        'backup': str(audit / 'strategy.before.py')}
    assert (audit / 'strategy.before.py').read_bytes() == b'V = 1\n'
    assert installed == [(preparation.PRIVATE_STRATEGY, '0640', 'qsys-live-core')]


def test_bind_sync_is_a_no_op_when_the_strategy_is_current(monkeypatch, tmp_path):
    monkeypatch.setattr(preparation, 'sudo', lambda *a: _Stub(_sha(b'V = 2\n') + '  x\n'))
    monkeypatch.setattr(preparation, '_install_bytes', lambda *a, **k: pytest.fail('no rewrite'))
    assert preparation.sync_strategy(b'V = 2\n', tmp_path) is None
