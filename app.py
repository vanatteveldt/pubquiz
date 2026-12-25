"""Pub quiz: collect questions by web, REST API or MCP, and project them per round."""
import base64
import binascii
import contextlib
import hmac
import json
import os
import secrets
import sqlite3
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field

HOST_KEY = os.environ.get("HOST_KEY", "")
if len(HOST_KEY) < 12:
    raise SystemExit("Set HOST_KEY to a random string of at least 12 characters")
DATA = Path(os.environ.get("DATA_DIR", "data"))
IMAGES = DATA / "images"
IMAGES.mkdir(parents=True, exist_ok=True)
STATIC = Path(__file__).parent / "static"
MAX_BODY = 8_000_000
MAX_IMAGE = 5_000_000
MAX_QUESTIONS = 500
MAX_ROUNDS = 40
CODE_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"

SCHEMA = """
CREATE TABLE IF NOT EXISTS quizzes(
  id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL, title TEXT NOT NULL,
  open INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS rounds(
  id INTEGER PRIMARY KEY, title TEXT NOT NULL, pos INTEGER NOT NULL,
  quiz_id INTEGER NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS questions(
  id INTEGER PRIMARY KEY, pos INTEGER NOT NULL, question TEXT NOT NULL,
  answer TEXT NOT NULL, options TEXT NOT NULL, note TEXT NOT NULL,
  author TEXT NOT NULL, image TEXT, edit_key TEXT NOT NULL,
  round_id INTEGER NOT NULL REFERENCES rounds(id) ON DELETE CASCADE);
"""


@contextlib.contextmanager
def db():
    con = sqlite3.connect(DATA / "quiz.db", timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    try:
        with con:
            yield con
    finally:
        con.close()


with db() as _con:
    _con.execute("PRAGMA journal_mode=WAL")
    _con.executescript(SCHEMA)


# ---------- models ----------

Option = Annotated[str, Field(min_length=1, max_length=200)]


class QuestionIn(BaseModel):
    question: str = Field(min_length=1, max_length=600)
    answer: str = Field(min_length=1, max_length=400)
    options: list[Option] = Field(
        default_factory=list, max_length=6,
        description="Multiple-choice options, including the correct one. Empty for an open question.")
    note: str = Field(default="", max_length=600, description="Optional fun fact, shown with the answer")
    image_base64: str | None = Field(
        default=None, description="Optional PNG, JPEG, GIF or WebP picture, at most 5 MB")


class QuestionPatch(BaseModel):
    question: str | None = Field(default=None, min_length=1, max_length=600)
    answer: str | None = Field(default=None, min_length=1, max_length=400)
    options: list[Option] | None = Field(default=None, max_length=6)
    note: str | None = Field(default=None, max_length=600)
    image_base64: str | None = Field(default=None, description="New picture; an empty string removes it")


class Submission(BaseModel):
    round: str = Field(min_length=1, max_length=100,
                       description="Round title. Created if no round has this title yet.")
    author: str = Field(default="", max_length=60)
    questions: list[QuestionIn] = Field(min_length=1, max_length=50)


class Title(BaseModel):
    title: str = Field(min_length=1, max_length=100)


class QuizPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=100)
    open: bool | None = None


class Order(BaseModel):
    ids: list[int] = Field(max_length=MAX_QUESTIONS)


class Login(BaseModel):
    key: str = Field(max_length=200)


# ---------- logic shared by REST and MCP ----------

def save_image(data: str) -> str:
    if data.startswith("data:"):
        data = data.partition(",")[2]
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(422, "The picture is not valid base64")
    if len(raw) > MAX_IMAGE:
        raise HTTPException(413, "The picture is larger than 5 MB")
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        ext = "png"
    elif raw.startswith(b"\xff\xd8\xff"):
        ext = "jpg"
    elif raw[:6] in (b"GIF87a", b"GIF89a"):
        ext = "gif"
    elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        ext = "webp"
    else:
        raise HTTPException(422, "Use a PNG, JPEG, GIF or WebP picture")
    name = f"{secrets.token_urlsafe(16)}.{ext}"
    (IMAGES / name).write_bytes(raw)
    return name


