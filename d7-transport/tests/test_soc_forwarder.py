import json
from unittest.mock import patch

from bus.soc_forwarder import forward_record


class Response:
    status = 202

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_forwarder_sends_safe_allowlisted_fields():
    record = {
        "ts": "2026-12-20T10:00:00Z",
        "district": "transport",
        "service": "producer",
        "level": "INFO",
        "event": "event.published",
        "outcome": "success",
        "details": {"id": "evt-1", "type": "transport.delivery", "phone": "+79990000000"},
        "passport": "must-not-be-sent",
    }

    with patch("bus.soc_forwarder.urllib.request.urlopen", return_value=Response()) as send:
        assert forward_record(record) is True

    request = send.call_args.args[0]
    payload = json.loads(request.data)

    assert payload["district"] == "transport"
    assert payload["details"] == {"id": "evt-1", "type": "transport.delivery"}
    assert "passport" not in payload
    assert "phone" not in payload["details"]


def test_forwarder_reports_unavailable_receiver():
    with patch(
        "bus.soc_forwarder.urllib.request.urlopen",
        side_effect=OSError("receiver unavailable"),
    ):
        assert forward_record({"event": "event.published"}) is False
