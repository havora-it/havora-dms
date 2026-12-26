"""Belegt-Prüfung „processing“ (bin/busy-processing, lib/busy_tasks.py,
ADR 0058 Schritt 2).

Prüft die Auswertung der Antwort aus dem Container und den Ablauf ohne
echten Container: systemctl und podman exec werden ersetzt.
"""
import importlib.machinery
import importlib.util
import json
import sys
import types
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
MODULE = ROOT / "module"
SCRIPT = MODULE / "bin" / "busy-processing"
HELPER = MODULE / "lib" / "busy_tasks.py"
META = yaml.safe_load((MODULE / "module.yaml").read_text())


def load(path, name):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


@pytest.fixture
def bp():
    return load(SCRIPT, "busy_processing")


def test_contract():
    """module.yaml: Prüfung und Verweise der Units (ADR 0058, 3.); Stufe bleibt session."""
    assert META["busy"] == [{"id": "processing", "kind": "work", "command": ["bin/busy-processing"],
                             "timeout": "10s"}]
    assert META["restart"]["default"] == "session"
    containers = {q["file"].rsplit(".", 1)[0] for q in META["quadlets"] if q["file"].endswith(".container")}
    # Pod (freehold-core#228): startet alle Container mit, gleiche Stufe und Prüfung
    containers |= {q["file"][:-len(".pod")] + "-pod" for q in META["quadlets"] if q["file"].endswith(".pod")}
    assert META["restart"]["units"] == {u: {"class": "session", "busy": ["processing"]} for u in containers}
    assert SCRIPT.stat().st_mode & 0o111


def test_helper_mounted():
    """lib/ ist im Container unter /havora eingehängt (Quadlet), dort sucht bin/busy-processing."""
    quadlet = (MODULE / "quadlet" / "havora-dms-paperless.container").read_text()
    assert "Volume=/usr/share/havora/modules/dms/lib:/havora:ro" in quadlet
    assert load(SCRIPT, "bp_helper").HELPER == "/havora/" + HELPER.name


@pytest.mark.parametrize("tasks,code,reason", [
    ([], 0, "keine laufende Verarbeitung"),
    (["documents.tasks.consume_file"], 1, "1 laufende Aufgabe (consume_file)"),
    (["documents.tasks.consume_file", "documents.tasks.consume_file", "paperless_mail.tasks.process_mail_accounts"],
     1, "3 laufende Aufgaben (consume_file, process_mail_accounts)"),
])
def test_evaluate(bp, tasks, code, reason):
    got, result = bp.evaluate(tasks)
    assert got == code and result == {"busy": code == 1, "reason": reason, "count": len(tasks)}


def test_parse_helper(bp):
    out = 'Warnung von Django\n{"workers": 1, "tasks": ["documents.tasks.consume_file"]}\n'
    assert bp.parse_helper(out) == ["documents.tasks.consume_file"]
    assert bp.parse_helper('{"workers": 1, "tasks": []}') == []
    for bad in ("", "kein json", "[]", '{"workers": 0, "tasks": []}', '{"workers": 1}',
                '{"error": "OperationalError: Error 111"}'):
        with pytest.raises(bp.CheckError):
            bp.parse_helper(bad)


class Result:
    def __init__(self, stdout="", returncode=0, stderr=""):
        self.stdout, self.returncode, self.stderr = stdout, returncode, stderr


def run_main(bp, monkeypatch, capsys, active=True, exec_result=None):
    calls = []
    monkeypatch.setenv("HAVORA_USER", "hv-dms")
    monkeypatch.setattr(bp.pwd, "getpwnam", lambda user: types.SimpleNamespace(pw_uid=2001))

    def run(cmd):
        calls.append(cmd)
        if cmd[0] == "systemctl":
            return Result("active\n" if active else "inactive\n")
        return exec_result

    monkeypatch.setattr(bp, "run", run)
    code = bp.main()
    out = capsys.readouterr().out.splitlines()
    assert len(out) == 1
    return code, json.loads(out[0]), calls


def test_main_busy(bp, monkeypatch, capsys):
    code, result, calls = run_main(bp, monkeypatch, capsys, exec_result=Result(
        '{"workers": 1, "tasks": ["documents.tasks.consume_file"]}\n'))
    assert code == 1 and result == {"busy": True, "reason": "1 laufende Aufgabe (consume_file)", "count": 1}
    assert calls[0] == ["systemctl", "--user", "-M", "hv-dms@", "is-active", "havora-dms-paperless.service"]
    assert calls[1][:6] == ["runuser", "-u", "hv-dms", "--", "env", "XDG_RUNTIME_DIR=/run/user/2001"]
    assert calls[1][-9:-1] == ["podman", "exec", "-w", "/", "havora-dms-paperless", "python3", "-I", "-B"]
    assert calls[1][-1] == "/havora/busy_tasks.py"


def test_main_free(bp, monkeypatch, capsys):
    code, result, _ = run_main(bp, monkeypatch, capsys, exec_result=Result('{"workers": 1, "tasks": []}'))
    assert code == 0 and result["busy"] is False and result["count"] == 0


def test_main_not_running(bp, monkeypatch, capsys):
    code, result, calls = run_main(bp, monkeypatch, capsys, active=False)
    assert code == 0 and result["reason"] == "läuft nicht" and len(calls) == 1


def test_main_failures(bp, monkeypatch, capsys):
    code, result, _ = run_main(bp, monkeypatch, capsys, exec_result=Result("", 125, "Error: no container"))
    assert code == 2 and result["busy"] is True and result["reason"].startswith("Prüfung gescheitert: ")
    code, result, _ = run_main(bp, monkeypatch, capsys, exec_result=Result('{"workers": 0, "tasks": []}'))
    assert code == 2 and "kein Celery-Worker" in result["reason"]


def test_helper_output(monkeypatch, capsys):
    """lib/busy_tasks.py gibt nur Namen der Aufgaben aus, keine Argumente (Dateinamen)."""
    active = {"celery@havora-dms": [{"id": "1", "name": "documents.tasks.consume_file", "args": [],
                                     "kwargs": {"input_doc": "original_file=PosixPath('/consume/Gehalt Meier.pdf')"}}]}

    class App:
        conf = types.SimpleNamespace()
        control = types.SimpleNamespace(inspect=lambda timeout, limit: types.SimpleNamespace(active=lambda: active))

    monkeypatch.setitem(sys.modules, "paperless", types.ModuleType("paperless"))
    monkeypatch.setitem(sys.modules, "paperless.celery", types.SimpleNamespace(app=App))
    helper = load(HELPER, "busy_tasks")
    assert helper.main() == 0
    out = capsys.readouterr().out
    assert json.loads(out) == {"workers": 1, "tasks": ["documents.tasks.consume_file"]} and "Meier" not in out
    assert App.conf.broker_connection_max_retries == 1
    active = None
    helper.main()
    assert json.loads(capsys.readouterr().out) == {"workers": 0, "tasks": []}


def test_helper_error_hides_credentials(monkeypatch, capsys):
    class App:
        conf = types.SimpleNamespace()

        class control:
            @staticmethod
            def inspect(timeout, limit):
                raise ConnectionError("cannot connect redis://hv-dms:geheim@169.254.1.3:6379/0")

    monkeypatch.setitem(sys.modules, "paperless", types.ModuleType("paperless"))
    monkeypatch.setitem(sys.modules, "paperless.celery", types.SimpleNamespace(app=App))
    helper = load(HELPER, "busy_tasks_err")
    helper.main()
    out = json.loads(capsys.readouterr().out)
    assert "geheim" not in out["error"] and "ConnectionError" in out["error"]
