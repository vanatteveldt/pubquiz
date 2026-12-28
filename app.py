"""Pub quiz: writers add questions by web, REST API or MCP with a personal link; the host projects them per round."""
import base64
import binascii
import contextlib
import hmac
import html
import json
import os
import re
import secrets
import sqlite3
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import AfterValidator, BaseModel, Field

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
MAX_WRITERS = 100
CODE_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"

SCHEMA = """
CREATE TABLE IF NOT EXISTS quizzes(
  id INTEGER PRIMARY KEY, code TEXT UNIQUE NOT NULL, title TEXT NOT NULL,
  open INTEGER NOT NULL DEFAULT 1, description TEXT NOT NULL DEFAULT '', image TEXT);
CREATE TABLE IF NOT EXISTS rounds(
  id INTEGER PRIMARY KEY, title TEXT NOT NULL, pos INTEGER NOT NULL,
  writer_id INTEGER REFERENCES writers(id) ON DELETE SET NULL,  -- NULL: the host's round
  quiz_id INTEGER NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS writers(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, token TEXT UNIQUE NOT NULL,
  quiz_id INTEGER NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE);
CREATE TABLE IF NOT EXISTS questions(
  id INTEGER PRIMARY KEY, pos INTEGER NOT NULL, question TEXT NOT NULL,
  answer TEXT NOT NULL, options TEXT NOT NULL, note TEXT NOT NULL,
  author TEXT NOT NULL, image TEXT,
  spotify TEXT, spotify_start INTEGER NOT NULL DEFAULT 0, spotify_end INTEGER,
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
    _have = {r["name"] for r in _con.execute("PRAGMA table_info(quizzes)")}
    for _col, _type in [("description", "TEXT NOT NULL DEFAULT ''"), ("image", "TEXT")]:
        if _col not in _have:  # databases made before quizzes had a share preview
            _con.execute(f"ALTER TABLE quizzes ADD COLUMN {_col} {_type}")
    _have = {r["name"] for r in _con.execute("PRAGMA table_info(questions)")}
    for _col, _type in [("spotify", "TEXT"), ("spotify_start", "INTEGER NOT NULL DEFAULT 0"),
                        ("spotify_end", "INTEGER")]:
        if _col not in _have:  # databases made before music was added
            _con.execute(f"ALTER TABLE questions ADD COLUMN {_col} {_type}")
    if "edit_key" in _have:  # questions had their own edit key before writers had links
        _con.execute("ALTER TABLE questions DROP COLUMN edit_key")
    if "writer_id" not in {r["name"] for r in _con.execute("PRAGMA table_info(rounds)")}:
        # Rounds used to be shared and questions had the writer. A round whose questions all come from
        # one writer becomes theirs; any other round becomes the host's. questions.writer_id stays unused.
        _con.execute("ALTER TABLE rounds ADD COLUMN writer_id INTEGER REFERENCES writers(id) ON DELETE SET NULL")
        if "writer_id" in _have:
            _con.execute("""UPDATE rounds SET writer_id=(SELECT MIN(writer_id) FROM questions WHERE round_id=rounds.id)
                WHERE (SELECT COUNT(DISTINCT writer_id) FROM questions WHERE round_id=rounds.id)=1
                AND NOT EXISTS(SELECT 1 FROM questions WHERE round_id=rounds.id AND writer_id IS NULL)""")


# ---------- models ----------

Option = Annotated[str, Field(min_length=1, max_length=200)]
SPOTIFY_TRACK = re.compile(
    r"(?:(?:https?://)?open\.spotify\.com/(?:intl-[a-z-]+/)?(?:embed/)?track/|spotify:track:)?"
    r"([A-Za-z0-9]{22})(?:[/?#].*)?")


def track_id(value: str) -> str:
    """A Spotify song link or URI becomes its track id; an empty string stays empty."""
    value = value.strip()
    if not value:
        return ""
    match = SPOTIFY_TRACK.fullmatch(value)
    if not match:
        raise ValueError("Gebruik een link naar een nummer op Spotify, via Delen › Link naar nummer kopiëren: https://open.spotify.com/track/…")
    return match[1]


SPOTIFY_HELP = ("Optional Spotify song link (https://open.spotify.com/track/…). Only use a link the person "
                "gave you or one you checked: a made-up link plays a different song.")
Spotify = Annotated[str, Field(max_length=300, description=SPOTIFY_HELP), AfterValidator(track_id)]
SpotifyStart = Annotated[int, Field(ge=0, le=3600, description="Second of the song where the clip starts")]
SpotifyEnd = Annotated[int, Field(ge=0, le=3600, description="Second of the song where the clip stops; 0 plays to the end")]


def check_clip(start: int, end: int | None):
    if end and end <= start:
        raise HTTPException(422, "Het fragment moet stoppen nadat het begint")


class QuestionIn(BaseModel):
    question: str = Field(min_length=1, max_length=600)
    answer: str = Field(min_length=1, max_length=400)
    options: list[Option] = Field(
        default_factory=list, max_length=6,
        description="Multiple-choice options, including the correct one. Empty for an open question.")
    note: str = Field(default="", max_length=600, description="Optional fun fact, shown with the answer")
    image_base64: str | None = Field(
        default=None, description="Optional PNG, JPEG, GIF or WebP picture, at most 5 MB")
    spotify: Spotify | None = None
    spotify_start: SpotifyStart = 0
    spotify_end: SpotifyEnd | None = None


class QuestionPatch(BaseModel):
    question: str | None = Field(default=None, min_length=1, max_length=600)
    answer: str | None = Field(default=None, min_length=1, max_length=400)
    options: list[Option] | None = Field(default=None, max_length=6)
    note: str | None = Field(default=None, max_length=600)
    image_base64: str | None = Field(default=None, description="New picture; an empty string removes it")
    spotify: Spotify | None = Field(default=None, description="New Spotify song link; an empty string removes it")
    spotify_start: SpotifyStart | None = None
    spotify_end: SpotifyEnd | None = Field(default=None, description="0 plays to the end of the song")


class Questions(BaseModel):
    questions: list[QuestionIn] = Field(min_length=1, max_length=50)


class Submission(Questions):
    round: str = Field(min_length=1, max_length=100,
                       description="Title of one of your rounds. Created if you have no round with this title yet.")


class Title(BaseModel):
    title: str = Field(min_length=1, max_length=100)


class QuizPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=100)
    open: bool | None = None
    description: str | None = Field(default=None, max_length=200, description="Shown to writers and when their link is shared")
    image_base64: str | None = Field(default=None, description="Picture shown when a link is shared; an empty string removes it")


class Order(BaseModel):
    ids: list[int] = Field(max_length=MAX_QUESTIONS)


class WriterIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)


class WriterPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=60)
    new_link: bool = Field(default=False, description="Make a new link; the old one stops working")


class Login(BaseModel):
    key: str = Field(max_length=200)


# ---------- logic shared by REST and MCP ----------

def save_image(data: str) -> str:
    if data.startswith("data:"):
        data = data.partition(",")[2]
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(422, "De afbeelding is geen geldige base64")
    if len(raw) > MAX_IMAGE:
        raise HTTPException(413, "De afbeelding is groter dan 5 MB")
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        ext = "png"
    elif raw.startswith(b"\xff\xd8\xff"):
        ext = "jpg"
    elif raw[:6] in (b"GIF87a", b"GIF89a"):
        ext = "gif"
    elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        ext = "webp"
    else:
        raise HTTPException(422, "Gebruik een afbeelding in PNG, JPEG, GIF of WebP")
    name = f"{secrets.token_urlsafe(16)}.{ext}"
    (IMAGES / name).write_bytes(raw)
    return name


def drop_images(names):
    for name in names:
        if name:
            (IMAGES / name).unlink(missing_ok=True)


TOKEN = re.compile(r"(?:.*/w/)?([A-Za-z0-9_-]{20,40})(?:[/?#].*)?")


def find_writer(con, link: str):
    """A writer's personal link, or just its token, gives the writer and their quiz."""
    match = TOKEN.fullmatch(link.strip())
    writer = match and con.execute(
        "SELECT w.*, z.title AS quiz_title, z.open, z.description, z.image FROM writers w JOIN quizzes z ON z.id=w.quiz_id "
        "WHERE w.token=?", (match[1],)).fetchone()
    if not writer:
        raise HTTPException(404, "Deze schrijverslink werkt niet (meer). Vraag de quizmaster om je link.")
    return writer


