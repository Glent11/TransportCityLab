import json
import sys
from datetime import datetime
from pathlib import Path

DEFAULT_LOG = Path(__file__).resolve().parents[1] / "logs/soc-sample.jsonl"


def load_events(path):
    events = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            event = json.loads(line)
            event["_time"] = datetime.fromisoformat(
                event["ts"].replace("Z", "+00:00")
            )
            events.append(event)
    return events


def window_alert(events, event_name, group_field, seconds, threshold):
    groups = {}

    for event in events:
        if event.get("event") == event_name and event.get(group_field):
            groups.setdefault(event[group_field], []).append(event)

    alerts = []

    for key, items in groups.items():
        items.sort(key=lambda item: item["_time"])
        left = 0
        maximum = 0

        for right, current in enumerate(items):
            while (
                current["_time"] - items[left]["_time"]
            ).total_seconds() > seconds:
                left += 1

            maximum = max(maximum, right - left + 1)

        if maximum >= threshold:
            alerts.append((key, maximum))

    return alerts


def main():
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_LOG
    events = load_events(path)
    passed = 0

    signatures = {}
    for event in events:
        if (
            event.get("event") == "event.published"
            and event.get("sig") != "citysig-ok"
        ):
            source = event.get("source", "<unknown>")
            signatures[source] = signatures.get(source, 0) + 1

    if signatures:
        for source, count in signatures.items():
            print(f"[ALERT] TRANSPORT-01: {source}, плохих подписей: {count}")
        passed += 1
    else:
        print("[OK] TRANSPORT-01: тревог нет")

    denied = window_alert(events, "access.denied", "by", 300, 20)
    if denied:
        for user, count in denied:
            print(f"[ALERT] TRANSPORT-02: {user}, отказов: {count}")
        passed += 1
    else:
        print("[OK] TRANSPORT-02: тревог нет")

    failed = window_alert(events, "login.failed", "src_ip", 60, 5)
    if failed:
        for ip, count in failed:
            print(f"[ALERT] TRANSPORT-03: IP {ip}, попыток: {count}")
        passed += 1
    else:
        print("[OK] TRANSPORT-03: тревог нет")

    print(f"Сработало правил: {passed} из 3")
    return 0 if passed == 3 else 1


if __name__ == "__main__":
    raise SystemExit(main())
