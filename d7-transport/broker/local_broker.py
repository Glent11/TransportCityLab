"""Учебный брокер шины событий — стандартная библиотека Python, без Docker.

Модель: темы (city.events.bank.fee.paid и т.п.), подписчики получают каждое
сообщение, пока не подтвердят обработку (POST /ack) — at-least-once.
Запуск:  python3 broker/local_broker.py            # 127.0.0.1:14167
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HOST, PORT = "127.0.0.1", int(os.environ.get("BUS_BROKER_PORT", "14167"))
MAX_ATTEMPTS = 10


# Защита от прямой публикации необработанных ПДн в обход producer.
PASSPORT_RE = re.compile(r"(?<!\d)\d{4}\s?\d{6}(?!\d)")
PHONE_RE = re.compile(
    r"(?<!\d)(?:\+7|8)[\s()-]*\d{3}[\s()-]*\d{3}"
    r"[\s-]*\d{2}[\s-]*\d{2}(?!\d)"
)


def contains_raw_pii(value):
    """Ищет паспорт и российский телефон во всех вложенных строках."""
    if isinstance(value, str):
        checked = re.sub(
            r"(?<![A-Za-z0-9_])psn:[0-9a-f]{32}(?![A-Za-z0-9_])",
            "",
            value,
        )
        return bool(PASSPORT_RE.search(checked) or PHONE_RE.search(checked))
    if isinstance(value, dict):
        return any(contains_raw_pii(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(contains_raw_pii(v) for v in value)
    return False


_lock = threading.Lock()
_topics: dict[str, list[dict]] = {}   # очередь событий по темам
_seen: set[str] = set()               # защита от повторной публикации
_rejections: list[dict] = []          # окончательные отказы подписчиков
_dead_letters: list[dict] = []        # события с исчерпанными попытками


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # тихий журнал
        pass

    def _reply(self, code: int, obj: dict):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/health":
            return self._reply(200, {"status": "ok"})
        if url.path == "/rejections":
            with _lock:
                return self._reply(200, {"rejections": list(_rejections)})
        if url.path == "/dead-letter":
            with _lock:
                return self._reply(200, {"dead_letters": list(_dead_letters)})
        if url.path == "/poll":
            sub = parse_qs(url.query).get("sub", ["anon"])[0]
            with _lock:
                out = []
                for topic, msgs in _topics.items():
                    for m in msgs:
                        if sub in m["acks"]:
                            continue

                        attempts = m.setdefault("attempts", {})
                        count = attempts.get(sub, 0)

                        if count >= MAX_ATTEMPTS:
                            m["acks"].append(sub)
                            dead_letter = {
                                "topic": topic,
                                "event": m["event"],
                                "sub": sub,
                                "attempts": count,
                                "reason": "max_attempts_exceeded",
                                "time": time.time(),
                            }
                            _dead_letters.append(dead_letter)
                            print(json.dumps({
                                "event": "service.error",
                                "level": "ERROR",
                                "message": "delivery attempts exhausted",
                                "topic": topic,
                                "id": m["event"].get("id"),
                                "sub": sub,
                                "attempts": count,
                            }, ensure_ascii=False), flush=True)
                            continue

                        attempts[sub] = count + 1
                        out.append({
                            "topic": topic,
                            "event": m["event"],
                            "attempt": attempts[sub],
                        })

            return self._reply(200, {"messages": out})
        self._reply(404, {"error": "not found"})

    def do_POST(self):
        url = urlparse(self.path)
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            return self._reply(400, {"error": "bad json"})
        with _lock:
            if url.path == "/publish":
                topic, event = body.get("topic", ""), body.get("event", {})
                eid = event.get("id", "")
                if not topic or not eid:
                    return self._reply(400, {"error": "need topic and event.id"})
                if contains_raw_pii({k: v for k, v in event.items() if k != "citysig"}):
                    return self._reply(400, {
                        "error": "raw personal data is not allowed"
                    })
                if eid in _seen:
                    return self._reply(202, {"accepted": True, "duplicate": True, "id": eid})
                _seen.add(eid)
                _topics.setdefault(topic, []).append({
                    "event": event,
                    "enqueued": time.time(),
                    "acks": [],
                    "attempts": {},
                })
                return self._reply(202, {"accepted": True, "id": eid})
            if url.path == "/ack":
                topic, eid, sub = body.get("topic", ""), body.get("id", ""), body.get("sub", "anon")
                found = False
                for m in _topics.get(topic, []):
                    if m["event"].get("id") == eid:
                        found = True
                        if sub not in m["acks"]:
                            m["acks"].append(sub)
                return self._reply(200, {"acked": found})
            if url.path == "/reject":
                topic = body.get("topic", "")
                eid = body.get("id", "")
                sub = body.get("sub", "anon")
                reason = body.get("reason", "")

                if not all(isinstance(v, str) and v.strip()
                           for v in (topic, eid, sub, reason)):
                    return self._reply(400, {
                        "error": "need topic, id, sub and reason"
                    })

                for m in _topics.get(topic, []):
                    if m["event"].get("id") == eid:
                        if sub not in m["acks"]:
                            m["acks"].append(sub)
                        rejection = {
                            "topic": topic,
                            "id": eid,
                            "sub": sub,
                            "reason": reason,
                            "time": time.time(),
                        }
                        if not any(
                            r["topic"] == topic and r["id"] == eid
                            and r["sub"] == sub
                            for r in _rejections
                        ):
                            _rejections.append(rejection)
                        return self._reply(200, {"rejected": True, "id": eid})

                return self._reply(404, {"error": "message not found"})
        self._reply(404, {"error": "not found"})


def main():
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"учебный брокер: http://{HOST}:{PORT}  (GET /health /poll, POST /publish /ack)")
    server.serve_forever()


if __name__ == "__main__":
    main()
