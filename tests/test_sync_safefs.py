"""module/bin/sync: Zustand in ~/.sync über havora.safefs (Angriffe mit Symlinks).

Der Abgleich läuft als root (Timer), das Home gehört dem Dienstnutzer: Der
kann .sync oder die Temp-Datei durch einen Symlink ersetzen bzw. eigene
Zustandsdateien unterschieben. Nur als root aussagekräftig (CI-Container).
"""
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path

import pytest

SYNC = Path(__file__).resolve().parent.parent / "module" / "bin" / "sync"
ATTACKER = 65534  # nobody
pytestmark = pytest.mark.skipif(os.geteuid() != 0, reason="Angriffstest braucht root (Container)")


@pytest.fixture
def sync(tmp_path, monkeypatch):
    loader = importlib.machinery.SourceFileLoader("sync_safefs", str(SYNC))
    spec = importlib.util.spec_from_loader("sync_safefs", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    home = tmp_path / "home"
    home.mkdir()
    os.chown(home, ATTACKER, ATTACKER)
    monkeypatch.setattr(mod, "HOME", home)
    monkeypatch.setattr(mod, "STATE_DIR", home / ".sync")
    return mod


@pytest.fixture
def victim(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    v = outside / "victim"
    v.write_text("GEHEIM")
    return v


def untouched(v):
    st = v.stat()
    return v.read_text() == "GEHEIM" and (st.st_uid, st.st_mode & 0o777) == (0, 0o644)


def test_write_json(sync):
    sync.write_json(sync.STATE_DIR / "locked.json", ["anna"])
    st = sync.STATE_DIR.stat()
    assert (st.st_uid, st.st_mode & 0o777) == (0, 0o700)
    assert sync.read_json(sync.STATE_DIR / "locked.json") == ["anna"]
    assert sync.read_json(sync.STATE_DIR / "fehlt.json") is None


def test_write_json_symlink_dir(sync, victim):
    sync.STATE_DIR.symlink_to(victim.parent)
    with pytest.raises(Exception, match="Symlink"):
        sync.write_json(sync.STATE_DIR / "locked.json", ["anna"])
    assert untouched(victim) and sorted(p.name for p in victim.parent.iterdir()) == ["victim"]


def test_write_json_symlink_tmp(sync, victim):
    sync.STATE_DIR.mkdir()
    os.chown(sync.STATE_DIR, ATTACKER, ATTACKER)
    (sync.STATE_DIR / "locked.neu").symlink_to(victim)
    sync.write_json(sync.STATE_DIR / "locked.json", ["anna"])
    assert untouched(victim)
    assert json.loads((sync.STATE_DIR / "locked.json").read_text()) == ["anna"]
    assert sync.STATE_DIR.stat().st_uid == 0


def test_read_json_ignores_foreign_files(sync):
    sync.STATE_DIR.mkdir()
    os.chown(sync.STATE_DIR, ATTACKER, ATTACKER)
    planted = sync.STATE_DIR / "locked.json"
    planted.write_text('["boss"]')
    os.chown(planted, ATTACKER, ATTACKER)
    assert sync.read_json(planted) is None
