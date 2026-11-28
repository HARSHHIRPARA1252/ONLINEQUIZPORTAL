"""Routes, authentication, and scoring for the Online Quiz Portal."""

import math
import os
import secrets
import sqlite3
from functools import wraps
from pathlib import Path
from time import time

from flask import (
    Flask,
    abort,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

from db import get_db, init_app, seed_quiz


LOCKOUT_SECONDS = 5 * 60
FAILURE_LIMIT = 3
MARKS_PER_QUESTION = 4
MAX_SQLITE_ID = (1 << 63) - 1


def csrf_token():
    """Use the same unpredictable form token within one session."""
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


def check_csrf_token():
    expected = session.get("csrf_token")
    submitted = request.form.getlist("csrf_token")
    if (
        not expected
        or len(submitted) != 1
        or not secrets.compare_digest(expected.encode(), submitted[0].encode())
    ):
        abort(400, "This form expired. Open the page again and retry.")


def login_required(view):
    @wraps(view)
    def protected_view(*args, **kwargs):
        if g.user is None:
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return protected_view


def authenticate(username, password):
    """Return the user row after successful login, or a lockout timestamp."""
    database = get_db()

    # Reserve the write transaction before reading the count so concurrent
    # login requests cannot both update a stale failure count.
    database.execute("BEGIN IMMEDIATE")
    with database:
        now = time()
        state = database.execute(
            "SELECT failed_attempts, locked_until FROM login_attempts WHERE username = ?",
            (username,),
        ).fetchone()

        if state is not None and state["locked_until"] is not None:
            if state["locked_until"] > now:
                return None, state["locked_until"]
            database.execute("DELETE FROM login_attempts WHERE username = ?", (username,))
            state = None

        user = database.execute(
            "SELECT id, username, password_hash, role FROM users WHERE username = ?",
            (username,),
        ).fetchone()
        # Checking a dummy hash keeps the password-check work similar for
        # known and unknown usernames.
        password_hash = (
            user["password_hash"] if user is not None else current_app.config["DUMMY_PASSWORD_HASH"]
        )
        password_matches = check_password_hash(password_hash, password)
        if user is not None and password_matches:
            database.execute("DELETE FROM login_attempts WHERE username = ?", (username,))
            return user, None

        failures = 1 if state is None else state["failed_attempts"] + 1
        locked_until = time() + LOCKOUT_SECONDS if failures == FAILURE_LIMIT else None
        database.execute(
            """INSERT INTO login_attempts (username, failed_attempts, locked_until)
               VALUES (?, ?, ?)
               ON CONFLICT (username) DO UPDATE SET
                   failed_attempts = excluded.failed_attempts,
                   locked_until = excluded.locked_until""",
            (username, failures, locked_until),
        )
        return None, locked_until


def grade_for_score(score, total_marks):
    """Compare the exact percentage by multiplying both sides by total_marks."""
    percentage_numerator = score * 100
    if percentage_numerator >= 80 * total_marks:
        return "A"
    if percentage_numerator >= 60 * total_marks:
        return "B"
    if percentage_numerator >= 40 * total_marks:
        return "C"
    return "Fail"


def load_questions(quiz_id):
    rows = get_db().execute(
        """SELECT q.id AS question_id, q.prompt, o.id AS option_id, o.text
           FROM questions q
           JOIN question_options o ON o.question_id = q.id
           WHERE q.quiz_id = ?
           ORDER BY q.position, o.position""",
        (quiz_id,),
    ).fetchall()

    questions = {}
    for row in rows:
        question_id = row["question_id"]
        if question_id not in questions:
            questions[question_id] = {
                "id": question_id,
                "prompt": row["prompt"],
                "options": [],
            }
        questions[question_id]["options"].append({"id": row["option_id"], "text": row["text"]})
    return list(questions.values())


def load_attempt_review(database, attempt_id, quiz_id):
    """Load per-question student selections and correct answers for an attempt."""
    return database.execute(
        """SELECT q.position, q.prompt,
                  selected.text AS selected_text,
                  selected.is_correct AS selected_is_correct,
                  correct.text AS correct_text
           FROM questions q
           JOIN attempt_answers aa ON aa.question_id = q.id AND aa.attempt_id = ?
           LEFT JOIN question_options selected ON selected.id = aa.selected_option_id
           JOIN question_options correct ON correct.question_id = q.id AND correct.is_correct = 1
           WHERE q.quiz_id = ?
           ORDER BY q.position""",
        (attempt_id, quiz_id),
    ).fetchall()


def read_answers(form, questions):
    """Keep valid choices for redisplay and report any invalid form field."""
    field_names = {"csrf_token"}
    answers = {}
    invalid = False
    for question in questions:
        question_id = question["id"]
        field = f"question_{question_id}"
        field_names.add(field)
        values = form.getlist(field)
        if not values or values == [""]:
            continue

        allowed_values = {str(option["id"]) for option in question["options"]}
        if len(values) == 1 and values[0] in allowed_values:
            answers[question_id] = values[0]
        else:
            invalid = True

    if set(form) - field_names:
        invalid = True
    return answers, invalid


def save_attempt(student_id, quiz, answers):
    database = get_db()
    correct_options = database.execute(
        """SELECT o.question_id, o.id
           FROM question_options o
           JOIN questions q ON q.id = o.question_id
           WHERE q.quiz_id = ? AND o.is_correct = 1""",
        (quiz["id"],),
    ).fetchall()

    correct_count = sum(answers.get(row["question_id"]) == str(row["id"]) for row in correct_options)
    wrong_count = len(answers) - correct_count
    score = max(0, MARKS_PER_QUESTION * correct_count - wrong_count)
    total_marks = quiz["total_marks"]
    percentage = score * 100 / total_marks
    grade = grade_for_score(score, total_marks)

    # SQLite serializes the writes. If a second submission arrives at the
    # same time, the unique constraint preserves the first successful one.
    with database:
        cursor = database.execute(
            """INSERT INTO attempts (student_id, quiz_id, score, total_marks, percentage, grade)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT (student_id, quiz_id) DO NOTHING""",
            (student_id, quiz["id"], score, total_marks, percentage, grade),
        )
        attempt = database.execute(
            "SELECT id FROM attempts WHERE student_id = ? AND quiz_id = ?",
            (student_id, quiz["id"]),
        ).fetchone()
        if cursor.rowcount == 1:
            question_rows = database.execute(
                "SELECT id FROM questions WHERE quiz_id = ? ORDER BY position",
                (quiz["id"],),
            ).fetchall()
            for q_row in question_rows:
                q_id = q_row["id"]
                selected_opt = answers.get(q_id)
                database.execute(
                    """INSERT INTO attempt_answers (attempt_id, question_id, selected_option_id)
                       VALUES (?, ?, ?)""",
                    (attempt["id"], q_id, int(selected_opt) if selected_opt is not None else None),
                )
    return attempt["id"]


def parse_quiz_form(form):
    """Parse and validate a teacher's new-quiz form submission."""
    title = form.get("title", "").strip()

    indices = []
    for key in form:
        if key.startswith("question_prompt_"):
            suffix = key[len("question_prompt_") :]
            if suffix.isdigit() and int(suffix) > 0:
                indices.append(int(suffix))
    indices.sort()

    questions = []
    for idx in indices:
        prompt = form.get(f"question_prompt_{idx}", "").strip()
        options = [form.get(f"option_{idx}_{opt_idx}", "").strip() for opt_idx in range(1, 5)]
        correct = form.get(f"correct_{idx}", "").strip()
        questions.append({"prompt": prompt, "options": options, "correct": correct})

    if not questions:
        questions = [{"prompt": "", "options": ["", "", "", ""], "correct": ""}]
        return title, questions, "Add at least one question."
    if not title:
        return title, questions, "Enter a quiz title."

    for number, question in enumerate(questions, start=1):
        if not question["prompt"]:
            return title, questions, f"Enter a prompt for question {number}."
        if any(not option for option in question["options"]):
            return title, questions, f"Fill in all four options for question {number}."
        if question["correct"] not in {"1", "2", "3", "4"}:
            return title, questions, f"Select the correct option for question {number}."

    return title, questions, None


def create_app(test_config=None):
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_mapping(
        DATABASE=Path(app.instance_path) / "quiz.sqlite3",
        SECRET_KEY=os.environ.get("QUIZ_SECRET_KEY") or secrets.token_hex(32),
        DUMMY_PASSWORD_HASH=generate_password_hash(secrets.token_urlsafe(32)),
        SESSION_COOKIE_NAME="quiz_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        MAX_CONTENT_LENGTH=64 * 1024,
    )
    if test_config is not None:
        app.config.update(test_config)

    init_app(app)
    app.jinja_env.globals["csrf_token"] = csrf_token

    @app.before_request
    def load_user():
        user_id = session.get("user_id")
        g.user = None
        if user_id is not None:
            g.user = get_db().execute(
                "SELECT id, username, role FROM users WHERE id = ?", (user_id,)
            ).fetchone()

    @app.after_request
    def prevent_page_caching(response):
        if request.endpoint != "static":
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/")
    def index():
        return redirect(url_for("quizzes" if g.user is not None else "login"))

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if g.user is not None:
            return redirect(url_for("quizzes"))
        if request.method == "GET":
            return render_template("login.html", username="")

        check_csrf_token()
        username = request.form.get("username", "").strip().casefold()
        password = request.form.get("password", "")
        user, locked_until = authenticate(username, password)
        if locked_until is not None:
            flash("Too many failed attempts. Try again after the 5-minute lockout.", "error")
            wait_seconds = max(1, math.ceil(locked_until - time()))
            return render_template("login.html", username=username), 429, {"Retry-After": str(wait_seconds)}
        if user is None:
            flash("Invalid username or password.", "error")
            return render_template("login.html", username=username), 401

        session.clear()
        session["user_id"] = user["id"]
        return redirect(url_for("quizzes"), code=303)

    @app.post("/logout")
    @login_required
    def logout():
        check_csrf_token()
        session.clear()
        return redirect(url_for("login"), code=303)

    @app.get("/quizzes")
    @login_required
    def quizzes():
        quiz_list = get_db().execute(
            """SELECT q.id, q.title, COUNT(question.id) AS question_count,
                      ? * COUNT(question.id) AS total_marks, a.id AS attempt_id
               FROM quizzes q
               LEFT JOIN questions question ON question.quiz_id = q.id
               LEFT JOIN attempts a ON a.quiz_id = q.id AND a.student_id = ?
               GROUP BY q.id, q.title, a.id
               ORDER BY q.id""",
            (MARKS_PER_QUESTION, g.user["id"]),
        ).fetchall()
        return render_template("quizzes.html", quizzes=quiz_list)

    @app.route("/quizzes/new", methods=["GET", "POST"])
    @login_required
    def create_quiz():
        if g.user["role"] != "teacher":
            abort(403, "Only teachers can create quizzes.")

        if request.method == "GET":
            empty_question = [{"prompt": "", "options": ["", "", "", ""], "correct": ""}]
            return render_template("create_quiz.html", title="", questions=empty_question)

        check_csrf_token()
        title, questions_data, error = parse_quiz_form(request.form)
        if error:
            flash(error, "error")
            return render_template("create_quiz.html", title=title, questions=questions_data), 400

        database = get_db()
        existing = database.execute(
            "SELECT id FROM quizzes WHERE lower(title) = lower(?)", (title,)
        ).fetchone()
        if existing is not None:
            flash("A quiz with this title already exists.", "error")
            return render_template("create_quiz.html", title=title, questions=questions_data), 400

        formatted_questions = [
            (q["prompt"], tuple(q["options"]), int(q["correct"])) for q in questions_data
        ]
        try:
            with database:
                seed_quiz(database, title, formatted_questions)
        except sqlite3.IntegrityError:
            flash("A quiz with this title already exists.", "error")
            return render_template("create_quiz.html", title=title, questions=questions_data), 400

        flash(f'Quiz "{title}" was created.', "info")
        return redirect(url_for("quizzes"), code=303)

    @app.route("/quizzes/<int:quiz_id>", methods=["GET", "POST"])
    @login_required
    def take_quiz(quiz_id):
        if g.user["role"] != "student":
            abort(403, "Only students can attempt quizzes.")
        if not 0 < quiz_id <= MAX_SQLITE_ID:
            abort(404, "Quiz not found.")

        student_id = g.user["id"]
        database = get_db()
        quiz = database.execute(
            """SELECT q.id, q.title, COUNT(question.id) AS question_count,
                      ? * COUNT(question.id) AS total_marks
               FROM quizzes q
               LEFT JOIN questions question ON question.quiz_id = q.id
               WHERE q.id = ?
               GROUP BY q.id, q.title""",
            (MARKS_PER_QUESTION, quiz_id),
        ).fetchone()
        if quiz is None:
            abort(404, "Quiz not found.")

        if request.method == "POST":
            check_csrf_token()
        existing = database.execute(
            "SELECT id FROM attempts WHERE student_id = ? AND quiz_id = ?",
            (student_id, quiz_id),
        ).fetchone()
        if existing is not None:
            return redirect(url_for("result", attempt_id=existing["id"]), code=303)

        questions = load_questions(quiz_id)
        selected_answers = {}
        status = 200
        if request.method == "POST":
            selected_answers, invalid = read_answers(request.form, questions)
            if invalid:
                flash("One or more submitted answers were invalid. Check your choices and retry.", "error")
                status = 400
            elif not selected_answers:
                flash("Answer at least one question before submitting.", "error")
                status = 400
            else:
                attempt_id = save_attempt(student_id, quiz, selected_answers)
                return redirect(url_for("result", attempt_id=attempt_id), code=303)

        return render_template(
            "quiz.html", quiz=quiz, questions=questions, selected_answers=selected_answers
        ), status

    @app.get("/results/<int:attempt_id>")
    @login_required
    def result(attempt_id):
        if g.user["role"] != "student":
            abort(403, "Only students can open individual quiz results.")
        if not 0 < attempt_id <= MAX_SQLITE_ID:
            abort(404, "Result not found.")

        database = get_db()
        attempt = database.execute(
            """SELECT a.id, a.quiz_id, q.title, a.score, a.total_marks, a.percentage, a.grade
               FROM attempts a
               JOIN quizzes q ON q.id = a.quiz_id
               WHERE a.id = ? AND a.student_id = ?""",
            (attempt_id, g.user["id"]),
        ).fetchone()
        if attempt is None:
            abort(404, "Result not found.")

        review = load_attempt_review(database, attempt_id, attempt["quiz_id"])
        return render_template("result.html", attempt=attempt, review=review, student_name=None)

    @app.get("/attempts/<int:attempt_id>")
    @login_required
    def teacher_attempt_review(attempt_id):
        if g.user["role"] != "teacher":
            abort(403, "Only teachers can review student attempt details.")
        if not 0 < attempt_id <= MAX_SQLITE_ID:
            abort(404, "Attempt not found.")

        database = get_db()
        attempt = database.execute(
            """SELECT a.id, a.quiz_id, u.username, q.title, a.score, a.total_marks, a.percentage, a.grade
               FROM attempts a
               JOIN users u ON u.id = a.student_id
               JOIN quizzes q ON q.id = a.quiz_id
               WHERE a.id = ?""",
            (attempt_id,),
        ).fetchone()
        if attempt is None:
            abort(404, "Attempt not found.")

        review = load_attempt_review(database, attempt_id, attempt["quiz_id"])
        return render_template(
            "result.html", attempt=attempt, review=review, student_name=attempt["username"]
        )

    @app.get("/dashboard")
    @login_required
    def dashboard():
        if g.user["role"] == "teacher":
            report = get_db().execute(
                """SELECT u.username, q.title, a.id AS attempt_id, a.score, a.total_marks, a.grade
                   FROM users u
                   CROSS JOIN quizzes q
                   LEFT JOIN attempts a ON a.student_id = u.id AND a.quiz_id = q.id
                   WHERE u.role = 'student'
                   ORDER BY u.username, q.id"""
            ).fetchall()
            return render_template("dashboard.html", report=report)

        attempts = get_db().execute(
            """SELECT a.id, q.title, a.score, a.total_marks, a.grade
               FROM attempts a
               JOIN quizzes q ON q.id = a.quiz_id
               WHERE a.student_id = ?
               ORDER BY a.id DESC""",
            (g.user["id"],),
        ).fetchall()
        return render_template("dashboard.html", attempts=attempts)

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    def show_error(error):
        return render_template("error.html", status_code=error.code, message=error.description), error.code

    return app
