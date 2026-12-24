"""Laufende Aufgaben von Celery in Paperless-ngx (Belegt-Prüfung, ADR 0058).

Läuft im Container havora-dms-paperless über
  python3 -I -B /havora/busy_tasks.py
(bin/busy-processing per podman exec). Fragt die Worker über den Broker
(Valkey) nach ihren gerade ausgeführten Aufgaben (celery inspect active).
Ausgabe, letzte Zeile: JSON {"workers": <Anzahl antwortender Worker>,
"tasks": [<Name der Aufgabe>, ...]} bzw. {"error": "..."}. Nur die Namen
der Aufgaben (z. B. documents.tasks.consume_file), keine Argumente: Die
enthalten Dateinamen.
"""
import json
import re
import sys

sys.path.insert(0, "/usr/src/paperless/src")

# Wartezeit auf die Antwort der Worker; limit=1: Im Container läuft genau
# ein Worker, mit dessen Antwort ist die Abfrage fertig (sonst wartet
# inspect immer die volle Zeit)
TIMEOUT = 4.0


def main():
    try:
        from paperless.celery import app
        # Broker nicht erreichbar: schnell scheitern statt mehrfach neu zu
        # verbinden (sonst über 7 s, havora-core wartet höchstens 10 s)
        app.conf.broker_connection_timeout = 2
        app.conf.broker_connection_max_retries = 1
        replies = app.control.inspect(timeout=TIMEOUT, limit=1).active()
    except Exception as e:  # noqa: BLE001 – Fehler gehen als JSON an bin/busy-processing
        # Zugangsdaten aus einer Broker-Adresse (redis://user:pass@…) nie ausgeben
        message = re.sub(r"//[^@/\s]*@", "//***@", str(e))[:200]
        print(json.dumps({"error": f"{type(e).__name__}: {message}"}))
        return 0
    replies = replies or {}
    tasks = [str(t.get("name") or "") for active in replies.values() for t in (active or [])]
    print(json.dumps({"workers": len(replies), "tasks": tasks}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
