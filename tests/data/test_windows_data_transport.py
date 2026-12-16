from __future__ import annotations

import hashlib
import io
import json
import subprocess

import pytest

from qsys.data.windows_data_transport import WindowsDataTransport


def transport(monkeypatch, contents, *, name='minutes_00000.parquet', corrupt=False):
    client=WindowsDataTransport('Administrator@example','/private/key',component='tushare-sync',known_hosts='/private/known_hosts')
    inventory={'files':[{'name':name,'size':len(contents),'sha256':hashlib.sha256(contents).hexdigest()}]}
    monkeypatch.setattr(client,'_json',lambda *a,**kw:inventory)
    def get(args,**kw):
        kw['stdout'].write(b'wrong' if corrupt else contents)
        return subprocess.CompletedProcess(args,0)
    monkeypatch.setattr(subprocess,'run',get)
    return client


def test_received_results_are_hash_verified_and_existing_parquet_never_overwritten(monkeypatch,tmp_path):
    client=transport(monkeypatch,b'bytes')
    assert client.receive('minute_20261021',tmp_path)==1
    target=tmp_path/'minutes_00000.parquet'
    assert target.read_bytes()==b'bytes'
    client=transport(monkeypatch,b'changed')
    with pytest.raises(ValueError,match='differs'):client.receive('minute_20261021',tmp_path)
    assert target.read_bytes()==b'bytes'


def test_bad_transfer_never_publishes_a_partial_result(monkeypatch,tmp_path):
    client=transport(monkeypatch,b'correct',corrupt=True)
    with pytest.raises(ValueError,match='mismatch'):client.receive('minute_20261021',tmp_path)
    assert not list(tmp_path.iterdir())


def test_updated_progress_preserves_original_metadata_before_replace(monkeypatch,tmp_path):
    target=tmp_path/'result.json';target.write_bytes(b'old-result')
    client=transport(monkeypatch,b'new-result',name='result.json')
    client.receive('minute_20261021',tmp_path)
    assert target.read_bytes()==b'new-result'
    assert next(tmp_path.glob('.previous-*')).read_bytes()==b'old-result'


@pytest.mark.parametrize('name',['../private.json','C:/private.json','..\\private.json'])
def test_output_inventory_cannot_escape_namespace(monkeypatch,tmp_path,name):
    client=transport(monkeypatch,b'bytes',name=name)
    with pytest.raises(ValueError,match='unsafe'):client.receive('minute_20261021',tmp_path)
    assert not list(tmp_path.iterdir())


def test_probe_refuses_wrong_component_or_protocol(monkeypatch):
    client=WindowsDataTransport('host','key',component='tushare-sync',known_hosts='/private/known_hosts')
    monkeypatch.setattr(client,'_json',lambda *a,**kw:{'protocol':1,'component':'daily-archive'})
    with pytest.raises(ValueError,match='mismatch'):client.probe()


def test_private_key_and_host_key_are_explicit_and_ssh_config_cannot_override_them():
    client=WindowsDataTransport('Administrator@example','key',component='tushare-sync',known_hosts='pinned')
    args=client.command('probe')
    assert args[:3]==['ssh','-F','/dev/null']
    assert 'IdentitiesOnly=yes' in args
    assert 'StrictHostKeyChecking=yes' in args
    assert 'UserKnownHostsFile=pinned' in args
    with pytest.raises(ValueError,match='known_hosts'):
        WindowsDataTransport('host','key',component='tushare-sync',known_hosts='')


PREAUTH = b'kex_exchange_identification: read: Connection reset by peer\r\nConnection reset by 192.0.2.1 port 22\r\n'


