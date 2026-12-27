"""Isolated Windows probe for the recovery draft."""
import os
from pathlib import Path
from queue import Queue
import subprocess
import sys
import tempfile
from threading import Event, Thread
import time
import uuid


def gateway():
    from http.server import BaseHTTPRequestHandler, HTTPServer

    class Health(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"gateway":true,"service":"hermes-native-frange"}')

    with HTTPServer(("127.0.0.1", 8788), Health) as server:
        server.timeout = 0.25
        deadline = time.monotonic() + 70
        while time.monotonic() < deadline:
            server.handle_request()
            if Path(os.environ["HERMES_HOME"], "backups/frange/healthy.yaml").exists():
                os._exit(9)
    raise RuntimeError("Snapshot was never written")


def supervisor(home):
    from hermes_cli import frange

    config = home / "config.yaml"
    good = b"model: example\n"
    config.write_bytes(good)
    children = []

    def launch():
        if not children:
            child = subprocess.Popen([sys.executable, __file__, "gateway"])
        else:
            assert children[0].returncode == 9
            child = subprocess.Popen([sys.executable, "-c", "raise SystemExit(0)"])
        children.append(child)
        return child

    assert frange.supervise(config, launch) == 0
    assert [child.returncode for child in children] == [9, 0]
    assert (home / "backups/frange/healthy.yaml").read_bytes() == good
    print("PASS: 15 HTTP health probes, crash, restart, clean stop")
    config.write_bytes(b"model: [")
    assert frange.supervise(config, launch) == 0
    assert config.read_bytes() == good
    rejected, = home.rglob("rejected-*.yaml")
    assert rejected.read_bytes() == b"model: ["
    print("PASS: invalid edit saved, exact healthy configuration restored")
    failures = []

    def crash():
        child = subprocess.Popen([sys.executable, "-c", "raise SystemExit(7)"])
        failures.append(child)
        return child

    start = time.monotonic()
    assert frange.supervise(config, crash) == 7
    assert len(failures) == 5 and time.monotonic() - start >= 30
    print("PASS: five failing processes exhausted the 30 second backoff budget")


def task(home):
    from hermes_cli import gateway_windows as win

    name = "FrangeProbe-" + uuid.uuid4().hex
    launcher = home / "gateway.vbs"
    raw = home / "exit.txt"
    (home / "config.yaml").write_text("model: [")
    win._GATEWAY_ENV += (("FRANGE_RECOVERY", "1"),)
    script = win._build_gateway_vbs_script(sys.executable, str(Path.cwd()), str(home), "")
    capture = f'CreateObject("Scripting.FileSystemObject").CreateTextFile("{raw}", True).WriteLine CStr(code)'
    script = script.replace(win._LAUNCHER_FATAL_CONFIG_EXIT, capture + "\r\n" + win._LAUNCHER_FATAL_CONFIG_EXIT)
    launcher.write_bytes(script.encode("utf-16"))
    xml = home / "task.xml"
    xml.write_bytes(win._build_scheduled_task_xml(name, launcher, win._resolve_task_user()).encode("utf-16"))
    command = ["schtasks.exe"]
    subprocess.run(command + ["/Create", "/TN", name, "/XML", str(xml)], check=True)
    try:
        print("PASS: registered generated logon task")
        subprocess.run(command + ["/Run", "/TN", name], check=True)
        for _ in range(40):
            if raw.exists() and raw.stat().st_size:
                break
            time.sleep(1)
        subprocess.run(command + ["/Query", "/TN", name, "/FO", "LIST", "/V"], check=True)
        assert raw.read_text().strip() == "78"
        result = subprocess.check_output(["powershell.exe", "-NoProfile", "-Command",
            f"(Get-ScheduledTaskInfo -TaskName '{name}').LastTaskResult"], text=True)
        assert result.strip() == "0", result
        print("PASS: on-demand launch of logon task, actual gateway entry returned 78, task parked with 0")
    finally:
        subprocess.run(command + ["/Delete", "/TN", name, "/F"], check=True)


def live(home):
    """Crash and drain a real, unpaired gateway in a disposable profile."""
    import psutil
    from gateway.status import live_gateway_pid_for_home, write_planned_stop_marker
    from hermes_cli import frange

    config = home / "config.yaml"
    config.write_text("frange:\n  host: 127.0.0.1\ngateway:\n  multiplex_profiles: false\n")
    healthy = home / "backups/frange/healthy.yaml"
    children = []
    result = Queue()
    abort = Event()
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP")
           if key in os.environ}
    env.update(HERMES_HOME=str(home), HERMES_RUNTIME_DIR=str(home / "runtime"),
               HERMES_COMPANION_DIR=str(home / "companion"), HOME=str(home),
               USERPROFILE=str(home), HERMES_SUPERVISED_CHILD="1",
               HERMES_GATEWAY_DETACHED="1", PYTHONIOENCODING="utf-8",
               HERMES_DISABLE_LAZY_INSTALLS="1")

    def launch():
        if abort.is_set():
            raise RuntimeError("Probe aborted")
        if children:
            assert config.read_bytes() == healthy.read_bytes()
            print("PASS: restored exact snapshot before launching replacement")
        child = subprocess.Popen([sys.executable, "-m", "hermes_cli.main", "gateway", "run"], env=env)
        children.append(child)
        return child

    def run():
        try:
            result.put(frange.supervise(config, launch))
        except Exception as error:
            result.put(error)

    def wait_for(predicate, description):
        deadline = time.monotonic() + 85
        while not predicate():
            if not thread.is_alive() or time.monotonic() >= deadline:
                raise RuntimeError(f"Did not observe {description}")
            time.sleep(0.25)

    thread = Thread(target=run, daemon=True)
    thread.start()
    try:
        wait_for(lambda: len(children) == 1 and healthy.exists() and frange.ready(),
                 "healthy snapshot from the first gateway")
        initial = children[0]
        gateway_pid = live_gateway_pid_for_home(home)
        assert gateway_pid
        print("First gateway matches launcher PID:", gateway_pid == initial.pid)
        psutil.Process(gateway_pid).kill()
        initial.wait(timeout=10)
        config.write_text("frange: [")
        wait_for(lambda: len(children) == 2 and frange.ready(), "restarted gateway")
        assert initial.returncode != 0
        assert config.read_bytes() == healthy.read_bytes()
        settings = frange.read_config_doc(config)
        assert settings["frange"]["host"] == "127.0.0.1"
        assert settings["gateway"]["multiplex_profiles"] is False
        rejected, = home.glob("backups/frange/rejected-*.yaml")
        assert rejected.read_text() == "frange: ["
        print("PASS: actual gateway crash, healthy settings restored and new gateway ready")
        replacement = children[1]
        current_pid = live_gateway_pid_for_home(home)
        assert current_pid and current_pid != gateway_pid
        print("Replacement matches launcher PID:", current_pid == replacement.pid)
        assert write_planned_stop_marker(current_pid)
        if sys.platform != "win32":
            replacement.terminate()
        assert result.get(timeout=40) == 0
        assert len(children) == 2 and replacement.returncode == 0
        print("PASS: actual gateway clean stop without a restart")
    finally:
        abort.set()
        for child in children:
            if child.poll() is None:
                child.kill()
        thread.join(timeout=10)


if __name__ == "__main__":
    if sys.argv[1] == "gateway":
        gateway()
    else:
        with tempfile.TemporaryDirectory(prefix="Frange probe ") as folder:
            os.environ["HERMES_HOME"] = folder
            {"task": task, "supervisor": supervisor, "live": live}[sys.argv[1]](Path(folder))