def drop_images(names):
    for name in names:
        if name:
            (IMAGES / name).unlink(missing_ok=True)


def find_quiz(con, code: str):
    quiz = con.execute("SELECT * FROM quizzes WHERE code=?", (code.strip().lower(),)).fetchone()
    if not quiz:
        raise HTTPException(404, "No quiz has this code")
    return quiz


def public_quiz(code: str) -> dict:
    """What contributors may see: no questions or answers, so they can still play along."""
    with db() as con:
        quiz = find_quiz(con, code)
        rounds = con.execute(
            "SELECT r.title, COUNT(q.id) AS questions FROM rounds r LEFT JOIN questions q "
            "ON q.round_id=r.id WHERE r.quiz_id=? GROUP BY r.id ORDER BY r.pos, r.id", (quiz["id"],))
        return {"title": quiz["title"], "code": quiz["code"], "open": bool(quiz["open"]),
                "rounds": [dict(r) for r in rounds]}


def add_to_quiz(code: str, sub: Submission) -> dict:
    saved: list[str] = []
    try:
        with db() as con:
            con.execute("BEGIN IMMEDIATE")
            quiz = find_quiz(con, code)
            if not quiz["open"]:
                raise HTTPException(403, "This quiz is closed for new questions")
            total = con.execute(
                "SELECT COUNT(*) FROM questions q JOIN rounds r ON r.id=q.round_id WHERE r.quiz_id=?",
                (quiz["id"],)).fetchone()[0]
            if total + len(sub.questions) > MAX_QUESTIONS:
                raise HTTPException(409, f"A quiz holds at most {MAX_QUESTIONS} questions")
            title = sub.round.strip()
            if not title:
                raise HTTPException(422, "Give the round a title")
            rounds = con.execute("SELECT id, title FROM rounds WHERE quiz_id=?", (quiz["id"],)).fetchall()
            match = next((r for r in rounds if r["title"].casefold() == title.casefold()), None)
            if match:
                round_id, title = match["id"], match["title"]
            else:
                round_id = insert_round(con, quiz["id"], title)
            pos = con.execute("SELECT COALESCE(MAX(pos),0) FROM questions WHERE round_id=?",
                              (round_id,)).fetchone()[0]
            out = []
            for i, q in enumerate(sub.questions, 1):
                image = save_image(q.image_base64) if q.image_base64 else None
                if image:
                    saved.append(image)
                key = secrets.token_urlsafe(16)
                cur = con.execute(
                    "INSERT INTO questions(round_id,pos,question,answer,options,note,author,image,edit_key)"
                    " VALUES(?,?,?,?,?,?,?,?,?)",
                    (round_id, pos + i, q.question.strip(), q.answer.strip(), json.dumps(q.options),
                     q.note.strip(), sub.author.strip(), image, key))
                out.append({"id": cur.lastrowid, "edit_key": key, "question": q.question.strip()})
            return {"round": title, "added": out}
    except BaseException:
        drop_images(saved)
        raise


def insert_round(con, quiz_id: int, title: str) -> int:
    count, pos = con.execute("SELECT COUNT(*), COALESCE(MAX(pos),0) FROM rounds WHERE quiz_id=?",
                             (quiz_id,)).fetchone()
    if count >= MAX_ROUNDS:
        raise HTTPException(409, f"A quiz holds at most {MAX_ROUNDS} rounds")
    return con.execute("INSERT INTO rounds(quiz_id,title,pos) VALUES(?,?,?)",
                       (quiz_id, title, pos + 1)).lastrowid