@pytest.mark.parametrize('kind', ['json', 'download', 'get'])
def test_only_preauth_reset_retries_then_succeeds(monkeypatch, tmp_path, kind):
    from types import SimpleNamespace
    from qsys.data import windows_data_transport as module
    client = WindowsDataTransport('host', 'key', component='tushare-sync', known_hosts='pinned')
    sleeps = []
    calls = []
    monkeypatch.setattr(module.time, 'sleep', sleeps.append)
    def execute(command, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise subprocess.CalledProcessError(255, command, output=b'', stderr=PREAUTH)
        if 'stdout' in kwargs:
            kwargs['stdout'].write(b'complete')
        return subprocess.CompletedProcess(command, 0, stdout=b'{"protocol":1,"component":"tushare-sync"}')
    monkeypatch.setattr(module.subprocess, 'run', execute)
    if kind == 'json':
        assert client._json('probe') == {'protocol': 1, 'component': 'tushare-sync'}
    elif kind == 'get':
        with (tmp_path/'download').open('w+b') as stream:
            client._run_ssh(['ssh'], stdout=stream, check=True, timeout=120)
            stream.seek(0)
            assert stream.read() == b'complete'
    else:
        def runner(command, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(returncode=255 if len(calls)==1 else 0,
                                   output=PREAUTH.decode() if len(calls)==1 else 'business progress', error='')
        assert client.run_download(['ssh'], runner=runner, timeout=120).returncode == 0
    assert len(calls) == 2 and sleeps == [2]


@pytest.mark.parametrize('output,error', [
    ('Connection reset by peer', ''),
    ('Permission denied (publickey,password).', ''),
    ('progress started\n'+PREAUTH.decode(), ''),
    (PREAUTH.decode()+'remote command started\n', ''),
    (PREAUTH.decode(), 'download timeout'),
])
def test_stream_execution_authentication_or_timeout_errors_are_never_replayed(monkeypatch, output, error):
    from types import SimpleNamespace
    from qsys.data import windows_data_transport as module
    client = WindowsDataTransport('host', 'key', component='tushare-sync', known_hosts='pinned')
    monkeypatch.setattr(module.time, 'sleep', lambda *a: pytest.fail('unsafe retry'))
    expected = SimpleNamespace(returncode=255, output=output, error=error)
    calls = []
    assert client.run_download(['ssh'], runner=lambda *a,**kw: calls.append(kw) or expected, timeout=120) is expected
    assert len(calls) == 1


def test_preauth_retry_limit_is_five_attempts(monkeypatch):
    from types import SimpleNamespace
    from qsys.data import windows_data_transport as module
    client = WindowsDataTransport('host', 'key', component='tushare-sync', known_hosts='pinned')
    sleeps=[];calls=[]
    monkeypatch.setattr(module.time, 'sleep', sleeps.append)
    result = SimpleNamespace(returncode=255, output=PREAUTH.decode(), error='')
    assert client.run_download(['ssh'], runner=lambda *a,**kw:calls.append(kw) or result, timeout=120) is result
    assert len(calls)==5 and sleeps==[2,5,10,15]


@pytest.mark.parametrize('failure', ['partial', 'timeout', 'auth', 'session-reset'])
def test_rpc_and_file_receive_do_not_replay_after_possible_execution(monkeypatch, tmp_path, failure):
    from qsys.data import windows_data_transport as module
    client = WindowsDataTransport('host', 'key', component='tushare-sync', known_hosts='pinned')
    monkeypatch.setattr(module.time, 'sleep', lambda *a: pytest.fail('unsafe retry'))
    calls=[]
    def execute(command, **kwargs):
        calls.append(kwargs)
        if failure == 'partial':
            kwargs['stdout'].write(b'partial bytes')
        if failure == 'timeout':
            raise subprocess.TimeoutExpired(command, 120)
        stderr = PREAUTH if failure=='partial' else b'Permission denied' if failure=='auth' else b'Connection reset by peer'
        raise subprocess.CalledProcessError(255, command, stderr=stderr)
    monkeypatch.setattr(module.subprocess, 'run', execute)
    with (tmp_path/'partial').open('w+b') as stream, pytest.raises((subprocess.CalledProcessError,subprocess.TimeoutExpired)):
        client._run_ssh(['ssh'], stdout=stream, check=True, timeout=120)
    assert len(calls)==1


@pytest.mark.parametrize('kind', ['json', 'get'])
def test_rpc_preauth_limit_remains_bounded(monkeypatch, tmp_path, kind):
    from qsys.data import windows_data_transport as module
    client = WindowsDataTransport('host','key',component='tushare-sync',known_hosts='pinned')
    calls=[];sleeps=[]
    monkeypatch.setattr(module.time,'sleep',sleeps.append)
    def rejected(command,**kwargs):
        calls.append(kwargs)
        raise subprocess.CalledProcessError(255,command,output=b'',stderr=PREAUTH)
    monkeypatch.setattr(module.subprocess,'run',rejected)
    with pytest.raises(subprocess.CalledProcessError):
        if kind=='json': client._json('probe')
        else:
            with (tmp_path/'output').open('w+b') as output:
                client._run_ssh(['ssh'],stdout=output,timeout=120,check=True)
    assert len(calls)==5 and sleeps==[2,5,10,15]


def test_stream_retry_does_not_reset_total_timeout_budget(monkeypatch):
    from types import SimpleNamespace
    from qsys.data import windows_data_transport as module
    client=WindowsDataTransport('host','key',component='tushare-sync',known_hosts='pinned')
    clock=[0.0];calls=[]
    monkeypatch.setattr(module.time,'monotonic',lambda:clock[0])
    monkeypatch.setattr(module.time,'sleep',lambda *a:pytest.fail('remaining budget exhausted'))
    result=SimpleNamespace(returncode=255,output=PREAUTH.decode(),error='')
    def runner(*a,**kw):
        calls.append(kw);clock[0]=119.0;return result
    assert client.run_download(['ssh'],runner=runner,timeout=120) is result
    assert len(calls)==1


@pytest.mark.parametrize('component', ['tushare-sync', 'daily-archive'])
def test_mixed_operations_cannot_reuse_first_forced_command(monkeypatch, component):
    import base64
    client = WindowsDataTransport('host', 'key', component=component, known_hosts='pinned')
    seen = []
    def execute(command, **kwargs):
        # Simulate the observed server: a multiplexed channel repeats probe.
        assert 'ControlMaster=no' in command and 'ControlPath=none' in command
        assert 'ControlPersist=no' in command
        request = json.loads(base64.urlsafe_b64decode(command[-1].split(' ', 1)[1]))
        seen.append(request['op'])
        value = {'protocol': 1, 'component': component} if request['op'] == 'probe' else {'files': []}
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(value).encode())
    monkeypatch.setattr(subprocess, 'run', execute)
    with client:
        assert client.probe()['component'] == component
        assert client._json('list', job='minute_20261022') == {'files': []}
    assert seen == ['probe', 'list']


@pytest.mark.parametrize('op,fields', [('prepare', {'job': 'minute_20261022'}),
                                     ('list', {'job': 'minute_20261022'}),
                                     ('put', {'job': 'minute_20261022'})])
def test_stale_probe_response_is_rejected_without_replay(monkeypatch, op, fields):
    client = WindowsDataTransport('host', 'key', component='tushare-sync', known_hosts='pinned')
    calls = []
    def execute(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, stdout=b'{"protocol":1,"component":"tushare-sync"}')
    monkeypatch.setattr(subprocess, 'run', execute)
    with pytest.raises(ValueError, match='response does not match'):
        client._json(op, **fields)
    assert len(calls) == 1


CLOSED = b'kex_exchange_identification: Connection closed by remote host\r\nConnection closed by 192.0.2.1 port 22\r\n'


@pytest.mark.parametrize('stderr', [CLOSED, b''])
def test_rpc_retries_kex_close_and_silent_255_before_any_output(monkeypatch, stderr):
    """#723：sshd 被公网扫描占满时，kex 阶段关闭或完全无输出的 255 都在认证前，RPC 可有限重试。"""
    from qsys.data import windows_data_transport as module
    client = WindowsDataTransport('host', 'key', component='tushare-sync', known_hosts='pinned')
    sleeps = []; calls = []
    monkeypatch.setattr(module.time, 'sleep', sleeps.append)
    def execute(command, **kwargs):
        calls.append(kwargs)
        if len(calls) < 3:
            raise subprocess.CalledProcessError(255, command, output=b'', stderr=stderr)
        return subprocess.CompletedProcess(command, 0, stdout=b'{"uploaded": 7}')
    monkeypatch.setattr(module.subprocess, 'run', execute)
    assert client._json('put', job='dividend_20261123_x', size=7, sha256='0' * 64) == {'uploaded': 7}
    assert len(calls) == 3 and sleeps == [2, 5]


@pytest.mark.parametrize('stdout,stderr,code', [
    (b'{"partial', b'', 255),                       # 已有业务输出：可能已执行，不重放
    (b'', b'data gateway refused: ValueError: x', 1),  # 网关明确拒绝
    (b'', b'', 1),                                  # 非 255
    (b'', b'Connection to host closed by remote host.', 255),  # 会话建立后断开
    (b'', b'Connection closed by 192.0.2.1 port 22', 255),     # 无 kex 前缀：阶段不明，不重放
])
def test_rpc_never_replays_when_execution_is_possible(monkeypatch, stdout, stderr, code):
    from qsys.data import windows_data_transport as module
    client = WindowsDataTransport('host', 'key', component='tushare-sync', known_hosts='pinned')
    monkeypatch.setattr(module.time, 'sleep', lambda *a: pytest.fail('unsafe retry'))
    calls = []
    def execute(command, **kwargs):
        calls.append(kwargs)
        raise subprocess.CalledProcessError(code, command, output=stdout, stderr=stderr)
    monkeypatch.setattr(module.subprocess, 'run', execute)
    with pytest.raises(subprocess.CalledProcessError):
        client._json('put', job='dividend_20261123_x', size=7, sha256='0' * 64)
    assert len(calls) == 1


def test_silent_255_is_not_retried_for_downloader_streams(monkeypatch):
    """下载器（run）可能以任意退出码结束，静默 255 不视为认证前失败。"""
    from types import SimpleNamespace
    from qsys.data import windows_data_transport as module
    client = WindowsDataTransport('host', 'key', component='tushare-sync', known_hosts='pinned')
    monkeypatch.setattr(module.time, 'sleep', lambda *a: pytest.fail('unsafe retry'))
    result = SimpleNamespace(returncode=255, output='', error='')
    calls = []
    assert client.run_download(['ssh'], runner=lambda *a, **kw: calls.append(kw) or result, timeout=120) is result
    assert len(calls) == 1
    closed = SimpleNamespace(returncode=255, output=CLOSED.decode(), error='')
    monkeypatch.setattr(module.time, 'sleep', lambda *a: None)
    calls.clear()
    assert client.run_download(['ssh'], runner=lambda *a, **kw: calls.append(kw) or closed, timeout=120) is closed
    assert len(calls) == 5                            # kex 阶段关闭在下载器路径同样可重试


@pytest.mark.parametrize("failure,expected", [
    ("empty", "未知远端异常（退出码 1）"),
    ("unknown", "未知远端异常（退出码 1）"),
    ("traceback", "远端异常 PermissionError（退出码 1）"),
    ("gateway", "数据网关拒绝请求（退出码 1）"),
    ("disconnect", "SSH 执行状态未知（退出码 255）"),
    ("timeout", "执行超时"),
    ("local", "本地调用失败"),
    ("missing", "本地调用失败"),
])
def test_snapshot_failure_is_safe_in_cli_run_and_services_page(monkeypatch, tmp_path, failure, expected):
    import traceback
    from datetime import date, datetime

    from qsys.ops.services import ServiceRun
    from qsys.webapp.queries.operations import OperationsQuery

    script = tmp_path / "private-script.py"
    if failure != "missing":
        script.write_text("# approved")
    client = WindowsDataTransport("private-host", "/private/key", component="tushare-sync",
                                  known_hosts="/private/known_hosts")
    day = date(2026, 12, 16)
    calls = []

    def execute(command, **kwargs):
        calls.append(command)
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, 900, stderr=b"private-output")
        if failure == "local":
            raise OSError("private-path")
        stderr = {
            "empty": b"",
            "traceback": b"Traceback (most recent call last):\r\n  private-path\r\nPermissionError: private-output\r\n",
            "gateway": b"data gateway refused: ValueError: private-output",
            "disconnect": b"Connection to private-host closed",
        }.get(failure, b"\xffprivate-output: PermissionError")
        raise subprocess.CalledProcessError(255 if failure == "disconnect" else 1, command,
                                            output=b"private-stdout", stderr=stderr)

    monkeypatch.setattr(subprocess, "run", execute)
    with pytest.raises(RuntimeError) as caught:
        with ServiceRun.open(tmp_path, "tushare-sync") as run:
            with run.step("QMT送配完整快照"):
                client.run_snapshot("job", script, run.run_id, day, day, timeout=900)

    assert len(calls) == (0 if failure == "missing" else 1)
    record = json.loads(next(tmp_path.rglob("*.json")).read_text())
    item = OperationsQuery._run_item(record, datetime.now())
    assert item.run_id == run.run_id
    assert item.state == item.steps[0].state == "failed"
    assert item.error == item.steps[0].detail == f"RuntimeError: QMT 送配快照执行失败：{expected}"
    assert caught.value.__context__ is None
    output = "".join(traceback.format_exception(caught.value)) + json.dumps(record)
    assert "private-" not in output and "/private/key" not in output and "qsys-data " not in output


