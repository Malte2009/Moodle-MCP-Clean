"""Render a student's WebUntis timetable, homework, and exams as Markdown."""

from datetime import date, datetime, timedelta
import re
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from markdownify import markdownify


def _label(value) -> str:
    text = BeautifulSoup(str(value or ""), "html.parser").get_text(" ", strip=True)
    return re.sub(r"([\\`\[\]|])", r"\\\1", " ".join(text.split()))


def _date(value) -> date | None:
    if isinstance(value, bool) or value is None or value == "":
        return None
    text = str(value)
    try:
        if re.fullmatch(r"\d{8}", text):
            return datetime.strptime(text, "%Y%m%d").date()
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            return date.fromisoformat(text)
    except ValueError:
        pass
    return None


def _time(value) -> str:
    if isinstance(value, bool) or value is None:
        return "Unknown"
    text = str(value)
    if text.isdigit() and len(text) <= 4:
        hour, minute = divmod(int(text), 100)
        if hour < 24 and minute < 60:
            return f"{hour:02}:{minute:02}"
    return "Unknown"


def _names(values, *, room=False, teacher=False, missing="Unknown") -> str:
    if isinstance(values, str):
        return _label(values) or missing
    if values is None:
        values = []
    elif not isinstance(values, (list, tuple)):
        values = [values]
    names = []
    for value in values or []:
        item = value.get("element", value) if isinstance(value, dict) else value
        if isinstance(item, dict):
            code = item.get("name")
            description = item.get("longname") or item.get("longName") or item.get("displayname")
            item = description or code
            if room and code:
                item = f"{code} ({description})" if description and description != code else code
            if item is None:
                identifier = value.get("id") if isinstance(value, dict) else None
                if teacher and identifier is not None and not isinstance(identifier, bool):
                    item = f"Teacher ID {identifier}"
        elif teacher and isinstance(item, (int, float)) and not isinstance(item, bool):
            item = f"Teacher ID {item}"
        if item:
            label = _label(item)
            if label:
                names.append(label)
    return ", ".join(dict.fromkeys(names)) or missing


def _elements(values):
    if values is None:
        return []
    return values if isinstance(values, (list, tuple)) else [values]


def _changed(lesson) -> bool:
    flags = lesson.get("is") or {}
    return bool(
        lesson.get("code") in {"cancelled", "irregular"}
        or lesson.get("cellState") in {"SUBSTITUTION", "ROOMSUBSTITUTION"}
        or flags.get("substitution") or flags.get("roomSubstitution")
        or lesson.get("substText")
        or any(
            item.get("orgname") and item.get("orgname") != item.get("name")
            for item in _elements(lesson.get("ro")) + _elements(lesson.get("te"))
            if isinstance(item, dict)
        )
    )


def _within_range(value, start: date, end: date) -> bool:
    parsed = _date(value)
    return parsed is not None and start <= parsed <= end