def own_question(con, qid: int, edit_key: str, host: bool):
    row = con.execute(
        "SELECT q.*, z.open FROM questions q JOIN rounds r ON r.id=q.round_id "
        "JOIN quizzes z ON z.id=r.quiz_id WHERE q.id=?", (qid,)).fetchone()
    if not host and (not row or not hmac.compare_digest(row["edit_key"].encode(), edit_key.encode())):
        raise HTTPException(404, "No question has this id and edit key")
    if not row:
        raise HTTPException(404, "No such question")
    if not host and not row["open"]:
        raise HTTPException(403, "This quiz is closed for changes")
    return row


def as_question(row) -> dict:
    return {"id": row["id"], "question": row["question"], "answer": row["answer"],
            "options": json.loads(row["options"]), "note": row["note"], "author": row["author"],
            "image": f"/images/{row['image']}" if row["image"] else None}


def change_question(qid: int, patch: QuestionPatch, edit_key: str = "", host: bool = False) -> dict:
    fields: dict[str, Any] = patch.model_dump(exclude_unset=True, exclude_none=True)
    new_image, old_image = None, None
    try:
        with db() as con:
            row = own_question(con, qid, edit_key, host)
            if "image_base64" in fields:
                data = fields.pop("image_base64")
                new_image = save_image(data) if data else None
                old_image = row["image"]
                fields["image"] = new_image
            if "options" in fields:
                fields["options"] = json.dumps(fields["options"])
            if fields:  # keys come from the model above, never from the request
                con.execute(f"UPDATE questions SET {','.join(k + '=?' for k in fields)} WHERE id=?",
                            (*fields.values(), qid))
            result = as_question(con.execute("SELECT * FROM questions WHERE id=?", (qid,)).fetchone())
    except BaseException:
        drop_images([new_image])
        raise
    drop_images([old_image])
    return result


def remove_question(qid: int, edit_key: str = "", host: bool = False):
    with db() as con:
        row = own_question(con, qid, edit_key, host)
        con.execute("DELETE FROM questions WHERE id=?", (qid,))
    drop_images([row["image"]])


# ---------- MCP, for Claude, ChatGPT and other assistants ----------

mcp = FastMCP(
    "Pub quiz",
    instructions="Adds questions to a pub quiz. The person must give the quiz code. Show them the "
                 "questions before adding any, and check the answers are right.",
    stateless_http=True, json_response=True, streamable_http_path="/mcp",
    # A public server with no cookies or ambient login on this endpoint: any hostname is fine.
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))


def tool_errors(call, *args, **kwargs):
    try:
        return call(*args, **kwargs)
    except HTTPException as e:
        raise ValueError(e.detail)


class TextQuestion(BaseModel):
    question: str = Field(min_length=1, max_length=600)
    answer: str = Field(min_length=1, max_length=400)
    options: list[Option] = Field(
        default_factory=list, max_length=6,
        description="Multiple-choice options, including the correct one. Empty for an open question.")
    note: str = Field(default="", max_length=600, description="Optional fun fact, shown with the answer")


@mcp.tool()
def get_quiz(quiz_code: str) -> dict:
    """Get a quiz's title, whether it is open, and its rounds with question counts."""
    return tool_errors(public_quiz, quiz_code)


@mcp.tool()
def add_questions(quiz_code: str, round: str, questions: list[TextQuestion], author: str = "") -> dict:
    """Add 1 to 50 questions to a round, which is created if it does not exist.

    Returns an id and edit_key per question, needed to change or delete it later."""
    sub = Submission(round=round, author=author,
                     questions=[QuestionIn(**q.model_dump()) for q in questions])
    return tool_errors(add_to_quiz, quiz_code, sub)


@mcp.tool()
def update_question(question_id: int, edit_key: str, question: str | None = None,
                    answer: str | None = None, options: list[str] | None = None,
                    note: str | None = None) -> dict:
    """Change a question added earlier. Only the fields given are changed."""
    given = {"question": question, "answer": answer, "options": options, "note": note}
    patch = QuestionPatch(**{k: v for k, v in given.items() if v is not None})
    return tool_errors(change_question, question_id, patch, edit_key)


