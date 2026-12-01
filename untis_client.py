"""Read the signed-in student's WebUntis timetable, exams and homework."""

import asyncio
import base64
import os
import re
from datetime import date, datetime, timedelta
from urllib.parse import urlencode

import httpx


class UntisError(RuntimeError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")


def _date_range(start: date, end: date) -> dict[str, int]:
    if not isinstance(start, date) or not isinstance(end, date) or isinstance(start, datetime) or isinstance(end, datetime):
        raise ValueError("WebUntis ranges require calendar dates.")
    if end < start or (end - start).days > 365:
        raise ValueError("WebUntis ranges must be ordered and contain at most 366 days.")
    return {"startDate": int(start.strftime("%Y%m%d")), "endDate": int(end.strftime("%Y%m%d"))}


def _integer(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _period_identity(period: dict, lesson_number_field: str) -> tuple[int, int, int, int] | None:
    values = (
        _integer(period.get("date")),
        _integer(period.get("startTime")),
        _integer(period.get("endTime")),
        _integer(period.get(lesson_number_field)),
    )
    return values if all(value is not None for value in values) else None


def _needs_teacher_enrichment(period: dict) -> bool:
    teachers = period.get("te", period.get("teachers"))
    if not isinstance(teachers, list) or not teachers:
        return True
    for teacher in teachers:
        if isinstance(teacher, str) and teacher.strip():
            continue
        if isinstance(teacher, dict):
            teacher = teacher.get("element", teacher)
            if isinstance(teacher, dict) and any(
                isinstance(teacher.get(key), str) and teacher[key].strip()
                for key in ("name", "longname", "longName", "displayname")
            ):
                continue
        return True
    return False


def _display_name(element: dict | None) -> str | None:
    if not isinstance(element, dict):
        return None
    for key in ("longname", "longName", "displayname", "name"):
        value = element.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _weekly_teachers(period: dict, elements: dict[str, dict]) -> list[dict]:
    teachers = []
    for reference in period.get("elements", []):
        if not isinstance(reference, dict) or reference.get("type") != 2 or reference.get("missing") is True:
            continue
        teacher_id = reference.get("id")
        current = elements.get(str(teacher_id)) if teacher_id is not None else None
        name = _display_name(current)
        if teacher_id is None and name is None:
            continue
        teacher = {"id": teacher_id} if teacher_id is not None else {}
        if name:
            teacher["name"] = name
        original_id = reference.get("orgId")
        if original_id is not None and str(original_id) != str(teacher_id):
            original_name = _display_name(elements.get(str(original_id)))
            if original_name:
                teacher["orgname"] = original_name
        teachers.append(teacher)
    return teachers


def _merge_teacher_data(existing, enriched: list[dict]) -> list[dict]:
    if not isinstance(existing, list) or not existing:
        return enriched

    merged = []
    existing_ids = set()
    existing_names = set()
    for item in existing:
        element = item.get("element", item) if isinstance(item, dict) else item
        if isinstance(element, dict):
            normalized = dict(element)
        elif isinstance(element, str) and element.strip():
            normalized = {"name": element.strip()}
        elif isinstance(element, (int, float)) and not isinstance(element, bool):
            normalized = {"id": element}
        else:
            continue
        if normalized.get("id") is not None:
            existing_ids.add(str(normalized["id"]))
        name = _display_name(normalized)
        if name:
            existing_names.add(name)
        merged.append(normalized)

    has_existing_names = bool(existing_names)
    for teacher in enriched:
        teacher_id = teacher.get("id")
        name = _display_name(teacher)
        match = next((item for item in merged if teacher_id is not None and str(item.get("id")) == str(teacher_id)), None)
        if match is not None:
            if name and not any(match.get(key) for key in ("longname", "longName", "displayname")):
                match["longname"] = name
                existing_names.add(name)
            if teacher.get("orgname") and not match.get("orgname"):
                match["orgname"] = teacher["orgname"]
            continue
        if name:
            if name in existing_names:
                continue
            merged.append(dict(teacher))
            existing_names.add(name)
            if teacher_id is not None:
                existing_ids.add(str(teacher_id))
        elif not has_existing_names and teacher_id is not None and str(teacher_id) not in existing_ids:
            merged.append(dict(teacher))
            existing_ids.add(str(teacher_id))
    return merged


class UntisClient:
    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None):
        host = os.environ.get("WEBUNTIS_HOST", "")
        if not re.fullmatch(r"[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)*\.webuntis\.com", host):
            raise ValueError("WEBUNTIS_HOST must be a WebUntis hostname without a scheme or path.")
        self.base_url = f"https://{host}"
        self.school = os.environ.get("WEBUNTIS_SCHOOL", "")
        if not self.school or any(ord(character) < 32 for character in self.school):
            raise ValueError("WEBUNTIS_SCHOOL must contain the school's WebUntis identifier.")
        username = os.environ.get("WEBUNTIS_USERNAME", "")
        password = os.environ.get("WEBUNTIS_PASSWORD", "")
        if bool(username) != bool(password):
            raise ValueError("Set both WEBUNTIS_USERNAME and WEBUNTIS_PASSWORD together.")
        self._username = username
        self._password = password
        self.source_url = self.base_url + "/WebUntis/?" + urlencode({"school": self.school})
        self._client = httpx.AsyncClient(
            base_url=self.base_url, timeout=30, follow_redirects=False, trust_env=False,
            headers={"X-Requested-With": "XMLHttpRequest"}, transport=transport,
        )
        self._session = None
        self._failure = None
        self._lock = asyncio.Lock()

    async def _response(self, method: str, path: str, **kwargs):
        try:
            response = await self._client.request(method, path, **kwargs)
        except httpx.HTTPError:
            raise UntisError("webuntis_unavailable", "WebUntis could not be reached.") from None
        if response.status_code in {401, 302, 303}:
            raise UntisError("webuntis_login_required", "The WebUntis session has expired.")
        if response.status_code == 403:
            raise UntisError("webuntis_access_denied", "WebUntis did not permit this reading operation.")
        if response.status_code != 200:
            raise UntisError("webuntis_read_failed", "WebUntis could not complete the reading operation.")
        return response

    async def _bearer_headers(self) -> dict[str, str]:
        """Exchange the current student's session cookie for a browser API token."""
        response = await self._response("GET", "/WebUntis/api/token/new")
        token = response.text.strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", token):
            raise UntisError("webuntis_invalid_response", "WebUntis did not provide a browser API token.")
        return {"Authorization": f"Bearer {token}"}

    async def _request(self, method: str, path: str, **kwargs):
        response = await self._response(method, path, **kwargs)
        try:
            value = response.json()
        except ValueError:
            raise UntisError("webuntis_invalid_response", "WebUntis returned an unexpected response.") from None
        if not isinstance(value, dict):
            raise UntisError("webuntis_invalid_response", "WebUntis returned an unexpected response.")
        return value

    async def _rpc(self, method: str, params: dict):
        value = await self._request("POST", "/WebUntis/jsonrpc.do", params={"school": self.school}, json={
            "id": "student-mcp", "method": method, "params": params, "jsonrpc": "2.0",
        })
        error = value.get("error")
        if error:
            code = error.get("code") if isinstance(error, dict) else None
            if code == -8520:
                raise UntisError("webuntis_login_required", "The WebUntis session has expired.")
            raise UntisError("webuntis_read_failed", "WebUntis rejected the reading operation.")
        if "result" not in value:
            raise UntisError("webuntis_invalid_response", "WebUntis did not return the expected result.")
        return value["result"]

    async def _login(self):
        if self._failure:
            raise self._failure
        try:
            if not self._username or not self._password:
                raise UntisError("webuntis_login_required", "Set the WebUntis or Moodle username and password in the private environment file.")
            result = await self._rpc("authenticate", {"user": self._username, "password": self._password, "client": "student-mcp"})
            if not isinstance(result, dict) or not isinstance(result.get("sessionId"), str) or not result["sessionId"]:
                raise UntisError("webuntis_login_required", "WebUntis rejected the credentials or requires another sign-in method.")
            if not isinstance(result.get("personId"), int) or result["personId"] <= 0 or result.get("personType") != 5:
                raise UntisError("webuntis_login_required", "The WebUntis account did not identify a student.")
            self._session = result
            self._client.cookies.set("JSESSIONID", result["sessionId"], domain=self._client.base_url.host, path="/WebUntis")
            school_cookie = "_" + base64.b64encode(self.school.encode()).decode("ascii")
            self._client.cookies.set("schoolname", school_cookie, domain=self._client.base_url.host, path="/WebUntis")
        except UntisError as error:
            if error.code in {"webuntis_login_required", "webuntis_read_failed"}:
                self._failure = UntisError("webuntis_login_required", "WebUntis sign-in failed. Check the credentials and restart the service.")
                raise self._failure from None
            raise

    async def _read(self, operation):
        async with self._lock:
            if self._failure:
                raise self._failure
            if self._session is None:
                await self._login()
            try:
                return await operation()
            except UntisError as error:
                if error.code != "webuntis_login_required":
                    raise
            self._session = None
            await self._login()
            try:
                return await operation()
            except UntisError as error:
                if error.code == "webuntis_login_required":
                    self._failure = error
                raise

    async def timetable(self, start: date, end: date) -> list[dict]:
        dates = _date_range(start, end)

        async def weekly_periods(week_start: date):
            value = await self._request(
                "GET",
                "/WebUntis/api/public/timetable/weekly/data",
                params={
                    "elementType": self._session["personType"],
                    "elementId": self._session["personId"],
                    "date": week_start.isoformat(),
                    "formatId": 1,
                },
            )
            envelope = value.get("data")
            if not isinstance(envelope, dict) or envelope.get("error"):
                raise UntisError("webuntis_read_failed", "The optional weekly teacher details were unavailable.")
            result = envelope.get("result")
            data = result.get("data") if isinstance(result, dict) else None
            if not isinstance(data, dict):
                raise UntisError("webuntis_invalid_response", "WebUntis returned invalid weekly teacher details.")
            element_periods = data.get("elementPeriods")
            if not isinstance(element_periods, dict):
                raise UntisError("webuntis_invalid_response", "WebUntis returned invalid weekly teacher details.")
            periods = element_periods.get(str(self._session["personId"]))
            if periods is None:
                periods = element_periods.get(self._session["personId"])
            if not isinstance(periods, list) or not all(isinstance(item, dict) for item in periods):
                raise UntisError("webuntis_invalid_response", "WebUntis returned invalid weekly teacher details.")
            elements = data.get("elements", [])
            if not isinstance(elements, list) or not all(isinstance(item, dict) for item in elements):
                raise UntisError("webuntis_invalid_response", "WebUntis returned invalid weekly teacher details.")
            teacher_elements = {
                str(item["id"]): item for item in elements
                if item.get("type") == 2 and item.get("id") is not None
            }
            return periods, teacher_elements

        async def enrich_missing_teachers(rows):
            by_week = {}
            legacy_counts = {}
            for row in rows:
                identity = _period_identity(row, "lsnumber")
                if identity is None:
                    continue
                legacy_counts[identity] = legacy_counts.get(identity, 0) + 1
                if not _needs_teacher_enrichment(row):
                    continue
                try:
                    day = datetime.strptime(str(identity[0]), "%Y%m%d").date()
                except ValueError:
                    continue
                week_start = day - timedelta(days=day.weekday())
                by_week.setdefault(week_start, []).append((row, identity))

            for week_start, week_rows in by_week.items():
                try:
                    periods, elements = await weekly_periods(week_start)
                except UntisError:
                    continue
                weekly_matches = {}
                for period in periods:
                    identity = _period_identity(period, "lessonNumber")
                    if identity is not None:
                        weekly_matches.setdefault(identity, []).append(period)
                for row, identity in week_rows:
                    matches = weekly_matches.get(identity, [])
                    if legacy_counts[identity] != 1 or len(matches) != 1:
                        continue
                    teachers = _weekly_teachers(matches[0], elements)
                    if teachers:
                        existing = row.get("te", row.get("teachers"))
                        row["te"] = _merge_teacher_data(existing, teachers)

        async def operation():
            options = {
                "element": {"id": self._session["personId"], "type": self._session["personType"]},
                **dates, "showLsText": True, "showStudentgroup": True, "showLsNumber": True,
                "showSubstText": True, "showInfo": True, "showBooking": True,
                "klasseFields": ["id", "name", "longname"], "roomFields": ["id", "name", "longname"],
                "subjectFields": ["id", "name", "longname"], "teacherFields": ["id", "name", "longname"],
            }
            result = await self._rpc("getTimetable", {"options": options})
            if not isinstance(result, list) or not all(isinstance(item, dict) for item in result):
                raise UntisError("webuntis_invalid_response", "The personal timetable was unavailable.")
            await enrich_missing_teachers(result)
            return result

        return await self._read(operation)

    async def _rest(self, path: str, dates: dict, key: str, **params):
        value = await self._request("GET", path, params={**dates, **params})
        data = value.get("data")
        if not isinstance(data, dict) or key not in data:
            raise UntisError("webuntis_invalid_response", "WebUntis did not return the expected student data.")
        return data

    async def exams(self, start: date, end: date) -> list[dict]:
        dates = _date_range(start, end)

        async def operation():
            data = await self._rest("/WebUntis/api/exams", dates, "exams", klasseId=-1, withGrades="false")
            rows = data["exams"]
            if not isinstance(rows, list) or not all(isinstance(item, dict) for item in rows):
                raise UntisError("webuntis_invalid_response", "The exam list was unavailable.")
            own_id = self._session["personId"]
            result = []
            for row in rows:
                students = row.get("assignedStudents")
                if not isinstance(students, list):
                    raise UntisError("webuntis_invalid_response", "WebUntis did not identify the exam participants.")
                if any(isinstance(student, dict) and student.get("id") == own_id for student in students):
                    result.append({key: value for key, value in row.items() if key not in {"assignedStudents", "grade"}})
            return result

        return await self._read(operation)

    async def homework(self, start: date, end: date) -> dict:
        dates = _date_range(start, end)

        async def operation():
            data = await self._rest("/WebUntis/api/homeworks/lessons", dates, "homeworks")
            if not isinstance(data["homeworks"], list) or not all(isinstance(item, dict) for item in data["homeworks"]):
                raise UntisError("webuntis_invalid_response", "The homework list was unavailable.")
            return data

        return await self._read(operation)

    async def close(self):
        async with self._lock:
            if self._client.is_closed:
                return
            try:
                if self._session is not None:
                    try:
                        await self._rpc("logout", {})
                    except UntisError:
                        pass
            finally:
                self._session = None
                await self._client.aclose()