def writable(w):
    if not w["open"]:
        raise HTTPException(403, "Deze quiz is gesloten voor wijzigingen")


def own_round(con, w, round_id: int):
    r = con.execute("SELECT * FROM rounds WHERE id=? AND writer_id=?", (round_id, w["id"])).fetchone()
    if not r:
        raise HTTPException(404, "Je hebt geen ronde met dit nummer")
    return r


def round_questions(con, round_id: int) -> list[dict]:
    return [as_question(q) for q in con.execute(
        "SELECT * FROM questions WHERE round_id=? ORDER BY pos, id", (round_id,))]


def writer_view(link: str) -> dict:
    """What a writer may see: their own rounds and the questions in them."""
    with db() as con:
        w = find_writer(con, link)
        rounds = con.execute("SELECT * FROM rounds WHERE writer_id=? ORDER BY pos, id", (w["id"],)).fetchall()
        return {"quiz": w["quiz_title"], "description": w["description"], "writer": w["name"], "open": bool(w["open"]),
                "rounds": [{"id": r["id"], "title": r["title"], "questions": round_questions(con, r["id"])}
                           for r in rounds]}


def writer_round(link: str, round_id: int) -> dict:
    """One of the writer's rounds as the presenter shows it, numbered by its place in the quiz."""
    with db() as con:
        w = find_writer(con, link)
        r = own_round(con, w, round_id)
        order = [x["id"] for x in con.execute("SELECT id FROM rounds WHERE quiz_id=? ORDER BY pos, id", (w["quiz_id"],))]
        return {"id": r["id"], "title": r["title"], "number": order.index(r["id"]) + 1,
                "questions": round_questions(con, r["id"])}