@mcp.tool()
def delete_question(question_id: int, edit_key: str) -> str:
    """Delete a question added earlier."""
    tool_errors(remove_question, question_id, edit_key)
    return "Deleted"


# ---------- web app ----------

mcp_app = mcp.streamable_http_app()


@contextlib.asynccontextmanager
async def lifespan(_):
    async with mcp.session_manager.run():
        yield


app = FastAPI(title="Pub quiz", lifespan=lifespan,
              description="Contributors need only the quiz code. Host calls need `Authorization: Bearer HOST_KEY`.")


@app.middleware("http")
async def guard(request: Request, call_next):
    if request.method in ("POST", "PUT", "PATCH"):
        size = request.headers.get("content-length", "")
        if not size.isdigit():
            return Response("Content-Length required", 411)
        if int(size) > MAX_BODY:
            return Response("Too large", 413)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["X-Frame-Options"] = "DENY"
    return response


def is_host(request: Request) -> bool:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    given = token if scheme.lower() == "bearer" else request.cookies.get("host_key", "")
    return hmac.compare_digest(given.encode(), HOST_KEY.encode())


def host_only(request: Request):
    if not is_host(request):
        raise HTTPException(401, "Host login needed")


Host = [Depends(host_only)]


@app.get("/api/quiz/{code}", tags=["contribute"])
def get_quiz_info(code: str):
    return public_quiz(code)


@app.post("/api/quiz/{code}/questions", status_code=201, tags=["contribute"])
def post_questions(code: str, sub: Submission):
    return add_to_quiz(code, sub)


@app.patch("/api/questions/{qid}", tags=["contribute"])
def patch_question(qid: int, patch: QuestionPatch, request: Request, x_edit_key: str = Header("")):
    return change_question(qid, patch, x_edit_key, is_host(request))


@app.delete("/api/questions/{qid}", status_code=204, tags=["contribute"])
def delete_question_rest(qid: int, request: Request, x_edit_key: str = Header("")):
    remove_question(qid, x_edit_key, is_host(request))


@app.post("/api/host/login", status_code=204, tags=["host"])
def login(body: Login, request: Request, response: Response):
    if not hmac.compare_digest(body.key.strip().encode(), HOST_KEY.encode()):
        raise HTTPException(401, "That host key is not right")
    secure = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    response.set_cookie("host_key", HOST_KEY, max_age=90 * 86400, httponly=True,
                        samesite="strict", secure=secure)


@app.post("/api/host/logout", status_code=204, tags=["host"])
def logout(response: Response):
    response.delete_cookie("host_key")


@app.get("/api/host/quizzes", dependencies=Host, tags=["host"])
def list_quizzes():
    with db() as con:
        return [dict(r) | {"open": bool(r["open"])} for r in con.execute(
            "SELECT z.*, COUNT(q.id) AS questions FROM quizzes z LEFT JOIN rounds r ON r.quiz_id=z.id "
            "LEFT JOIN questions q ON q.round_id=r.id GROUP BY z.id ORDER BY z.id DESC")]


@app.post("/api/host/quizzes", status_code=201, dependencies=Host, tags=["host"])
def create_quiz(body: Title):
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(10))
    with db() as con:
        qid = con.execute("INSERT INTO quizzes(code,title) VALUES(?,?)", (code, body.title)).lastrowid
    return {"id": qid, "code": code, "title": body.title}


@app.get("/api/host/quizzes/{quiz_id}", dependencies=Host, tags=["host"])
def full_quiz(quiz_id: int):
    with db() as con:
        quiz = con.execute("SELECT * FROM quizzes WHERE id=?", (quiz_id,)).fetchone()
        if not quiz:
            raise HTTPException(404, "No such quiz")
        rounds = [{"id": r["id"], "title": r["title"], "questions": [
            as_question(q) for q in con.execute(
                "SELECT * FROM questions WHERE round_id=? ORDER BY pos, id", (r["id"],))]}
            for r in con.execute("SELECT * FROM rounds WHERE quiz_id=? ORDER BY pos, id", (quiz_id,)).fetchall()]
        return dict(quiz) | {"open": bool(quiz["open"]), "rounds": rounds}


