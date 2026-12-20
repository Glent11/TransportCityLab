"""Продюсер событий района: конверт Р5 (CloudEvents) + подпись + доставка.

Публикует в брокер из .env (BUS_BROKER). Если брокер недоступен — копит события
в spool/ и шлёт при следующей попытке (очередь недоставленных).
Ключ HMAC — только из окружения/файла .env, в Git не попадает.

Использование:
    python3 bus/producer.py demo
    python3 bus/producer.py publish --type city.transport.delivery.failed.v1 \\
        --source /d7-transport/api --subject <ID_исходного_события> \\
        --data '{"event_id":"...","event_type":"city.bank.fee.paid.v1",...}'
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import sign as bussign  # noqa: E402
from privacy.boundary import BoundaryError, filter_event
from soc_forwarder import forward_record  # noqa: E402

SPOOL = Path(__file__).resolve().parent.parent / "spool"
SUB = "producer"

TYPE_PATTERN = re.compile(
    r"city\.[a-z0-9]+(?:\.[a-z0-9]+){2,}\.v[1-9][0-9]*"
)
DELIVERY_FAILED_TYPE = "city.transport.delivery.failed.v1"
SCHEMA_PATH = (
    Path(__file__).resolve().parent.parent
    / "contracts"
    / "schema-registry"
    / "city.transport.delivery.failed.v1.schema.json"
)


def validate_event(event: dict) -> None:
    """Проверяет конверт CloudEvents и схему собственного события Транспорта."""
    if not isinstance(event, dict):
        raise ValueError("Конверт события должен быть JSON-объектом")

    required = ("specversion", "id", "source", "type", "time", "data")
    missing = [field for field in required if field not in event]
    if missing:
        raise ValueError(f"В конверте отсутствуют поля: {', '.join(missing)}")

    if event["specversion"] != "1.0":
        raise ValueError("Поддерживается только CloudEvents specversion 1.0")

    try:
        uuid.UUID(event["id"])
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Поле id должно содержать UUID") from None

    if not isinstance(event["source"], str) or not event["source"].strip():
        raise ValueError("Поле source должно быть непустой строкой")

    etype = event["type"]
    if not isinstance(etype, str) or not TYPE_PATTERN.fullmatch(etype):
        raise ValueError(
            "Некорректный type: ожидается city.<district>.<object>.<action>.vN"
        )

    if not isinstance(event["data"], dict):
        raise ValueError("Поле data должно быть JSON-объектом")

    try:
        timestamp = datetime.fromisoformat(event["time"].replace("Z", "+00:00"))
        if timestamp.tzinfo is None or not event["time"].endswith("Z"):
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Поле time должно быть временем UTC в формате RFC 3339 с Z") from None

    if "subject" in event and (
        not isinstance(event["subject"], str) or not event["subject"].strip()
    ):
        raise ValueError("Поле subject должно быть непустой строкой")

    if etype == DELIVERY_FAILED_TYPE:
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        validator = Draft202012Validator(
            schema, format_checker=FormatChecker()
        )
        errors = sorted(validator.iter_errors(event["data"]), key=lambda err: list(err.path))
        if errors:
            details = "; ".join(
                f"{'.'.join(str(part) for part in error.path) or 'data'}: {error.message}"
                for error in errors
            )
            raise ValueError(f"data не соответствует JSON Schema: {details}")

        if event.get("subject") != event["data"]["event_id"]:
            raise ValueError("Для delivery.failed subject должен совпадать с data.event_id")


def load_env() -> tuple[str, bytes]:
    broker = os.environ.get("BUS_BROKER", "http://127.0.0.1:14167")
    key = os.environ.get("BUS_KEY", "")
    privacy_salt = os.environ.get("PRIVACY_SALT", "")
    envfile = Path(__file__).resolve().parent.parent / ".env"
    if envfile.exists():
        for line in envfile.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                name, value = k.strip(), v.strip()
                if name == "BUS_BROKER" and not os.environ.get(name):
                    broker = value
                elif name == "BUS_KEY" and not os.environ.get(name):
                    key = value
                elif name == "PRIVACY_SALT" and not os.environ.get(name):
                    privacy_salt = value
    if not key:
        sys.exit("Нет BUS_KEY: задайте в .env (openssl rand -hex 32)")
    if not privacy_salt:
        sys.exit("Нет PRIVACY_SALT: задайте соль района в .env")
    try:
        bytes.fromhex(privacy_salt)
    except ValueError:
        sys.exit("PRIVACY_SALT должен быть шестнадцатеричной строкой")
    os.environ["PRIVACY_SALT"] = privacy_salt
    return broker, bytes.fromhex(key)



def ensure_privacy_salt() -> None:
    """Загружает соль района, даже если publish вызван напрямую."""
    salt = os.environ.get("PRIVACY_SALT", "")
    if not salt:
        envfile = Path(__file__).resolve().parent.parent / ".env"
        if envfile.exists():
            for line in envfile.read_text(encoding="utf-8").splitlines():
                if "=" in line and not line.strip().startswith("#"):
                    name, value = line.split("=", 1)
                    if name.strip() == "PRIVACY_SALT":
                        salt = value.strip()
                        break
    if not salt:
        raise RuntimeError("PRIVACY_SALT не задана")
    try:
        bytes.fromhex(salt)
    except ValueError:
        raise RuntimeError("PRIVACY_SALT должна быть hex-строкой") from None
    os.environ["PRIVACY_SALT"] = salt


def build_event(etype: str, data: dict, source: str, subject: str | None = None) -> dict:
    """Создаёт конверт CloudEvents 1.0; subject добавляется, если передан."""
    event = {
        "specversion": "1.0",
        "id": str(uuid.uuid4()),
        "source": source,
        "type": etype,
        "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "datacontenttype": "application/json",
        "data": data,
    }
    if subject:
        event["subject"] = subject
    return event


def log(event: str, **fields):
    """Журнал Р4: одна строка — один JSON."""
    rec = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "district": os.environ.get("DISTRICT", "transport"),
        "service": "producer",
        "level": "INFO",
        "event": event,
        "outcome": "success",
    }
    rec.update(fields)
    print(json.dumps(rec, ensure_ascii=False))
    forward_record(rec)


def _post(broker: str, path: str, payload: dict) -> dict:
    req = urllib.request.Request(
        broker + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read())


def publish(topic: str, event: dict, broker: str, key: bytes) -> bool:
    """Фильтрует ПДн, проверяет и подписывает событие перед отправкой."""
    try:
        ensure_privacy_salt()
        outgoing = filter_event(event)
    except BoundaryError as exc:
        log(
            "event.blocked",
            level="WARN",
            outcome="failure",
            msg="событие остановлено фильтром границы",
            details={"field": exc.field},
        )
        return False

    validate_event(outgoing)
    bussign.sign(outgoing, key)
    try:
        _post(broker, "/publish", {"topic": topic, "event": outgoing})
        log(
            "event.published",
            msg="событие отправлено в шину",
            details={"id": outgoing["id"], "type": outgoing["type"]},
        )
        return True
    except OSError as exc:
        log(
            "service.error",
            level="ERROR",
            outcome="failure",
            msg="брокер недоступен, событие в очереди",
            details={"id": outgoing["id"], "error": str(exc)},
        )
        SPOOL.mkdir(exist_ok=True)
        (SPOOL / f"{outgoing['id']}.json").write_text(
            json.dumps({
                "topic": topic,
                "event": outgoing,
                "privacy_filtered": True,
            }),
            encoding="utf-8",
        )
        return False


def flush_spool(broker: str, key: bytes) -> int:
    """Отправляет накопленные события без повторной фильтрации."""
    sent = 0
    for f in sorted(SPOOL.glob("*.json")):
        item = json.loads(f.read_text(encoding="utf-8"))
        event = item["event"]

        if item.get("privacy_filtered") is True:
            if not bussign.verify(event, key):
                log(
                    "spool.invalid_signature",
                    level="ERROR",
                    outcome="failure",
                    msg="запись очереди не прошла проверку подписи",
                    details={"id": event.get("id")},
                )
                continue
            try:
                _post(broker, "/publish", {
                    "topic": item["topic"],
                    "event": event,
                })
            except OSError:
                continue
            log(
                "event.published",
                msg="событие из очереди отправлено в шину",
                details={"id": event["id"], "type": event["type"]},
            )
            f.unlink()
            sent += 1
        elif publish(item["topic"], event, broker, key):
            # Старые записи очереди проходят фильтр перед повторной отправкой.
            f.unlink()
            sent += 1
    return sent


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("demo")

    p = sub.add_parser("publish")
    p.add_argument("--type", required=True, help="например city.transport.delivery.failed.v1")
    p.add_argument("--data", required=True, help="JSON полезной нагрузки")
    p.add_argument(
        "--source",
        default=f"/d{os.environ.get('DISTRICT_NUM', '7')}-{os.environ.get('DISTRICT', 'transport')}/api",
    )
    p.add_argument("--subject", help="ID недоставленного события для delivery.failed")

    args = ap.parse_args()
    broker, key = load_env()

    if args.cmd in ("demo", "publish"):
        sent = flush_spool(broker, key)
        if sent:
            log("event.published", msg=f"из очереди недоставленных доставлено: {sent}")

    if args.cmd == "demo":
        failed_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

        event = build_event(
            "city.transport.delivery.failed.v1",
            {
                "event_id": failed_id,
                "event_type": "city.bank.fee.paid.v1",
                "source": "/d4-bank/api",
                "target": "/d3-cityhall/api",
                "reason": "timeout",
                "attempts": 5,
                "first_seen": now,
                "last_seen": now,
                "request_id": "demo-request-001",
            },
            "/d7-transport/api",
            subject=failed_id,
        )
        publish("city.events.transport.delivery.failed", event, broker, key)

    elif args.cmd == "publish":
        parts = args.type.split(".")
        if len(parts) < 5 or parts[0] != "city" or not parts[-1].startswith("v"):
            ap.error("Некорректный --type: ожидается city.<district>.<object>.<action>.vN")

        district = parts[1]
        event = build_event(args.type, json.loads(args.data), args.source, args.subject)
        topic = f"city.events.{district}.{'.'.join(parts[2:-1])}"
        publish(topic, event, broker, key)

    else:
        ap.print_help()
        return

if __name__ == "__main__":
    main()
