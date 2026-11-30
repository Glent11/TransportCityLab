import json
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

LOG = Path("logs/soc-sample.jsonl")
EXPECTED_SIGNATURE = "citysig-ok"

def load_events():
    events = []
    for line_number, line in enumerate(LOG.read_text(encoding="utf-8").splitlines(), 1):
        try:
            event = json.loads(line)
            event["_time"] = datetime.fromisoformat(
                event["ts"].replace("Z", "+00:00")
            )
            events.append(event)
        except (json.JSONDecodeError, KeyError, ValueError) as error:
            raise ValueError(f"Ошибка в строке {line_number}: {error}")
    return sorted(events, key=lambda event: event["_time"])

def has_threshold_in_window(events, event_name, group_field, threshold, seconds):
    groups = defaultdict(list)

    for event in events:
        if event.get("event") == event_name:
            group_value = event.get(group_field)
            if group_value:
                groups[group_value].append(event["_time"])

    window = timedelta(seconds=seconds)

    for timestamps in groups.values():
        left = 0
        for right, current_time in enumerate(timestamps):
            while current_time - timestamps[left] > window:
                left += 1
            if right - left + 1 >= threshold:
                return True

    return False

def check_rule(rule_id, passed, description):
    status = "OK" if passed else "FAIL"
    print(f"[{status}] {rule_id}: {description}")
    return passed

def main():
    if not LOG.exists():
        print(f"[FAIL] Журнал не найден: {LOG}")
        return 1

    try:
        events = load_events()
    except (ValueError, OSError) as error:
        print(f"[FAIL] Не удалось прочитать журнал: {error}")
        return 1

    results = []

    results.append(check_rule(
        "TRANSPORT-01",
        has_threshold_in_window(
            events, "login.failed", "src_ip", 5, 60
        ),
        "не менее 5 login.failed с одного IP за 60 секунд"
    ))

    results.append(check_rule(
        "TRANSPORT-02",
        has_threshold_in_window(
            events, "access.denied", "token", 20, 300
        ),
        "не менее 20 access.denied с одним token за 300 секунд"
    ))

    invalid_signature_events = [
        event for event in events
        if event.get("event") == "event.published"
        and event.get("sig") != EXPECTED_SIGNATURE
        and event.get("source")
    ]

    results.append(check_rule(
        "TRANSPORT-03",
        bool(invalid_signature_events),
        "event.published с отсутствующей или неверной подписью"
    ))

    print()
    print(f"Проверено событий: {len(events)}")
    print(f"Успешно: {sum(results)} из {len(results)}")

    return 0 if all(results) else 1

if __name__ == "__main__":
    sys.exit(main())