class WebUntis:
    def __init__(self, client):
        self.client = client

    @staticmethod
    def _range(start_date, end_date, *, homework=False, days=7):
        today = datetime.now(ZoneInfo("Europe/Berlin")).date()
        start = _date(start_date) if start_date is not None else today
        if homework and start_date is None:
            start -= timedelta(days=start.weekday())
        end = _date(end_date)
        if end_date is None and start is not None:
            end = start + timedelta(days=days - 1)
        for value in (start_date, end_date):
            if value is not None and (not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)):
                raise ValueError("Use ISO dates in YYYY-MM-DD format.")
        if start is None or end is None or end < start or (end - start).days >= 366:
            raise ValueError("Choose an ordered date range of at most 366 days.")
        return start, end

    def _source(self):
        return f"[Open WebUntis]({getattr(self.client, 'source_url', 'https://webuntis.com/')})"

    async def read_timetable(self, start_date: str | None = None, end_date: str | None = None, changes_only: bool = False) -> str:
        """Read a date range, defaulting to today and the following six days."""
        start, end = self._range(start_date, end_date)
        lessons = await self.client.timetable(start, end)
        if not isinstance(lessons, list):
            raise ValueError("WebUntis returned an invalid timetable.")
        rows = [
            lesson for lesson in lessons
            if _within_range(lesson.get("date"), start, end)
            and (not changes_only or _changed(lesson))
        ]
        rows.sort(key=lambda row: (str(row["date"]), int(row.get("startTime") or 0), int(row.get("endTime") or 0)))
        lines = ["# My timetable", "", f"{start}–{end} · Times in Europe/Berlin", ""]
        previous_day = None
        for lesson in rows:
            day = _date(lesson["date"])
            if day != previous_day:
                lines.extend([f"## {day}", "", "| Time | Subject | Teacher | Room | Notes |", "| --- | --- | --- | --- | --- |"])
                previous_day = day
            notes = []
            if lesson.get("code") == "cancelled":
                notes.append("**Cancelled**")
            elif _changed(lesson):
                notes.append("**Changed**")
            for key in ("substText", "info", "lstext", "lessonText", "periodText", "periodInfo", "bkText", "bkRemark"):
                if lesson.get(key):
                    notes.append(_label(lesson[key]))
            for key, kind in (("ro", "Room"), ("te", "Teacher")):
                for item in _elements(lesson.get(key)):
                    if not isinstance(item, dict):
                        continue
                    if item.get("orgname") and item["orgname"] != item.get("name"):
                        notes.append(f"{kind}: {_label(item['orgname'])} → {_label(item.get('name'))}")
            cells = [
                f"{_time(lesson.get('startTime'))}–{_time(lesson.get('endTime'))}",
                _names(lesson.get("su", lesson.get("subjects"))),
                _names(lesson.get("te", lesson.get("teachers")), teacher=True, missing="Not provided by WebUntis"),
                _names(lesson.get("ro", lesson.get("rooms")), room=True),
                " · ".join(dict.fromkeys(notes)) or "—",
            ]
            lines.append("| " + " | ".join(cells) + " |")
        if not rows:
            lines.append("No timetable changes were reported in this range." if changes_only else "No lessons were reported in this range.")
        lines.extend(["", self._source()])
        return "\n".join(lines)

    async def list_exams(self, start_date: str | None = None, end_date: str | None = None) -> str:
        """List the student's exams, defaulting to the next 30 days."""
        start, end = self._range(start_date, end_date, days=30)
        exams = await self.client.exams(start, end)
        if not isinstance(exams, list):
            raise ValueError("WebUntis returned an invalid exam list.")
        rows = [row for row in exams if _within_range(row.get("examDate"), start, end)]
        rows.sort(key=lambda row: (str(row["examDate"]), int(row.get("startTime") or 0)))
        lines = ["# My exams", "", f"{start}–{end} · Times in Europe/Berlin", ""]
        for row in rows:
            lines.extend([f"## {_date(row['examDate'])} · {_label(row.get('subject')) or 'Subject unavailable'}", "", f"{_time(row.get('startTime'))}–{_time(row.get('endTime'))} · {_label(row.get('name')) or 'Exam'}", "", f"Room: {_names(row.get('rooms'), room=True)}", f"Teacher: {_names(row.get('teachers'))}"])
            if row.get("examType"):
                lines.append(f"Type: {_label(row['examType'])}")
            if row.get("text"):
                lines.extend(["", self._body(row["text"])])
            lines.append("")
        if not rows:
            lines.append("No exams were reported in this range.")
        lines.extend(["", self._source()])
        return "\n".join(lines)

    @staticmethod
    def _body(value):
        document = BeautifulSoup(str(value or ""), "html.parser")
        for tag in document.select("script, style, iframe, form"):
            tag.decompose()
        return markdownify(str(document), heading_style="ATX", bullets="-").strip()

    async def list_homework(self, start_date: str | None = None, end_date: str | None = None, open_only: bool = False) -> str:
        """List homework by due date, defaulting to the current Monday–Sunday."""
        start, end = self._range(start_date, end_date, homework=True)
        # Include the preceding week before applying the exact due-date filter.
        cursor = start - timedelta(days=7)
        homework, lessons, teachers, records = {}, {}, {}, []
        while cursor <= end:
            last = min(cursor + timedelta(days=27), end)
            result = await self.client.homework(cursor, last)
            if not isinstance(result, dict) or not isinstance(result.get("homeworks"), list):
                raise ValueError("WebUntis returned invalid homework data.")
            lessons.update((row["id"], row) for row in result.get("lessons", []) if "id" in row)
            teachers.update((row["id"], row) for row in result.get("teachers", []) if "id" in row)
            records.extend(result.get("records", []))
            for row in result["homeworks"]:
                identity = row.get("id") or (row.get("lessonId"), row.get("date"), row.get("dueDate"), row.get("text"))
                homework[identity] = row
            cursor = last + timedelta(days=1)
        rows = [
            row for row in homework.values()
            if _within_range(row.get("dueDate"), start, end)
            and (not open_only or row.get("completed") is False)
        ]
        rows.sort(key=lambda row: (str(row["dueDate"]), str(row.get("date", "")), str(row.get("id", ""))))
        lines = ["# My homework", "", f"Due {start}–{end} · Dates in Europe/Berlin", ""]
        for row in rows:
            subject = lessons.get(row.get("lessonId"), {}).get("subject")
            subject = _names([subject]) if isinstance(subject, dict) else _label(subject) or "Subject unavailable"
            completed = row.get("completed")
            state = {True: "Completed", False: "Open"}.get(completed, "Unknown") if isinstance(completed, bool) else "Unknown"
            lines.extend([f"## {_date(row['dueDate'])} · {subject}", "", f"Assigned: {_date(row.get('date')) or 'Unavailable'} · Status: {state}", "", self._body(row.get("text")) or "Task description unavailable."])
            if row.get("remark"):
                lines.extend(["", "Remark: " + self._body(row["remark"])])
            teacher_ids = [record.get("teacherId") for record in records if record.get("homeworkId") == row.get("id")]
            teacher_names = _names([teachers[value] for value in dict.fromkeys(teacher_ids) if value in teachers])
            if teacher_names != "Unknown":
                lines.extend(["", f"Teacher: {teacher_names}"])
            if row.get("attachments"):
                lines.extend(["", f"Attachments: {len(row['attachments'])} (open WebUntis to view)"])
            lines.append("")
        if not rows:
            lines.append("No open homework is due in this range." if open_only else "No homework is due in this range.")
        missing_dates = sum(_date(row.get("dueDate")) is None for row in homework.values())
        if missing_dates:
            lines.extend(["", f"{missing_dates} returned task(s) had an unavailable due date and could not be assigned to this range."])
        if open_only:
            unknown_status = sum(
                _within_range(row.get("dueDate"), start, end)
                and not isinstance(row.get("completed"), bool)
                for row in homework.values()
            )
            if unknown_status:
                lines.extend(["", f"Omitted {unknown_status} task(s) with unknown completion status."])
        lines.extend([
            "", "Filtered by due date. The API search also includes the preceding seven days.",
            "For a general task search, also check lesson notes (read_timetable), teaching content "
            "(read_class_register), and private messages (list_messages and read_message).",
            "", self._source(),
        ])
        return "\n".join(lines)
