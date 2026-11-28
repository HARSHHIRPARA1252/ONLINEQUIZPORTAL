CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('student', 'teacher'))
);

CREATE TABLE IF NOT EXISTS login_attempts (
    username TEXT PRIMARY KEY,
    failed_attempts INTEGER NOT NULL CHECK (failed_attempts BETWEEN 1 AND 3),
    locked_until REAL
);

CREATE TABLE IF NOT EXISTS quizzes (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY,
    quiz_id INTEGER NOT NULL REFERENCES quizzes (id),
    position INTEGER NOT NULL CHECK (position > 0),
    prompt TEXT NOT NULL,
    UNIQUE (quiz_id, position)
);

CREATE TABLE IF NOT EXISTS question_options (
    id INTEGER PRIMARY KEY,
    question_id INTEGER NOT NULL REFERENCES questions (id),
    position INTEGER NOT NULL CHECK (position > 0),
    text TEXT NOT NULL,
    is_correct INTEGER NOT NULL CHECK (is_correct IN (0, 1)),
    UNIQUE (question_id, position)
);

CREATE UNIQUE INDEX IF NOT EXISTS one_correct_option_per_question
    ON question_options (question_id)
    WHERE is_correct = 1;

CREATE TABLE IF NOT EXISTS attempts (
    id INTEGER PRIMARY KEY,
    student_id INTEGER NOT NULL REFERENCES users (id),
    quiz_id INTEGER NOT NULL REFERENCES quizzes (id),
    score INTEGER NOT NULL CHECK (score >= 0 AND score <= total_marks),
    total_marks INTEGER NOT NULL CHECK (total_marks > 0),
    percentage REAL NOT NULL CHECK (percentage BETWEEN 0 AND 100),
    grade TEXT NOT NULL CHECK (grade IN ('A', 'B', 'C', 'Fail')),
    UNIQUE (student_id, quiz_id)
);

CREATE TABLE IF NOT EXISTS attempt_answers (
    id INTEGER PRIMARY KEY,
    attempt_id INTEGER NOT NULL REFERENCES attempts (id) ON DELETE CASCADE,
    question_id INTEGER NOT NULL REFERENCES questions (id),
    selected_option_id INTEGER REFERENCES question_options (id),
    UNIQUE (attempt_id, question_id)
);
