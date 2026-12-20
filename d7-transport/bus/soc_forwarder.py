"""Передача безопасной копии событий в SOC."""
import json
import os
import urllib.request


def forward_record(record):
    url = os.environ.get(
        "SOC_URL", "http://127.0.0.1:8080/soc/ingest"
    )
    allowed = ("ts", "district", "service", "level", "event", "outcome")
    safe = {key: record[key] for key in allowed if key in record}

    details = record.get("details")
    if isinstance(details, dict):
        safe["details"] = {
            key: details[key]
            for key in ("id", "type", "field")
            if key in details
        }

    request = urllib.request.Request(
        url,
        data=json.dumps(safe, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            return response.status == 202
    except (OSError, ValueError):
        return False
