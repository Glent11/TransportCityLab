"""Консьюмер событий района 7: проверка подписи и времени,
дедупликация, атомарное сохранение состояния в SQLite и ack брокеру.

Порядок операций: verify -> fresh -> SQLite transaction -> ack.
Использование:
    python3 bus/consumer.py
    python3 bus/consumer.py --sub transport-soc --topics city.events.transport.delivery.failed
    python3 bus/consumer.py --once --sub transport-soc --topics city.events.transport.delivery.failed
"""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
import sqlite3
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sign as bussign  # noqa: E402

BASE = Path(__file__).resolve().parent.parent
PROCESSED = BASE / "processed.jsonl"
TRANSPORT_TOPIC = "city.events.transport.delivery.failed"


def load_env() -> tuple[str, bytes]:
    broker = os.environ.get("BUS_BROKER", "http://127.0.0.1:14167")
    key = os.environ.get("BUS_KEY", "")
    envfile = BASE / ".env"
    if envfile.exists():
        for line in envfile.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip()
                if k == "BUS_BROKER" and not os.environ.get("BUS_BROKER"):
                    broker = v
                elif k == "BUS_KEY" and not os.environ.get("BUS_KEY"):
                    key = v
    if not key:
        sys.exit("Нет BUS_KEY: задайте его в .env")
    try:
        return broker, bytes.fromhex(key)
    except ValueError:
        sys.exit("BUS_KEY должен быть hex-строкой")


def log(event: str, outcome: str = "success", level: str = "INFO", **fields):
    rec = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "district": os.environ.get("DISTRICT", "d7-transport"),
        "service": "consumer",
        "level": level,
        "event": event,
        "outcome": outcome,
    }
    rec.update(fields)
    print(json.dumps(rec, ensure_ascii=False), flush=True)


