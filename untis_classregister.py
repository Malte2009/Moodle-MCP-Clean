"""Read lesson-specific teaching content from the signed-in student's WebUntis calendar."""

from datetime import datetime, timedelta

from untis import _date, _label, _names, _time
from untis_client import UntisError


_ENDPOINT = "/WebUntis/api/rest/view/v2/calendar-entry/detail"
_MAX_RANGE_DAYS = 31


def _entry_time(value):
    if not isinstance(value, str):
        return None, "Unknown"
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None, "Unknown"
    return parsed.date(), parsed.strftime("%H:%M")


def _teaching_entries(payload):
    entries = payload.get("calendarEntries")
    if not isinstance(entries, list) or not all(isinstance(item, dict) for item in entries):
        raise UntisError("webuntis_invalid_response", "WebUntis returned invalid lesson-content data.")

    for lesson in entries:
        singles = lesson.get("singleEntries")
        if singles is not None and (
            not isinstance(singles, list) or not all(isinstance(item, dict) for item in singles)
        ):
            raise UntisError("webuntis_invalid_response", "WebUntis returned invalid lesson-period data.")
        detailed = [
            item for item in singles or [] if _label(item.get("teachingContent"))
        ]
        if detailed:
            for period in detailed:
                yield lesson, period
        elif _label(lesson.get("teachingContent")):
            yield lesson, lesson


async def read_class_register(service, start_date: str | None = None, end_date: str | None = None) -> str:
    """Read teachingContent for the student's own timetable; default to this school week."""
    start, end = service._range(start_date, end_date, homework=True)
    if (end - start).days + 1 > _MAX_RANGE_DAYS:
        raise ValueError("Choose a class-register date range of at most 31 days.")

    client = service.client

    async def operation():
        headers = await client._bearer_headers()
        teaching = []
        day = start
        while day <= end:
            payload = await client._request(
                "GET",
                _ENDPOINT,
                headers=headers,
                params={
                    "elementId": client._session["personId"],
                    "elementType": 5,
                    "startDateTime": f"{day.isoformat()}T00:00:00",
                    "endDateTime": f"{day.isoformat()}T23:59:59",
                    "homeworkOption": "DUE",
                },
            )
            if not isinstance(payload, dict):
                raise UntisError("webuntis_invalid_response", "WebUntis returned invalid lesson-content data.")
            for lesson, period in _teaching_entries(payload):
                period_day, start_time = _entry_time(period.get("startDateTime"))
                _, end_time = _entry_time(period.get("endDateTime"))
                lesson_day, _ = _entry_time(lesson.get("startDateTime"))
                period_day = period_day or lesson_day or day
                if period_day != day:
                    continue
                subject = _names(lesson.get("subject"), missing="Subject unavailable")
                teacher = _names(lesson.get("teachers"), teacher=True, missing="Teacher unavailable")
                title = f"## {period_day} · {start_time}–{end_time} · {subject}"
                if teacher != "Teacher unavailable":
                    title += f" · {teacher}"
                body = service._body(period["teachingContent"])
                teaching.append((period_day, start_time, title, body or _label(period["teachingContent"])))
            day += timedelta(days=1)
        return teaching

    try:
        rows = await client._read(operation)
    except UntisError as error:
        if error.code == "webuntis_access_denied":
            raise UntisError(
                error.code,
                "WebUntis denied access to class-register teaching content for this student account.",
            ) from None
        raise

    lines = ["# My lesson contents", "", f"{start}–{end} · Dates and times in Europe/Berlin", ""]
    rows.sort(key=lambda row: (row[0], row[1]))
    for _, _, title, content in rows:
        lines.extend([title, "", content, ""])
    if not rows:
        lines.append("No lesson contents were reported in this range.")
    lines.extend(["", service._source()])
    return "\n".join(lines)
