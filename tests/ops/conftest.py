"""Filesystem boundary for deployment-record tests with synthetic component SHAs."""
import pytest


@pytest.fixture
def simulated_component(monkeypatch, tmp_path):
    def configure(gateway):
        root = tmp_path / "systemd-lock"
        root.mkdir(exist_ok=True)
        monkeypatch.setattr(gateway, "SYSTEMD_UNIT_ROOT", root)
        monkeypatch.setattr(gateway, "_trusted_directory", lambda path: path.stat())
        monkeypatch.setattr(gateway, "_require_switch_protocol", lambda *args: None)

        class Pair:
            def __init__(self, repo, args, previous, active):
                self.args, self.previous, self.repo = args, previous, repo

            def verify_previous(self, active):
                assert gateway._current_component_sha(self.args.component) == self.previous

            before_stage = after_stage = verify_previous

            def verify_backup(self, backup):
                assert backup.name == "old-dropin"

            def verify_candidate(self, active, *, stopping=False):
                assert gateway._current_component_sha(self.args.component) == self.args.sha

            def activate(self):
                self.verify_candidate(False)

            def restore(self):
                if not gateway._rollback_component(self.args.component, self.previous, self.repo):
                    raise ValueError("recovery failed")

        monkeypatch.setattr(gateway, "_ComponentSwitch", Pair)

    return configure
