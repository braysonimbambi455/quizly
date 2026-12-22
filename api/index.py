import os, secrets, string, datetime, re
import psycopg2
from psycopg2.extras import RealDictCursor
from flask import Flask, render_template, request, redirect, url_for, session, flash
from flask_wtf.csrf import CSRFProtect
from werkzeug.security import generate_password_hash, check_password_hash
from dotenv import load_dotenv
from werkzeug.middleware.proxy_fix import ProxyFix

load_dotenv()
DATABASE_URL = os.environ.get("DATABASE_URL")

app = Flask(__name__, template_folder='../templates', static_folder='../static')
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
app.config.update(
    SECRET_KEY=os.environ["SECRET_KEY"],
    SESSION_COOKIE_SECURE=False,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    WTF_CSRF_SSL_STRICT=False,
    WTF_CSRF_ENABLED=False,
)
csrf = CSRFProtect(app)
EDUCATOR_ROLES = {"lecturer", "educator", "teacher", "instructor", "professor", "tutor"}

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{3,30}$")
PASSWORD_MIN_LEN = 8
QUIZ_CODE_RE = re.compile(r"^[A-Z0-9]{6}$")
FULL_NAME_RE = re.compile(r"^[A-Za-z\s.'-]{2,100}$")

def validate_email(email):
    return bool(EMAIL_RE.match(email))

def validate_username(username):
    return bool(USERNAME_RE.match(username))

def validate_password(password):
    if len(password) < PASSWORD_MIN_LEN:
        return False, f"Password must be at least {PASSWORD_MIN_LEN} characters"
    if not re.search(r"[A-Z]", password):
        return False, "Password must contain at least one uppercase letter"
    if not re.search(r"[a-z]", password):
        return False, "Password must contain at least one lowercase letter"
    if not re.search(r"\d", password):
        return False, "Password must contain at least one number"
    return True, ""

def validate_full_name(name):
    return bool(FULL_NAME_RE.match(name))

def validate_quiz_code(code):
    return bool(QUIZ_CODE_RE.match(code))

def validate_quiz_title(title):
    return 3 <= len(title.strip()) <= 100

def validate_question(text):
    return 5 <= len(text.strip()) <= 500

def validate_option(opt):
    return 1 <= len(opt.strip()) <= 200

def sanitize_input(text, max_len=1000):
    text = text.strip()[:max_len]
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                .replace('"', "&quot;").replace("'", "&#x27;"))

QUESTION_TYPES = ("multiple_choice", "true_false", "short_answer", "matching")
MATCHING_SEPARATOR = "::"
MATCHING_PAIR_SEPARATOR = ";"
MATCHING_PAIR_PAIRS = 3

def normalize_short_answer(text):
    return " ".join((text or "").strip().lower().split())

def split_matching_options(options):
    """Return (lefts, rights) from a matching options string."""
    if MATCHING_SEPARATOR in (options or ""):
        left_part, right_part = options.split(MATCHING_SEPARATOR, 1)
        return left_part.split("|"), right_part.split("|")
    return [], []

def parse_matching_answer(answer):
    """Parse '1:2;2:3;3:1' into a set of (left_idx, right_idx) 1-based pairs."""
    pairs = set()
    for part in (answer or "").split(MATCHING_PAIR_SEPARATOR):
        part = part.strip()
        if not part or ":" not in part:
            continue
        left, right = part.split(":", 1)
        try:
            pairs.add((int(left), int(right)))
        except ValueError:
            continue
    return pairs

def format_matching_answer(pairs):
    return MATCHING_PAIR_SEPARATOR.join(f"{l}:{r}" for l, r in sorted(pairs))

def grade_question(qrow, chosen):
    """Return 1 if correct else 0. qrow has question_type/options/answer."""
    qtype = qrow.get("question_type") or "multiple_choice"
    if chosen is None:
        return 0
    if qtype == "short_answer":
        acceptable = [normalize_short_answer(a) for a in (qrow.get("answer") or "").split("|") if a.strip()]
        return 1 if normalize_short_answer(chosen) in acceptable else 0
    if qtype == "matching":
        return 1 if parse_matching_answer(chosen) == parse_matching_answer(qrow.get("answer")) else 0
    # multiple_choice / true_false: exact option text match
    return 1 if chosen == qrow.get("answer") else 0

def parse_questions_from_form(form):
    """Parse q0..qN from a form. Returns (questions, errors)."""
    questions = []
    errors = []
    i = 0
    while True:
        qtext = form.get(f"q{i}")
        if qtext is None:
            break
        qtext = sanitize_input(qtext)
        qtype = (form.get(f"q{i}_type") or "multiple_choice").strip()
        if qtype not in QUESTION_TYPES:
            qtype = "multiple_choice"
        if qtext.strip():
            if not validate_question(qtext):
                errors.append(f"Question {i+1}: must be 5-500 characters")
            elif qtype == "multiple_choice":
                opts = [sanitize_input(form.get(f"q{i}_o{j}", "")) for j in range(4)]
                opts = [o for o in opts if o]
                ans = sanitize_input(form.get(f"q{i}_ans", ""))
                if not (2 <= len(opts) <= 4) or not all(validate_option(o) for o in opts):
                    errors.append(f"Question {i+1}: provide 2-4 options, each 1-200 characters")
                elif ans not in opts:
                    errors.append(f"Question {i+1}: answer must match one of the options")
                else:
                    questions.append({
                        "index": i, "qtext": qtext, "question_type": qtype,
                        "options": "|".join(opts), "answer": ans,
                        "question_id": form.get(f"q{i}_id") or None,
                    })
            elif qtype == "true_false":
                ans = sanitize_input(form.get(f"q{i}_ans", ""))
                if ans not in ("True", "False"):
                    errors.append(f"Question {i+1}: select True or False as the correct answer")
                else:
                    questions.append({
                        "index": i, "qtext": qtext, "question_type": qtype,
                        "options": "True|False", "answer": ans,
                        "question_id": form.get(f"q{i}_id") or None,
                    })
            elif qtype == "short_answer":
                raw = sanitize_input(form.get(f"q{i}_ans", ""))
                acceptable = [p.strip() for p in raw.split("|") if p.strip()]
                if not acceptable or not all(1 <= len(p) <= 200 for p in acceptable):
                    errors.append(f"Question {i+1}: enter at least one correct answer (1-200 chars, separate alternatives with |)")
                else:
                    questions.append({
                        "index": i, "qtext": qtext, "question_type": qtype,
                        "options": "", "answer": "|".join(acceptable),
                        "question_id": form.get(f"q{i}_id") or None,
                    })
            else:  # matching
                lefts = [sanitize_input(form.get(f"q{i}_l{j}", "")) for j in range(MATCHING_PAIR_PAIRS)]
                rights = [sanitize_input(form.get(f"q{i}_r{j}", "")) for j in range(MATCHING_PAIR_PAIRS)]
                if not all(validate_option(o) for o in lefts + rights):
                    errors.append(f"Question {i+1}: each matching item must be 1-200 characters")
                else:
                    pairs_ok = True
                    pairs = set()
                    for j in range(MATCHING_PAIR_PAIRS):
                        p = form.get(f"q{i}_p{j}")
                        try:
                            right_idx = int(p)
                        except (TypeError, ValueError):
                            pairs_ok = False
                            break
                        if not (1 <= right_idx <= MATCHING_PAIR_PAIRS):
                            pairs_ok = False
                            break
                        pairs.add((j + 1, right_idx))
                    if not pairs_ok or len(pairs) != MATCHING_PAIR_PAIRS:
                        errors.append(f"Question {i+1}: match every left item to a different right item")
                    else:
                        questions.append({
                            "index": i, "qtext": qtext, "question_type": qtype,
                            "options": "|".join(lefts) + MATCHING_SEPARATOR + "|".join(rights),
                            "answer": format_matching_answer(pairs),
                            "question_id": form.get(f"q{i}_id") or None,
                        })
        i += 1
    if not questions:
        errors.append("At least one question required")
    return questions, errors

