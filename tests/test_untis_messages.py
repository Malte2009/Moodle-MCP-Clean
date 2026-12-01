import asyncio
import unittest

from untis_messages import list_messages, read_message
from untis_client import UntisError
from untis import WebUntis


class FakeClient:
    source_url = "https://school.example/WebUntis/?school=test"

    def __init__(self, messages, details=None, receipts=None):
        self.messages = messages
        self.details = details or {}
        self.receipts = receipts or []
        self.calls = []

    async def _read(self, operation):
        return await operation()

    async def _bearer_headers(self):
        return {"Authorization": "Bearer test"}

    async def _request(self, method, path, **kwargs):
        self.calls.append((method, path, kwargs))
        if path.endswith("/messages"):
            return {"incomingMessages": self.messages, "readConfirmationMessages": self.receipts}
        message_id = int(path.rsplit("/", 1)[1])
        return self.details[message_id]


class FakeService:
    _range = staticmethod(WebUntis._range)
    _body = staticmethod(WebUntis._body)

    def __init__(self, client):
        self.client = client

    def _source(self):
        return f"[Open WebUntis]({self.client.source_url})"


def message(message_id, sent, *, read=False, subject="Homework"):
    return {
        "id": message_id,
        "subject": subject,
        "contentPreview": "<p>Task: finish exercise 4.</p>",
        "sender": {"displayName": "Teacher"},
        "sentDateTime": sent,
        "isMessageRead": read,
        "hasAttachments": False,
    }


class WebUntisMessageTests(unittest.TestCase):
    def test_list_messages_filters_sorts_and_returns_task_previews(self):
        client = FakeClient([
            message(1, "2037-11-20T08:00:00"),
            message(2, "2037-11-19T12:30:00", read=True),
            message(3, "2037-11-21T09:00:00"),
        ])

        result = asyncio.run(list_messages(FakeService(client), "2037-11-19", "2037-11-20"))

        self.assertLess(result.index("2037-11-20 08:00"), result.index("2037-11-19 12:30"))
        self.assertIn("Task: finish exercise 4.", result)
        self.assertIn("Preview:", result)
        self.assertIn("Unread", result)
        self.assertIn("Read", result)
        self.assertNotIn("2037-11-21", result)
        self.assertEqual(client.calls[0][0:2], ("GET", "/WebUntis/api/rest/view/v1/messages"))

    def test_inbox_includes_distinct_confirmation_messages_and_deduplicates_ids(self):
        client = FakeClient(
            [message(1, "2037-11-20T08:00:00"), message(2, "2037-11-19T12:30:00")],
            receipts=[message(1, "2037-11-20T08:00:00", subject="Duplicate"), message(3, "2037-11-18T10:00:00", subject="Receipt")],
        )

        result = asyncio.run(list_messages(FakeService(client), "2037-11-18", "2037-11-20"))

        self.assertEqual(result.count("Message ID:"), 3)
        self.assertIn("Receipt", result)
        self.assertNotIn("Duplicate", result)

    def test_list_normalizes_offset_timestamps_to_berlin_time(self):
        client = FakeClient([message(4, "2037-11-19T23:30:00-02:00")])

        result = asyncio.run(list_messages(FakeService(client), "2037-11-20", "2037-11-20"))

        self.assertIn("2037-11-20 02:30", result)

    def test_read_message_fetches_detail_only_after_confirming_inbox_ownership(self):
        client = FakeClient(
            [message(7, "2037-11-20T08:00:00", read=True)],
            {7: {"id": 7, "subject": "Homework", "content": "<p>Finish <b>exercise 4</b>.</p>",
                 "sender": {"displayName": "Teacher"}, "sentDateTime": "2037-11-20T08:00:00",
                 "attachments": []}},
        )

        result = asyncio.run(read_message(FakeService(client), 7))

        self.assertIn("### Message body", result)
        self.assertIn("Finish **exercise 4**.", result)
        self.assertIn("Status: Read", result)
        self.assertEqual([call[0] for call in client.calls], ["GET", "GET"])
        self.assertTrue(client.calls[1][1].endswith("/messages/7"))

    def test_read_message_rejects_ids_outside_own_inbox_without_detail_request(self):
        client = FakeClient([message(7, "2037-11-20T08:00:00")])

        with self.assertRaises(UntisError):
            asyncio.run(read_message(FakeService(client), 8))

        self.assertEqual(len(client.calls), 1)

    def test_rejects_invalid_ranges_and_ids(self):
        client = FakeClient([message(7, "2037-11-20T08:00:00")])
        service = FakeService(client)
        for start, end in [("2037-11-21", "2037-11-20"), ("bad", "2037-11-20"),
                           ("2025-01-01", "2037-11-20")]:
            with self.subTest(start=start), self.assertRaises(ValueError):
                asyncio.run(list_messages(service, start, end))
        for message_id in [0, -1, True, "7"]:
            with self.subTest(message_id=message_id), self.assertRaises(ValueError):
                asyncio.run(read_message(service, message_id))
