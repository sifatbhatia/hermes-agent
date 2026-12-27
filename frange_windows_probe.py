"""Isolated Windows probe for the recovery draft."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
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


if __name__ == "__main__":
    if sys.argv[1] == "gateway":
        gateway()
    else:
        with tempfile.TemporaryDirectory(prefix="Frange probe ") as folder:
            os.environ["HERMES_HOME"] = folder
            {"task": task, "supervisor": supervisor}[sys.argv[1]](Path(folder))