def db():
    return psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)

def init_db():
    with db() as c:
        cur = c.cursor()
        cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id SERIAL PRIMARY KEY,
            username TEXT UNIQUE NOT NULL,
            password TEXT NOT NULL,
            role TEXT NOT NULL,
            email TEXT,
            institution TEXT,
            reg_number TEXT,
            full_name TEXT
        );
        CREATE TABLE IF NOT EXISTS quizzes (
            id SERIAL PRIMARY KEY,
            code TEXT UNIQUE NOT NULL,
            title TEXT NOT NULL,
            lecturer_id INTEGER NOT NULL REFERENCES users(id),
            time_limit INTEGER DEFAULT 0,
            available_from TIMESTAMP,
            available_until TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS questions (
            id SERIAL PRIMARY KEY,
            quiz_id INTEGER NOT NULL REFERENCES quizzes(id),
            question TEXT NOT NULL,
            options TEXT NOT NULL,
            answer TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS results (
            id SERIAL PRIMARY KEY,
            quiz_id INTEGER NOT NULL REFERENCES quizzes(id),
            student_id INTEGER NOT NULL REFERENCES users(id),
            score INTEGER NOT NULL,
            total INTEGER NOT NULL,
            taken_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(quiz_id, student_id)
        );
        CREATE TABLE IF NOT EXISTS student_answers (
            id SERIAL PRIMARY KEY,
            result_id INTEGER NOT NULL REFERENCES results(id),
            question_id INTEGER NOT NULL REFERENCES questions(id),
            chosen_answer TEXT,
            is_correct INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS reset_tokens (
            token TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id),
            expires TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS quiz_progress (
            id SERIAL PRIMARY KEY,
            quiz_id INTEGER NOT NULL REFERENCES quizzes(id),
            student_id INTEGER NOT NULL REFERENCES users(id),
            question_id INTEGER NOT NULL REFERENCES questions(id),
            chosen_answer TEXT,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(quiz_id, student_id, question_id)
        );
        CREATE TABLE IF NOT EXISTS quiz_sessions (
            id SERIAL PRIMARY KEY,
            quiz_id INTEGER NOT NULL REFERENCES quizzes(id),
            student_id INTEGER NOT NULL REFERENCES users(id),
            started_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(quiz_id, student_id)
        );
        """)
        cur.execute("ALTER TABLE questions ADD COLUMN IF NOT EXISTS question_type TEXT NOT NULL DEFAULT 'multiple_choice'")
        cur.execute("ALTER TABLE quizzes ADD COLUMN IF NOT EXISTS available_from TIMESTAMP")
        cur.execute("ALTER TABLE quizzes ADD COLUMN IF NOT EXISTS available_until TIMESTAMP")
        c.commit()

init_db()

def gen_code():
    return ''.join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(6))

def finish_quiz(quiz, qs, answers, user_id):
    score = 0
    result_id = None
    with db() as c:
        cur = c.cursor()
        cur.execute(
            "INSERT INTO results(quiz_id,student_id,score,total) VALUES (%s,%s,%s,%s) RETURNING id",
            (quiz["id"], user_id, 0, len(qs)))
        result_id = cur.fetchone()["id"]
        for q in qs:
            chosen = answers.get(str(q["id"]))
            is_correct = 1 if grade_question(q, chosen) else 0
            if is_correct:
                score += 1
            cur.execute(
                "INSERT INTO student_answers(result_id,question_id,chosen_answer,is_correct) "
                "VALUES (%s,%s,%s,%s)", (result_id, q["id"], chosen, is_correct))
        cur.execute("UPDATE results SET score=%s WHERE id=%s", (score, result_id))
        # Clean up progress table and quiz session since answers are now permanent in student_answers
        cur.execute("DELETE FROM quiz_progress WHERE quiz_id=%s AND student_id=%s",
                    (quiz["id"], user_id))
        cur.execute("DELETE FROM quiz_sessions WHERE quiz_id=%s AND student_id=%s",
                    (quiz["id"], user_id))
        c.commit()
    quiz_id = quiz["id"]
    session.pop(f"quiz_start_{quiz_id}", None)
    session.pop(f"quiz_answers_{quiz_id}", None)
    return redirect(url_for("result", code=quiz["code"]))

@app.route("/")
def index():
    if "user_id" in session:
        return redirect(url_for("dashboard"))
    return render_template("home.html")

@app.route("/about")
def about():
    return render_template("about.html")

@app.route("/privacy")
def privacy():
    return render_template("privacy.html")

@app.route("/contact", methods=["GET", "POST"])
def contact():
    if request.method == "POST":
        name = sanitize_input(request.form.get("name", ""))
        email = sanitize_input(request.form.get("email", ""))
        subject = sanitize_input(request.form.get("subject", ""))
        message = sanitize_input(request.form.get("message", ""))

        errors = []
        if not name or len(name) < 2:
            errors.append("Please enter your name")
        if not validate_email(email):
            errors.append("Invalid email format")
        if not subject or len(subject) < 3:
            errors.append("Please enter a subject")
        if not message or len(message) < 10:
            errors.append("Message must be at least 10 characters")

        if errors:
            for e in errors:
                flash(e, "error")
            return redirect(url_for("contact"))

        flash("Thank you for your message. We'll get back to you soon.", "success")
        return redirect(url_for("contact"))

    return render_template("contact.html")

@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "POST":
        u = sanitize_input(request.form.get("username", ""))
        full_name = sanitize_input(request.form.get("full_name", ""))
        email = sanitize_input(request.form.get("email", ""))
        institution = sanitize_input(request.form.get("institution", ""))
        reg_number = sanitize_input(request.form.get("reg_number", ""))
        p = request.form.get("password", "")
        role = request.form.get("role", "")

        errors = []
        if not validate_username(u):
            errors.append("Username must be 3-30 alphanumeric characters or underscores")
        if not validate_full_name(full_name):
            errors.append("Full name must be 2-100 letters, spaces, dots, apostrophes, or hyphens")
        if not validate_email(email):
            errors.append("Invalid email format")
        ok, msg = validate_password(p)
        if not ok:
            errors.append(msg)
        if role not in EDUCATOR_ROLES and role != "student":
            errors.append("Invalid role")

        if errors:
            for e in errors:
                flash(e, "error")
            return redirect(url_for("signup"))
        try:
            hashed_pw = generate_password_hash(p)
            with db() as c:
                cur = c.cursor()
                cur.execute(
                    "INSERT INTO users(username,password,role,email,institution,reg_number,full_name) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                    (u, hashed_pw, role, email, institution, reg_number, full_name))
                c.commit()
            flash("Account created. Please log in.", "success")
            return redirect(url_for("login"))
        except psycopg2.IntegrityError:
            flash("Username or email taken", "error")
            return redirect(url_for("signup"))
    return render_template("signup.html")

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        u = sanitize_input(request.form.get("username", ""))
        p = request.form.get("password", "")
        if not u or not p:
            flash("Username/email and password required", "error")
            return redirect(url_for("login"))
        with db() as c:
            cur = c.cursor()
            cur.execute("SELECT * FROM users WHERE username=%s OR email=%s", (u, u))
            user = cur.fetchone()
        if user and check_password_hash(user["password"], p):
            session["user_id"] = user["id"]
            session["username"] = user["username"]
            session["full_name"] = user["full_name"] or user["username"]
            session["role"] = user["role"]
            return redirect(url_for("dashboard"))
        flash("Invalid credentials", "error")
    return render_template("login.html")

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))

@app.route("/forgot", methods=["GET", "POST"])
def forgot():
    if request.method == "POST":
        email = sanitize_input(request.form.get("email", ""))
        if not validate_email(email):
            flash("Invalid email format", "error")
            return redirect(url_for("forgot"))
        with db() as c:
            cur = c.cursor()
            cur.execute("SELECT * FROM users WHERE email=%s", (email,))
            user = cur.fetchone()
        if user:
            token = secrets.token_urlsafe(32)
            exp = (datetime.datetime.now() + datetime.timedelta(hours=1)).isoformat()
            with db() as c:
                cur = c.cursor()
                cur.execute(
                    "INSERT INTO reset_tokens(token,user_id,expires) VALUES (%s,%s,%s)",
                    (token, user["id"], exp))
                c.commit()
            flash(f"Reset link: /reset/{token}", "success")
        else:
            flash("If email exists, reset link sent.", "success")
        return redirect(url_for("login"))
    return render_template("forgot.html")

@app.route("/reset/<token>", methods=["GET", "POST"])
def reset(token):
    token = sanitize_input(token)
    with db() as c:
        cur = c.cursor()
        cur.execute("SELECT * FROM reset_tokens WHERE token=%s", (token,))
        rt = cur.fetchone()
    if not rt or datetime.datetime.fromisoformat(rt["expires"]) < datetime.datetime.now():
        flash("Invalid or expired token", "error")
        return redirect(url_for("login"))
    if request.method == "POST":
        p = request.form.get("password", "")
        ok, msg = validate_password(p)
        if not ok:
            flash(msg, "error")
            return redirect(url_for("reset", token=token))
        hashed_pw = generate_password_hash(p)
        with db() as c:
            cur = c.cursor()
            cur.execute("UPDATE users SET password=%s WHERE id=%s", (hashed_pw, rt["user_id"]))
            cur.execute("DELETE FROM reset_tokens WHERE token=%s", (token,))
            c.commit()
        flash("Password updated. Please log in.", "success")
        return redirect(url_for("login"))
    return render_template("reset.html", token=token)

@app.route("/dashboard")
def dashboard():
    if "user_id" not in session:
        return redirect(url_for("login"))
    if session["role"] != "student":
        with db() as c:
            cur = c.cursor()
            cur.execute("SELECT * FROM quizzes WHERE lecturer_id=%s", (session["user_id"],))
            quizzes = cur.fetchall()
            cur.execute("""SELECT COUNT(*) AS cnt FROM results r
                JOIN quizzes q ON r.quiz_id=q.id WHERE q.lecturer_id=%s""",
                (session["user_id"],))
            total_attempts = cur.fetchone()["cnt"]
            cur.execute("""SELECT COUNT(*) AS cnt FROM questions q2
                JOIN quizzes q ON q2.quiz_id=q.id WHERE q.lecturer_id=%s""",
                (session["user_id"],))
            total_questions = cur.fetchone()["cnt"]
            quiz_data = []
            for q in quizzes:
                cur.execute("SELECT COUNT(*) AS cnt FROM results WHERE quiz_id=%s", (q["id"],))
                attempt_count = cur.fetchone()["cnt"]
                cur.execute("SELECT COUNT(*) AS cnt FROM questions WHERE quiz_id=%s", (q["id"],))
                question_count = cur.fetchone()["cnt"]
                quiz_data.append({
                    "id": q["id"], "title": q["title"], "code": q["code"],
                    "time_limit": q["time_limit"] if q.get("time_limit") else 0,
                    "attempt_count": attempt_count, "question_count": question_count,
                })
        return render_template("lecturer_dashboard.html", quizzes=quiz_data,
                               total_attempts=total_attempts, total_questions=total_questions,
                               role=session["role"])
    with db() as c:
        cur = c.cursor()
        cur.execute("SELECT COUNT(*) AS cnt FROM results WHERE student_id=%s", (session["user_id"],))
        total_quizzes_taken = cur.fetchone()["cnt"]
        cur.execute("SELECT AVG(score*1.0/total*100) AS avg FROM results WHERE student_id=%s",
                    (session["user_id"],))
        avg_score = cur.fetchone()["avg"]
        cur.execute("""SELECT COUNT(*) AS cnt FROM results
            WHERE student_id=%s AND score*1.0/total >= 0.5""", (session["user_id"],))
        certificates_earned = cur.fetchone()["cnt"]
        cur.execute("""SELECT r.*, q.title, q.code FROM results r
            JOIN quizzes q ON r.quiz_id=q.id WHERE r.student_id=%s
            ORDER BY r.taken_at DESC LIMIT 5""", (session["user_id"],))
        recent_results = cur.fetchall()
    return render_template("student_dashboard.html",
                           total_quizzes_taken=total_quizzes_taken,
                           avg_score=avg_score or 0,
                           certificates_earned=certificates_earned,
                           recent_results=recent_results)

def parse_pasted_questions(text):
    """Parse pasted question text into a list of cards shaped for the create form."""
    questions = []
    blocks = re.split(r"\n\s*\n", (text or "").replace("\r", ""))
    for raw in blocks:
        raw = raw.strip()
        if not raw:
            continue
        lines = [l.strip() for l in raw.split("\n") if l.strip()]
        if not lines:
            continue
        answer_line = None
        body = []
        for line in lines:
            m = re.match(r"^(?:answer|correct|ans)\s*[:\-]\s*(.+)$", line, re.IGNORECASE)
            if m and answer_line is None:
                answer_line = m.group(1).strip()
            else:
                body.append(line)
        if not body:
            continue
        question_text = re.sub(r"^\s*\d+[.)]\s*", "", body[0]).strip()
        # Skip reasoning/explanation lines that aren't actual questions
        if re.match(r"^(reasoning|explanation|answer|note):", question_text, re.IGNORECASE):
            continue
        option_lines = body[1:]
        # True/False
        if option_lines == [] and answer_line and re.match(r"^(true|false)$", answer_line, re.IGNORECASE):
            questions.append({
                "type": "true_false",
                "question": question_text,
                "answer": answer_line[:1].upper() + answer_line[1:].lower(),
            })
            continue
        # Short answer (no options)
        if option_lines == []:
            questions.append({
                "type": "short_answer",
                "question": question_text,
                "answer": answer_line or "",
            })
            continue
        # Multiple choice
        opts = []
        for line in option_lines:
            m = re.match(r"^\s*[A-Da-d][.)]\s*(.+)$", line)
            if m:
                opts.append(m.group(1).strip())
            else:
                opts.append(line)
        opts = opts[:4]
        if len(opts) < 2:
            questions.append({
                "type": "short_answer",
                "question": question_text,
                "answer": opts[0] if opts else "",
            })
            continue
        answer_idx = -1
        if answer_line:
            am = re.match(r"^\s*([A-Da-d])\s*$", answer_line)
            if am:
                answer_idx = ord(am.group(1).upper()) - 65
            else:
                low = answer_line.lower()
                for k, o in enumerate(opts):
                    if o and o.lower() == low:
                        answer_idx = k
                        break
        questions.append({
            "type": "multiple_choice",
            "question": question_text,
            "options": opts,
            "answerIdx": answer_idx,
        })
    return questions


@app.route("/quiz/create", methods=["GET", "POST"])
def create_quiz():
    if "user_id" not in session or session["role"] not in EDUCATOR_ROLES:
        return redirect(url_for("login"))
    if request.method == "POST":
        title = sanitize_input(request.form.get("title", ""))
        if not validate_quiz_title(title):
            flash("Quiz title must be 3-100 characters", "error")
            return redirect(url_for("create_quiz"))
        time_limit = request.form.get("time_limit", "0")
        try:
            time_limit = int(time_limit)
            if time_limit < 0 or time_limit > 300:
                time_limit = 0
        except ValueError:
            time_limit = 0

        available_from_date = request.form.get("available_from_date", "") or None
        available_from_time = request.form.get("available_from_time", "") or None
        available_until_date = request.form.get("available_until_date", "") or None
        available_until_time = request.form.get("available_until_time", "") or None

        # Combine date + time into a single timestamp
        available_from = None
        if available_from_date:
            available_from = available_from_date + " " + (available_from_time or "00:00:00")
        available_until = None
        if available_until_date:
            available_until = available_until_date + " " + (available_until_time or "00:00:00")

        # Validate schedule: if both set, available_from must be before available_until
        if available_from and available_until and available_from >= available_until:
            flash("Available From must be before Available Until", "error")
            return redirect(url_for("create_quiz"))

        questions, errors = parse_questions_from_form(request.form)
        if errors:
            for e in errors:
                flash(e, "error")
            return redirect(url_for("create_quiz"))

        code = gen_code()
        with db() as c:
            cur = c.cursor()
            cur.execute(
                "INSERT INTO quizzes(code,title,lecturer_id,time_limit,available_from,available_until) VALUES (%s,%s,%s,%s,%s,%s) RETURNING id",
                (code, title, session["user_id"], time_limit, available_from, available_until))
            qid = cur.fetchone()["id"]
            for q in questions:
                cur.execute(
                    "INSERT INTO questions(quiz_id,question,options,answer,question_type) "
                    "VALUES (%s,%s,%s,%s,%s)",
                    (qid, q["qtext"], q["options"], q["answer"], q.get("question_type", "multiple_choice")))
            c.commit()
        flash(f"Quiz created. Share code: {code}", "success")
        session.pop("pasted_questions", None)
        return redirect(url_for("dashboard"))
    preloaded = session.get("pasted_questions")
    if preloaded:
        flash(f"{len(preloaded)} pasted question(s) loaded. Review each answer, then save.", "info")
    return render_template("create_quiz.html", preloaded=preloaded)

@app.route("/quiz/create/paste", methods=["GET", "POST"])
def paste_questions():
    if "user_id" not in session or session["role"] not in EDUCATOR_ROLES:
        return redirect(url_for("login"))
    if request.method == "POST":
        text = request.form.get("paste_text", "")
        parsed = parse_pasted_questions(text)
        if not parsed:
            flash("Could not parse any questions. Please check the format (one question per block, separate with a blank line).", "error")
            return render_template("paste_questions.html", paste_text=text)
        session["pasted_questions"] = parsed
        session.modified = True
        return redirect(url_for("create_quiz"))
    return render_template("paste_questions.html")

@app.route("/quiz/<int:qid>/edit", methods=["GET", "POST"])
def edit_quiz(qid):
    if "user_id" not in session or session["role"] not in EDUCATOR_ROLES:
        return redirect(url_for("login"))
    with db() as c:
        cur = c.cursor()
        cur.execute("SELECT * FROM quizzes WHERE id=%s AND lecturer_id=%s",
                    (qid, session["user_id"]))
        quiz = cur.fetchone()
        if not quiz:
            flash("Quiz not found", "error")
            return redirect(url_for("dashboard"))

        cur.execute("SELECT COUNT(*) AS cnt FROM results WHERE quiz_id=%s", (qid,))
        attempt_count = cur.fetchone()["cnt"]
        if attempt_count > 0:
            flash("Cannot edit this quiz after students have taken it. "
                  "Delete the quiz and create a new one instead.", "error")
            return redirect(url_for("dashboard"))

        if request.method == "POST":
            title = sanitize_input(request.form.get("title", ""))
            if not validate_quiz_title(title):
                flash("Quiz title must be 3-100 characters", "error")
                return redirect(url_for("edit_quiz", qid=qid))

            time_limit = request.form.get("time_limit", "0")
            try:
                time_limit = int(time_limit)
                if time_limit < 0 or time_limit > 300:
                    time_limit = 0
            except ValueError:
                time_limit = 0

            available_from_date = request.form.get("available_from_date", "") or None
            available_from_time = request.form.get("available_from_time", "") or None
            available_until_date = request.form.get("available_until_date", "") or None
            available_until_time = request.form.get("available_until_time", "") or None

            # Combine date + time into a single timestamp
            available_from = None
            if available_from_date:
                available_from = available_from_date + " " + (available_from_time or "00:00:00")
            available_until = None
            if available_until_date:
                available_until = available_until_date + " " + (available_until_time or "00:00:00")

            # Validate schedule: if both set, available_from must be before available_until
            if available_from and available_until and available_from >= available_until:
                flash("Available From must be before Available Until", "error")
                return redirect(url_for("edit_quiz", qid=qid))

            cur.execute("UPDATE quizzes SET title=%s, time_limit=%s, available_from=%s, available_until=%s WHERE id=%s",
                        (title, time_limit, available_from, available_until, qid))
            c.commit()
            flash("Quiz updated", "success")
            return redirect(url_for("dashboard"))

    return render_template("edit_quiz.html", quiz=quiz)

@app.route("/quiz/<int:qid>/questions/edit")
def edit_questions(qid):
    if "user_id" not in session or session["role"] not in EDUCATOR_ROLES:
        return redirect(url_for("login"))
    with db() as c:
        cur = c.cursor()
        cur.execute("SELECT * FROM quizzes WHERE id=%s AND lecturer_id=%s",
                    (qid, session["user_id"]))
        quiz = cur.fetchone()
        if not quiz:
            flash("Quiz not found", "error")
            return redirect(url_for("dashboard"))
        cur.execute("SELECT * FROM questions WHERE quiz_id=%s ORDER BY id", (qid,))
        questions = cur.fetchall()
        # Enrich matching questions with parsed left/right items and pairing.
        enriched = []
        for q in questions:
            q = dict(q)
            qtype = q.get("question_type") or "multiple_choice"
            if qtype == "matching":
                q["lefts"], q["rights"] = split_matching_options(q.get("options") or "")
                pairs = parse_matching_answer(q.get("answer") or "")
                q["pairing"] = [pairs.get(i + 1, 1) for i in range(MATCHING_PAIR_PAIRS)]
            else:
                q["lefts"], q["rights"], q["pairing"] = [], [], []
            enriched.append(q)
        questions = enriched
        cur.execute("SELECT COUNT(*) AS cnt FROM results WHERE quiz_id=%s", (qid,))
        attempt_count = cur.fetchone()["cnt"]
    return render_template("edit_questions.html", quiz=quiz,
                           questions=questions, attempt_count=attempt_count)

@app.route("/quiz/<int:qid>/questions/edit", methods=["POST"])
def edit_questions_post(qid):
    if "user_id" not in session or session["role"] not in EDUCATOR_ROLES:
        return redirect(url_for("login"))
    with db() as c:
        cur = c.cursor()
        cur.execute("SELECT * FROM quizzes WHERE id=%s AND lecturer_id=%s",
                    (qid, session["user_id"]))
        quiz = cur.fetchone()
        if not quiz:
            flash("Quiz not found", "error")
            return redirect(url_for("dashboard"))

        cur.execute("SELECT COUNT(*) AS cnt FROM results WHERE quiz_id=%s", (qid,))
        if cur.fetchone()["cnt"] > 0:
            flash("Cannot edit questions after students have taken this quiz. "
                  "Delete the quiz and create a new one instead.", "error")
            return redirect(url_for("edit_questions", qid=qid))

        questions, errors = parse_questions_from_form(request.form)
        if errors:
            for e in errors:
                flash(e, "error")
            return redirect(url_for("edit_questions", qid=qid))

        cur.execute("SELECT id FROM questions WHERE quiz_id=%s", (qid,))
        existing_ids = {r["id"] for r in cur.fetchall()}
        submitted_ids = {int(q["question_id"]) for q in questions if q["question_id"]}

        removed = existing_ids - submitted_ids
        if removed:
            cur.execute("DELETE FROM questions WHERE id = ANY(%s)", (list(removed),))

        for q in questions:
            if q["question_id"]:
                cur.execute(
                    "UPDATE questions SET question=%s, options=%s, answer=%s, question_type=%s "
                    "WHERE id=%s AND quiz_id=%s",
                    (q["qtext"], q["options"], q["answer"], q.get("question_type", "multiple_choice"),
                     int(q["question_id"]), qid))
            else:
                cur.execute(
                    "INSERT INTO questions(quiz_id,question,options,answer,question_type) "
                    "VALUES (%s,%s,%s,%s,%s)",
                    (qid, q["qtext"], q["options"], q["answer"], q.get("question_type", "multiple_choice")))

        c.commit()
    flash("Questions updated", "success")
    return redirect(url_for("edit_questions", qid=qid))

@app.route("/quiz/enter", methods=["POST"])
def enter_quiz():
    if "user_id" not in session or session["role"] != "student":
        return redirect(url_for("login"))
    code = request.form.get("code", "").strip().upper()
    if not validate_quiz_code(code):
        flash("Invalid quiz code format (6 uppercase letters/numbers)", "error")
        return redirect(url_for("dashboard"))
    with db() as c:
        cur = c.cursor()
        cur.execute("SELECT * FROM quizzes WHERE code=%s", (code,))
        quiz = cur.fetchone()
        if not quiz:
            flash("Invalid code", "error")
            return redirect(url_for("dashboard"))
        cur.execute("SELECT * FROM results WHERE quiz_id=%s AND student_id=%s",
                    (quiz["id"], session["user_id"]))
        r = cur.fetchone()
    if r:
        flash("Already taken this quiz", "error")
        return redirect(url_for("dashboard"))
    # Persist quiz start server-side so the timer survives browser close
    with db() as c:
        cur = c.cursor()
        cur.execute("""
            INSERT INTO quiz_sessions (quiz_id, student_id, started_at)
            VALUES (%s, %s, %s)
            ON CONFLICT (quiz_id, student_id)
            DO UPDATE SET started_at = EXCLUDED.started_at
        """, (quiz["id"], session["user_id"], datetime.datetime.now().isoformat()))
        c.commit()
    return redirect(url_for("take_quiz", code=code))

@app.route("/quiz/<code>", methods=["GET", "POST"])
@csrf.exempt
def take_quiz(code):
    if "user_id" not in session or session["role"] != "student":
        return redirect(url_for("login"))
    with db() as c:
        cur = c.cursor()
        cur.execute("SELECT * FROM quizzes WHERE code=%s", (code.upper(),))
        quiz = cur.fetchone()
        if not quiz:
            flash("Quiz not found", "error")
            return redirect(url_for("dashboard"))
        # Guard: a result already exists → send them straight to it
        cur.execute("SELECT id FROM results WHERE quiz_id=%s AND student_id=%s",
                    (quiz["id"], session["user_id"]))
        if cur.fetchone():
            session.pop(f"quiz_start_{quiz['id']}", None)
            session.pop(f"quiz_answers_{quiz['id']}", None)
            cur.execute("DELETE FROM quiz_progress WHERE quiz_id=%s AND student_id=%s",
                        (quiz["id"], session["user_id"]))
            cur.execute("DELETE FROM quiz_sessions WHERE quiz_id=%s AND student_id=%s",
                        (quiz["id"], session["user_id"]))
            c.commit()
            return redirect(url_for("result", code=code))
        cur.execute("SELECT * FROM questions WHERE quiz_id=%s ORDER BY id", (quiz["id"],))
        qs = cur.fetchall()

        # Schedule enforcement
        now = datetime.datetime.now()
        if quiz.get("available_from"):
            af = quiz["available_from"]
            if hasattr(af, "replace"):
                af = af.replace(tzinfo=None)
            if now < af:
                flash(f"This quiz is not available yet. It opens at {af.strftime('%Y-%m-%d %H:%M')}.", "error")
                return redirect(url_for("dashboard"))
        if quiz.get("available_until"):
            au = quiz["available_until"]
            if hasattr(au, "replace"):
                au = au.replace(tzinfo=None)
            if now > au:
                flash(f"This quiz has closed. It was available until {au.strftime('%Y-%m-%d %H:%M')}.", "error")
                return redirect(url_for("dashboard"))

        # Load saved progress from database so answers survive browser close
        cur.execute("SELECT question_id, chosen_answer FROM quiz_progress WHERE quiz_id=%s AND student_id=%s",
                    (quiz["id"], session["user_id"]))
        progress_rows = cur.fetchall()
        progress_map = {str(row["question_id"]): row["chosen_answer"] for row in progress_rows}

    quiz_id = quiz["id"]
    answers_key = f"quiz_answers_{quiz_id}"

    # progress_map already loaded from DB inside the with block (source of truth).
    # Merge session cache with DB progress (DB wins on conflict)
    if answers_key not in session:
        session[answers_key] = {}
    session_answers = session.get(answers_key, {})
    merged = dict(session_answers)
    merged.update(progress_map)
    session[answers_key] = merged
    session.modified = True

    # Persisted start time from quiz_sessions (survives browser close)
    time_limit = quiz["time_limit"] if quiz["time_limit"] else 0
    start_time_str = None
    with db() as ts:
        tcur = ts.cursor()
        tcur.execute("SELECT started_at FROM quiz_sessions WHERE quiz_id=%s AND student_id=%s",
                     (quiz_id, session["user_id"]))
        ts_row = tcur.fetchone()
        if ts_row:
            start_time_str = ts_row["started_at"]
            if hasattr(start_time_str, "isoformat"):
                start_time_str = start_time_str.isoformat()
    # Backfill session for template convenience only
    if start_time_str:
        session[f"quiz_start_{quiz_id}"] = start_time_str

    time_remaining = time_limit * 60 if time_limit > 0 else None

    if request.method == "GET" and time_limit > 0 and not start_time_str:
        # First time starting: record started_at server-side
        with db() as pc:
            pcur = pc.cursor()
            pcur.execute("""
                INSERT INTO quiz_sessions (quiz_id, student_id, started_at)
                VALUES (%s, %s, %s)
                ON CONFLICT (quiz_id, student_id)
                DO UPDATE SET started_at = EXCLUDED.started_at
            """, (quiz_id, session["user_id"], datetime.datetime.now().isoformat()))
            pc.commit()
        start_time_str = datetime.datetime.now().isoformat()
        session[f"quiz_start_{quiz_id}"] = start_time_str

    if request.method == "GET" and start_time_str and time_limit > 0:
        start_time = datetime.datetime.fromisoformat(start_time_str)
        elapsed = (datetime.datetime.now() - start_time).total_seconds()
        time_remaining = max(0, time_limit * 60 - int(elapsed))
        if time_remaining <= 0:
            answers = dict(progress_map)
            return finish_quiz(quiz, qs, answers, session["user_id"])

    if not qs:
        flash("No questions in this quiz", "error")
        return redirect(url_for("dashboard"))

    q_index = request.args.get("q", type=int, default=0)
    if q_index < 0:
        q_index = 0
    if q_index >= len(qs):
        q_index = len(qs) - 1

    current_q = qs[q_index]
    # Read current answer from the DB source of truth
    current_answer = progress_map.get(str(current_q["id"]))
    # Fall back to session cache if DB has nothing
    if current_answer is None:
        current_answer = session.get(answers_key, {}).get(str(current_q["id"]))

    qtype = current_q.get("question_type") or "multiple_choice"
    current_match = None
    if qtype == "matching" and current_answer:
        pairs = parse_matching_answer(current_answer)
        current_match = [pairs.get(j + 1, 0) for j in range(MATCHING_PAIR_PAIRS)]

    if request.method == "POST":
        action = request.form.get("action", "next")
        chosen = request.form.get("answer")

        if action == "exit":
            # Keep progress in DB so student can resume; clear session + quiz_sessions
            session.pop(f"quiz_start_{quiz_id}", None)
            session.pop(answers_key, None)
            session.modified = True
            with db() as pc:
                pcur = pc.cursor()
                pcur.execute("DELETE FROM quiz_sessions WHERE quiz_id=%s AND student_id=%s",
                             (quiz_id, session["user_id"]))
                pc.commit()
            flash("Quiz exited. Your answers are saved and you can resume later.", "info")
            return redirect(url_for("dashboard"))

        qtype = current_q.get("question_type") or "multiple_choice"
        if qtype == "matching":
            pairs = []
            for j in range(MATCHING_PAIR_PAIRS):
                right_idx = request.form.get(f"match_{j}")
                try:
                    right_num = int(right_idx)
                except (TypeError, ValueError):
                    right_num = 0
                if right_num >= 1:
                    pairs.append((j + 1, right_num))
            chosen = format_matching_answer(set(pairs)) if pairs else None

        if chosen:
            session[answers_key][str(current_q["id"])] = chosen
            session.modified = True

        # Persist answer server-side as the source of truth
        with db() as pc:
            pcur = pc.cursor()
            pcur.execute("""
                INSERT INTO quiz_progress (quiz_id, student_id, question_id, chosen_answer)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (quiz_id, student_id, question_id)
                DO UPDATE SET chosen_answer = EXCLUDED.chosen_answer,
                              updated_at = CURRENT_TIMESTAMP
            """, (quiz_id, session["user_id"], current_q["id"], chosen))
            pc.commit()

        if action == "prev" and q_index > 0:
            return redirect(url_for("take_quiz", code=code) + f"?q={q_index - 1}")
        elif action == "next" and q_index + 1 < len(qs):
            return redirect(url_for("take_quiz", code=code) + f"?q={q_index + 1}")
        else:
            answers = dict(progress_map)
            answers[str(current_q["id"])] = chosen
            return finish_quiz(quiz, qs, answers, session["user_id"])

    return render_template("take_quiz.html", quiz=quiz, question=current_q,
                           q_index=q_index, total=len(qs), time_limit=time_limit,
                           time_remaining=time_remaining, current_answer=current_answer,
                           current_match=current_match)

@app.route("/result/<code>")
def result(code):
    if "user_id" not in session:
        return redirect(url_for("login"))
    with db() as c:
        cur = c.cursor()
        cur.execute("SELECT * FROM quizzes WHERE code=%s", (code.upper(),))
        quiz = cur.fetchone()
        if not quiz:
            flash("Quiz not found", "error")
            return redirect(url_for("dashboard"))
        cur.execute("SELECT * FROM results WHERE quiz_id=%s AND student_id=%s",
                    (quiz["id"], session["user_id"]))
        r = cur.fetchone()
        if not r:
            flash("You have not taken this quiz", "error")
            return redirect(url_for("dashboard"))
        cur.execute("""SELECT q.*, sa.chosen_answer, sa.is_correct
            FROM questions q
            LEFT JOIN student_answers sa ON q.id = sa.question_id AND sa.result_id = %s
            WHERE q.quiz_id = %s ORDER BY q.id""", (r["id"], quiz["id"]))
        questions = cur.fetchall()
    circumference = 2 * 3.14159 * 54
    return render_template("result.html", quiz=quiz, result=r,
                           username=session.get("username"),
                           code=code, circumference=circumference, questions=questions)

@app.route("/results")
def results_history():
    if "user_id" not in session or session["role"] not in EDUCATOR_ROLES:
        return redirect(url_for("login"))
    with db() as c:
        cur = c.cursor()
        cur.execute("""SELECT r.*, q.title, q.code, u.username, u.full_name,
                u.institution, u.reg_number
            FROM results r
            JOIN quizzes q ON r.quiz_id=q.id
            JOIN users u ON r.student_id=u.id
            WHERE q.lecturer_id=%s ORDER BY r.taken_at DESC""",
            (session["user_id"],))
        rows = cur.fetchall()
    return render_template("results.html", rows=rows)

@app.route("/quiz/<int:qid>/results")
def quiz_results(qid):
    if "user_id" not in session or session["role"] not in EDUCATOR_ROLES:
        return redirect(url_for("login"))
    with db() as c:
        cur = c.cursor()
        cur.execute("SELECT * FROM quizzes WHERE id=%s AND lecturer_id=%s",
                    (qid, session["user_id"]))
        quiz = cur.fetchone()
        if not quiz:
            flash("Quiz not found", "error")
            return redirect(url_for("dashboard"))
        cur.execute("""SELECT r.*, u.username, u.full_name, u.reg_number, u.institution
            FROM results r JOIN users u ON r.student_id=u.id
            WHERE r.quiz_id=%s ORDER BY r.score DESC, r.taken_at""", (qid,))
        rows = cur.fetchall()
        cur.execute("""SELECT COUNT(*) as total_students,
            AVG(score*1.0/total*100) as avg_percentage,
            MAX(score) as max_score,
            MIN(score) as min_score
            FROM results WHERE quiz_id=%s""", (qid,))
        stats = cur.fetchone()
    return render_template("quiz_results.html", quiz=quiz, rows=rows, stats=stats)

@app.route("/quiz/<int:qid>/analytics")
def question_analytics(qid):
    if "user_id" not in session or session["role"] not in EDUCATOR_ROLES:
        return redirect(url_for("login"))
    with db() as c:
        cur = c.cursor()
        cur.execute("SELECT * FROM quizzes WHERE id=%s AND lecturer_id=%s",
                    (qid, session["user_id"]))
        quiz = cur.fetchone()
        if not quiz:
            flash("Quiz not found", "error")
            return redirect(url_for("dashboard"))
        cur.execute("SELECT * FROM questions WHERE quiz_id=%s ORDER BY id", (qid,))
        questions = cur.fetchall()
        cur.execute("""SELECT sa.question_id, sa.result_id, sa.chosen_answer, sa.is_correct
            FROM student_answers sa
            JOIN results r ON sa.result_id = r.id
            WHERE r.quiz_id=%s""", (qid,))
        answers = cur.fetchall()

    total_attempts = len({a["result_id"] for a in answers})
    analytics = []
    for q in questions:
        q_answers = [a for a in answers if a["question_id"] == q["id"]]
        answered = len(q_answers)
        correct = sum(1 for a in q_answers if a["is_correct"] == 1)
        entry = {
            "id": q["id"],
            "question": q["question"],
            "question_type": q.get("question_type") or "multiple_choice",
            "answered": answered,
            "correct": correct,
            "incorrect": answered - correct,
            "attempts": total_attempts,
            "pct": round((correct * 100.0 / answered), 1) if answered else 0.0,
            "options": [],
            "distribution": {},
        }
        if entry["question_type"] == "matching":
            lefts, rights = split_matching_options(q["options"] or "")
            entry["lefts"] = lefts
            entry["rights"] = rights
            correct_pairs = parse_matching_answer(q["answer"] or "")
            pair_stats = []
            for l in range(1, MATCHING_PAIR_PAIRS + 1):
                target_right = next((r for (ll, r) in correct_pairs if ll == l), None)
                hit = 0
                for a in q_answers:
                    chosen_pairs = parse_matching_answer(a["chosen_answer"] or "")
                    if (l, target_right) in chosen_pairs:
                        hit += 1
                pair_stats.append({
                    "left": lefts[l - 1] if l - 1 < len(lefts) else str(l),
                    "correct_right": rights[target_right - 1] if target_right and target_right - 1 < len(rights) else "",
                    "correct": hit,
                })
            entry["pair_stats"] = pair_stats
        else:
            opts = (q["options"] or "").split("|") if q["options"] else []
            dist = {o: 0 for o in opts}
            for a in q_answers:
                dist[a["chosen_answer"]] = dist.get(a["chosen_answer"], 0) + 1
            entry["options"] = opts
            entry["distribution"] = dist
        analytics.append(entry)

    return render_template("analytics.html", quiz=quiz, analytics=analytics,
                           total_attempts=total_attempts)

@app.route("/quiz/<int:qid>/questions")
def view_questions(qid):
    if "user_id" not in session or session["role"] not in EDUCATOR_ROLES:
        return redirect(url_for("login"))
    with db() as c:
        cur = c.cursor()
        cur.execute("SELECT * FROM quizzes WHERE id=%s AND lecturer_id=%s",
                    (qid, session["user_id"]))
        quiz = cur.fetchone()
        if not quiz:
            flash("Quiz not found", "error")
            return redirect(url_for("dashboard"))
        cur.execute("SELECT * FROM questions WHERE quiz_id=%s", (qid,))
        questions = cur.fetchall()
    return render_template("view_questions.html", quiz=quiz, questions=questions)

@app.route("/quiz/<int:qid>/delete", methods=["POST"])
def delete_quiz(qid):
    if "user_id" not in session or session["role"] not in EDUCATOR_ROLES:
        return redirect(url_for("login"))
    with db() as c:
        cur = c.cursor()
        cur.execute("SELECT id FROM quizzes WHERE id=%s AND lecturer_id=%s",
                    (qid, session["user_id"]))
        quiz = cur.fetchone()
        if not quiz:
            flash("Quiz not found", "error")
            return redirect(url_for("dashboard"))
        cur.execute("""DELETE FROM student_answers WHERE result_id IN
                     (SELECT id FROM results WHERE quiz_id=%s)""", (qid,))
        cur.execute("DELETE FROM results WHERE quiz_id=%s", (qid,))
        cur.execute("DELETE FROM questions WHERE quiz_id=%s", (qid,))
        cur.execute("DELETE FROM quizzes WHERE id=%s AND lecturer_id=%s",
                    (qid, session["user_id"]))
        c.commit()
    flash("Quiz deleted", "success")
    return redirect(url_for("dashboard"))

@app.route("/certificate/<code>")
def certificate_pdf(code):
    if "user_id" not in session:
        return redirect(url_for("login"))
    with db() as c:
        cur = c.cursor()
        cur.execute("SELECT * FROM quizzes WHERE code=%s", (code.upper(),))
        quiz = cur.fetchone()
        if not quiz:
            flash("Quiz not found", "error")
            return redirect(url_for("dashboard"))
        cur.execute("SELECT * FROM results WHERE quiz_id=%s AND student_id=%s",
                    (quiz["id"], session["user_id"]))
        r = cur.fetchone()
        if not r:
            flash("You have not taken this quiz", "error")
            return redirect(url_for("dashboard"))

    percentage = (r['score'] * 1.0 / r['total']) * 100 if r['total'] else 0
    if percentage >= 80:
        grade = "A"
    elif percentage >= 65:
        grade = "B"
    elif percentage >= 50:
        grade = "C"
    elif percentage >= 40:
        grade = "D"
    else:
        grade = "E"

    from reportlab.lib.pagesizes import letter
    from reportlab.pdfgen import canvas
    from reportlab.lib.colors import HexColor
    from flask import Response
    import io

    NAVY = HexColor("#1e3a5f")
    NAVY_DARK = HexColor("#0f2a44")
    GOLD = HexColor("#c5a059")
    INK = HexColor("#111827")
    MUTED = HexColor("#4b5563")
    BORDER = HexColor("#e2e8f0")
    PAPER = HexColor("#ffffff")

    buf = io.BytesIO()
    cv = canvas.Canvas(buf, pagesize=letter)
    width, height = letter

    # Outer paper + corner frame (matches certificate_preview.html)
    cv.setFillColor(PAPER)
    cv.rect(0, 0, width, height, fill=1, stroke=0)
    cv.setStrokeColor(BORDER)
    cv.setLineWidth(1)
    cv.roundRect(40, 40, width - 80, height - 80, 18, stroke=1, fill=0)
    cv.setStrokeColor(NAVY)
    cv.setLineWidth(2)
    corner = 26
    cv.roundRect(52, 52, corner, corner, 6, stroke=1, fill=0)                      # top-left
    cv.roundRect(width - 52 - corner, 52, corner, corner, 6, stroke=1, fill=0)     # top-right
    cv.roundRect(52, height - 52 - corner, corner, corner, 6, stroke=1, fill=0)    # bottom-left
    cv.roundRect(width - 52 - corner, height - 52 - corner, corner, corner, 6, stroke=1, fill=0)  # bottom-right
    cv.setStrokeColor(BORDER)
    cv.setLineWidth(1)
    cv.roundRect(58, 58, width - 116, height - 116, 14, stroke=1, fill=0)          # inner frame

    # Badge image (badge.jpg) at top — replaces the drawn seal icon
    badge_path = os.path.join(os.path.dirname(__file__), '..', 'static', 'badge.jpg')
    badge_size = 130
    badge_x = (width - badge_size) / 2
    badge_y = height - 150
    if os.path.exists(badge_path):
        try:
            cv.drawImage(badge_path, badge_x, badge_y, width=badge_size,
                         height=badge_size, preserveAspectRatio=True, mask='auto')
        except Exception:
            pass

    # Title
    cv.setFillColor(INK)
    cv.setFont("Helvetica-Bold", 26)
    cv.drawCentredString(width / 2, badge_y - 24, "Certificate of Achievement")

    # Subtitle
    cv.setFillColor(MUTED)
    cv.setFont("Helvetica", 13)
    cv.drawCentredString(width / 2, badge_y - 48, "This certifies that")

    # Name
    cv.setFillColor(INK)
    cv.setFont("Helvetica-Bold", 26)
    cv.drawCentredString(width / 2, badge_y - 78, session.get("full_name") or session["username"])

    # Subtitle
    cv.setFillColor(MUTED)
    cv.setFont("Helvetica", 13)
    cv.drawCentredString(width / 2, badge_y - 102, "has successfully completed the quiz")

    # Quiz title
    cv.setFillColor(NAVY)
    cv.setFont("Helvetica-Bold", 20)
    cv.drawCentredString(width / 2, badge_y - 126, quiz['title'])

    # Score
    cv.setFillColor(MUTED)
    cv.setFont("Helvetica", 14)
    cv.drawCentredString(width / 2, badge_y - 152, f"Score: {r['score']} / {r['total']}   ({percentage:.0f}%)")

    # Grade badge (navy pill)
    badge_text = f"Grade: {grade}  ({percentage:.0f}%)"
    cv.setFont("Helvetica-Bold", 15)
    badge_w = cv.stringWidth(badge_text, "Helvetica-Bold", 15) + 36
    badge_x2 = (width - badge_w) / 2
    badge_y2 = badge_y - 190
    cv.setFillColor(HexColor("#f0f4fb"))
    cv.roundRect(badge_x2, badge_y2 - 13, badge_w, 32, 11, fill=1, stroke=0)
    cv.setStrokeColor(NAVY)
    cv.setLineWidth(1)
    cv.roundRect(badge_x2, badge_y2 - 13, badge_w, 32, 11, fill=0, stroke=1)
    cv.setFillColor(NAVY)
    cv.drawCentredString(width / 2, badge_y2 + 4, badge_text)

    # Meta row: Date | Quiz Code (spread toward bottom)
    meta_y = badge_y2 - 140
    cv.setFillColor(MUTED)
    cv.setFont("Helvetica-Bold", 10)
    cv.drawCentredString(width / 2 - 170, meta_y - 18, "DATE")
    cv.drawCentredString(width / 2 + 170, meta_y - 18, "QUIZ CODE")
    cv.setFillColor(INK)
    cv.setFont("Helvetica-Bold", 13)
    cv.drawCentredString(width / 2 - 170, meta_y + 10, str(r['taken_at']))
    cv.drawCentredString(width / 2 + 170, meta_y + 10, quiz['code'])

    cv.setStrokeColor(BORDER)
    cv.setLineWidth(1)
    cv.line(width / 2 - 280, meta_y - 30, width / 2 + 280, meta_y - 30)

    cv.save()
    buf.seek(0)
    return Response(buf.getvalue(), mimetype="application/pdf",
                    headers={"Content-Disposition": f"attachment;filename=certificate_{code}.pdf"})

@app.route("/certificate/preview/<code>")
def certificate_preview(code):
    if "user_id" not in session:
        return redirect(url_for("login"))
    with db() as c:
        cur = c.cursor()
        cur.execute("SELECT * FROM quizzes WHERE code=%s", (code.upper(),))
        quiz = cur.fetchone()
        if not quiz:
            flash("Quiz not found", "error")
            return redirect(url_for("dashboard"))
        cur.execute("SELECT * FROM results WHERE quiz_id=%s AND student_id=%s",
                    (quiz["id"], session["user_id"]))
        r = cur.fetchone()
        if not r:
            flash("You have not taken this quiz", "error")
            return redirect(url_for("dashboard"))
    percentage = (r['score'] * 1.0 / r['total']) * 100 if r['total'] else 0
    if percentage >= 80:
        grade = "A"
    elif percentage >= 65:
        grade = "B"
    elif percentage >= 50:
        grade = "C"
    elif percentage >= 40:
        grade = "D"
    else:
        grade = "E"
    return render_template("certificate_preview.html", quiz=quiz, result=r,
                           username=session.get("full_name") or session["username"],
                           percentage=percentage, grade=grade)

@app.route("/my-results")
def my_results():
    if "user_id" not in session:
        return redirect(url_for("login"))
    with db() as c:
        cur = c.cursor()
        cur.execute("""SELECT r.*, q.title, q.code FROM results r
            JOIN quizzes q ON r.quiz_id=q.id WHERE r.student_id=%s
            ORDER BY r.taken_at DESC""", (session["user_id"],))
        rows = cur.fetchall()
    return render_template("my_results.html", rows=rows)

@app.route("/profile", methods=["GET", "POST"])
def profile():
    if "user_id" not in session:
        return redirect(url_for("login"))
    if request.method == "POST":
        username = sanitize_input(request.form.get("username", ""))
        full_name = sanitize_input(request.form.get("full_name", ""))
        email = sanitize_input(request.form.get("email", ""))
        institution = sanitize_input(request.form.get("institution", ""))
        reg_number = (sanitize_input(request.form.get("reg_number", ""))
                      if session.get("role") == "student" else "")
        password = request.form.get("password", "")

        errors = []
        if not validate_username(username):
            errors.append("Username must be 3-30 alphanumeric characters or underscores")
        if not validate_full_name(full_name):
            errors.append("Full name must be 2-100 letters, spaces, dots, apostrophes, or hyphens")
        if not validate_email(email):
            errors.append("Invalid email format")
        if password:
            ok, msg = validate_password(password)
            if not ok:
                errors.append(msg)

        if errors:
            for e in errors:
                flash(e, "error")
            return redirect(url_for("profile"))

        try:
            with db() as c:
                cur = c.cursor()
                if password:
                    hashed_pw = generate_password_hash(password)
                    cur.execute("""UPDATE users SET username=%s, email=%s, password=%s,
                                 institution=%s, reg_number=%s, full_name=%s WHERE id=%s""",
                                (username, email, hashed_pw, institution, reg_number,
                                 full_name, session["user_id"]))
                else:
                    cur.execute("""UPDATE users SET username=%s, email=%s, institution=%s,
                                 reg_number=%s, full_name=%s WHERE id=%s""",
                                (username, email, institution, reg_number,
                                 full_name, session["user_id"]))
                c.commit()
        except psycopg2.IntegrityError:
            flash("Username or email taken", "error")
            return redirect(url_for("profile"))

        session["username"] = username
        session["full_name"] = full_name or username
        flash("Profile updated", "success")
        return redirect(url_for("profile"))
    with db() as c:
        cur = c.cursor()
        cur.execute("SELECT * FROM users WHERE id=%s", (session["user_id"],))
        user = cur. fetchone()
    return render_template("profile.html", user=user)

if __name__ == "__main__":
    app.run(debug=True)