def create_own_round(link: str, title: str) -> dict:
    with db() as con:
        w = find_writer(con, link)
        writable(w)
        rid = insert_round(con, w["quiz_id"], title.strip(), w["id"])
        return {"id": rid, "title": title.strip(), "questions": []}


def rename_own_round(link: str, round_id: int, title: str):
    with db() as con:
        w = find_writer(con, link)
        writable(w)
        own_round(con, w, round_id)
        con.execute("UPDATE rounds SET title=? WHERE id=?", (title.strip(), round_id))


def delete_own_round(link: str, round_id: int):
    with db() as con:
        w = find_writer(con, link)
        writable(w)
        own_round(con, w, round_id)
        images = [r["image"] for r in con.execute("SELECT image FROM questions WHERE round_id=?", (round_id,))]
        con.execute("DELETE FROM rounds WHERE id=?", (round_id,))
    drop_images(images)


def add_to_round(link: str, questions: list[QuestionIn], round_id: int | None = None, title: str = "") -> dict:
    """Add questions to one of the writer's rounds: by id, or by title, making the round if needed."""
    saved: list[str] = []
    try:
        with db() as con:
            con.execute("BEGIN IMMEDIATE")
            w = find_writer(con, link)
            writable(w)
            total = con.execute(
                "SELECT COUNT(*) FROM questions q JOIN rounds r ON r.id=q.round_id WHERE r.quiz_id=?",
                (w["quiz_id"],)).fetchone()[0]
            if total + len(questions) > MAX_QUESTIONS:
                raise HTTPException(409, f"Een quiz heeft hoogstens {MAX_QUESTIONS} vragen")
            if round_id is not None:
                r = own_round(con, w, round_id)
            else:
                title = title.strip()
                if not title:
                    raise HTTPException(422, "Geef de ronde een titel")
                mine = con.execute("SELECT * FROM rounds WHERE writer_id=?", (w["id"],)).fetchall()
                r = next((x for x in mine if x["title"].casefold() == title.casefold()), None)
                if not r:
                    r = own_round(con, w, insert_round(con, w["quiz_id"], title, w["id"]))
            pos = con.execute("SELECT COALESCE(MAX(pos),0) FROM questions WHERE round_id=?", (r["id"],)).fetchone()[0]
            for q in questions:
                check_clip(q.spotify_start, q.spotify_end)
            out = []
            for i, q in enumerate(questions, 1):
                image = save_image(q.image_base64) if q.image_base64 else None
                if image:
                    saved.append(image)
                cur = con.execute(
                    "INSERT INTO questions(round_id,pos,question,answer,options,note,author,image,"
                    "spotify,spotify_start,spotify_end) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (r["id"], pos + i, q.question.strip(), q.answer.strip(), json.dumps(q.options),
                     q.note.strip(), w["name"], image, q.spotify or None, q.spotify_start, q.spotify_end or None))
                out.append({"id": cur.lastrowid, "question": q.question.strip()})
            return {"round": r["title"], "round_id": r["id"], "added": out}
    except BaseException:
        drop_images(saved)
        raise


