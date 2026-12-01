import unittest
from datetime import date

from untis import WebUntis
from untis_client import UntisError
from untis_classregister import read_class_register


class FakeClient:
    source_url = "https://demo-school.webuntis.com/WebUntis/?school=school"
    _session = {"personId": 42, "personType": 5}

    def __init__(self, daily_payloads=None, error=None):
        self.daily_payloads = list(daily_payloads or [])
        self.error = error
        self.requests = []
        self.token_requests = 0

    async def _read(self, operation):
        return await operation()

    async def _bearer_headers(self):
        self.token_requests += 1
        return {"Authorization": "Bearer test-token"}

    async def _request(self, method, path, **kwargs):
        self.requests.append((method, path, kwargs))
        if self.error:
            raise self.error
        return self.daily_payloads.pop(0)


class ClassRegisterTests(unittest.IsolatedAsyncioTestCase):
    def lesson(self, **changes):
        value = {
            "id": 91,
            "subject": {"name": "PH", "longName": "Physik Demo"},
            "teachers": [{"name": "TEST", "longName": "Testlehrkraft"}],
            "singleEntries": [],
        }
        value.update(changes)
        return value

    async def test_reads_actual_teaching_content_for_each_day_and_only_own_student(self):
        client = FakeClient([
            {"calendarEntries": [self.lesson(
                startDateTime="2037-11-24T09:55:00",
                teachingContent="A neighbouring date returned unexpectedly.",
            )]},
            {"calendarEntries": [self.lesson(
                teachingContent="Duplicate merged content is omitted.",
                singleEntries=[
                    {"startDateTime": "2037-11-24T10:15:00", "endDateTime": "2037-11-24T11:00:00",
                     "teachingContent": "<p>Lichtbrechung</p><p>Übungsfrage beantworten.</p>"},
                    {"startDateTime": "2037-11-24T11:05:00", "endDateTime": "2037-11-24T11:50:00",
                     "teachingContent": "Totalreflexion."},
                ],
            )]},
            {"calendarEntries": []},
            {"calendarEntries": []},
            {"calendarEntries": [self.lesson(
                startDateTime="2037-11-27T08:00:00",
                teachingContent="Draw a ray diagram.",
            )]},
        ])

        result = await read_class_register(WebUntis(client), "2037-11-23", "2037-11-27")

        self.assertIn("2037-11-24 · 10:15–11:00 · Physik Demo · Testlehrkraft", result)
        self.assertIn("Lichtbrechung", result)
        self.assertIn("Übungsfrage beantworten.", result)
        self.assertIn("Totalreflexion.", result)
        self.assertIn("Draw a ray diagram.", result)
        self.assertNotIn("Duplicate merged content", result)
        self.assertNotIn("neighbouring date", result)
        self.assertEqual(client.token_requests, 1)
        self.assertEqual(len(client.requests), 5)
        method, path, request = client.requests[0]
        self.assertEqual((method, path), ("GET", "/WebUntis/api/rest/view/v2/calendar-entry/detail"))
        self.assertEqual(request["params"]["elementId"], 42)
        self.assertEqual(request["params"]["elementType"], 5)
        self.assertEqual(request["params"]["startDateTime"], "2037-11-23T00:00:00")
        self.assertEqual(request["params"]["endDateTime"], "2037-11-23T23:59:59")
        self.assertEqual(request["params"]["homeworkOption"], "DUE")
        self.assertEqual(request["headers"], {"Authorization": "Bearer test-token"})

    async def test_rejects_ranges_that_would_require_excessive_daily_requests(self):
        client = FakeClient()

        with self.assertRaisesRegex(ValueError, "at most 31 days"):
            await read_class_register(WebUntis(client), "2037-11-01", "2037-12-02")

        self.assertEqual(client.token_requests, 0)
        self.assertEqual(client.requests, [])

    async def test_reports_no_teaching_content_when_entries_are_empty(self):
        result = await read_class_register(WebUntis(FakeClient([{"calendarEntries": []}])),
                                           "2037-11-23", "2037-11-23")

        self.assertIn("No lesson contents were reported in this range.", result)

    async def test_surfaces_access_denial_as_an_error(self):
        denial = UntisError("webuntis_access_denied", "WebUntis did not permit this reading operation.")

        with self.assertRaises(UntisError) as raised:
            await read_class_register(WebUntis(FakeClient(error=denial)), "2037-11-23", "2037-11-23")

        self.assertEqual(raised.exception.code, "webuntis_access_denied")
        self.assertIn("class-register teaching content", str(raised.exception))

    async def test_propagates_login_and_invalid_response_errors(self):
        error = UntisError("webuntis_login_required", "The WebUntis session has expired.")
        with self.assertRaises(UntisError) as raised:
            await read_class_register(WebUntis(FakeClient(error=error)), "2037-11-23", "2037-11-23")
        self.assertIs(raised.exception, error)

        for payload in [
            {"calendarEntries": "unexpected"},
            {"calendarEntries": [{"singleEntries": "unexpected"}]},
            {"calendarEntries": [{"singleEntries": ["unexpected"]}]},
        ]:
            with self.subTest(payload=payload):
                client = FakeClient([payload])
                with self.assertRaises(UntisError) as raised:
                    await read_class_register(WebUntis(client), "2037-11-23", "2037-11-23")
                self.assertEqual(raised.exception.code, "webuntis_invalid_response")


if __name__ == "__main__":
    unittest.main()
