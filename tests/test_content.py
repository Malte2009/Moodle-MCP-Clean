import unittest

from content import Moodle


class FakeSession:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    async def html(self, path):
        self.calls.append(path)
        return self.pages[path]


class ContentTests(unittest.IsolatedAsyncioTestCase):
    async def test_outline_deduplicates_tab_destinations_without_lesson_text(self):
        session = FakeSession({"/course/view.php?id=321": """
        <h1>Mathematik</h1><main id="region-main">
        <div id="tabs-tree-start"><ul>
          <li><a href="/course/view.php?id=321&amp;section=2">Klausuren</a></li>
          <li><a href="/course/view.php?id=321&amp;section=3">Vektorrechnung</a></li>
        </ul><ul>
          <li><a href="/course/view.php?id=321&amp;section=3">allgemein</a></li>
          <li><a href="/course/view.php?id=321&amp;section=8">Vektoren addieren</a></li>
        </ul></div>
        <li id="section-8"><h4>Exercise secret</h4><p>Long lesson</p></li>
        </main>"""})
        output = await Moodle(session).read_course(321)
        self.assertIn("`321/3` allgemein", output)
        self.assertEqual(output.count("`321/3`"), 1)
        self.assertNotIn("Long lesson", output)
        self.assertNotIn("Exercise secret", output)
        self.assertLess(output.index("Klausuren"), output.index("allgemein"))

    async def test_section_preserves_text_math_and_file_refs_and_excludes_neighbor(self):
        session = FakeSession({"/course/view.php?id=321&section=8": r"""
        <h1>Mathematik</h1><main id="region-main"><div class="course-content">
          <li class="section" id="section-7"><p>Other section</p></li>
          <li class="section" id="section-8"><h3 class="sectionname">Vektoren addieren</h3>
          <div class="summary"><h4>Einstieg</h4><p>Find \(x_1\).</p>
            <script type="math/tex; mode=display">x^2 + y^2 = 1</script></div>
          <li class="activity resource"><a href="/mod/resource/view.php?id=81">Worksheet</a></li>
          <li class="activity assign"><a href="/mod/assign/view.php?id=95">Problem set</a></li>
          <div><img src="/pluginfile.php/4/course/section/8/diagram.png" alt="Diagram"></div>
          </li></div></main>"""})
        output = await Moodle(session).read_section(321, 8)
        self.assertTrue(output.startswith("# Vektoren addieren\n"))
        self.assertIn("Einstieg", output)
        self.assertIn(r"\(x_1\)", output)
        self.assertIn("x^2 + y^2 = 1", output)
        self.assertIn("File `81`", output)
        self.assertIn("Assignment `95`", output)
        self.assertIn("/pluginfile.php/4/course/section/8/diagram.png", output)
        self.assertNotIn("Other section", output)

    async def test_page_removes_session_secrets_and_retains_inline_content(self):
        session = FakeSession({"/mod/page/view.php?id=73": """
        <h1>Worked examples</h1><main id="region-main"><div class="generalbox center clearfix">
        <div class="no-overflow"><h2>Example</h2><p>Read this.</p>
        <a href="/pluginfile.php/4/mod_page/content/1/notes.pdf?token=secret&amp;forcedownload=1">Notes</a>
        <a href="/login/logout.php?sesskey=secret">Log out</a></div></div>
        <form><input name="sesskey" value="secret"></form></main>"""})
        output = await Moodle(session).read_page(73)
        self.assertIn("Read this.", output)
        self.assertIn("File `/pluginfile.php/4/mod_page/content/1/notes.pdf`", output)
        self.assertNotIn("secret", output)
        self.assertNotIn("logout.php", output)

    async def test_assignment_reports_real_status_and_machine_dates(self):
        session = FakeSession({"/mod/assign/view.php?id=95": """
        <h1>Problem set 3</h1><main id="region-main"><div id="intro"><p>Upload a PDF.</p>
        <a href="/pluginfile.php/4/mod_assign/introattachment/0/questions.pdf">Questions</a></div>
        <div data-region="activity-dates"><div><strong>Geöffnet:</strong>
        <time datetime="2031-02-03T09:00:00+01:00">3. Februar</time></div>
        <div><strong>Fällig:</strong><time datetime="2031-02-11T12:00:00+01:00">11. Februar</time></div></div>
        <table class="submissionstatustable"><tr><th>Abgabestatus</th><td>Entwurf (nicht abgegeben)</td></tr>
        <tr><th>Dateiabgabe</th><td><a href="/pluginfile.php/4/assignsubmission_file/submission_files/0/answer.pdf">answer.pdf</a></td></tr>
        </table><button>Abgabe hinzufügen</button></main>"""})
        output = await Moodle(session).read_assignment(95)
        self.assertIn("Submission: Draft", output)
        self.assertIn("2031-02-11T12:00:00+01:00", output)
        self.assertIn("2031-02-03T09:00:00+01:00", output)
        self.assertIn("Upload a PDF.", output)
        self.assertIn("answer.pdf", output)
        self.assertNotIn("Abgabe hinzufügen", output)

    async def test_assignment_reads_current_span_date_labels_and_empty_german_submission_state(self):
        assignment = """
        <h1>Abgabe Übungsblatt</h1><main id="region-main">
        <div class="activity-dates" data-region="activity-dates">
          <div class="date-item"><span class="date-item-label">Geöffnet:</span>
            Mittwoch, 14. Mai 2031, 18:00</div>
          <div class="date-item"><span class="date-item-label">Fällig:</span>
            Mittwoch, 21. Mai 2031, 00:00</div>
        </div>
        <div class="submissionstatustable"><table>
          <tr><th>Abgabestatus</th><td>Bisher wurden keine Aufgaben abgegeben</td></tr>
          <tr><th>Bewertungsstatus</th><td>Nicht bewertet</td></tr>
          <tr><th>Zuletzt geändert</th><td>-</td></tr>
        </table></div></main>"""
        session = FakeSession({"/mod/assign/view.php?id=765": assignment})

        output = await Moodle(session).read_assignment(765)

        self.assertIn("Opens: Mittwoch, 14. Mai 2031, 18:00", output)
        self.assertIn("Due: Mittwoch, 21. Mai 2031, 00:00", output)
        self.assertIn("Submission: Not submitted", output)

    async def test_assignment_list_preserves_dates_and_not_submitted_status_from_current_markup(self):
        session = FakeSession({
            "/mod/assign/index.php?id=42": """
            <h1>Literature</h1><main id="region-main">
              <a href="/mod/assign/view.php?id=765">Abgabe Übungsblatt</a>
            </main>""",
            "/mod/assign/view.php?id=765": """
            <h1>Abgabe Übungsblatt</h1><main id="region-main">
              <div class="activity-dates">
                <div><span class="date-item-label">Geöffnet:</span>Mittwoch, 14. Mai 2031, 18:00</div>
                <div><span class="date-item-label">Fällig:</span>Mittwoch, 21. Mai 2031, 00:00</div>
              </div>
              <div class="submissionstatustable"><table>
                <tr><th>Abgabestatus</th><td>Bisher wurden keine Aufgaben abgegeben</td></tr>
              </table></div>
            </main>""",
        })

        output = await Moodle(session).list_assignments(42)

        self.assertIn("Mittwoch, 14. Mai 2031, 18:00", output)
        self.assertIn("Mittwoch, 21. Mai 2031, 00:00", output)
        self.assertIn("| (`42`) | [Abgabe Übungsblatt]", output)
        self.assertTrue(output.rstrip().endswith("| Not submitted |\n\nDates without an offset are shown as Moodle displays them."))

    async def test_assignment_list_uses_labeled_overview_fallbacks_for_missing_detail(self):
        session = FakeSession({
            "/mod/assign/index.php?id=42": """
            <h1>Literature</h1><main id="region-main">
              <table class="course-overview-table">
                <thead><tr><th>Name</th><th>Fälligkeitsdatum</th><th>Öffnungsdatum</th>
                  <th>Status</th><th>Abgabestatus</th><th>Bewertung</th></tr></thead>
                <tbody>
                  <tr><td><a href="/mod/assign/view.php?id=95">Handout</a></td>
                    <td>-</td><td>Mittwoch, 14. Mai 2031, 18:00</td>
                    <td>Erledigt</td><td>Keine Abgabe</td><td>-</td></tr>
                  <tr><td><a href="/mod/assign/view.php?id=96">Presentation</a></td>
                    <td>Donnerstag, 3. Dezember, 00:00</td><td>-</td>
                    <td>Erledigt</td><td>Keine Abgabe</td><td>-</td></tr>
                  <tr><td><a href="/mod/assign/view.php?id=97">Worksheet</a></td>
                    <td>-</td><td>-</td><td>Erledigt</td><td>-</td><td>-</td></tr>
                </tbody>
              </table>
            </main>""",
            "/mod/assign/view.php?id=95": """
            <h1>Handout</h1><main id="region-main"><div id="intro">Instructions</div>
              <div class="submissionstatustable"><table><tr><th>Abgabestatus</th>
                <td>Bisher wurden keine Aufgaben abgegeben</td></tr></table></div></main>""",
            "/mod/assign/view.php?id=96": """
            <h1>Presentation</h1><main id="region-main">
              <div class="activity-dates"><div><strong>Geöffnet:</strong>Detail open date</div>
                <div><strong>Fällig:</strong>Detail due date</div></div>
              <div class="submissionstatustable"><table><tr><th>Abgabestatus</th>
                <td>Zur Bewertung abgegeben</td></tr></table></div></main>""",
            "/mod/assign/view.php?id=97": '<h1>Worksheet</h1><main id="region-main"></main>',
        })

        output = await Moodle(session).list_assignments(42)

        self.assertIn("| (`42`) | [Handout]", output)
        self.assertIn("| Mittwoch, 14. Mai 2031, 18:00 | Not set | Not submitted |", output)
        self.assertIn("Detail open date | Detail due date | Submitted", output)
        self.assertIn("| Not set | Not set | Unknown |", output)
        self.assertNotIn("Erledigt", output)

    async def test_unknown_submission_does_not_become_not_submitted(self):
        session = FakeSession({"/mod/assign/view.php?id=95": '<h1>Task</h1><main id="region-main"><div id="intro">Instructions</div></main>'})
        output = await Moodle(session).read_assignment(95)
        self.assertIn("Submission: Unknown", output)
        self.assertIn("Due: Unavailable", output)

    async def test_courses_follow_page_links_and_ignore_other_course_links(self):
        session = FakeSession({
            "/my/courses.php": '<main id="region-main"><div class="dashboard-card"><a href="/course/view.php?id=42">Math</a></div><a rel="next" href="/my/courses.php?page=1">Next</a></main>',
            "/my/courses.php?page=1": '<main id="region-main"><div class="dashboard-card"><a href="/course/view.php?id=43">Physics</a></div></main>',
        })
        output = await Moodle(session).list_courses()
        self.assertIn("`42`", output)
        self.assertIn("`43`", output)
        self.assertEqual(len(session.calls), 2)

    async def test_standard_course_sections_are_outline_only(self):
        session = FakeSession({"/course/view.php?id=42": '<h1>Math</h1><main id="region-main"><div class="course-content"><li class="section" id="section-0"><h3 class="sectionname">General</h3><p>Hello</p></li><li class="section" id="section-1"><h3 class="sectionname">Algebra</h3></li></div></main>'})
        output = await Moodle(session).read_course(42)
        self.assertIn("`42/1` Algebra", output)
        self.assertNotIn("Hello", output)

    async def test_assignment_list_reads_details_and_ignores_inline_task_headings(self):
        session = FakeSession({
            "/mod/assign/index.php?id=42": '<h1>Math</h1><main id="region-main"><h2>Aufgabe</h2><table><tr><td><a href="/mod/assign/view.php?id=95">PDF task</a></td></tr></table></main>',
            "/mod/assign/view.php?id=95": '<h1>PDF task</h1><main id="region-main"><div id="intro">Read text</div><table class="submissionstatustable"><tr><th>Submission status</th><td>Submitted for grading</td></tr><tr><th>Due date</th><td>-</td></tr></table></main>',
        })
        output = await Moodle(session).list_assignments(42)
        self.assertIn("PDF task", output)
        self.assertIn("Not set", output)
        self.assertIn("Submitted", output)
        self.assertNotIn("Aufgabe", output)
        self.assertIn("(`95`)", output)
        self.assertIn("/mod/assign/view.php?id=95", output)

    async def test_missing_section_raises_instead_of_reading_all_sections(self):
        session = FakeSession({"/course/view.php?id=42&section=8": '<main id="region-main"><li class="section" id="section-7">Other</li></main>'})
        with self.assertRaisesRegex(ValueError, "requested Moodle section"):
            await Moodle(session).read_section(42, 8)

    async def test_invalid_identifiers_never_reach_session(self):
        session = FakeSession({})
        for invalid in (True, -1, "1&action=delete"):
            with self.assertRaises(ValueError):
                await Moodle(session).read_course(invalid)
        self.assertEqual(session.calls, [])

    async def test_realistic_assignment_header_and_history_keep_current_status(self):
        session = FakeSession({"/mod/assign/view.php?id=95": """
        <header><h1>Math course</h1></header><h2>Worksheet 3</h2>
        <div class="activity-header" data-for="page-activity-header">
          <div data-region="activity-dates"><div><strong>Geöffnet:</strong>Freitag, 20. November 2026, 09:00</div>
          <div><strong>Fällig:</strong>Dienstag, 1. Dezember 2026, 12:00</div></div>
          <div id="intro" class="activity-description"><div class="generalbox boxaligncenter">
            <p>Intro text</p><div class="no-overflow">Post-start activity instructions</div>
            <div class="introattachments"><a href="/pluginfile.php/7/mod_assign/introattachment/0/task.pdf?forcedownload=1">task.pdf</a></div>
          </div></div></div>
        <main id="region-main"><div class="submissionstatustable"><table><tr><th>Abgabestatus</th>
          <td class="submissionstatussubmitted">Zur Bewertung abgegeben</td></tr></table></div>
          <div class="submissionhistory"><table><tr><th>Abgabestatus</th><td>Entwurf</td></tr></table></div>
        </main>"""})
        output = await Moodle(session).read_assignment(95)
        self.assertTrue(output.startswith("# Worksheet 3\n"))
        self.assertIn("Post-start activity instructions", output)
        self.assertIn("task.pdf", output)
        self.assertIn("Submission: Submitted", output)
        self.assertIn("1. Dezember 2026, 12:00", output)

    async def test_compact_submission_status_class_is_recognized(self):
        session = FakeSession({"/mod/assign/view.php?id=95": '<h1>Task</h1><main id="region-main"><div class="submissionstatustable"><div class="submissionstatusdraft">Entwurf</div></div></main>'})
        output = await Moodle(session).read_assignment(95)
        self.assertIn("Submission: Draft", output)

    async def test_german_no_submission_text(self):
        session = FakeSession({"/mod/assign/view.php?id=95": '<h1>Task</h1><main id="region-main"><div class="submissionstatustable"><table><tr><th>Abgabestatus</th><td>Bisher wurde nichts abgegeben</td></tr></table></div></main>'})
        output = await Moodle(session).read_assignment(95)
        self.assertIn("Submission: Not submitted", output)

    async def test_jumpmenu_includes_sections_under_inactive_parent_in_order(self):
        session = FakeSession({"/course/view.php?id=42": """
        <h1>Math</h1><main id="region-main"><div id="tabs-tree-start">
          <a href="/course/view.php?id=42&amp;section=0">General</a>
          <a href="/course/view.php?id=42&amp;section=3">Linear Algebra</a>
        </div><form id="sectionmenu"><select>
          <option value="">Jump to</option>
          <option value="/course/view.php?id=42&amp;section=0">General</option>
          <option value="/course/view.php?id=42&amp;section=3">Linear Algebra</option>
          <option value="/course/view.php?id=42&amp;section=4"> Vectors</option>
          <option value="/course/view.php?id=42&amp;section=5"> Planes</option>
          <option value="https://other.invalid/course/view.php?id=42&amp;section=6">Foreign</option>
          <option value="/course/view.php?id=43&amp;section=7">Other course</option>
        </select></form></main>"""})
        output = await Moodle(session).read_course(42)
        self.assertIn("`42/4` Vectors", output)
        self.assertIn("`42/5` Planes", output)
        self.assertLess(output.index("Linear Algebra"), output.index("Vectors"))
        self.assertNotIn("Foreign", output)
        self.assertNotIn("Other course", output)

    async def test_nested_section_is_reference_without_its_lesson_content(self):
        session = FakeSession({"/course/view.php?id=42&section=1": '<main id="region-main"><li class="section" id="section-1"><h3 class="sectionname">Algebra</h3><p>Selected text</p><li class="section" id="section-2"><h3 class="sectionname">Nested section</h3><p>Long nested lesson</p></li></li></main>'})
        output = await Moodle(session).read_section(42, 1)
        self.assertIn("Selected text", output)
        self.assertIn("Section `42/2`", output)
        self.assertNotIn("Long nested lesson", output)

    async def test_section_expands_folder_file_references(self):
        session = FakeSession({
            "/course/view.php?id=42&section=1": '<main id="region-main"><li class="section" id="section-1"><h3 class="sectionname">Algebra</h3><li class="activity folder"><a href="/mod/folder/view.php?id=88">Materials</a></li></li></main>',
            "/mod/folder/view.php?id=88": '<main id="region-main"><div class="foldertree"><ul><li><a href="/pluginfile.php/1/mod_folder/content/0/notes.pdf">notes.pdf</a></li><li><a href="/pluginfile.php/1/mod_folder/content/0/diagram.png">diagram.png</a></li></ul></div></main>',
        })
        output = await Moodle(session).read_section(42, 1)
        self.assertIn("Folder — Materials", output)
        self.assertIn("File `/pluginfile.php/1/mod_folder/content/0/notes.pdf`", output)
        self.assertIn("File `/pluginfile.php/1/mod_folder/content/0/diagram.png`", output)


if __name__ == "__main__":
    unittest.main()
