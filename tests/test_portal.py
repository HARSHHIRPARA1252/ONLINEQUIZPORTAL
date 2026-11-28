import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from html.parser import HTMLParser
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from werkzeug.datastructures import MultiDict
from werkzeug.security import check_password_hash

from app import create_app, grade_for_score


class Page(HTMLParser):
    """Read form inputs and table rows from the rendered HTML."""

    def __init__(self, response):
        super().__init__()
        self.inputs = []
        self.rows = []
        self.row = None
        self.cell = None
        self.feed(response.get_data(as_text=True))

    def handle_starttag(self, tag, attrs):
        if tag == "input":
            self.inputs.append(dict(attrs))
        elif tag == "tr":
            self.row = []
        elif tag in {"th", "td"} and self.row is not None:
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in {"th", "td"} and self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None


class PortalTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.database = Path(workspace.name) / "test.sqlite"
        self.app = create_app(
            {"TESTING": True, "DATABASE": self.database, "SECRET_KEY": "test-only-key"}
        )
        runner = self.app.test_cli_runner()
        initialized = runner.invoke(args=["init-db"])
        self.assertEqual(initialized.exit_code, 0, initialized.output or initialized.exception)
        self.client = self.app.test_client()

    def records(self, sql, parameters=()):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.row_factory = sqlite3.Row
            return connection.execute(sql, parameters).fetchall()

    def token(self, response):
        return next(
            field["value"]
            for field in Page(response).inputs
            if field.get("name") == "csrf_token"
        )

    def login(self, client, username="student1", password="student123"):
        login_form = client.get("/login")
        return client.post(
            "/login",
            data={"username": username, "password": password, "csrf_token": self.token(login_form)},
        )

    def log_in_student(self, client=None, username="student1"):
        client = self.client if client is None else client
        response = self.login(client, username)
        self.assertIn(response.status_code, (302, 303))
        self.assertEqual(response.location, "/quizzes")
        return client

    def logout(self, client):
        quizzes = client.get("/quizzes")
        return client.post("/logout", data={"csrf_token": self.token(quizzes)})

    def quiz_id(self, title="Python Fundamentals"):
        return self.records("SELECT id FROM quizzes WHERE title = ?", (title,))[0]["id"]

    def answer_fields(self, quiz_id, correct=True):
        rows = self.records(
            """
            SELECT q.id AS question_id, o.id AS option_id
            FROM questions AS q
            JOIN question_options AS o ON o.question_id = q.id
            WHERE q.quiz_id = ? AND o.is_correct = ?
            ORDER BY q.position, o.position
            """,
            (quiz_id, correct),
        )
        answers = {}
        for row in rows:
            answers.setdefault(f"question_{row['question_id']}", str(row["option_id"]))
        return answers

    def submit(self, client, quiz_id, answers):
        path = f"/quizzes/{quiz_id}"
        return client.post(path, data={"csrf_token": self.token(client.get(path)), **answers})

    def one_answer(self, quiz_id):
        return dict(list(self.answer_fields(quiz_id).items())[:1])

    def test_demo_accounts_are_seeded_with_password_hashes(self):
        users = self.records("SELECT username, role, password_hash FROM users ORDER BY username")
        self.assertEqual(
            [(user["username"], user["role"]) for user in users],
            [("student1", "student"), ("student2", "student"), ("teacher", "teacher")],
        )
        for user in users:
            password = "teacher123" if user["role"] == "teacher" else "student123"
            self.assertNotEqual(user["password_hash"], password)
            self.assertTrue(check_password_hash(user["password_hash"], password))

    def test_wrong_credentials_show_an_error(self):
        for username, password in [("student1", "wrong"), ("unknown", "student123")]:
            with self.subTest(username=username):
                response = self.login(self.client, username, password)
                self.assertEqual(response.status_code, 401)
                self.assertRegex(response.get_data(as_text=True).lower(), r"invalid|incorrect")
                self.assertRedirectToLogin(self.client.get("/dashboard"))

    def test_lockout_persists_across_sessions_for_five_minutes(self):
        with patch("app.time", return_value=1_000) as clock:
            for username in ("student1", "Student1", " STUDENT1 "):
                # A different browser session obtains a fresh form token for each attempt.
                client = self.app.test_client()
                response = self.login(client, username, "wrong")
                self.assertIn(response.status_code, (401, 429))

            client = self.app.test_client()
            self.assertEqual(self.login(client).status_code, 429)
            self.assertRedirectToLogin(client.get("/quizzes"))
            self.log_in_student(self.app.test_client(), username="student2")
            clock.return_value = 1_299
            self.assertEqual(self.login(client).status_code, 429)
            clock.return_value = 1_300
            self.log_in_student(client)

    def test_lockout_expiry_resets_the_failure_count(self):
        with patch("app.time", return_value=1_000) as clock:
            for _ in range(3):
                self.login(self.client, password="wrong")
            self.assertEqual(self.login(self.client).status_code, 429)
            clock.return_value = 1_300
            # The first bad password after expiry starts a new count.
            self.assertEqual(self.login(self.client, password="wrong").status_code, 401)
            self.log_in_student()

    def test_successful_login_resets_the_failure_count(self):
        for _ in range(2):
            self.assertEqual(self.login(self.client, password="wrong").status_code, 401)
        self.log_in_student()
        self.logout(self.client)
        for _ in range(2):
            self.assertEqual(self.login(self.client, password="wrong").status_code, 401)
        self.log_in_student()

    def assertRedirectToLogin(self, response):
        self.assertIn(response.status_code, (302, 303))
        self.assertTrue(response.location.startswith("/login"), response.location)

    def test_protected_pages_redirect_to_login_and_logout_clears_session(self):
        for url in ["/quizzes", f"/quizzes/{self.quiz_id()}", "/results/1", "/dashboard"]:
            with self.subTest(url=url):
                self.assertRedirectToLogin(self.client.get(url))
        self.log_in_student()
        self.assertEqual(self.client.get("/dashboard").status_code, 200)
        self.assertRedirectToLogin(self.logout(self.client))
        self.assertRedirectToLogin(self.client.get("/dashboard"))
        with self.client.session_transaction() as session:
            self.assertFalse(session)

    def test_teacher_sees_quizzes_and_cannot_open_or_submit_attempts(self):
        response = self.login(self.client, "teacher", "teacher123")
        self.assertIn(response.status_code, (302, 303))
        quizzes = self.client.get("/quizzes")
        page = Page(quizzes)
        self.assertEqual(quizzes.status_code, 200)
        self.assertEqual(
            [heading.casefold() for heading in page.rows[0]],
            ["quiz title", "number of questions", "total marks"],
        )
        self.assertCountEqual(
            [row[:3] for row in page.rows[1:]],
            [["Python Fundamentals", "5", "20"], ["Flask & SQLite", "5", "20"]],
        )
        path = f"/quizzes/{self.quiz_id()}"
        self.assertEqual(self.client.get(path).status_code, 403)
        self.assertEqual(
            self.client.post(path, data={"csrf_token": self.token(quizzes)}).status_code, 403
        )
        self.assertFalse(self.records("SELECT id FROM attempts"))

    def test_quiz_shows_radio_options_without_answer_key(self):
        self.log_in_student()
        quiz_id = self.quiz_id()
        response = self.client.get(f"/quizzes/{quiz_id}")
        radios = [field for field in Page(response).inputs if field.get("type") == "radio"]
        correct = self.answer_fields(quiz_id)
        self.assertEqual({radio["name"] for radio in radios}, set(correct))
        self.assertEqual(len(radios), 5 * len(correct))
        self.assertTrue(all("required" not in radio for radio in radios))
        self.assertEqual(
            {radio["name"]: radio["value"] for radio in radios if "checked" in radio},
            dict.fromkeys(correct, ""),
        )
        self.assertNotIn("is_correct", response.get_data(as_text=True))

    def test_blank_submission_can_be_retried_with_partial_answers(self):
        self.log_in_student()
        quiz_id = self.quiz_id()
        correct_answers = self.answer_fields(quiz_id)
        blank_answers = dict.fromkeys(correct_answers, "")
        blank = self.submit(self.client, quiz_id, blank_answers)
        self.assertEqual(blank.status_code, 400)
        self.assertFalse(self.records("SELECT id FROM attempts"))
        wrong_answers = self.answer_fields(quiz_id, correct=False)
        first, second = list(correct_answers)[:2]
        response = self.submit(
            self.client, quiz_id,
            {**blank_answers, first: correct_answers[first], second: wrong_answers[second]},
        )
        self.assertEqual(response.status_code, 303)
        result = self.client.get(response.location)
        self.assertEqual(result.status_code, 200)
        result_html = result.get_data(as_text=True)
        self.assertRegex(result_html, r"<dt>Score</dt>\s*<dd>3</dd>")
        self.assertRegex(result_html, r"<dt>Total marks</dt>\s*<dd>20</dd>")
        self.assertIn("15.00%", result_html)
        self.assertIn("Fail", result_html)
        self.assertEqual(
            tuple(self.records("SELECT score, total_marks, percentage, grade FROM attempts")[0]),
            (3, 20, 15.0, "Fail"),
        )
        attempted = self.client.get("/quizzes")
        row = next(row for row in Page(attempted).rows if "Python Fundamentals" in row)
        self.assertTrue(any("Attempted" in cell for cell in row))

    def test_option_from_a_different_question_is_rejected(self):
        self.log_in_student()
        quiz_id = self.quiz_id()
        answers = self.answer_fields(quiz_id)
        first, second = list(answers)[:2]
        invalid = self.submit(self.client, quiz_id, {first: answers[second]})
        self.assertEqual(invalid.status_code, 400)
        self.assertFalse(self.records("SELECT id FROM attempts"))
        self.assertEqual(self.submit(self.client, quiz_id, {first: answers[first]}).status_code, 303)

    def test_multiple_values_for_one_radio_group_are_rejected(self):
        self.log_in_student()
        quiz_id = self.quiz_id()
        path = f"/quizzes/{quiz_id}"
        name, correct_option = next(iter(self.answer_fields(quiz_id).items()))
        wrong_option = self.answer_fields(quiz_id, correct=False)[name]
        response = self.client.post(
            path,
            data=MultiDict([
                ("csrf_token", self.token(self.client.get(path))),
                (name, correct_option),
                (name, wrong_option),
            ]),
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.records("SELECT id FROM attempts"))

    def test_form_submissions_require_csrf_token(self):
        self.assertEqual(
            self.client.post("/login", data={"username": "student1", "password": "student123"}).status_code,
            400,
        )
        self.log_in_student()
        quiz_id = self.quiz_id()
        self.assertEqual(
            self.client.post(f"/quizzes/{quiz_id}", data=self.one_answer(quiz_id)).status_code,
            400,
        )
        self.assertEqual(self.client.post("/logout").status_code, 400)
        self.assertEqual(self.client.get("/dashboard").status_code, 200)

    def test_wrong_answers_floor_the_final_score_at_zero(self):
        self.log_in_student()
        quiz_id = self.quiz_id()
        response = self.submit(self.client, quiz_id, self.answer_fields(quiz_id, correct=False))
        self.assertEqual(response.status_code, 303)
        stored = self.records("SELECT score, total_marks, percentage, grade FROM attempts")[0]
        self.assertEqual(tuple(stored), (0, 20, 0.0, "Fail"))

    def test_grade_boundaries_use_the_unrounded_percentage(self):
        total = 400_000
        for score, expected in [
            (320_000, "A"), (319_999, "B"), (240_000, "B"),
            (239_999, "C"), (160_000, "C"), (159_999, "Fail"),
        ]:
            with self.subTest(score=score):
                self.assertEqual(grade_for_score(score, total), expected)

    def test_retrying_a_submission_keeps_the_original_result(self):
        self.log_in_student()
        quiz_id = self.quiz_id()
        path = f"/quizzes/{quiz_id}"
        csrf = self.token(self.client.get(path))
        original = self.client.post(path, data={"csrf_token": csrf, **self.one_answer(quiz_id)})
        duplicate = self.client.post(path, data={"csrf_token": csrf, **self.answer_fields(quiz_id)})
        self.assertEqual(original.status_code, 303)
        self.assertEqual(duplicate.status_code, 303)
        self.assertEqual(duplicate.location, original.location)
        self.assertEqual(self.client.get(path).location, original.location)
        rows = self.records("SELECT score FROM attempts")
        self.assertEqual([row["score"] for row in rows], [4])
        with closing(sqlite3.connect(self.database)) as connection:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "UNIQUE constraint failed"):
                connection.execute(
                    """
                    INSERT INTO attempts (student_id, quiz_id, score, total_marks, percentage, grade)
                    SELECT student_id, quiz_id, score, total_marks, percentage, grade FROM attempts
                    """
                )

    def test_two_concurrent_submissions_create_one_attempt(self):
        quiz_id = self.quiz_id()
        path = f"/quizzes/{quiz_id}"
        clients = [self.log_in_student(self.app.test_client()) for _ in range(2)]
        tokens = [self.token(client.get(path)) for client in clients]
        answer = self.one_answer(quiz_id)
        barrier = Barrier(2, timeout=5)

        def submit_in_browser(browser):
            client, csrf = browser
            barrier.wait()
            response = client.post(path, data={"csrf_token": csrf, **answer})
            return response.status_code, response.location

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(submit_in_browser, zip(clients, tokens)))
        self.assertEqual(responses[0], responses[1])
        self.assertEqual(responses[0][0], 303)
        self.assertEqual(len(self.records("SELECT id FROM attempts")), 1)

    def test_student_dashboard_and_result_are_private(self):
        first_student = self.log_in_student()
        second_student = self.log_in_student(self.app.test_client(), username="student2")
        python_quiz = self.quiz_id()
        flask_quiz = self.quiz_id("Flask & SQLite")
        self.submit(first_student, python_quiz, self.one_answer(python_quiz))
        private_result = self.submit(second_student, flask_quiz, self.answer_fields(flask_quiz))
        dashboard = Page(first_student.get("/dashboard"))
        self.assertEqual(len(dashboard.rows), 2)
        self.assertIn("Python Fundamentals", dashboard.rows[1])
        self.assertIn("4 / 20", dashboard.rows[1])
        self.assertIn("Fail", dashboard.rows[1])
        self.assertFalse(any("Flask & SQLite" in row for row in dashboard.rows))
        self.assertEqual(first_student.get(private_result.location).status_code, 404)
        self.assertEqual(second_student.get(private_result.location).status_code, 200)

    def test_teacher_dashboard_lists_every_student_quiz_pair(self):
        first_student = self.log_in_student()
        quiz_id = self.quiz_id()
        submission = self.submit(first_student, quiz_id, self.answer_fields(quiz_id))
        teacher = self.app.test_client()
        self.login(teacher, "teacher", "teacher123")
        self.assertEqual(teacher.get(submission.location).status_code, 403)
        report = Page(teacher.get("/dashboard")).rows[1:]
        students = {"student1", "student2"}
        titles = {"Python Fundamentals", "Flask & SQLite"}
        pairs = {(row[0], row[1]): row for row in report}
        self.assertEqual(set(pairs), {(student, title) for student in students for title in titles})
        attempted_pair = ("student1", "Python Fundamentals")
        for pair, row in pairs.items():
            if pair == attempted_pair:
                self.assertIn("A", row)
                self.assertIn("20 / 20", row)
            else:
                self.assertTrue(any("Not attempted" in cell for cell in row))

    def test_reinitializing_preserves_existing_attempts_and_seed_counts(self):
        self.log_in_student()
        quiz_id = self.quiz_id()
        self.submit(self.client, quiz_id, self.one_answer(quiz_id))
        before = [tuple(row) for row in self.records("SELECT * FROM attempts")]
        self.assertEqual(len(before), 1)
        initialized = self.app.test_cli_runner().invoke(args=["init-db"])
        self.assertEqual(initialized.exit_code, 0, initialized.output or initialized.exception)
        after = [tuple(row) for row in self.records("SELECT * FROM attempts")]
        self.assertEqual(after, before)
        self.assertEqual(len(self.records("SELECT id FROM users")), 3)
        self.assertEqual(len(self.records("SELECT id FROM quizzes")), 2)
        self.assertEqual(len(self.records("SELECT id FROM questions")), 10)

    def test_only_teachers_can_access_create_quiz(self):
        self.assertRedirectToLogin(self.client.get("/quizzes/new"))
        self.log_in_student()
        self.assertEqual(self.client.get("/quizzes/new").status_code, 403)
        quizzes = self.client.get("/quizzes")
        self.assertEqual(
            self.client.post(
                "/quizzes/new",
                data={"csrf_token": self.token(quizzes), "title": "Unauthorized Quiz"},
            ).status_code,
            403,
        )

    def test_teacher_can_create_quiz_and_student_can_take_it(self):
        teacher = self.app.test_client()
        self.login(teacher, "teacher", "teacher123")
        form_page = teacher.get("/quizzes/new")
        self.assertEqual(form_page.status_code, 200)

        created = teacher.post(
            "/quizzes/new",
            data={
                "csrf_token": self.token(form_page),
                "title": "SQL Basics",
                "question_prompt_1": "Which command retrieves rows from a table?",
                "option_1_1": "SELECT",
                "option_1_2": "INSERT",
                "option_1_3": "DELETE",
                "option_1_4": "DROP",
                "correct_1": "1",
                "question_prompt_2": "Which clause filters rows?",
                "option_2_1": "ORDER BY",
                "option_2_2": "WHERE",
                "option_2_3": "GROUP BY",
                "option_2_4": "LIMIT",
                "correct_2": "2",
            },
        )
        self.assertEqual(created.status_code, 303)
        self.assertEqual(created.location, "/quizzes")

        teacher_quizzes = Page(teacher.get("/quizzes"))
        self.assertIn(["SQL Basics", "2", "8"], [row[:3] for row in teacher_quizzes.rows[1:]])

        student = self.log_in_student(self.app.test_client())
        new_quiz_id = self.quiz_id("SQL Basics")
        submission = self.submit(student, new_quiz_id, self.answer_fields(new_quiz_id))
        self.assertEqual(submission.status_code, 303)
        result = student.get(submission.location)
        self.assertEqual(result.status_code, 200)
        self.assertRegex(result.get_data(as_text=True), r"<dt>Score</dt>\s*<dd>8</dd>")
        self.assertIn("100.00%", result.get_data(as_text=True))

        report = Page(teacher.get("/dashboard")).rows[1:]
        self.assertTrue(
            any(row[0] == "student1" and row[1] == "SQL Basics" and "8 / 8" in row for row in report)
        )

    def test_create_quiz_validates_inputs_and_duplicate_title(self):
        teacher = self.app.test_client()
        self.login(teacher, "teacher", "teacher123")
        csrf = self.token(teacher.get("/quizzes/new"))

        invalid_payloads = [
            {
                "csrf_token": csrf,
                "title": "   ",
                "question_prompt_1": "Prompt",
                "option_1_1": "A",
                "option_1_2": "B",
                "option_1_3": "C",
                "option_1_4": "D",
                "correct_1": "1",
            },
            {
                "csrf_token": csrf,
                "title": "Valid Title",
                "question_prompt_1": "Prompt",
                "option_1_1": "A",
                "option_1_2": "",
                "option_1_3": "C",
                "option_1_4": "D",
                "correct_1": "1",
            },
            {
                "csrf_token": csrf,
                "title": "Valid Title",
                "question_prompt_1": "Prompt",
                "option_1_1": "A",
                "option_1_2": "B",
                "option_1_3": "C",
                "option_1_4": "D",
            },
            {
                "csrf_token": csrf,
                "title": "python fundamentals",
                "question_prompt_1": "Prompt",
                "option_1_1": "A",
                "option_1_2": "B",
                "option_1_3": "C",
                "option_1_4": "D",
                "correct_1": "1",
            },
        ]
        for payload in invalid_payloads:
            with self.subTest(payload=payload):
                response = teacher.post("/quizzes/new", data=payload)
                self.assertEqual(response.status_code, 400)
        self.assertEqual(len(self.records("SELECT id FROM quizzes")), 2)

    def test_create_quiz_requires_csrf_token(self):
        teacher = self.app.test_client()
        self.login(teacher, "teacher", "teacher123")
        response = teacher.post(
            "/quizzes/new",
            data={
                "title": "No CSRF Quiz",
                "question_prompt_1": "Prompt",
                "option_1_1": "A",
                "option_1_2": "B",
                "option_1_3": "C",
                "option_1_4": "D",
                "correct_1": "1",
            },
        )
        self.assertEqual(response.status_code, 400)

    def test_result_page_shows_correct_wrong_and_unanswered_review(self):
        self.log_in_student()
        quiz_id = self.quiz_id()
        correct_answers = self.answer_fields(quiz_id)
        wrong_answers = self.answer_fields(quiz_id, correct=False)
        first, second = list(correct_answers)[:2]
        response = self.submit(
            self.client,
            quiz_id,
            {first: correct_answers[first], second: wrong_answers[second]},
        )
        self.assertEqual(response.status_code, 303)
        result_html = self.client.get(response.location).get_data(as_text=True)
        self.assertIn("Answer review", result_html)
        self.assertIn("Correct", result_html)
        self.assertIn("Wrong", result_html)
        self.assertIn("Unanswered", result_html)
        self.assertIn("Correct answer", result_html)

    def test_teacher_can_view_student_attempt_answers(self):
        student = self.log_in_student()
        quiz_id = self.quiz_id()
        correct_answers = self.answer_fields(quiz_id)
        wrong_answers = self.answer_fields(quiz_id, correct=False)
        first, second = list(correct_answers)[:2]
        self.submit(student, quiz_id, {first: correct_answers[first], second: wrong_answers[second]})

        attempt_id = self.records("SELECT id FROM attempts")[0]["id"]
        self.assertEqual(student.get(f"/attempts/{attempt_id}").status_code, 403)

        teacher = self.app.test_client()
        self.login(teacher, "teacher", "teacher123")
        dashboard_html = teacher.get("/dashboard").get_data(as_text=True)
        self.assertIn(f"/attempts/{attempt_id}", dashboard_html)
        self.assertIn("View answers", dashboard_html)

        review_html = teacher.get(f"/attempts/{attempt_id}").get_data(as_text=True)
        self.assertIn("student1", review_html)
        self.assertIn("Answer review", review_html)
        self.assertIn("Correct", review_html)
        self.assertIn("Wrong", review_html)


if __name__ == "__main__":
    unittest.main()