def order_own(link: str, round_id: int, ids: list[int]):
    with db() as con:
        w = find_writer(con, link)
        writable(w)
        own_round(con, w, round_id)
        have = [r["id"] for r in con.execute("SELECT id FROM questions WHERE round_id=?", (round_id,))]
        if sorted(have) != sorted(ids):
            raise HTTPException(422, "Noem elke vraag van deze ronde precies één keer")
        con.executemany("UPDATE questions SET pos=? WHERE id=?", [(i, qid) for i, qid in enumerate(ids, 1)])


def insert_round(con, quiz_id: int, title: str, writer_id: int | None = None) -> int:
    count, pos = con.execute("SELECT COUNT(*), COALESCE(MAX(pos),0) FROM rounds WHERE quiz_id=?",
                             (quiz_id,)).fetchone()
    if count >= MAX_ROUNDS:
        raise HTTPException(409, f"Een quiz heeft hoogstens {MAX_ROUNDS} rondes")
    return con.execute("INSERT INTO rounds(quiz_id,title,pos,writer_id) VALUES(?,?,?,?)",
                       (quiz_id, title, pos + 1, writer_id)).lastrowid


def own_question(con, qid: int, link: str | None):
    """The question, if it is in a round of the writer with this link; link None means the host."""
    row = con.execute(
        "SELECT q.*, z.open, r.writer_id AS owner FROM questions q JOIN rounds r ON r.id=q.round_id "
        "JOIN quizzes z ON z.id=r.quiz_id WHERE q.id=?", (qid,)).fetchone()
    if link is not None:
        writer = find_writer(con, link)
        if not row or row["owner"] != writer["id"]:
            raise HTTPException(404, "Je hebt geen vraag met dit nummer")
        if not row["open"]:
            raise HTTPException(403, "Deze quiz is gesloten voor wijzigingen")
    if not row:
        raise HTTPException(404, "Deze vraag bestaat niet")
    return row


def as_question(row) -> dict:
    return {"id": row["id"], "question": row["question"], "answer": row["answer"],
            "options": json.loads(row["options"]), "note": row["note"], "author": row["author"],
            "image": f"/images/{row['image']}" if row["image"] else None,
            "spotify": f"https://open.spotify.com/track/{row['spotify']}" if row["spotify"] else None,
            "spotify_start": row["spotify_start"], "spotify_end": row["spotify_end"]}


