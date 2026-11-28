"""SQLite connections and repeatable setup for the local demo."""

import sqlite3
from pathlib import Path

import click
from flask import current_app, g
from flask.cli import with_appcontext
from werkzeug.security import generate_password_hash


DEMO_USERS = (
    ("teacher", "teacher123", "teacher"),
    ("student1", "student123", "student"),
    ("student2", "student123", "student"),
)

# Each question contains its prompt, its options in display order, and the
# one-based position of the correct option.
DEMO_QUIZZES = {
    "Python Fundamentals": (
        (
            "Which Python collection stores values in key-value pairs?",
            ("list", "dict", "set", "tuple"),
            2,
        ),
        (
            "What is the result of len([10, 20, 30])?",
            ("3", "2", "30", "60"),
            1,
        ),
        (
            "Which keyword starts a standard function definition?",
            ("func", "function", "def", "lambda"),
            3,
        ),
        (
            "Which Python value represents the absence of a value?",
            ("False", "0", '""', "None"),
            4,
        ),
        (
            "Which expression reads the first element of a non-empty list named numbers?",
            ("numbers[1]", "numbers[0]", "numbers(0)", "numbers.first()"),
            2,
        ),
    ),
    "Flask & SQLite": (
        (
            "Which decorator maps a URL to a Flask view function?",
            ("@app.template", "@app.url", "@app.route", "@app.view"),
            3,
        ),
        (
            "Which sqlite3 function opens a database connection?",
            ("open", "connect", "bind", "execute"),
            2,
        ),
        (
            "Which Jinja syntax outputs the value of the username variable?",
            ("{% username %}", "{# username #}", "{username}", "{{ username }}"),
            4,
        ),
        (
            "Which SQL join keeps rows from the left table even when they have no match?",
            ("LEFT JOIN", "INNER JOIN", "WHERE", "GROUP BY"),
            1,
        ),
        (
            "Which Flask request attribute contains submitted HTML form fields?",
            ("request.args", "request.headers", "request.form", "request.path"),
            3,
        ),
    ),
}


def get_db():
    """Reuse one connection until the current request or CLI command ends."""
    if "db" not in g:
        g.db = sqlite3.connect(current_app.config["DATABASE"])
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


def close_db(_error=None):
    database = g.pop("db", None)
    if database is not None:
        database.close()


def init_db():
    database_path = Path(current_app.config["DATABASE"])
    database_path.parent.mkdir(parents=True, exist_ok=True)
    database = get_db()
    schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
    database.executescript(schema)

    # Seed only missing entries. One transaction keeps concurrent setup
    # commands from adding the same quiz or leaving it partially seeded.
    database.execute("BEGIN IMMEDIATE")
    with database:
        for username, password, role in DEMO_USERS:
            existing = database.execute(
                "SELECT id FROM users WHERE username = ?", (username,)
            ).fetchone()
            if existing is None:
                database.execute(
                    "INSERT INTO users (username, password_hash, role) VALUES (?, ?, ?)",
                    (username, generate_password_hash(password), role),
                )

        for title, questions in DEMO_QUIZZES.items():
            existing = database.execute(
                "SELECT id FROM quizzes WHERE title = ?", (title,)
            ).fetchone()
            if existing is None:
                seed_quiz(database, title, questions)


def seed_quiz(database, title, questions):
    quiz_id = database.execute("INSERT INTO quizzes (title) VALUES (?)", (title,)).lastrowid
    for position, (prompt, options, correct_position) in enumerate(questions, start=1):
        question_id = database.execute(
            "INSERT INTO questions (quiz_id, position, prompt) VALUES (?, ?, ?)",
            (quiz_id, position, prompt),
        ).lastrowid
        for option_position, option_text in enumerate(options, start=1):
            database.execute(
                """INSERT INTO question_options (question_id, position, text, is_correct)
                   VALUES (?, ?, ?, ?)""",
                (question_id, option_position, option_text, option_position == correct_position),
            )


@click.command("init-db")
@with_appcontext
def init_db_command():
    """Create the database tables and add any missing demo data."""
    init_db()
    click.echo("Database is ready. Existing attempts were preserved.")


def init_app(app):
    app.teardown_appcontext(close_db)
    app.cli.add_command(init_db_command)
