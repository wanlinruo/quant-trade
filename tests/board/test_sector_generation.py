import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace

import pytest

from qsys.data.board.sector_generation import (
    Unavailable, begin_write, initialize, publish, verify,
)

VERSION = "a" * 64


def test_same_bytes_do_not_restore_old_generation(tmp_path):
    path = tmp_path / "gate"
    initialize(path)
    first = begin_write(path)
    publish(path, first, VERSION)
    verify(path, first, VERSION)
    with pytest.raises(Unavailable):
        verify(path, first, "b" * 64)
    second = begin_write(path)
    assert second.number > first.number and second.token != first.token
    with pytest.raises(Unavailable):
        verify(path, first, VERSION)
    for stale in (first, replace(second, token=first.token)):
        with pytest.raises(Unavailable):
            publish(path, stale, VERSION)
    with pytest.raises(Unavailable):
        publish(path, second, "")
    publish(path, second, VERSION)
    with pytest.raises(Unavailable):
        publish(path, second, VERSION)
    with pytest.raises(Unavailable):
        verify(path, first, VERSION)
    verify(path, second, VERSION)


def test_competing_process_and_crash(tmp_path):
    path = tmp_path / "gate"
    initialize(path)
    code = """
from pathlib import Path
import os, sys
from qsys.data.board.sector_generation import begin_write
begin_write(Path(sys.argv[1]))
print('writing', flush=True)
sys.stdin.readline()
os._exit(17)
"""
    with subprocess.Popen([sys.executable, "-c", code, str(path)], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, text=True) as child:
        try:
            assert child.stdout.readline().strip() == "writing"
            with pytest.raises(Unavailable):
                begin_write(path)
        finally:
            child.communicate("\n", timeout=10)
    assert child.returncode == 17
    with pytest.raises(Unavailable):
        begin_write(path)
    with pytest.raises(FileExistsError):
        initialize(path)


def test_no_implicit_create_or_failed_invalidation(tmp_path):
    path = tmp_path / "gate"
    with pytest.raises(FileNotFoundError):
        begin_write(path)
    assert not path.exists()
    initialize(path)
    with closing(sqlite3.connect(path)) as con:
        con.execute("BEGIN")
        assert con.execute("SELECT phase FROM gate").fetchone() == ("empty",)
        with pytest.raises(sqlite3.OperationalError):
            begin_write(path)
        con.rollback()
        assert con.execute("SELECT generation FROM gate").fetchone() == (0,)
        con.execute("UPDATE gate SET phase='published'")
        con.commit()
    with pytest.raises(Unavailable):
        begin_write(path)


def test_refuse_alias_before_creation_or_invalidation(tmp_path):
    path = tmp_path / "gate"
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(Unavailable):
        initialize(alias / "gate")
    assert not path.exists()
    initialize(path)
    alias = tmp_path / "file-link"
    alias.symlink_to(path)
    with pytest.raises(Unavailable):
        begin_write(alias)
