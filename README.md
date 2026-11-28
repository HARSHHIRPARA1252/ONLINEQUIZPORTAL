# Online Quiz Portal

An MCA Python practical project built with Flask, Jinja2, SQLite, HTML, and CSS. It connects to SQLite through Python's `sqlite3` module. Students take multiple-choice quizzes and review their results. Teachers view scores and grades for every student and quiz.

## Run in Windows PowerShell

Extract the project into `D:\OnlineQuizPortal`, or use the folder you opened in Codex. Install Python 3.10 or later, then run these commands in PowerShell. Change the first path if you extracted the project elsewhere.

```powershell
Set-Location 'D:\OnlineQuizPortal'
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m flask --app app init-db
.\.venv\Scripts\python.exe -m flask --app app run --host 127.0.0.1 --port 5000
```

If Windows provides `python` in place of the `py` launcher, use `python -m venv .venv` for the second command.

If virtual environment setup fails while installing pip, use an existing Python installation that includes pip.

```powershell
python -m pip install --user -r .\requirements.txt
python -m flask --app app init-db
python -m flask --app app run --host 127.0.0.1 --port 5000
```

### Update an existing copy

To apply the refreshed design to a working copy, stop Flask with `Ctrl+C`. Copy `templates/` and `static/` from the new ZIP over the folders in your project, then restart Flask with the same run command. Your account and attempt data stay in `instance/quiz.sqlite3`.

## Run on macOS or Linux

Use Python 3.10 or later and run these commands from the folder containing `app.py`.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m flask --app app init-db
.venv/bin/python -m flask --app app run --host 127.0.0.1 --port 5000
```

## Open the portal

After starting Flask, open [http://127.0.0.1:5000](http://127.0.0.1:5000) in your browser. Press `Ctrl+C` in the terminal to stop the server.

## Demo accounts

| Role | Username | Password |
| --- | --- | --- |
| Teacher | `teacher` | `teacher123` |
| Student | `student1` | `student123` |
| Student | `student2` | `student123` |

`init-db` creates the schema and seeds the demo accounts and two quizzes, **Python Fundamentals** and **Flask & SQLite**. Each quiz contains five questions and is worth 20 marks. Rerunning initialization preserves existing submissions and scores. The database is stored in `instance/quiz.sqlite3`.

## Project structure

| Path | Purpose |
| --- | --- |
| `app.py` | Flask routes, login and role checks, quiz validation, and scoring |
| `db.py`, `schema.sql` | SQLite connection, demo data, and database schema |
| `templates/` | Jinja2 pages for login, quizzes, results, and dashboards |
| `static/` | Shared CSS and the bundled sign-in photo |
| `tests/` | Automated checks using an isolated SQLite database |
| `EXAM_PRESENTATION.md` | Slide outline, viva practice, screenshot checklist, and recording walkthrough |

## How the portal works

1. At sign-in, Werkzeug checks the password against its stored hash. SQLite records failed attempts by normalized username, so the five-minute lockout applies across browsers. A successful login or an expired lockout resets the count.
2. A student can leave individual questions unanswered. Flask checks that each selected option belongs to its question and requires at least one answer. SQLite allows one attempt per student per quiz.
3. A correct answer earns 4 marks, a wrong answer costs 1 mark, and a blank answer earns 0. The final score is at least zero. The total is four times the number of questions. The grade uses the unrounded percentage. A starts at 80%, B starts at 60%, C starts at 40%, and Fail applies below 40%.
4. Students see their own attempts and results. The teacher dashboard lists every student–quiz pair, including those marked **Not attempted**.

## Run the verification suite

### Windows PowerShell

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

### macOS or Linux

```bash
.venv/bin/python -m unittest discover -s tests -v
```

The demo accounts are for your local exam setup. The `.gitignore` excludes the local database, virtual environment, and Python caches from your GitHub upload.