@app.patch("/api/host/quizzes/{quiz_id}", status_code=204, dependencies=Host, tags=["host"])
def edit_quiz(quiz_id: int, body: QuizPatch):
    with db() as con:
        con.execute("UPDATE quizzes SET title=COALESCE(?,title), open=COALESCE(?,open) WHERE id=?",
                    (body.title, body.open, quiz_id))


@app.delete("/api/host/quizzes/{quiz_id}", status_code=204, dependencies=Host, tags=["host"])
def delete_quiz(quiz_id: int):
    with db() as con:
        images = [r["image"] for r in con.execute(
            "SELECT image FROM questions q JOIN rounds r ON r.id=q.round_id WHERE r.quiz_id=?", (quiz_id,))]
        con.execute("DELETE FROM quizzes WHERE id=?", (quiz_id,))
    drop_images(images)


@app.post("/api/host/quizzes/{quiz_id}/rounds", status_code=201, dependencies=Host, tags=["host"])
def create_round(quiz_id: int, body: Title):
    with db() as con:
        if not con.execute("SELECT 1 FROM quizzes WHERE id=?", (quiz_id,)).fetchone():
            raise HTTPException(404, "No such quiz")
        return {"id": insert_round(con, quiz_id, body.title)}


@app.put("/api/host/quizzes/{quiz_id}/order", status_code=204, dependencies=Host, tags=["host"])
def order_rounds(quiz_id: int, body: Order):
    with db() as con:
        con.executemany("UPDATE rounds SET pos=? WHERE id=? AND quiz_id=?",
                        [(i, rid, quiz_id) for i, rid in enumerate(body.ids, 1)])


@app.patch("/api/host/rounds/{round_id}", status_code=204, dependencies=Host, tags=["host"])
def rename_round(round_id: int, body: Title):
    with db() as con:
        con.execute("UPDATE rounds SET title=? WHERE id=?", (body.title, round_id))


@app.delete("/api/host/rounds/{round_id}", status_code=204, dependencies=Host, tags=["host"])
def delete_round(round_id: int):
    with db() as con:
        images = [r["image"] for r in con.execute("SELECT image FROM questions WHERE round_id=?", (round_id,))]
        con.execute("DELETE FROM rounds WHERE id=?", (round_id,))
    drop_images(images)


@app.put("/api/host/rounds/{round_id}/order", status_code=204, dependencies=Host, tags=["host"])
def order_questions(round_id: int, body: Order):
    """Set the question order of a round. Questions of the same quiz's other rounds move here."""
    with db() as con:
        con.executemany(
            "UPDATE questions SET pos=?, round_id=? WHERE id=? AND round_id IN "
            "(SELECT id FROM rounds WHERE quiz_id=(SELECT quiz_id FROM rounds WHERE id=?))",
            [(i, round_id, qid, round_id) for i, qid in enumerate(body.ids, 1)])


@app.get("/", include_in_schema=False)
def home_page():
    return FileResponse(STATIC / "home.html")


@app.get("/q/{code}", include_in_schema=False)
def contribute_page(code: str):
    return FileResponse(STATIC / "contribute.html")


@app.get("/host", include_in_schema=False)
def host_page():
    return FileResponse(STATIC / "host.html")


@app.get("/present/{quiz_id}/{round_id}", include_in_schema=False)
def present_page(quiz_id: int, round_id: int):
    return FileResponse(STATIC / "present.html")


app.mount("/images", StaticFiles(directory=IMAGES))
app.mount("/static", StaticFiles(directory=STATIC))
app.mount("/", mcp_app)  # serves /mcp; last, so that every route above wins
