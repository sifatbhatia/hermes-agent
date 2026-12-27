import subprocess

from hermes_cli.frange import supervise


class Gateway:
    def __init__(self, code, ticks):
        self.ticks = ticks
        self.code = code
        self.returncode = None

    def poll(self):
        return self.returncode

    def wait(self, timeout):
        if self.ticks:
            self.ticks -= 1
            raise subprocess.TimeoutExpired("gateway", timeout)
        self.returncode = self.code
        return self.code


def run(config, outcomes):
    starts = []
    delays = []
    children = iter(outcomes)
    current = None

    def launch():
        nonlocal current
        starts.append(config.read_text())
        current = Gateway(*next(children))
        return current

    def ready():
        return current is not None and current.poll() is None

    code = supervise(config, launch, ready, delays.append)
    return code, starts, delays


def test_recover_after_cold_restart(tmp_path):
    config = tmp_path / "config.yaml"
    good = "# original\nmodel: valid\n"
    config.write_text(good)
    assert run(config, [(0, 15)]) == (0, [good], [])
    config.write_text("model: [")
    assert run(config, [(0, 0)]) == (0, [good], [])
    broken = "model: broken"
    config.write_text(broken)
    assert run(config, [(1, 3), (1, 0), (0, 15)]) == (0, [broken, broken, good], [2, 4])
    assert {f.read_text() for f in tmp_path.rglob("rejected-*.yaml")} == {"model: [", broken}


def test_no_backup_and_bounded_crashes(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("model: [")
    assert run(config, []) == (78, [], [])
    config.write_text("model: valid")
    assert run(config, [(1, 0)] * 5) == (1, ["model: valid"] * 5, [2, 4, 8, 16])
    assert run(config, [(1, 15), (0, 0)]) == (0, ["model: valid"] * 2, [2])


def test_child_process_crash_restarts_once(tmp_path):
    import sys

    config = tmp_path / "config.yaml"
    config.write_text("model: valid")
    exits = iter([1, 0])
    children = []

    def launch():
        child = subprocess.Popen([sys.executable, "-c", f"raise SystemExit({next(exits)})"])
        children.append(child)
        return child

    assert supervise(config, launch, lambda: False, lambda _: None) == 0
    assert [child.returncode for child in children] == [1, 0]


def test_refuse_duplicate_gateway(tmp_path):
    assert supervise(tmp_path / "config.yaml", None, lambda: True) == 1


def test_logon_task_parks_after_crash_budget(tmp_path, monkeypatch):
    from hermes_cli import frange

    monkeypatch.setenv("FRANGE_RECOVERY", "1")
    monkeypatch.setattr(frange, "get_hermes_home", lambda: tmp_path)
    (tmp_path / "config.yaml").write_text("model: valid")
    starts = []

    def launch(command, env):
        assert "FRANGE_RECOVERY" not in env
        starts.append(command)
        return Gateway(1, 0)

    monkeypatch.setattr(frange.subprocess, "Popen", launch)
    monkeypatch.setattr(frange, "supervise", lambda path, start: supervise(path, start, lambda: False, lambda _: None))
    assert frange.run_logon_task() == 78
    assert len(starts) == 5


def test_newer_edit_and_invalid_snapshot_are_preserved(tmp_path):
    from hermes_cli.frange import restore

    config = tmp_path / "config.yaml"
    healthy = tmp_path / "healthy.yaml"
    config.write_bytes(b"model: newer")
    healthy.write_bytes(b"model: previous")
    assert not restore(config, healthy, b"model: failed")
    healthy.write_bytes(b"model: [")
    assert not restore(config, healthy, config.read_bytes())
    assert config.read_bytes() == b"model: newer"
