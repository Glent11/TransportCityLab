"""check-bus.py — 9 проверок пары «продюсер → консьюмер» (ЛР4).

Сценарий: поднимает учебный брокер в отдельном процессе, гоняет события,
проверяет подпись/повтор/окно/доставку/recovery.md. Итог: «пройдено N из 9».

Запуск: python3 scripts/check-bus.py [--kit ПУТЬ] [--district d4-bank]
"""
from __future__ import annotations

import argparse
import json
import os
import re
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
    consumer.BASE = workdir          # handle() пишет state.json в изолированную папку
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

        # 8. Consumer получил сообщение и аварийно завершился до обработки.
        # Новый экземпляр загружает тот же журнал и обрабатывает повторную доставку.
        topic8 = TOPIC + ".restartcheck"
        event = fresh_event({"application_id": "2026-000777", "amount": 100})
        bussign.sign(event, KEY)
        consumer._post(url, "/publish", {"topic": topic8, "event": event})

        journal3 = workdir / "processed3.jsonl"
        first_consumer = consumer.Dedup(journal3)

        poll_url = url + "/poll?sub=check3"
        with urllib.request.urlopen(poll_url, timeout=3) as response:
            first_messages = json.loads(response.read()).get("messages", [])

        received_before_crash = any(
            m.get("topic") == topic8
            and m.get("event", {}).get("id") == event["id"]
            for m in first_messages
        )
        crashed_before_processing = not first_consumer.seen(event["id"])

        # Имитация перезапуска: новый объект читает тот же файл журнала.
        restarted_consumer = consumer.Dedup(journal3)
        received_after_restart = consumer.poll_once(
            url, KEY, [topic8], "check3", restarted_consumer
        )
        received_after_ack = consumer.poll_once(
            url, KEY, [topic8], "check3", consumer.Dedup(journal3)
        )

        state_path = workdir / "state.json"
        st_after = json.loads(state_path.read_text()) if state_path.exists() else {}
        journal_reloaded = consumer.Dedup(journal3)
        once = (
            received_before_crash and crashed_before_processing
            and received_after_restart == 1
            and received_after_ack == 0
            and journal_reloaded.seen(event["id"])
            and "2026-000777" in st_after
        )
        results.append((
            8,
            "перезапуск consumer после получения, до обработки",
            once,
            f"получено до сбоя={received_before_crash}, после перезапуска={received_after_restart}, после ACK={received_after_ack}",
        ))

        # 9. recovery.md у района
        repo = Path(args.district) if args.district else BASE.parent
        rm = repo / "docs" / "recovery.md"
        need = ["зависимости", "секреты", "порядок запуска", "проверка"]
        ok9 = rm.exists() and all(any(n in ln.lower() for ln in rm.read_text(encoding="utf-8").splitlines()) for n in need)
        if not rm.exists():
            hint = f"нет {rm}"
        else:
            hint = "разделы: " + (", ".join(n for n in need if any(n in ln.lower() for ln in rm.read_text(encoding="utf-8").splitlines())))
        results.append((9, "docs/recovery.md с четырьмя разделами", ok9, hint))
    finally:
        broker.terminate()

    passed = sum(1 for *_, ok, _ in [(r[0], r[1], r[2], r[3]) for r in results] if ok)
    for num, name, ok, hint in results:
        mark = "OK  " if ok else "FAIL"
        print(f"[{mark}] {num}. {name}" + (f"   ({hint})" if hint and not ok else ""))
    print(f"\nпройдено {passed} из 9")
    return 0 if passed == 9 else 1


if __name__ == "__main__":
    sys.exit(main())
