"""check-bus.py — 13 проверок пары «продюсер → консьюмер» (ЛР4).

Сценарий: поднимает учебный брокер в отдельном процессе, гоняет события,
проверяет подпись, доставку, аварийное восстановление, reject, dead-letter и recovery.md. Итог: «пройдено N из 13».

Запуск: python3 scripts/check-bus.py [--kit ПУТЬ] [--district d4-bank]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE / "bus"))

import sign as bussign  # noqa: E402
import producer  # noqa: E402
import consumer  # noqa: E402

TOPIC = "city.events.bank.fee.paid"
KEY = bytes.fromhex("11" * 32)
WRONG_KEY = bytes.fromhex("22" * 32)


def wait_broker(url: str, proc: subprocess.Popen, timeout: float = 10.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            urllib.request.urlopen(url + "/health", timeout=1)
            return True
        except OSError:
            time.sleep(0.2)
    return False


def fresh_event(data=None):
    event = producer.build_event("city.bank.fee.paid.v1",
                                 data or {"application_id": "2026-000123", "amount": 1500,
                                          "currency": "RUB", "payer": "user:ivanov"},
                                 "/d4-bank/api")
    return event


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--kit", default=str(BASE))
    ap.add_argument("--district", default=None, help="репозиторий района: проверка 9 читает его recovery.md")
    args = ap.parse_args()
    kit = Path(args.kit)

    results: list[tuple[int, str, bool, str]] = []

    # Для тестового брокера выбирается отдельный свободный порт.
    # Рабочий брокер на 14167 не затрагивается.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        test_port = sock.getsockname()[1]

    broker_env = os.environ.copy()
    broker_env["BUS_BROKER_PORT"] = str(test_port)
    url = f"http://127.0.0.1:{test_port}"

    def start_test_broker():
        return subprocess.Popen(
            [sys.executable, str(kit / "broker/local_broker.py")],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=broker_env,
        )

    broker = start_test_broker()
    if not wait_broker(url, broker):
        broker.terminate()
        broker.wait()
        print("Изолированный тестовый брокер не поднялся — проверки невозможны")
        return 1

    workdir = Path(tempfile.mkdtemp(prefix="check-bus-"))
    consumer.BASE = workdir          # состояние тестов хранится в изолированной папке
    dedup = consumer.Dedup(workdir / "processed.jsonl")
    try:
        # 1. Конверт события валиден
        event = fresh_event()
        type_ok = bool(re.fullmatch(r"city\.[a-z0-9]+(\.[a-z0-9]+){2,3}\.v\d+",
                                    event["type"])) and event["time"].endswith("Z")
        envelope_ok = all(k in event for k in ("specversion", "id", "source", "type", "time", "data"))
        results.append((1, "конверт CloudEvents (поля, шаблон type, UTC)", envelope_ok and type_ok, ""))

        # 2. Собственная подпись сходится
        producer_broker = url
        event = fresh_event()
        sig = bussign.sign(event, KEY)
        results.append((2, "подпись собственного события", bussign.verify(event, KEY), ""))

        # 3. Подмена data → подпись не сходится
        event = fresh_event()
        bussign.sign(event, KEY)
        event["data"]["amount"] = 1
        results.append((3, "подмена data отвергается", not bussign.verify(event, KEY), ""))

        # 4. Чужой ключ → не сходится
        event = fresh_event()
        bussign.sign(event, WRONG_KEY)
        results.append((4, "подпись чужим ключом отвергается", not bussign.verify(event, KEY), ""))

        # 12. Подмена source после подписи отвергается
        event = fresh_event()
        bussign.sign(event, KEY)
        event["source"] = "/d8-other/api"
        results.append((12, "подмена source отвергается", not bussign.verify(event, KEY), ""))

        # 13. Подмена subject после подписи отвергается
        event = fresh_event()
        event["subject"] = "resident-original"
        bussign.sign(event, KEY)
        event["subject"] = "resident-tampered"
        results.append((13, "подмена subject отвергается", not bussign.verify(event, KEY), ""))

        # 5. Повтор с тем же id → duplicate
        event = fresh_event()
        bussign.sign(event, KEY)
        consumer._post(url, "/publish", {"topic": TOPIC, "event": event})
        r1 = consumer.process(event, url, KEY, TOPIC, "check", dedup)
        r2 = consumer.process(event, url, KEY, TOPIC, "check", dedup)
        results.append((5, "повтор события → reject duplicate", r1 == "accepted" and r2 == "duplicate", f"{r1}/{r2}"))

        # 6. Старое событие (10 минут) → stale
        event = fresh_event()
        event["time"] = "2026-10-13T05:07:31.415Z"
        bussign.sign(event, KEY)
        consumer._post(url, "/publish", {"topic": TOPIC, "event": event})
        r = consumer.process(event, url, KEY, TOPIC, "check", dedup)
        results.append((6, "событие старше окна → reject stale", r == "stale", r))

        # 7. Брокер недоступен → spool; после восстановления — poll и ACK.
        topic7 = TOPIC + ".spoolcheck"
        event = fresh_event()
        bussign.sign(event, KEY)
        producer.SPOOL = workdir / "spool"
        producer.publish(topic7, event, "http://127.0.0.1:14999", KEY)
        queued = len(list((workdir / "spool").glob("*.json"))) == 1

        broker.terminate()
        broker.wait()
        broker = start_test_broker()
        restarted = wait_broker(url, broker)

        producer.SPOOL = workdir / "spool"
        sent = producer.flush_spool(url, KEY) if restarted else 0
        d2 = consumer.Dedup(workdir / "processed2.jsonl")
        received = consumer.poll_once(url, KEY, [topic7], "check2", d2) if restarted else 0
        received_again = consumer.poll_once(url, KEY, [topic7], "check2", d2) if restarted else -1

        test7_ok = (
            queued and restarted and sent == 1
            and received == 1 and received_again == 0
            and d2.seen(event["id"])
        )
        results.append((
            7,
            "spool после восстановления брокера: poll → обработка → ACK",
            test7_ok,
            f"queue={queued}, sent={sent}, poll={received}/{received_again}",
        ))

        # 8. Настоящее падение отдельного consumer-процесса после получения.
        topic8 = TOPIC + ".restartcheck"
        event = fresh_event({"application_id": "2026-000777", "amount": 100})
        bussign.sign(event, KEY)
        consumer._post(url, "/publish", {"topic": topic8, "event": event})

        crash_code = """