def change_question(qid: int, patch: QuestionPatch, link: str | None) -> dict:
    fields: dict[str, Any] = patch.model_dump(exclude_unset=True, exclude_none=True)
    new_image, old_image = None, None
    try:
        with db() as con:
            row = own_question(con, qid, link)
            if "image_base64" in fields:
                data = fields.pop("image_base64")
                new_image = save_image(data) if data else None
                old_image = row["image"]
                fields["image"] = new_image
            if "options" in fields:
                fields["options"] = json.dumps(fields["options"])
            if "spotify" in fields:
                fields["spotify"] = fields["spotify"] or None
            if "spotify_end" in fields:
                fields["spotify_end"] = fields["spotify_end"] or None
            check_clip(fields.get("spotify_start", row["spotify_start"]), fields.get("spotify_end", row["spotify_end"]))
            if fields:  # keys come from the model above, never from the request
                con.execute(f"UPDATE questions SET {','.join(k + '=?' for k in fields)} WHERE id=?",
                            (*fields.values(), qid))
            result = as_question(con.execute("SELECT * FROM questions WHERE id=?", (qid,)).fetchone())
    except BaseException:
        drop_images([new_image])
        raise
    drop_images([old_image])
    return result


def remove_question(qid: int, link: str | None):
    with db() as con:
        row = own_question(con, qid, link)
        con.execute("DELETE FROM questions WHERE id=?", (qid,))
    drop_images([row["image"]])


# ---------- MCP, for Claude, ChatGPT and other assistants ----------

