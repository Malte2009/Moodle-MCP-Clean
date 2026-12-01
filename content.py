"""Read Moodle's student pages and render compact Markdown tool results."""

import os
import re
from urllib.parse import parse_qs, quote, urljoin, urlsplit

from bs4 import BeautifulSoup, NavigableString, Tag
from markdownify import markdownify


def _identifier(value: int, *, allow_zero: bool = False) -> int:
    minimum = 0 if allow_zero else 1
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError("Moodle identifiers must be valid positive integers.")
    return value


def _text(node: Tag | None) -> str:
    return node.get_text(" ", strip=True) if node else ""


def _label(value: str) -> str:
    return re.sub(r"([\\`\[\]|])", r"\\\1", " ".join(value.split()))


class Moodle:
    def __init__(self, session):
        self.session = session
        self.base_url = str(getattr(session, "base_url", os.environ.get("MOODLE_BASE_URL", "https://moodle.invalid"))).rstrip("/")

    def _url(self, path: str) -> str:
        return self.base_url + path

    def _local_path(self, href: str) -> str | None:
        target = urlsplit(urljoin(self.base_url + "/", href))
        base = urlsplit(self.base_url)
        if (target.scheme, target.netloc) != (base.scheme, base.netloc):
            return None
        prefix = base.path.rstrip("/")
        if prefix and not target.path.startswith(prefix + "/"):
            return None
        path = target.path[len(prefix):]
        return path + ("?" + target.query if target.query else "")

    def _module_id(self, href: str, module: str) -> int | None:
        local = self._local_path(href)
        if not local:
            return None
        parsed = urlsplit(local)
        if parsed.path != f"/mod/{module}/view.php":
            return None
        values = parse_qs(parsed.query).get("id", [])
        if len(values) == 1 and values[0].isdigit() and int(values[0]) > 0:
            return int(values[0])
        return None

    def _file_ref(self, href: str) -> str | None:
        resource_id = self._module_id(href, "resource")
        if resource_id is not None:
            return str(resource_id)
        local = self._local_path(href)
        if local and urlsplit(local).path.startswith("/pluginfile.php/"):
            # Moodle file authentication comes from the browser session.
            return quote(urlsplit(local).path, safe="/%:@!$&'()*+,;=-._~")
        return None

    @staticmethod
    def _soup(html: str) -> BeautifulSoup:
        return BeautifulSoup(html, "html.parser")

    @staticmethod
    def _main(soup: BeautifulSoup) -> Tag:
        main = soup.select_one("#region-main, main, [role=main]")
        if main is None:
            raise ValueError("Moodle's main content area was unavailable.")
        return main

    @staticmethod
    def _title(soup: BeautifulSoup) -> str:
        return _text(soup.select_one("h1")) or "Moodle"

    def _activity_title(self, soup: BeautifulSoup) -> str:
        header = soup.select_one(".activity-header")
        heading = header.find_previous_sibling("h2") if header else None
        return _text(heading) or self._title(soup)

    def _section_destination(self, href: str, course_id: int) -> int | None:
        local = self._local_path(href)
        if not local or urlsplit(local).path != "/course/view.php":
            return None
        query = parse_qs(urlsplit(local).query)
        numbers = query.get("section", [])
        if query.get("id") == [str(course_id)] and len(numbers) == 1 and numbers[0].isdigit():
            return int(numbers[0])
        return None

    @staticmethod
    def _section_number(section: Tag) -> int | None:
        number = section.get("data-number", "")
        if number.isdigit():
            return int(number)
        match = re.fullmatch(r"section-(\d+)", section.get("id", ""))
        return int(match.group(1)) if match else None

    def _markdown(self, node: Tag) -> str:
        fragment = self._soup(str(node))
        for math in fragment.select("mjx-container, .MathJax, math"):
            if math.parent is None:
                continue
            annotation = math.select_one('annotation[encoding="application/x-tex"]')
            if annotation:
                math.replace_with(NavigableString("\\[" + annotation.get_text() + "\\]"))
        for script in fragment.select('script[type^="math/tex"]'):
            display = "mode=display" in script.get("type", "")
            opening, closing = ("\\[", "\\]") if display else ("\\(", "\\)")
            script.replace_with(NavigableString(opening + script.get_text() + closing))
        for element in fragment.select("script, style, form, button, nav, .activity-completion, .completion-info, .accesshide, .sr-only, [aria-hidden=true]"):
            element.decompose()
        for image in fragment.select("img"):
            reference = self._file_ref(image.get("src", ""))
            if reference:
                image.replace_with(NavigableString(f"Image `{reference}` — {_label(image.get('alt', '') or 'Image')}"))
        for frame in fragment.select("iframe[src]"):
            source = frame["src"].strip()
            if source:
                # Let the link normalization below handle relative URLs and sensitive query parameters.
                link = fragment.new_tag("a", href=source)
                link.string = frame.get("title") or "Embedded content"
                frame.replace_with(link)
            else:
                frame.decompose()
        for link in fragment.select("a[href]"):
            href = link.get("href", "")
            title = _label(_text(link))
            reference = self._file_ref(href)
            if reference:
                link.replace_with(NavigableString(f"File `{reference}` — {title}"))
                continue
            for module, kind in (("page", "Page"), ("assign", "Assignment")):
                module_id = self._module_id(href, module)
                if module_id is not None:
                    link.replace_with(NavigableString(f"{kind} `{module_id}` — {title}"))
                    break
            else:
                parsed = urlsplit(urljoin(self.base_url + "/", href))
                query = parse_qs(parsed.query)
                if (parsed.scheme not in ("https", "http") or not parsed.hostname or parsed.username or parsed.password
                        or any(key.lower() in {"sesskey", "token", "wstoken", "password"} for key in query)
                        or "/login/" in parsed.path):
                    link.unwrap()
                else:
                    link["href"] = parsed.geturl()
        result = markdownify(str(fragment), heading_style="ATX", bullets="-", escape_underscores=False)
        return re.sub(r"\n{3,}", "\n\n", result).strip()

    async def _courses(self) -> list[tuple[int, str]]:
        courses = {}
        path = "/my/courses.php"
        seen = set()
        while path:
            if path in seen or len(seen) >= 100:
                raise ValueError("Moodle course pagination did not complete.")
            seen.add(path)
            soup = self._soup(await self.session.html(path))
            main = self._main(soup)
            cards = main.select(".dashboard-card, .coursebox, .course-info-container, [data-region=course-content]")
            containers = cards or [main]
            for container in containers:
                for link in container.select("a[href]"):
                    local = self._local_path(link["href"])
                    if not local or urlsplit(local).path != "/course/view.php":
                        continue
                    ids = parse_qs(urlsplit(local).query).get("id", [])
                    if len(ids) == 1 and ids[0].isdigit() and int(ids[0]) > 0:
                        full_title = link.select_one(".multiline .visually-hidden, .multiline .sr-only")
                        label = _text(full_title or link).removeprefix("Kursname ").removeprefix("Course name ")
                        if label:
                            courses[int(ids[0])] = label
            next_link = main.select_one('a[rel=next], .pagination a[aria-label="Next"], .pagination a[aria-label="Nächste Seite"]')
            # The JavaScript overview uses "#" for its pager even after rendering all courses.
            href = next_link.get("href", "") if next_link else ""
            path = self._local_path(href) if href and not href.startswith("#") else None
            if path and urlsplit(path).path != "/my/courses.php":
                raise ValueError("Unexpected Moodle course pagination destination.")
        return list(courses.items())

    async def list_courses(self) -> str:
        courses = await self._courses()
        lines = ["# My courses", ""]
        lines.extend(f"- `{course_id}` [{_label(title)}]({self._url(f'/course/view.php?id={course_id}')})" for course_id, title in courses)
        if not courses:
            lines.append("No enrolled courses were displayed by Moodle.")
        return "\n".join(lines)

    async def read_course(self, course_id: int) -> str:
        course_id = _identifier(course_id)
        path = f"/course/view.php?id={course_id}"
        soup = self._soup(await self.session.html(path))
        main = self._main(soup)
        sections = {}
        for option in main.select("select option[value]"):
            number = self._section_destination(option["value"], course_id)
            if number is not None:
                sections[number] = _text(option)
        tabs = main.select_one("#tabs-tree-start, .tabs-tree, .tabs-tree-start")
        if tabs:
            for link in tabs.select("a[href]"):
                number = self._section_destination(link["href"], course_id)
                if number is not None:
                    sections[number] = _text(link)
        if not sections:
            for section in main.select(".course-content .section, .course-content [id^=section-]"):
                number = self._section_number(section)
                if number is not None:
                    heading = section.select_one(".sectionname, .section-title, h2, h3")
                    sections[number] = _text(heading) or f"Section {number}"
        if not sections:
            raise ValueError("Moodle's course section outline could not be identified.")
        lines = [f"# {_label(self._title(soup))}", "", f"[Open course]({self._url(path)})", ""]
        lines.extend(f"- `{course_id}/{number}` {_label(title)}" for number, title in sections.items())
        return "\n".join(lines)

    async def read_section(self, course_id: int, section: int) -> str:
        course_id = _identifier(course_id)
        section = _identifier(section, allow_zero=True)
        path = f"/course/view.php?id={course_id}&section={section}"
        soup = self._soup(await self.session.html(path))
        main = self._main(soup)
        content = main.select_one(f'#section-{section}, .section[data-number="{section}"]')
        if content is None:
            raise ValueError("The requested Moodle section was unavailable.")
        heading = content.select_one(".sectionname, .section-title")
        title = _text(heading)
        if heading:
            heading.decompose()
        if not title:
            tabs = main.select_one("#tabs-tree-start, .tabs-tree, .tabs-tree-start")
            for link in tabs.select("a[href]") if tabs else []:
                local = self._local_path(link["href"])
                query = parse_qs(urlsplit(local).query) if local else {}
                if query.get("id") == [str(course_id)] and query.get("section") == [str(section)]:
                    title = _text(link)
        title = title or f"Section {section}"
        for nested in content.select(".section[id^=section-], .section[data-number]"):
            number = self._section_number(nested)
            if number is not None and nested.parent is not None:
                name = _text(nested.select_one(".sectionname, .section-title, h2, h3")) or f"Section {number}"
                nested.replace_with(NavigableString(f"Section `{course_id}/{number}` — {_label(name)}"))
        for link in content.select("a[href]"):
            folder_id = self._module_id(link["href"], "folder")
            if folder_id is None:
                continue
            container = soup.new_tag("div")
            label = soup.new_tag("p")
            label.string = "Folder — " + _text(link)
            container.append(label)
            activity = link.find_parent(class_=re.compile(r"\b(activity|modtype_folder)\b"))
            inline_tree = activity.select_one(".foldertree") if activity else None
            if inline_tree is None:
                folder_soup = self._soup(await self.session.html(f"/mod/folder/view.php?id={folder_id}"))
                tree = self._main(folder_soup).select_one(".foldertree")
                if tree:
                    container.append(tree)
                else:
                    unavailable = soup.new_tag("p")
                    unavailable.string = "Folder file list unavailable."
                    container.append(unavailable)
            link.replace_with(container)
        headings = content.find_all(re.compile(r"^h[1-6]$"))
        if headings:
            minimum = min(int(item.name[1]) for item in headings)
            for item in headings:
                item.name = f"h{min(6, int(item.name[1]) - minimum + 2)}"
        content.name = "div"
        return f"# {_label(title)}\n\n{self._markdown(content)}\n\n[Open section]({self._url(path)})"

    async def read_page(self, page_id: int) -> str:
        page_id = _identifier(page_id)
        path = f"/mod/page/view.php?id={page_id}"
        soup = self._soup(await self.session.html(path))
        main = self._main(soup)
        body = main.select_one(".generalbox .no-overflow, .generalbox, .page-content")
        if body is None:
            raise ValueError("Moodle's page text was unavailable.")
        return f"# {_label(self._activity_title(soup))}\n\n{self._markdown(body)}\n\n[Open page]({self._url(path)})"

    @staticmethod
    def _value(node: Tag) -> str:
        time = node.select_one("time[datetime]")
        if time:
            return time["datetime"]
        value = _text(node)
        return "Not set" if value in {"", "-", "—"} else value

    def _fields(self, main: Tag, *, include_tables: bool = True) -> dict[str, str]:
        fields = {}
        for row in main.select("tr") if include_tables else []:
            cells = row.find_all(["th", "td"], recursive=False)
            if len(cells) == 2:
                fields[_text(cells[0]).strip(":").casefold()] = self._value(cells[1])
        for label in main.select(
            "[data-region=activity-dates] strong, .activity-dates strong, "
            "[data-region=activity-dates] .date-item-label, .activity-dates .date-item-label"
        ):
            copy = self._soup(str(label.parent))
            first = copy.select_one("strong, .date-item-label")
            if first:
                first.decompose()
            fields[_text(label).strip(":").casefold()] = self._value(copy)
        return fields

    @staticmethod
    def _field(fields: dict[str, str], labels: tuple[str, ...]) -> str:
        for label in labels:
            if label in fields:
                return fields[label]
        return "Unavailable"

    @staticmethod
    def _submission_status(raw_status: str, status_node: Tag | None = None) -> str:
        folded = raw_status.casefold()
        status = "Unknown"
        if "draft" in folded or "entwurf" in folded:
            status = "Draft"
        elif any(text in folded for text in (
            "no submission", "no submissions have been made", "no assignments have been submitted",
            "keine abgabe", "nothing has been submitted", "nicht abgegeben", "nichts abgegeben",
            "bisher wurden keine aufgaben abgegeben", "no attempt",
        )):
            status = "Not submitted"
        elif "submitted for grading" in folded or "zur bewertung abgegeben" in folded or "zur bewertung eingereicht" in folded:
            status = "Submitted"
        if status_node:
            if "submissionstatusdraft" in status_node.get("class", []):
                status = "Draft"
            elif "submissionstatussubmitted" in status_node.get("class", []):
                status = "Submitted"
        return status

    def _assignment_overview(self, main: Tag) -> dict[int, dict[str, str]]:
        """Read values only from columns whose table headings identify their meaning."""
        aliases = {
            "opens": {
                "opens", "opened", "open date", "opening date", "available from",
                "allow submissions from", "abgabebeginn", "geöffnet", "öffnungsdatum",
            },
            "due": {"due", "due date", "fällig", "fälligkeitsdatum", "abgabetermin"},
            "status": {"submission status", "abgabestatus", "status der abgabe"},
        }
        values_by_assignment = {}
        for table in main.select("table"):
            header_row = table.select_one("thead tr")
            if header_row is None:
                header_row = next(
                    (row for row in table.select("tr") if row.find_all("th", recursive=False)),
                    None,
                )
            if header_row is None:
                continue
            headings = [
                re.sub(r"\s+", " ", _text(cell).strip(":").casefold())
                for cell in header_row.find_all(["th", "td"], recursive=False)
            ]
            columns = {
                field: next((index for index, heading in enumerate(headings) if heading in labels), None)
                for field, labels in aliases.items()
            }
            if all(index is None for index in columns.values()):
                continue

            rows = table.select("tbody tr") or [
                row for row in table.select("tr") if row is not header_row and row.find("td", recursive=False)
            ]
            for row in rows:
                links = {
                    assignment_id
                    for link in row.select("a[href]")
                    if (assignment_id := self._module_id(link["href"], "assign")) is not None
                }
                if len(links) != 1:
                    continue
                cells = row.find_all(["th", "td"], recursive=False)
                fields = values_by_assignment.setdefault(links.pop(), {})
                for field, index in columns.items():
                    if index is not None and index < len(cells):
                        fields[field] = self._value(cells[index])
        return values_by_assignment

    async def _assignment(self, assignment_id: int) -> dict:
        path = f"/mod/assign/view.php?id={assignment_id}"
        soup = self._soup(await self.session.html(path))
        main = self._main(soup)
        submission = main.select_one(".submissionstatustable")
        fields = self._fields(submission) if submission else {}
        fields.update(self._fields(soup, include_tables=False))
        raw_status = self._field(fields, ("submission status", "abgabestatus"))
        status_node = submission.select_one(".submissionstatus, .submissionstatusdraft, .submissionstatussubmitted, .submissionstatusnew") if submission else None
        if status_node:
            raw_status = _text(status_node)
        status = self._submission_status(raw_status, status_node)
        intro = soup.select_one(".activity-header #intro, .activity-header .activity-description, #intro")
        return {
            "id": assignment_id,
            "title": self._activity_title(soup),
            "opens": self._field(fields, ("opens", "opened", "geöffnet", "abgabebeginn", "allow submissions from")),
            "due": self._field(fields, ("due", "due date", "fällig", "fälligkeitsdatum", "abgabetermin")),
            "status": status,
            "raw_status": raw_status,
            "instructions": self._markdown(intro) if intro else "Instructions unavailable.",
            "submission": self._markdown(submission) if submission else "Submission details unavailable.",
            "url": self._url(path),
        }

    async def read_assignment(self, assignment_id: int) -> str:
        assignment = await self._assignment(_identifier(assignment_id))
        return "\n".join([
            f"# {_label(assignment['title'])}", "",
            f"Opens: {assignment['opens']}", f"Due: {assignment['due']}",
            f"Submission: {assignment['status']}", "",
            "## Instructions", "", assignment["instructions"], "",
            "## My submission", "", assignment["submission"], "",
            "Dates without an offset are shown as Moodle displays them.", "",
            f"[Open assignment]({assignment['url']})",
        ])

    async def list_assignments(self, course_id: int | None = None) -> str:
        courses = [(str(_identifier(course_id)), "")] if course_id is not None else await self._courses()
        lines = ["# Assignments", "", "| Course | Assignment | Opens | Due | Submission |", "| --- | --- | --- | --- | --- |"]
        for current_id, title in courses:
            soup = self._soup(await self.session.html(f"/mod/assign/index.php?id={current_id}"))
            main = self._main(soup)
            overview = self._assignment_overview(main)
            ids = dict.fromkeys(self._module_id(link["href"], "assign") for link in main.select("a[href]"))
            for assignment_id in ids:
                if assignment_id is None:
                    continue
                assignment = await self._assignment(assignment_id)
                fallback = overview.get(assignment_id, {})
                if assignment["opens"] == "Unavailable":
                    assignment["opens"] = fallback.get("opens", assignment["opens"])
                if assignment["due"] == "Unavailable":
                    assignment["due"] = fallback.get("due", assignment["due"])
                if assignment["status"] == "Unknown" and "status" in fallback:
                    assignment["status"] = self._submission_status(fallback["status"])
                cells = [
                    f"{_label(title)} (`{current_id}`)".strip(),
                    f"[{_label(assignment['title'])}]({assignment['url']}) (`{assignment_id}`)",
                    _label(assignment["opens"]), _label(assignment["due"]), assignment["status"],
                ]
                lines.append("| " + " | ".join(cells) + " |")
        if len(lines) == 4:
            lines.extend(["", "No assignments were displayed by Moodle."])
        lines.extend(["", "Dates without an offset are shown as Moodle displays them."])
        return "\n".join(lines)