class Dedup:
    """Атомарное хранение состояния и обработанных event id в SQLite."""

    def __init__(self, path: Path | None = None):
        if path is None:
            state_dir = Path(os.environ.get("BUS_STATE_DIR", BASE))
            self.path = state_dir / "consumer.sqlite3"
            legacy = state_dir / "processed.jsonl"
        else:
            supplied = Path(path)
            if supplied.suffix == ".jsonl":
                self.path = supplied.with_suffix(".sqlite3")
                legacy = supplied
            else:
                self.path = supplied
                legacy = supplied.parent / "processed.jsonl"

        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS processed_events (
                    id TEXT PRIMARY KEY,
                    processed_at TEXT NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS consumer_state (
                    state_key TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                )
            """)

            # Однократный перенос старого журнала, если он есть.
            if legacy.exists() and legacy != self.path:
                for line in legacy.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    record = json.loads(line)
                    db.execute(
                        "INSERT OR IGNORE INTO processed_events(id, processed_at) VALUES (?, ?)",
                        (record["id"], record.get("ts", "")),
                    )

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.execute("PRAGMA synchronous=FULL")
        return db

    def seen(self, eid: str) -> bool:
        with closing(self._connect()) as db, db:
            row = db.execute(
                "SELECT 1 FROM processed_events WHERE id = ?", (eid,)
            ).fetchone()
        return row is not None

    def mark(self, eid: str):
        # Оставлено для совместимости со старым тестовым интерфейсом.
        ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT OR IGNORE INTO processed_events(id, processed_at) VALUES (?, ?)",
                (eid, ts),
            )

    def apply(self, event: dict) -> bool:
        """В одной транзакции сохраняет изменение состояния и event id.

        False означает, что событие уже было обработано.
        """
        event_id = event["id"]
        event_type = event.get("type", "")
        data = event.get("data", {})

        if event_type == "city.transport.delivery.failed.v1":
            source_event_id = data.get("event_id", event_id)
            target = data.get("target", "unknown")
            state_key = f"delivery.failed:{source_event_id}:{target}"
            state = {
                "type": event_type,
                "event_id": source_event_id,
                "target": target,
                "reason": data.get("reason"),
                "attempts": data.get("attempts"),
                "subject": event.get("subject"),
            }
        else:
            state_key = str(data.get("application_id", event_id))
            state = {"type": event_type, "data": data}

        ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            exists = db.execute(
                "SELECT 1 FROM processed_events WHERE id = ?", (event_id,)
            ).fetchone()
            if exists:
                db.rollback()
                return False

            db.execute(
                """INSERT INTO consumer_state(state_key, event_type, payload_json)
                   VALUES (?, ?, ?)
                   ON CONFLICT(state_key) DO UPDATE SET
                     event_type=excluded.event_type,
                     payload_json=excluded.payload_json""",
                (state_key, event_type, json.dumps(state, ensure_ascii=False)),
            )
            db.execute(
                "INSERT INTO processed_events(id, processed_at) VALUES (?, ?)",
                (event_id, ts),
            )
            db.commit()

        log("data.change", msg="событие сохранено атомарно",
            details={"key": state_key, "type": event_type})
        return True


def reject(event: dict, reason: str, broker: str, topic: str, sub: str):
    event_id = event.get("id") if isinstance(event, dict) else None
    event_type = event.get("type") if isinstance(event, dict) else None

    log(
        "event.rejected",
        outcome="failure",
        level="WARN",
        msg=f"событие отвергнуто: {reason}",
        details={"id": event_id, "type": event_type, "reason": reason},
    )

    # Без корректного id брокер не сможет найти сообщение для отклонения.
    if not isinstance(event_id, str) or not event_id.strip():
        log(
            "service.error",
            outcome="failure",
            level="ERROR",
            msg="отказ не передан брокеру: отсутствует корректный event id",
        )
        return

    try:
        _post(broker, "/reject", {
            "topic": topic,
            "id": event_id,
            "sub": sub,
            "reason": reason,
        })
    except OSError as exc:
        log(
            "service.error",
            outcome="failure",
            level="ERROR",
            msg=f"не удалось передать отказ брокеру: {exc}",
            details={"id": event_id, "reason": reason},
        )


def process(event: dict, broker: str, key: bytes, topic: str, sub: str, dedup: Dedup) -> str:
    """Проверки -> атомарная обработка -> ack."""
    if not bussign.verify(event, key):
        reject(event, "bad_signature", broker, topic, sub)
        return "bad_signature"
    if not bussign.fresh(event):
        reject(event, "stale", broker, topic, sub)
        return "stale"

    # Состояние и отметка event id фиксируются одной SQLite-транзакцией.
    if not dedup.apply(event):
        # Повтор после сбоя между COMMIT и ACK: подтверждаем, не обрабатывая снова.
        _post(broker, "/ack", {"topic": topic, "id": event["id"], "sub": sub})
        log("event.duplicate", msg="повтор уже обработанного события подтверждён",
            details={"id": event["id"]})
        return "duplicate"

    # ACK отправляется только после успешного COMMIT.
    _post(broker, "/ack", {"topic": topic, "id": event["id"], "sub": sub})
    log("event.consumed", msg="событие обработано",
        details={"id": event["id"], "type": event.get("type")})
    return "accepted"


def _post(broker: str, path: str, payload: dict):
    req = urllib.request.Request(
        broker + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        raw = resp.read()
        return json.loads(raw) if raw else {}


def poll_once(broker: str, key: bytes, topics: list[str], sub: str, dedup: Dedup) -> int:
    url = broker + "/poll?sub=" + urllib.parse.quote(sub)
    with urllib.request.urlopen(url, timeout=5) as resp:
        messages = json.loads(resp.read())["messages"]
    count = 0
    for message in messages:
        if topics and message["topic"] not in topics:
            continue
        process(message["event"], broker, key, message["topic"], sub, dedup)
        count += 1
    return count


def main():
    ap = argparse.ArgumentParser(description="Консьюмер событий района 7 — Транспорт")
    ap.add_argument("--sub", default=os.environ.get("DISTRICT", "d7-transport-consumer"))
    ap.add_argument("--topics", default=TRANSPORT_TOPIC)
    ap.add_argument("--once", action="store_true", help="один проход и выход")
    ap.add_argument("--demo", action="store_true", help="слушать транспортную демо-тему")
    args = ap.parse_args()

    broker, key = load_env()
    topics = [TRANSPORT_TOPIC] if args.demo else [
        topic.strip() for topic in args.topics.split(",") if topic.strip()
    ]
    dedup = Dedup()

    while True:
        try:
            poll_once(broker, key, topics, args.sub, dedup)
        except OSError as exc:
            log("service.error", outcome="failure", level="ERROR", msg=f"брокер недоступен: {exc}")
        if args.once:
            return
        time.sleep(3)


if __name__ == "__main__":
    main()
