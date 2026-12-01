import asyncio
import json
import unittest
from datetime import date
from unittest.mock import patch

import httpx

from untis_client import UntisClient, UntisError


class UntisClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.environment = patch.dict("os.environ", {
            "WEBUNTIS_HOST": "demo-school.webuntis.com",
            "WEBUNTIS_SCHOOL": "test school",
            "WEBUNTIS_USERNAME": "student",
            "WEBUNTIS_PASSWORD": "private-password",
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.requests = []
        self.login_count = 0
        self.data_requests = 0
        self.fail_login = False
        self.expire_once = False
        self.expire_always = False
        self.redirect = False
        self.timetable_rows = [{"id": 1, "date": 20371127, "startTime": 800, "endTime": 845}]
        self.weekly_data = None
        self.weekly_status = 200

    def handler(self, request):
        self.requests.append(request)
        if self.redirect:
            return httpx.Response(302, headers={"Location": "https://other.example/collect"})
        if request.url.path == "/WebUntis/jsonrpc.do":
            payload = json.loads(request.content)
            method = payload["method"]
            if method == "authenticate":
                self.login_count += 1
                if self.fail_login:
                    return httpx.Response(200, json={"error": {"code": -8504, "message": "private-password"}})
                return httpx.Response(200, json={"result": {"sessionId": "private-session", "personId": 11, "personType": 5, "klasseId": 8}})
            if method == "logout":
                return httpx.Response(200, json={"result": None})
            self.data_requests += 1
            if self.expire_once or self.expire_always:
                self.expire_once = False
                return httpx.Response(200, json={"error": {"code": -8520, "message": "not authenticated"}})
            if method == "getTimetable":
                self.assertEqual(payload["params"]["options"]["element"], {"id": 11, "type": 5})
                return httpx.Response(200, json={"result": self.timetable_rows})
        if request.url.path == "/WebUntis/api/public/timetable/weekly/data":
            self.assertEqual(request.url.params["elementType"], "5")
            self.assertEqual(request.url.params["elementId"], "11")
            self.assertEqual(request.url.params["formatId"], "1")
            return httpx.Response(self.weekly_status, json=self.weekly_data or {})
        if request.url.path == "/WebUntis/api/homeworks/lessons":
            return httpx.Response(200, json={"data": {"homeworks": [{"id": 3, "date": 20371120, "dueDate": 20371125}], "lessons": [], "teachers": []}})
        if request.url.path == "/WebUntis/api/exams":
            self.assertEqual(request.url.params["withGrades"], "false")
            self.assertEqual(request.url.params["klasseId"], "-1")
            return httpx.Response(200, json={"data": {"exams": [
                {"id": 2, "examDate": 20371202, "assignedStudents": [{"id": 11}, {"id": 12}], "grade": "1"},
                {"id": 3, "examDate": 20371203, "assignedStudents": [{"id": 12}]},
            ]}})
        raise AssertionError(f"Unexpected API request {request.method} {request.url.path}")

    def client(self):
        client = UntisClient(transport=httpx.MockTransport(self.handler))
        self.addAsyncCleanup(client.close)
        return client

    async def test_direct_login_reads_personal_timetable_with_school_cookie(self):
        rows = await self.client().timetable(date(2037, 11, 23), date(2037, 11, 29))
        self.assertEqual(rows[0]["id"], 1)
        self.assertEqual(self.login_count, 1)
        read = self.requests[-1]
        self.assertIn("JSESSIONID=private-session", read.headers["cookie"])
        self.assertIn("schoolname=", read.headers["cookie"])
        self.assertEqual(read.url.params["school"], "test school")
        self.assertNotIn("private-password", str(read.url))

    async def test_timetable_enriches_missing_teacher_from_own_weekly_period(self):
        self.timetable_rows = [{
            "id": 1, "date": 20371127, "startTime": 800, "endTime": 845, "lsnumber": 2,
        }]
        self.weekly_data = {"data": {"result": {"data": {
            "elementPeriods": {"11": [{
                "date": 20371127, "startTime": 800, "endTime": 845, "lessonNumber": 2,
                "elements": [{"type": 2, "id": 22, "orgId": 22, "state": "REGULAR", "missing": False}],
            }]},
            "elements": [{"type": 2, "id": 22, "name": "Ada Lovelace"}],
        }}}}

        rows = await self.client().timetable(date(2037, 11, 27), date(2037, 11, 27))

        self.assertEqual(rows[0]["te"], [{"id": 22, "name": "Ada Lovelace"}])
        weekly_request = next(request for request in self.requests if request.url.path.endswith("/weekly/data"))
        self.assertEqual(weekly_request.url.params["date"], "2037-11-23")

    async def test_timetable_enrichment_keeps_multiple_and_substitute_teacher_names(self):
        self.timetable_rows = [{
            "id": 1, "date": 20371127, "startTime": 800, "endTime": 845, "lsnumber": 2,
        }]
        self.weekly_data = {"data": {"result": {"data": {
            "elementPeriods": {"11": [{
                "date": 20371127, "startTime": 800, "endTime": 845, "lessonNumber": 2,
                "elements": [
                    {"type": 2, "id": 22, "orgId": 33, "state": "SUBSTITUTION", "missing": False},
                    {"type": 2, "id": 23, "orgId": 23, "state": "REGULAR", "missing": False},
                ],
            }]},
            "elements": [
                {"type": 2, "id": 22, "name": "CURRENT", "longname": "Current Teacher"},
                {"type": 2, "id": 33, "name": "Original Teacher"},
                {"type": 2, "id": 23, "name": "Second Teacher"},
            ],
        }}}}

        rows = await self.client().timetable(date(2037, 11, 27), date(2037, 11, 27))

        self.assertEqual(rows[0]["te"], [
            {"id": 22, "name": "Current Teacher", "orgname": "Original Teacher"},
            {"id": 23, "name": "Second Teacher"},
        ])

    async def test_timetable_enrichment_preserves_named_teacher_and_adds_full_name(self):
        self.timetable_rows = [{
            "id": 1, "date": 20371127, "startTime": 800, "endTime": 845, "lsnumber": 2,
            "te": [{"id": 22, "name": "TDEM"}, {"id": 23}],
        }]
        self.weekly_data = {"data": {"result": {"data": {
            "elementPeriods": {"11": [{
                "date": 20371127, "startTime": 800, "endTime": 845, "lessonNumber": 2,
                "elements": [
                    {"type": 2, "id": 22, "missing": False},
                    {"type": 2, "id": 23, "missing": False},
                ],
            }]},
            "elements": [
                {"type": 2, "id": 22, "name": "TDEM", "longname": "Teacher Full Name"},
                {"type": 2, "id": 23},
            ],
        }}}}

        rows = await self.client().timetable(date(2037, 11, 27), date(2037, 11, 27))

        self.assertEqual(rows[0]["te"][0]["name"], "TDEM")
        self.assertEqual(rows[0]["te"][0]["longname"], "Teacher Full Name")
        self.assertEqual(rows[0]["te"][1], {"id": 23})

    async def test_timetable_does_not_enrich_when_legacy_identity_is_duplicated(self):
        self.timetable_rows = [
            {"id": 1, "date": 20371127, "startTime": 800, "endTime": 845, "lsnumber": 2, "te": [{"name": "Existing Name"}]},
            {"id": 2, "date": 20371127, "startTime": 800, "endTime": 845, "lsnumber": 2},
        ]
        self.weekly_data = {"data": {"result": {"data": {
            "elementPeriods": {"11": [{
                "date": 20371127, "startTime": 800, "endTime": 845, "lessonNumber": 2,
                "elements": [{"type": 2, "id": 22, "missing": False}],
            }]},
            "elements": [{"type": 2, "id": 22, "name": "Weekly Name"}],
        }}}}

        rows = await self.client().timetable(date(2037, 11, 27), date(2037, 11, 27))

        self.assertEqual(rows[0]["te"], [{"name": "Existing Name"}])
        self.assertNotIn("te", rows[1])

    async def test_optional_weekly_unauthorized_response_does_not_fail_timetable(self):
        self.timetable_rows = [{
            "id": 1, "date": 20371127, "startTime": 800, "endTime": 845, "lsnumber": 2,
        }]
        self.weekly_status = 401

        rows = await self.client().timetable(date(2037, 11, 27), date(2037, 11, 27))

        self.assertEqual(rows[0]["id"], 1)
        self.assertNotIn("te", rows[0])
        self.assertEqual(self.login_count, 1)

    async def test_timetable_does_not_guess_when_period_match_is_ambiguous(self):
        self.timetable_rows = [{
            "id": 1, "date": 20371127, "startTime": 800, "endTime": 845, "lsnumber": 2,
        }]
        self.weekly_data = {"data": {"result": {"data": {
            "elementPeriods": {"11": [
                {"date": 20371127, "startTime": 800, "endTime": 845, "lessonNumber": 2,
                 "elements": [{"type": 2, "id": 22, "missing": False}]},
                {"date": 20371127, "startTime": 800, "endTime": 845, "lessonNumber": 2,
                 "elements": [{"type": 2, "id": 23, "missing": False}]},
            ]},
            "elements": [
                {"type": 2, "id": 22, "name": "First Teacher"},
                {"type": 2, "id": 23, "name": "Second Teacher"},
            ],
        }}}}

        rows = await self.client().timetable(date(2037, 11, 27), date(2037, 11, 27))

        self.assertNotIn("te", rows[0])

    async def test_unavailable_weekly_teacher_data_preserves_timetable_rows(self):
        self.timetable_rows = [{
            "id": 1, "date": 20371127, "startTime": 800, "endTime": 845, "lsnumber": 2,
        }]
        self.weekly_data = {"data": {"error": {"messageKey": "TTVIEW_NOT_ALLOWED"}}}

        rows = await self.client().timetable(date(2037, 11, 27), date(2037, 11, 27))

        self.assertEqual(rows[0]["id"], 1)
        self.assertNotIn("te", rows[0])

    async def test_rest_read_returns_full_homework_object(self):
        rows = await self.client().homework(date(2037, 11, 16), date(2037, 11, 29))
        self.assertEqual(rows["homeworks"][0]["date"], 20371120)
        self.assertEqual(rows["homeworks"][0]["dueDate"], 20371125)
        self.assertIn("lessons", rows)
        self.assertEqual(self.requests[-1].url.params["startDate"], "20371116")

    async def test_exams_include_only_personal_records_without_rosters_or_grades(self):
        client = self.client()
        rows = await client.exams(date(2037, 11, 23), date(2037, 12, 3))
        self.assertEqual([row["id"] for row in rows], [2])
        self.assertNotIn("assignedStudents", rows[0])
        self.assertNotIn("grade", rows[0])

    async def test_concurrent_readers_share_first_login(self):
        client = self.client()
        await asyncio.gather(*(client.timetable(date(2037, 11, 23), date(2037, 11, 29)) for _ in range(4)))
        self.assertEqual(self.login_count, 1)

    async def test_expired_rpc_session_reauthenticates_once(self):
        self.expire_once = True
        rows = await self.client().timetable(date(2037, 11, 23), date(2037, 11, 29))
        self.assertEqual(rows[0]["id"], 1)
        self.assertEqual(self.login_count, 2)
        self.assertEqual(self.data_requests, 2)

    async def test_persistently_expired_session_stops_renewal_attempts(self):
        self.expire_always = True
        client = self.client()
        for _ in range(2):
            with self.assertRaises(UntisError):
                await client.timetable(date(2037, 11, 23), date(2037, 11, 29))
        self.assertEqual(self.login_count, 2)

    async def test_rejected_credentials_latch_without_secret_in_error(self):
        self.fail_login = True
        client = self.client()
        for _ in range(2):
            with self.assertRaises(UntisError) as caught:
                await client.exams(date(2037, 11, 23), date(2037, 12, 3))
            self.assertNotIn("private-password", str(caught.exception))
        self.assertEqual(self.login_count, 1)

    async def test_redirects_are_never_followed(self):
        self.redirect = True
        with self.assertRaises(UntisError):
            await self.client().exams(date(2037, 11, 23), date(2037, 12, 3))
        self.assertEqual(len(self.requests), 1)

    async def test_invalid_range_never_sends_request(self):
        client = self.client()
        with self.assertRaises(ValueError):
            await client.timetable(date(2037, 12, 1), date(2037, 11, 1))
        self.assertEqual(self.requests, [])

    async def test_close_logs_out_only_an_authenticated_session_once(self):
        client = self.client()
        await client.exams(date(2037, 11, 23), date(2037, 12, 3))
        await client.close()
        await client.close()
        logouts = [request for request in self.requests if request.method == "POST" and json.loads(request.content)["method"] == "logout"]
        self.assertEqual(len(logouts), 1)

    async def test_unused_client_close_does_not_sign_in(self):
        await self.client().close()
        self.assertEqual(self.requests, [])

    def test_host_must_be_a_webuntis_hostname(self):
        for host in ("https://demo-school.webuntis.com", "demo-school.webuntis.com.evil.example", "demo-school.webuntis.com/path"):
            with patch.dict("os.environ", {"WEBUNTIS_HOST": host}), self.assertRaises(ValueError):
                UntisClient()

    def test_partial_webuntis_credentials_are_rejected(self):
        with patch.dict("os.environ", {"WEBUNTIS_PASSWORD": ""}), self.assertRaises(ValueError):
            UntisClient()

    async def test_moodle_credentials_are_never_sent_to_another_school(self):
        with patch.dict("os.environ", {
            "WEBUNTIS_USERNAME": "", "WEBUNTIS_PASSWORD": "",
            "MOODLE_USERNAME": "moodle-user", "MOODLE_PASSWORD": "moodle-password",
        }):
            client = self.client()
            with self.assertRaises(UntisError):
                await client.exams(date(2037, 11, 23), date(2037, 12, 3))
        self.assertEqual(self.requests, [])


if __name__ == "__main__":
    unittest.main()