def test_snapshot_success_after_preauth_reset(monkeypatch, tmp_path):
    from datetime import date

    from qsys.data import windows_data_transport

    script = tmp_path / "approved.py"
    script.write_text("# approved")
    client = WindowsDataTransport("host", "key", component="tushare-sync", known_hosts="pinned")
    day = date(2026, 12, 16)
    calls = []

    def execute(command, **kwargs):
        calls.append(command)
        if len(calls) == 1:
            raise subprocess.CalledProcessError(255, command, stderr=PREAUTH)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", execute)
    monkeypatch.setattr(windows_data_transport.time, "sleep", lambda _: None)
    assert client.run_snapshot("job", script, "run", day, day, timeout=900) is None
    assert calls == [client.download_command("job", script, "run", day, day)] * 2


@pytest.mark.parametrize("first_kex,output,stderr", [
    (False, b"", b""),
    (False, b"", b" \r\n"),
    (False, b"progress", PREAUTH),
    (True, b"", b""),
])
def test_snapshot_stops_on_uncertain_255(monkeypatch, tmp_path, first_kex, output, stderr):
    from datetime import date
    from qsys.data import windows_data_transport as module

    client = WindowsDataTransport("host", "key", component="tushare-sync", known_hosts="pinned")
    script = tmp_path / "approved.py"
    script.write_text("# approved")
    day = date(2026, 12, 16)
    calls, sleeps = [], []

    def execute(command, **kwargs):
        calls.append(command)
        if first_kex and len(calls) == 1:
            raise subprocess.CalledProcessError(255, command, stderr=CLOSED)
        raise subprocess.CalledProcessError(255, command, output=output, stderr=stderr)

    monkeypatch.setattr(subprocess, "run", execute)
    monkeypatch.setattr(module.time, "sleep", sleeps.append)
    with pytest.raises(RuntimeError, match="SSH 执行状态未知（退出码 255）"):
        client.run_snapshot("job", script, "run", day, day, timeout=900)
    assert len(calls) == (2 if first_kex else 1)
    assert sleeps == ([2] if first_kex else [])


@pytest.mark.parametrize("partial", [False, True])
def test_get_retries_silent_255_only_before_first_byte(monkeypatch, tmp_path, partial):
    from qsys.data import windows_data_transport as module

    client = transport(monkeypatch, b"complete")
    calls, sleeps = [], []

    def execute(command, *, stdout, stderr, timeout, check):
        calls.append(command)
        if len(calls) == 1:
            if partial:
                stdout.write(b"partial")
            raise subprocess.CalledProcessError(255, command, stderr=b"")
        stdout.write(b"complete")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", execute)
    monkeypatch.setattr(module.time, "sleep", sleeps.append)
    if partial:
        with pytest.raises(subprocess.CalledProcessError):
            client.receive("minute_20261021", tmp_path)
        assert len(calls) == 1 and not sleeps
        assert not list(tmp_path.iterdir())
    else:
        assert client.receive("minute_20261021", tmp_path) == 1
        assert (tmp_path / "minutes_00000.parquet").read_bytes() == b"complete"
        assert len(calls) == 2 and sleeps == [2]