mcp = FastMCP(
    "Pub quiz",
    instructions="Adds questions to a pub quiz. The person must give their personal writer link, "
                 "which the host sent them. Show them the questions before adding any, and check the "
                 "answers are right.",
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
    spotify: Spotify = ""
    spotify_start: SpotifyStart = 0
    spotify_end: SpotifyEnd = 0


LINK = "The person's personal writer link (https://…/w/…), from the quiz host"


@mcp.tool()
def get_quiz(link: Annotated[str, Field(description=LINK)]) -> dict:
    """Get the quiz title, whether it is open, and the person's own rounds with their questions."""
    return tool_errors(writer_view, link)


@mcp.tool()
def add_questions(link: Annotated[str, Field(description=LINK)], round: str,
                  questions: list[TextQuestion]) -> dict:
    """Add 1 to 50 questions to one of the person's rounds, by title. The round is made if they have none by that title."""
    return tool_errors(add_to_round, link, [QuestionIn(**q.model_dump()) for q in questions], title=round)


@mcp.tool()
def update_question(link: Annotated[str, Field(description=LINK)], question_id: int,
                    question: str | None = None, answer: str | None = None,
                    options: list[str] | None = None, note: str | None = None,
                    spotify: str | None = None, spotify_start: int | None = None,
                    spotify_end: int | None = None) -> dict:
    """Change one of the person's questions. Only the fields given are changed.

    An empty spotify removes the song; spotify_end 0 plays the song to the end."""
    given = {"question": question, "answer": answer, "options": options, "note": note,
             "spotify": spotify, "spotify_start": spotify_start, "spotify_end": spotify_end}
    patch = QuestionPatch(**{k: v for k, v in given.items() if v is not None})
    return tool_errors(change_question, question_id, patch, link)


@mcp.tool()
def delete_question(link: Annotated[str, Field(description=LINK)], question_id: int) -> str:
    """Delete one of the person's questions."""
    tool_errors(remove_question, question_id, link)
    return "Deleted"


# ---------- web app ----------

mcp_app = mcp.streamable_http_app()


@contextlib.asynccontextmanager
async def lifespan(_):
    async with mcp.session_manager.run():
        yield


app = FastAPI(title="Pub quiz", lifespan=lifespan,
              description="Writers use the token from their personal link (`/w/TOKEN`). "
                          "Host calls need `Authorization: Bearer HOST_KEY`.")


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
        raise HTTPException(401, "Log in als quizmaster")


Host = [Depends(host_only)]


@app.get("/api/w/{token}", tags=["write"])
def get_writer_quiz(token: str):
    """The quiz's rounds with question counts, and your own questions."""
    return writer_view(token)


@app.get("/api/w/{token}/rounds/{round_id}", tags=["write"])
def get_own_round(token: str, round_id: int):
    """A round with only your own questions, to preview it."""
    return writer_round(token, round_id)


@app.post("/api/w/{token}/rounds", status_code=201, tags=["write"])
def post_own_round(token: str, body: Title):
    return create_own_round(token, body.title)


@app.patch("/api/w/{token}/rounds/{round_id}", status_code=204, tags=["write"])
def patch_own_round(token: str, round_id: int, body: Title):
    rename_own_round(token, round_id, body.title)


@app.delete("/api/w/{token}/rounds/{round_id}", status_code=204, tags=["write"])
def delete_own_round_rest(token: str, round_id: int):
    """Delete one of your rounds and all its questions."""
    delete_own_round(token, round_id)


@app.post("/api/w/{token}/rounds/{round_id}/questions", status_code=201, tags=["write"])
def post_round_questions(token: str, round_id: int, body: Questions):
    return add_to_round(token, body.questions, round_id=round_id)


@app.post("/api/w/{token}/questions", status_code=201, tags=["write"])
def post_questions(token: str, sub: Submission):
    """Add questions to one of your rounds by its title; the round is made if needed."""
    return add_to_round(token, sub.questions, title=sub.round)


@app.put("/api/w/{token}/rounds/{round_id}/order", status_code=204, tags=["write"])
def order_own_questions(token: str, round_id: int, body: Order):
    """Set the order of the questions in one of your rounds. List each of them once."""
    order_own(token, round_id, body.ids)


@app.patch("/api/w/{token}/questions/{qid}", tags=["write"])
def patch_own_question(token: str, qid: int, patch: QuestionPatch):
    return change_question(qid, patch, token)


@app.delete("/api/w/{token}/questions/{qid}", status_code=204, tags=["write"])
def delete_own_question(token: str, qid: int):
    remove_question(qid, token)


@app.post("/api/host/login", status_code=204, tags=["host"])
def login(body: Login, request: Request, response: Response):
    if not hmac.compare_digest(body.key.strip().encode(), HOST_KEY.encode()):
        raise HTTPException(401, "Deze quizmastersleutel klopt niet")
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
    # Quizzes no longer have a public code, but older databases require the column to be filled.
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(10))
    with db() as con:
        qid = con.execute("INSERT INTO quizzes(code,title) VALUES(?,?)", (code, body.title)).lastrowid
    return {"id": qid, "title": body.title}


@app.get("/api/host/quizzes/{quiz_id}", dependencies=Host, tags=["host"])
def full_quiz(quiz_id: int):
    with db() as con:
        quiz = con.execute("SELECT * FROM quizzes WHERE id=?", (quiz_id,)).fetchone()
        if not quiz:
            raise HTTPException(404, "Deze quiz bestaat niet")
        writers = [dict(w) for w in con.execute(
            "SELECT w.id, w.name, w.token, COUNT(DISTINCT r.id) AS rounds, COUNT(q.id) AS questions FROM writers w "
            "LEFT JOIN rounds r ON r.writer_id=w.id LEFT JOIN questions q ON q.round_id=r.id "
            "WHERE w.quiz_id=? GROUP BY w.id ORDER BY w.name COLLATE NOCASE", (quiz_id,))]
        rounds = [{"id": r["id"], "title": r["title"], "writer_id": r["writer_id"], "writer": r["writer"], "questions": [
            as_question(q) for q in con.execute(
                "SELECT * FROM questions WHERE round_id=? ORDER BY pos, id", (r["id"],))]}
            for r in con.execute("SELECT r.*, w.name AS writer FROM rounds r LEFT JOIN writers w ON w.id=r.writer_id "
                                 "WHERE r.quiz_id=? ORDER BY r.pos, r.id", (quiz_id,)).fetchall()]
        return dict(quiz) | {"open": bool(quiz["open"]), "image": f"/images/{quiz['image']}" if quiz["image"] else None,
                             "rounds": rounds, "writers": writers}


