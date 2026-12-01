import unittest
from datetime import date, datetime

from untis import WebUntis


class FakeClient:
    source_url = "https://demo-school.webuntis.com/WebUntis/"

    def __init__(self):
        self.calls = []
        self.lessons = []
        self.exam_rows = []
        self.homework_rows = []

    async def timetable(self, start, end):
        self.calls.append(("timetable", start, end))
        return self.lessons

    async def exams(self, start, end):
        self.calls.append(("exams", start, end))
        return self.exam_rows

    async def homework(self, start, end):
        self.calls.append(("homework", start, end))
        rows = [
            row for row in self.homework_rows
            if start <= datetime.strptime(str(row["date"]), "%Y%m%d").date() <= end
        ]
        return {"homeworks": rows, "lessons": [{"id": 8, "subject": "Sowi"}], "teachers": []}


class UntisTests(unittest.IsolatedAsyncioTestCase):
    async def test_homework_includes_previous_week_assignment_by_due_date(self):
        client = FakeClient()
        client.homework_rows = [
            {"id": 1, "date": 20371120, "dueDate": 20371124, "lessonId": 8, "text": "<p>Read chapter 3.</p>", "completed": False},
            {"id": 2, "date": 20371123, "dueDate": 20371130, "lessonId": 8, "text": "Next week", "completed": False},
            {"id": 3, "date": 20371119, "dueDate": 20371125, "lessonId": 8, "text": "Finished essay", "completed": True},
        ]
        output = await WebUntis(client).list_homework("2037-11-23", "2037-11-29", open_only=True)
        self.assertIn("Read chapter 3.", output)
        self.assertIn("2037-11-20", output)
        self.assertIn("2037-11-24", output)
        self.assertIn("Sowi", output)
        self.assertNotIn("Next week", output)
        self.assertNotIn("Finished essay", output)
        self.assertEqual(client.calls[0][1], date(2037, 11, 16))
        self.assertTrue(all((end - start).days < 28 for _, start, end in client.calls))

    async def test_homework_deduplicates_overlapping_api_results(self):
        client = FakeClient()
        async def homework(start, end):
            return {"homeworks": [{"id": 1, "date": 20371120, "dueDate": 20371124, "text": "Only once"}], "lessons": []}
        client.homework = homework
        output = await WebUntis(client).list_homework("2037-11-23", "2037-11-29")
        self.assertEqual(output.count("Only once"), 1)
        self.assertIn("Unknown", output)

    async def test_timetable_changes_and_school_times(self):
        client = FakeClient()
        client.lessons = [
            {"id": 1, "date": 20371127, "startTime": 800, "endTime": 845, "su": [{"name": "M"}], "ro": [{"name": "101"}], "te": [{"name": "DEMO"}]},
            {"id": 2, "date": 20371127, "startTime": 900, "endTime": 945, "su": [{"longname": "Sowi"}], "code": "cancelled"},
            {"id": 3, "date": 20371127, "startTime": 1000, "endTime": 1045, "su": [{"name": "E"}], "ro": [{"name": "102", "orgname": "101"}], "substText": "Room change"},
        ]
        output = await WebUntis(client).read_timetable("2037-11-27", "2037-11-27", changes_only=True)
        self.assertIn("09:00–09:45", output)
        self.assertIn("Cancelled", output)
        self.assertIn("Room change", output)
        self.assertNotIn("08:00–08:45", output)
        self.assertIn("Europe/Berlin", output)

    async def test_timetable_keeps_room_code_and_description(self):
        client = FakeClient()
        client.lessons = [{"date": 20371127, "startTime": 800, "endTime": 845, "ro": [{"name": "R303", "longname": "Übungsraum 9z"}]}]
        output = await WebUntis(client).read_timetable("2037-11-27", "2037-11-27")
        self.assertIn("R303 (Übungsraum 9z)", output)
        self.assertIn("Not provided by WebUntis", output)

    async def test_timetable_preserves_numeric_teacher_ids_when_names_are_unavailable(self):
        client = FakeClient()
        client.lessons = [{"date": 20371127, "startTime": 800, "endTime": 845, "te": [{"id": 501}]}]
        output = await WebUntis(client).read_timetable("2037-11-27", "2037-11-27")
        self.assertIn("Teacher ID 501", output)
        self.assertNotIn("Not provided by WebUntis", output)

    async def test_timetable_handles_string_and_numeric_teacher_entries(self):
        client = FakeClient()
        client.lessons = [{
            "date": 20371127, "startTime": 800, "endTime": 845,
            "te": ["TDEM", 501], "ro": [101],
        }]
        output = await WebUntis(client).read_timetable("2037-11-27", "2037-11-27")
        self.assertIn("TDEM, Teacher ID 501", output)
        self.assertIn("| 101 |", output)

    async def test_numeric_identifier_fallback_is_scoped_to_teacher_display(self):
        client = FakeClient()
        client.lessons = [{
            "date": 20371127, "startTime": 800, "endTime": 845,
            "ro": [{"id": 501}],
        }]
        output = await WebUntis(client).read_timetable("2037-11-27", "2037-11-27")
        self.assertIn("Unknown", output)
        self.assertNotIn("Teacher ID 501", output)

    async def test_timetable_shows_all_teacher_names_and_substitution_note(self):
        client = FakeClient()
        client.lessons = [{
            "date": 20371127, "startTime": 800, "endTime": 845,
            "te": [
                {"name": "Current Teacher", "orgname": "Original Teacher"},
                {"name": "Second Teacher"},
            ],
        }]
        output = await WebUntis(client).read_timetable("2037-11-27", "2037-11-27")
        self.assertIn("Current Teacher, Second Teacher", output)
        self.assertIn("Teacher: Original Teacher → Current Teacher", output)

    async def test_open_only_excludes_unknown_completion_status(self):
        client = FakeClient()
        client.homework_rows = [
            {"id": 1, "date": 20371120, "dueDate": 20371124, "text": "Unknown task"},
            {"id": 2, "date": 20371120, "dueDate": 20371124, "text": "Open task", "completed": False},
        ]
        output = await WebUntis(client).list_homework("2037-11-23", "2037-11-29", open_only=True)
        self.assertNotIn("Unknown task", output)
        self.assertIn("Open task", output)
        self.assertIn("1 task(s) with unknown completion status", output)

    async def test_exams_omit_participants_and_grades(self):
        client = FakeClient()
        client.exam_rows = [{"id": 1, "examDate": 20371202, "startTime": 1045, "endTime": 1130, "name": "Klausur", "subject": "Sowi", "rooms": ["101"], "text": "Sample exam topic", "assignedStudents": [{"displayName": "Private person"}], "grade": "2"}]
        output = await WebUntis(client).list_exams("2037-11-27", "2037-12-03")
        self.assertIn("Sowi", output)
        self.assertIn("2037-12-02", output)
        self.assertIn("Sample exam topic", output)
        self.assertNotIn("Private person", output)
        self.assertNotIn("grade", output.casefold())

    async def test_rejects_invalid_ranges_before_api_access(self):
        client = FakeClient()
        service = WebUntis(client)
        for start, end in [("2037-11-30", "2037-11-01"), ("27.11.2037", "2037-12-01"), ("2025-01-01", "2038-01-01")]:
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                await service.list_homework(start, end)
        self.assertEqual(client.calls, [])

    async def test_empty_api_results_are_explicit(self):
        client = FakeClient()
        output = await WebUntis(client).read_timetable("2037-11-28", "2037-11-29")
        self.assertIn("No lessons", output)


if __name__ == "__main__":
    unittest.main()