import json, os, sys, urllib.request
url, topic, event_id = sys.argv[1:]
with urllib.request.urlopen(url + "/poll?sub=check3", timeout=3) as response:
    messages = json.loads(response.read()).get("messages", [])
received = any(
    m.get("topic") == topic and m.get("event", {}).get("id") == event_id
    for m in messages
)
if received:
    sys.stdout.write("received-before-crash")
    sys.stdout.flush()
    os._exit(73)
os._exit(74)
"""
        crash = subprocess.run(
            [sys.executable, "-c", crash_code, url, topic8, event["id"]],
            capture_output=True, text=True, timeout=8,
        )

        # Новый ОС-процесс запускает штатный consumer и получает redelivery.
        state_dir8 = workdir / "consumer8"
        consumer_env = os.environ.copy()
        consumer_env.update({
            "BUS_BROKER": url,
            "BUS_KEY": KEY.hex(),
            "BUS_STATE_DIR": str(state_dir8),
            "DISTRICT": "check3",
        })
        consumer_cmd = [
            sys.executable, str(kit / "bus/consumer.py"),
            "--once", "--sub", "check3", "--topics", topic8,
        ]
        recovered = subprocess.run(
            consumer_cmd, capture_output=True, text=True,  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-tainted-env-args.dangerous-subprocess-use-tainted-env-args
            env=consumer_env, timeout=10,
        )
        recovered_again = subprocess.run(
            consumer_cmd, capture_output=True, text=True,  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-tainted-env-args.dangerous-subprocess-use-tainted-env-args
            env=consumer_env, timeout=10,
        )

        db_path8 = state_dir8 / "consumer.sqlite3"
        db_ok = False
        state_ok = False
        if db_path8.exists():
            with sqlite3.connect(db_path8) as db:
                db_ok = db.execute(
                    "SELECT 1 FROM processed_events WHERE id = ?",
                    (event["id"],),
                ).fetchone() is not None
                state_ok = db.execute(
                    "SELECT 1 FROM consumer_state WHERE state_key = ?",
                    ("2026-000777",),
                ).fetchone() is not None

        test8_ok = (
            crash.returncode == 73
            and "received-before-crash" in crash.stdout
            and recovered.returncode == 0
            and recovered_again.returncode == 0
            and db_ok and state_ok
        )
        results.append((
            8,
            "реальное падение consumer после получения и redelivery в новом процессе",
            test8_ok,
            f"crash={crash.returncode}, recovery={recovered.returncode}, "
            f"second={recovered_again.returncode}, db={db_ok}, state={state_ok}",
        ))

        # 9. recovery.md у района
        repo = Path(args.district) if args.district else BASE
        rm = repo / "docs" / "recovery.md"
        need = ["зависимости", "секреты", "порядок запуска", "проверка"]
        ok9 = rm.exists() and all(any(n in ln.lower() for ln in rm.read_text(encoding="utf-8").splitlines()) for n in need)
        if not rm.exists():
            hint = f"нет {rm}"
        else:
            hint = "разделы: " + (", ".join(n for n in need if any(n in ln.lower() for ln in rm.read_text(encoding="utf-8").splitlines())))
        results.append((9, "docs/recovery.md с четырьмя разделами", ok9, hint))


        # 10. Некорректная подпись отправляет окончательный отказ брокеру.
        topic10 = TOPIC + ".rejectcheck"
        sub10 = "rejectcheck"
        event10 = fresh_event({"application_id": "2026-000810", "amount": 10})
        bussign.sign(event10, WRONG_KEY)
        consumer._post(url, "/publish", {"topic": topic10, "event": event10})
        reject_result = consumer.process(event10, url, KEY, topic10, sub10, dedup)

        with urllib.request.urlopen(url + "/rejections", timeout=3) as response:
            rejection_items = json.loads(response.read()).get("rejections", [])
        rejection_found = any(
            r.get("topic") == topic10
            and r.get("id") == event10["id"]
            and r.get("sub") == sub10
            and r.get("reason") == "bad_signature"
            for r in rejection_items
        )

        with urllib.request.urlopen(url + "/poll?sub=" + sub10, timeout=3) as response:
            remaining10 = json.loads(response.read()).get("messages", [])
        target10_redelivered = any(
            m.get("event", {}).get("id") == event10["id"] for m in remaining10
        )
        for message in remaining10:
            consumer._post(url, "/ack", {
                "topic": message["topic"],
                "id": message["event"]["id"],
                "sub": sub10,
            })

        ok10 = (
            reject_result == "bad_signature"
            and rejection_found
            and not target10_redelivered
        )
        results.append((
            10,
            "POST /reject: bad_signature попадает в журнал отказов",
            ok10,
            f"process={reject_result}, recorded={rejection_found}, redelivered={target10_redelivered}",
        ))

        # 11. После MAX_ATTEMPTS брокер переносит сообщение в dead-letter.
        topic11 = TOPIC + ".deadlettercheck"
        sub11 = "deadlettercheck"
        event11 = fresh_event({"application_id": "2026-000811", "amount": 11})
        bussign.sign(event11, KEY)
        consumer._post(url, "/publish", {"topic": topic11, "event": event11})

        attempts_ok = True
        for attempt_no in range(1, 11):
            with urllib.request.urlopen(url + "/poll?sub=" + sub11, timeout=3) as response:
                batch = json.loads(response.read()).get("messages", [])
            target = [
                m for m in batch
                if m.get("topic") == topic11
                and m.get("event", {}).get("id") == event11["id"]
            ]
            if len(target) != 1 or target[0].get("attempt") != attempt_no:
                attempts_ok = False

            # Подтверждаем посторонние сообщения, не затрагивая тестовое.
            for message in batch:
                if message.get("event", {}).get("id") != event11["id"]:
                    consumer._post(url, "/ack", {
                        "topic": message["topic"],
                        "id": message["event"]["id"],
                        "sub": sub11,
                    })

        # Следующий poll исчерпывает лимит и переносит тестовое сообщение в DLQ.
        with urllib.request.urlopen(url + "/poll?sub=" + sub11, timeout=3) as response:
            after_limit = json.loads(response.read()).get("messages", [])

        with urllib.request.urlopen(url + "/dead-letter", timeout=3) as response:
            dead_letters = json.loads(response.read()).get("dead_letters", [])

        dead_found = any(
            d.get("topic") == topic11
            and d.get("event", {}).get("id") == event11["id"]
            and d.get("sub") == sub11
            and d.get("attempts") == 10
            and d.get("reason") == "max_attempts_exceeded"
            for d in dead_letters
        )
        target_after_limit = any(
            m.get("event", {}).get("id") == event11["id"] for m in after_limit
        )
        ok11 = attempts_ok and dead_found and not target_after_limit
        results.append((
            11,
            "dead-letter после 10 попыток доставки",
            ok11,
            f"attempts_ok={attempts_ok}, dead_letter={dead_found}, redelivered={target_after_limit}",
        ))
    finally:
        broker.terminate()

    passed = sum(1 for *_, ok, _ in [(r[0], r[1], r[2], r[3]) for r in results] if ok)
    for num, name, ok, hint in results:
        mark = "OK  " if ok else "FAIL"
        print(f"[{mark}] {num}. {name}" + (f"   ({hint})" if hint and not ok else ""))
    print(f"\nпройдено {passed} из 13")
    return 0 if passed == 13 else 1


if __name__ == "__main__":
    sys.exit(main())