@app.patch("/api/host/quizzes/{quiz_id}", status_code=204, dependencies=Host, tags=["host"])
def edit_quiz(quiz_id: int, body: QuizPatch):
    new_image, old_image = None, None
    description = None if body.description is None else body.description.strip()
    try:
        with db() as con:
            quiz = con.execute("SELECT image FROM quizzes WHERE id=?", (quiz_id,)).fetchone()
            if not quiz:
                raise HTTPException(404, "Deze quiz bestaat niet")
            con.execute("UPDATE quizzes SET title=COALESCE(?,title), open=COALESCE(?,open), "
                        "description=COALESCE(?,description) WHERE id=?",
                        (body.title, body.open, description, quiz_id))
            if body.image_base64 is not None:
                new_image = save_image(body.image_base64) if body.image_base64 else None
                old_image = quiz["image"]
                con.execute("UPDATE quizzes SET image=? WHERE id=?", (new_image, quiz_id))
    except BaseException:
        drop_images([new_image])
        raise
    drop_images([old_image])


@app.delete("/api/host/quizzes/{quiz_id}", status_code=204, dependencies=Host, tags=["host"])
def delete_quiz(quiz_id: int):
    with db() as con:
        images = [r["image"] for r in con.execute(
            "SELECT image FROM questions q JOIN rounds r ON r.id=q.round_id WHERE r.quiz_id=? "
            "UNION ALL SELECT image FROM quizzes WHERE id=?", (quiz_id, quiz_id))]
        con.execute("DELETE FROM quizzes WHERE id=?", (quiz_id,))
    drop_images(images)


def possessive(name: str) -> str:
    """Dutch genitive for a round title: Wouters, Anna's, Kees'."""
    if name[-1:].lower() in "sxz" or name.lower().endswith("ce"):
        return name + "'"
    if name[-1:].lower() in "aiouy" or (name[-1:].lower() == "e" and name[-2:-1].lower() == "e"):
        return name + "'s"
    return name + "s"


@app.post("/api/host/quizzes/{quiz_id}/writers", status_code=201, dependencies=Host, tags=["host"])
def create_writer(quiz_id: int, body: WriterIn):
    """Add a writer. Send them the link /w/TOKEN: it is all they need."""
    with db() as con:
        if not con.execute("SELECT 1 FROM quizzes WHERE id=?", (quiz_id,)).fetchone():
            raise HTTPException(404, "Deze quiz bestaat niet")
        if con.execute("SELECT COUNT(*) FROM writers WHERE quiz_id=?", (quiz_id,)).fetchone()[0] >= MAX_WRITERS:
            raise HTTPException(409, f"Een quiz heeft hoogstens {MAX_WRITERS} schrijvers")
        token = secrets.token_urlsafe(16)
        wid = con.execute("INSERT INTO writers(quiz_id,name,token) VALUES(?,?,?)",
                          (quiz_id, body.name.strip(), token)).lastrowid
        # a round to start with, so a new writer can add questions straight away
        if con.execute("SELECT COUNT(*) FROM rounds WHERE quiz_id=?", (quiz_id,)).fetchone()[0] < MAX_ROUNDS:
            insert_round(con, quiz_id, possessive(body.name.strip()) + " ronde", wid)
    return {"id": wid, "name": body.name.strip(), "token": token}


@app.patch("/api/host/writers/{writer_id}", dependencies=Host, tags=["host"])
def edit_writer(writer_id: int, body: WriterPatch):
    with db() as con:
        if not con.execute("SELECT 1 FROM writers WHERE id=?", (writer_id,)).fetchone():
            raise HTTPException(404, "Deze schrijver bestaat niet")
        if body.name:
            con.execute("UPDATE writers SET name=? WHERE id=?", (body.name.strip(), writer_id))
            con.execute("UPDATE questions SET author=? WHERE round_id IN (SELECT id FROM rounds WHERE writer_id=?)",
                        (body.name.strip(), writer_id))
        if body.new_link:
            con.execute("UPDATE writers SET token=? WHERE id=?", (secrets.token_urlsafe(16), writer_id))
        return dict(con.execute("SELECT id, name, token FROM writers WHERE id=?", (writer_id,)).fetchone())


@app.delete("/api/host/writers/{writer_id}", status_code=204, dependencies=Host, tags=["host"])
def delete_writer(writer_id: int):
    """Remove a writer and their link. Their rounds stay in the quiz, as the host's."""
    with db() as con:
        con.execute("DELETE FROM writers WHERE id=?", (writer_id,))


@app.patch("/api/host/questions/{qid}", dependencies=Host, tags=["host"])
def patch_question(qid: int, patch: QuestionPatch):
    return change_question(qid, patch, None)


@app.delete("/api/host/questions/{qid}", status_code=204, dependencies=Host, tags=["host"])
def delete_question_rest(qid: int):
    remove_question(qid, None)


@app.post("/api/host/quizzes/{quiz_id}/rounds", status_code=201, dependencies=Host, tags=["host"])
def create_round(quiz_id: int, body: Title):
    with db() as con:
        if not con.execute("SELECT 1 FROM quizzes WHERE id=?", (quiz_id,)).fetchone():
            raise HTTPException(404, "Deze quiz bestaat niet")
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


@app.get("/w/{token}", include_in_schema=False)
def contribute_page(token: str, request: Request):
    """The writer page, with the quiz's title, description and picture for link previews in chats."""
    page = (STATIC / "contribute.html").read_text(encoding="utf-8")
    try:
        with db() as con:
            w = find_writer(con, token)
    except HTTPException:
        return HTMLResponse(page)  # the page itself says that the link does not work
    tags = {"og:type": "website", "og:title": w["quiz_title"],
            "og:description": w["description"] or "Schrijf je eigen ronde voor deze quiz."}
    if w["image"]:  # previews need a full address; the proxy in front says whether it is https
        scheme = "https" if request.headers.get("x-forwarded-proto") == "https" else request.url.scheme
        tags["og:image"] = f"{scheme}://{request.url.netloc}/images/{w['image']}"
    head = f"<title>{html.escape(w['quiz_title'])}</title>" + "".join(
        f'<meta property="{k}" content="{html.escape(v)}">' for k, v in tags.items())
    head += f'<meta name="twitter:card" content="{"summary_large_image" if w["image"] else "summary"}">'
    return HTMLResponse(page.replace("<title>Quizvragen schrijven</title>", head, 1))


@app.get("/w/{token}/present/{round_id}", include_in_schema=False)
def writer_present_page(token: str, round_id: int):
    return FileResponse(STATIC / "present.html")


@app.get("/host", include_in_schema=False)
def host_page():
    return FileResponse(STATIC / "host.html")


@app.get("/present/{quiz_id}/{round_id}", include_in_schema=False)
def present_page(quiz_id: int, round_id: int):
    return FileResponse(STATIC / "present.html")


app.mount("/images", StaticFiles(directory=IMAGES))
app.mount("/static", StaticFiles(directory=STATIC))
app.mount("/", mcp_app)  # serves /mcp; last, so that every route above wins
