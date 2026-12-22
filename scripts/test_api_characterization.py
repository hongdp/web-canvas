"""What the account, book-list, book-create, book-delete and version endpoints
do today, pinned through the real app (router, CSRF middleware, SQLite, the
content files) so a restructuring of api_server.py / server_auth.py cannot
change it unnoticed.

State is patched on the module that OWNS it (see the note at the top of
test_api_server.py): server_db.DB_PATH, server_auth.USERS_FILE /
SESSIONS_FILE, server_content.CONTENT_DIR.
"""
import hashlib
import json
import os
import re
import stat
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import api_server
import server_auth
import server_config
import server_content
import server_db
import server_runs

CSRF = "tok-1"
HEADERS = {"x-csrf-token": CSRF}
PASSWORD = "a-long-passphrase"


@pytest.fixture
def storage(tmp_path, monkeypatch):
    """An empty database, users file, sessions file and content directory."""
    monkeypatch.setattr(server_db, "DB_PATH", str(tmp_path / "metadata.db"))
    monkeypatch.setattr(server_auth, "USERS_FILE", str(tmp_path / "users.json"))
    monkeypatch.setattr(server_auth, "SESSIONS_FILE", str(tmp_path / "sessions.json"))
    monkeypatch.setattr(server_content, "CONTENT_DIR", str(tmp_path / "content"))
    server_db.init_db()
    server_runs.ensure_tables()  # runs, user_links, and through it run_context, turn_transcripts, attachments
    return tmp_path


def new_client() -> TestClient:
    # https: the app's cookies are Secure, and the client's jar only returns those over https.
    return TestClient(api_server.app, base_url="https://testserver")


def write_sessions(sessions: dict) -> None:
    with open(server_auth.SESSIONS_FILE, "w", encoding="utf-8") as f:
        json.dump(sessions, f)


def read_json(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def in_days(days: float) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat().replace("+00:00", "Z")


def signed_in(username: str = "alice", session_id: str = "sess-1") -> TestClient:
    """A client holding a live session for `username` (added to the sessions file) and a CSRF cookie."""
    sessions = read_json(server_auth.SESSIONS_FILE) if os.path.exists(server_auth.SESSIONS_FILE) else {}
    sessions[session_id] = {"username": username, "expiresAt": in_days(1)}
    write_sessions(sessions)
    client = new_client()
    client.cookies.set("web_canvas_session", session_id)
    client.cookies.set("csrf_token", CSRF)
    return client


def set_cookies(response) -> dict:
    """The response's Set-Cookie headers as {name: {"value": …, "<attribute>": … | True}}, attribute names lowercased."""
    out = {}
    for header in response.headers.get_list("set-cookie"):
        first, *attributes = [part.strip() for part in header.split(";")]
        name, _, value = first.partition("=")
        cookie = {"value": value}
        for attribute in attributes:
            key, sep, attr_value = attribute.partition("=")
            cookie[key.lower()] = attr_value if sep else True
        out[name] = cookie
    return out


def rows(sql: str, *params) -> list:
    conn = server_db.get_db()
    try:
        return [tuple(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def execute(sql: str, *params) -> None:
    conn = server_db.get_db()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


# ── Accounts and sessions ─────────────────────────────────────────────────────

def test_register_login_session_logout_round_trip(storage):
    client = new_client()

    # A first visit: not logged in, and handed a CSRF token as a script-readable cookie.
    res = client.get("/api/auth/session")
    assert res.status_code == 200
    token = res.json()["csrfToken"]
    assert res.json() == {"loggedIn": False, "csrfToken": token}
    assert re.fullmatch(r"[0-9a-f]{32}", token)
    csrf_cookie = set_cookies(res)["csrf_token"]
    assert csrf_cookie["value"] == token
    assert csrf_cookie["max-age"] == str(365 * 24 * 60 * 60)
    assert csrf_cookie["path"] == "/" and csrf_cookie["samesite"].lower() == "lax" and csrf_cookie["secure"] is True
    assert "httponly" not in csrf_cookie
    # The token is kept: a second check sets no new cookie and reports the same one.
    again = client.get("/api/auth/session")
    assert again.json()["csrfToken"] == token and "csrf_token" not in set_cookies(again)
    headers = {"x-csrf-token": token}

    # Registering stores a salted scrypt hash, never the password, and does not log in.
    res = client.post("/api/auth/register", headers=headers, json={"username": "alice", "password": PASSWORD})
    assert res.status_code == 200 and res.json() == {"success": True}
    assert set_cookies(res) == {}
    users = read_json(server_auth.USERS_FILE)
    assert list(users) == ["alice"] and set(users["alice"]) == {"username", "salt", "hash"}
    assert users["alice"]["username"] == "alice"
    assert re.fullmatch(r"[0-9a-f]{32}", users["alice"]["salt"])
    expected = hashlib.scrypt(PASSWORD.encode("utf-8"), salt=bytes.fromhex(users["alice"]["salt"]), n=16384, r=8, p=1, dklen=64).hex()
    assert users["alice"]["hash"] == expected
    assert PASSWORD not in json.dumps(users)
    assert client.get("/api/auth/session").json()["loggedIn"] is False
    assert not os.path.exists(server_auth.SESSIONS_FILE)

    # A wrong password and an unknown account get the same answer, and no session.
    for body in ({"username": "alice", "password": "not-the-passphrase"}, {"username": "nobody", "password": PASSWORD}):
        res = client.post("/api/auth/login", headers=headers, json=body)
        assert res.status_code == 401 and res.json() == {"detail": "Invalid username or password."}
        assert set_cookies(res) == {}
    assert not os.path.exists(server_auth.SESSIONS_FILE)

    # Logging in: a 7-day session in the sessions file, its id in an HttpOnly cookie.
    res = client.post("/api/auth/login", headers=headers, json={"username": "alice", "password": PASSWORD})
    assert res.status_code == 200
    assert res.json() == {"success": True, "username": "alice", "csrfToken": token}
    cookies = set_cookies(res)
    session_cookie = cookies["web_canvas_session"]
    session_id = session_cookie["value"]
    assert re.fullmatch(r"[0-9a-f]{64}", session_id)
    assert session_cookie["httponly"] is True and session_cookie["secure"] is True
    assert session_cookie["samesite"].lower() == "lax" and session_cookie["path"] == "/"
    assert session_cookie["max-age"] == str(7 * 24 * 60 * 60)
    assert cookies["csrf_token"]["value"] == token and "httponly" not in cookies["csrf_token"]
    sessions = read_json(server_auth.SESSIONS_FILE)
    assert list(sessions) == [session_id] and set(sessions[session_id]) == {"username", "expiresAt"}
    assert sessions[session_id]["username"] == "alice"
    assert sessions[session_id]["expiresAt"].endswith("Z")
    expires = datetime.fromisoformat(sessions[session_id]["expiresAt"].replace("Z", "+00:00"))
    assert abs(expires - (datetime.now(timezone.utc) + timedelta(days=7))) < timedelta(minutes=1)

    # The session is live: the session check names the user, and an authenticated route answers.
    assert client.get("/api/auth/session").json() == {
        "loggedIn": True, "username": "alice", "csrfToken": token, "lastActiveBookId": None}
    res = client.get("/api/books")
    assert res.status_code == 200 and res.json() == []

    # Logging out removes the session on the server and expires the cookie.
    res = client.post("/api/auth/logout", headers=headers)
    assert res.status_code == 200 and res.json() == {"success": True}
    gone = set_cookies(res)["web_canvas_session"]
    assert gone["value"] in ("", '""') and gone["max-age"] == "0" and gone["path"] == "/"
    assert read_json(server_auth.SESSIONS_FILE) == {}
    assert client.get("/api/auth/session").json() == {"loggedIn": False, "csrfToken": token}
    # …and the old id no longer opens anything, even if a client still sends it.
    client.cookies.set("web_canvas_session", session_id)
    res = client.get("/api/books")
    assert res.status_code == 401 and res.json() == {"detail": "Authentication required."}
    # Logging out again (no session left) is still a success.
    assert client.post("/api/auth/logout", headers=headers).json() == {"success": True}


def test_register_refuses_bad_input_and_a_taken_name(storage):
    client = new_client()
    client.cookies.set("csrf_token", CSRF)

    def register(**body):
        return client.post("/api/auth/register", headers=HEADERS, json=body)

    name_rule = {"detail": "Username must be alphanumeric, between 3 and 30 characters."}
    for username in ("ab", "a" * 31, "has space", "dot.name", ""):
        res = register(username=username, password=PASSWORD)
        assert res.status_code == 400 and res.json() == name_rule, username
    assert register(password=PASSWORD).json() == name_rule
    for password in ("1234567", ""):
        res = register(username="alice", password=password)
        assert res.status_code == 400 and res.json() == {"detail": "Password must be at least 8 characters long."}
    res = client.post("/api/auth/register", headers={**HEADERS, "content-type": "application/json"}, content=b"{not json")
    assert res.status_code == 400 and res.json() == {"detail": "Invalid JSON payload."}
    assert not os.path.exists(server_auth.USERS_FILE)

    # The 3-character and 30-character limits are inclusive; `_` and `-` are allowed.
    assert register(username="a_b", password="12345678").status_code == 200
    first = read_json(server_auth.USERS_FILE)
    res = register(username="a_b", password="another-passphrase")
    assert res.status_code == 400 and res.json() == {"detail": "Username is already taken."}
    assert read_json(server_auth.USERS_FILE) == first
    # A second account is added beside the first.
    assert register(username="b-" + "c" * 28, password="12345678").status_code == 200
    users = read_json(server_auth.USERS_FILE)
    assert list(users) == ["a_b", "b-" + "c" * 28] and users["a_b"] == first["a_b"]


def test_login_replaces_the_users_earlier_sessions_and_keeps_other_users(storage):
    client = new_client()
    client.cookies.set("csrf_token", CSRF)
    assert client.post("/api/auth/register", headers=HEADERS, json={"username": "alice", "password": PASSWORD}).status_code == 200
    write_sessions({
        "old-alice": {"username": "alice", "expiresAt": in_days(3)},
        "bob-1": {"username": "bob", "expiresAt": in_days(3)},
    })

    res = client.post("/api/auth/login", headers=HEADERS, json={"username": "alice", "password": PASSWORD})
    assert res.status_code == 200
    # The CSRF cookie the browser already had is the one reported and set again.
    assert res.json()["csrfToken"] == CSRF and set_cookies(res)["csrf_token"]["value"] == CSRF
    new_id = set_cookies(res)["web_canvas_session"]["value"]
    sessions = read_json(server_auth.SESSIONS_FILE)
    assert set(sessions) == {"bob-1", new_id}
    assert sessions["bob-1"]["username"] == "bob"

    earlier = new_client()
    earlier.cookies.set("web_canvas_session", "old-alice")
    assert earlier.get("/api/books").status_code == 401
    bob = new_client()
    bob.cookies.set("web_canvas_session", "bob-1")
    assert bob.get("/api/books").status_code == 200

    res = client.post("/api/auth/login", headers={**HEADERS, "content-type": "application/json"}, content=b"{not json")
    assert res.status_code == 400 and res.json() == {"detail": "Invalid request."}


def test_login_without_a_text_name_and_password_is_a_wrong_login_not_a_crash(storage):
    client = new_client()
    client.cookies.set("csrf_token", CSRF)
    assert client.post("/api/auth/register", headers=HEADERS, json={"username": "alice", "password": PASSWORD}).status_code == 200
    refusal = {"detail": "Invalid username or password."}

    for body in ({"username": "alice"}, {"username": "alice", "password": None}, {"username": "alice", "password": 12345678},
                 {"username": "alice", "password": [PASSWORD]}, {"username": ["alice"], "password": PASSWORD},
                 {"username": {"name": "alice"}, "password": PASSWORD}, {"password": PASSWORD}, {}):
        res = client.post("/api/auth/login", headers=HEADERS, json=body)
        assert res.status_code == 401 and res.json() == refusal, body
        assert set_cookies(res) == {}
    assert not os.path.exists(server_auth.SESSIONS_FILE)
    # The account is untouched and still opens with its password.
    assert client.post("/api/auth/login", headers=HEADERS, json={"username": "alice", "password": PASSWORD}).status_code == 200


def test_login_against_a_stored_hash_that_is_not_a_hex_digest_is_a_wrong_login(storage):
    client = new_client()
    client.cookies.set("csrf_token", CSRF)
    for stored_hash in ("café", 12345, None, ["ab"]):
        with open(server_auth.USERS_FILE, "w", encoding="utf-8") as f:
            json.dump({"alice": {"username": "alice", "salt": "00" * 16, "hash": stored_hash}}, f)
        res = client.post("/api/auth/login", headers=HEADERS, json={"username": "alice", "password": PASSWORD})
        assert res.status_code == 401 and res.json() == {"detail": "Invalid username or password."}, stored_hash
    assert not os.path.exists(server_auth.SESSIONS_FILE)


@pytest.mark.parametrize("session", [
    {"username": "alice", "expiresAt": "2020-01-01T00:00:00Z"},        # expired
    {"username": "alice", "expiresAt": "2020-01-01T00:00:00+00:00"},   # expired, the other spelling
    {"username": "alice", "expiresAt": "not a date"},
    {"username": "alice"},
    {"expiresAt": "2999-01-01T00:00:00Z"},
])
def test_an_expired_or_malformed_session_is_not_a_login(storage, session):
    write_sessions({"sess-1": session})
    client = new_client()
    client.cookies.set("web_canvas_session", "sess-1")
    client.cookies.set("csrf_token", CSRF)

    res = client.get("/api/books")
    # Every refusal reads the same: the "Session expired." the code raises is replaced by this one.
    assert res.status_code == 401 and res.json() == {"detail": "Authentication required."}
    assert client.get("/api/auth/session").json() == {"loggedIn": False, "csrfToken": CSRF}
    # The stale entry is left in the file; only a login or logout rewrites it.
    assert read_json(server_auth.SESSIONS_FILE) == {"sess-1": session}


def test_a_live_session_is_accepted_in_both_timestamp_spellings(storage):
    write_sessions({
        "with-z": {"username": "alice", "expiresAt": "2999-01-01T00:00:00Z"},
        "with-offset": {"username": "bob", "expiresAt": "2999-01-01T00:00:00+00:00"},
    })
    for session_id, username in (("with-z", "alice"), ("with-offset", "bob")):
        client = new_client()
        client.cookies.set("web_canvas_session", session_id)
        assert client.get("/api/books").status_code == 200
        body = client.get("/api/auth/session").json()
        assert body["loggedIn"] is True and body["username"] == username


def test_requests_without_a_known_session_are_refused(storage):
    refusal = {"detail": "Authentication required."}
    client = new_client()
    client.cookies.set("csrf_token", CSRF)
    # No sessions file at all.
    res = client.get("/api/books")
    assert res.status_code == 401 and res.json() == refusal
    client.cookies.set("web_canvas_session", "sess-unknown")
    assert client.get("/api/books").json() == refusal
    # A sessions file, but not this id.
    write_sessions({"sess-1": {"username": "alice", "expiresAt": in_days(1)}})
    assert client.get("/api/books").status_code == 401
    for method, path in (("GET", "/api/books/book-1"), ("POST", "/api/books"), ("PUT", "/api/books/book-1"),
                         ("DELETE", "/api/books/book-1"), ("GET", "/api/books/book-1/versions/ver-1"),
                         ("POST", "/api/books/book-1/versions"), ("DELETE", "/api/books/book-1/versions/ver-1")):
        res = client.request(method, path, headers=HEADERS, json=None if method in ("GET", "DELETE") else {})
        assert res.status_code == 401 and res.json() == refusal, (method, path)


def test_state_changing_requests_need_the_csrf_header_to_match_the_cookie(storage):
    refusal = {"error": "CSRF token mismatch or missing."}
    client = signed_in()

    # Without the header, or with another value, a POST / PUT / DELETE stops at the middleware.
    for headers in ({}, {"x-csrf-token": "tok-2"}, {"x-csrf-token": ""}):
        for method, path in (("POST", "/api/books"), ("PUT", "/api/books/book-1"), ("DELETE", "/api/books/book-1"),
                             ("POST", "/api/auth/logout"), ("POST", "/api/auth/login"), ("POST", "/api/auth/register")):
            res = client.request(method, path, headers=headers, json=None if method == "DELETE" else {})
            assert res.status_code == 403 and res.json() == refusal, (method, path, headers)
    assert rows("SELECT id FROM books") == []
    assert "sess-1" in read_json(server_auth.SESSIONS_FILE)  # the refused logout did nothing

    # The header without the cookie is refused too — and before authentication is looked at.
    bare = new_client()
    res = bare.post("/api/books", headers=HEADERS, json={})
    assert res.status_code == 403 and res.json() == refusal

    # Reads are not checked.
    assert client.get("/api/books").status_code == 200
    # With the header equal to the cookie the request goes through.
    res = client.post("/api/books", headers=HEADERS, json={"id": "book-1"})
    assert res.status_code == 200 and res.json() == {"success": True, "id": "book-1"}


# ── users.json / sessions.json ────────────────────────────────────────────────

def test_a_missing_or_unreadable_json_file_reads_as_empty(tmp_path):
    path = str(tmp_path / "state.json")
    assert server_config.load_json_file(path) == {}
    for broken in ("", "{\"sess-1\": {\"username\": \"ali", "not json"):
        with open(path, "w", encoding="utf-8") as f:
            f.write(broken)
        assert server_config.load_json_file(path) == {}


def test_a_saved_json_file_reads_back_and_keeps_its_format(tmp_path):
    path = str(tmp_path / "state.json")
    data = {"alice": {"username": "alice", "note": "café"}, "bob": {"username": "bob"}}
    server_config.save_json_file(path, data)
    assert server_config.load_json_file(path) == data
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()
    # Two-space indent, non-ASCII text written as itself.
    assert text == json.dumps(data, indent=2, ensure_ascii=False)
    assert "café" in text
    # A save replaces the whole file.
    server_config.save_json_file(path, {"bob": {"username": "bob"}})
    assert server_config.load_json_file(path) == {"bob": {"username": "bob"}}


def test_a_save_that_cannot_be_written_does_not_raise(tmp_path, capsys):
    path = str(tmp_path / "no-such-folder" / "state.json")
    server_config.save_json_file(path, {"alice": {}})
    assert not os.path.exists(path)
    assert "Error saving file" in capsys.readouterr().out


def test_a_save_replaces_the_file_whole_and_keeps_its_permissions(tmp_path):
    path = tmp_path / "state.json"
    server_config.save_json_file(str(path), {"alice": {"username": "alice"}})
    os.chmod(path, 0o600)
    server_config.save_json_file(str(path), {"alice": {"username": "alice"}, "bob": {"username": "bob"}})
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert os.listdir(tmp_path) == ["state.json"]  # no temporary file left beside it

    # A save that fails part-way leaves the previous file as it was, readable.
    before = path.read_text(encoding="utf-8")
    server_config.save_json_file(str(path), {"alice": {"username": "alice"}, "bob": object()})
    assert path.read_text(encoding="utf-8") == before
    assert server_config.load_json_file(str(path)) == {"alice": {"username": "alice"}, "bob": {"username": "bob"}}
    assert os.listdir(tmp_path) == ["state.json"]
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_a_save_through_a_symlink_replaces_the_file_it_points_to(tmp_path):
    real = tmp_path / "elsewhere" / "state.json"
    real.parent.mkdir()
    real.write_text("{}", encoding="utf-8")
    link = tmp_path / "state.json"
    os.symlink(real, link)
    server_config.save_json_file(str(link), {"alice": {"username": "alice"}})
    assert os.path.islink(link)
    assert read_json(str(real)) == {"alice": {"username": "alice"}}
    assert os.listdir(real.parent) == ["state.json"]


def test_an_unreadable_sessions_file_means_nobody_is_logged_in_and_login_rewrites_it(storage):
    client = new_client()
    client.cookies.set("csrf_token", CSRF)
    assert client.post("/api/auth/register", headers=HEADERS, json={"username": "alice", "password": PASSWORD}).status_code == 200
    with open(server_auth.SESSIONS_FILE, "w", encoding="utf-8") as f:
        f.write("{\"sess-1\": {\"username\": \"alice\", \"expi")  # cut off mid-write
    client.cookies.set("web_canvas_session", "sess-1")

    assert client.get("/api/books").status_code == 401
    assert client.get("/api/auth/session").json() == {"loggedIn": False, "csrfToken": CSRF}
    res = client.post("/api/auth/login", headers=HEADERS, json={"username": "alice", "password": PASSWORD})
    assert res.status_code == 200
    new_id = set_cookies(res)["web_canvas_session"]["value"]
    assert list(read_json(server_auth.SESSIONS_FILE)) == [new_id]
    assert client.get("/api/books").status_code == 200


def test_an_unreadable_users_file_knows_no_accounts(storage):
    with open(server_auth.USERS_FILE, "w", encoding="utf-8") as f:
        f.write("{\"alice\": {\"username\": \"alice\", \"sal")
    client = new_client()
    client.cookies.set("csrf_token", CSRF)
    res = client.post("/api/auth/login", headers=HEADERS, json={"username": "alice", "password": PASSWORD})
    assert res.status_code == 401 and res.json() == {"detail": "Invalid username or password."}
    # An account whose record lacks its salt or hash cannot log in either.
    with open(server_auth.USERS_FILE, "w", encoding="utf-8") as f:
        json.dump({"alice": {"username": "alice"}}, f)
    res = client.post("/api/auth/login", headers=HEADERS, json={"username": "alice", "password": PASSWORD})
    assert res.status_code == 401 and res.json() == {"detail": "Invalid username or password."}


# ── Books: list, create, delete ───────────────────────────────────────────────

def test_list_books_is_the_users_own_newest_first(storage):
    alice = signed_in("alice", "sess-1")
    assert alice.get("/api/books").json() == []
    for book_id, username, title, updated in (
        ("book-1", "alice", "My Book", "2026-10-01T00:00:00Z"),
        ("book-2", "alice", "Two", "2026-10-03T00:00:00Z"),
        ("book-3", "alice", "Three", "2026-10-02T00:00:00Z"),
        ("book-1", "bob", "Other", "2026-10-04T00:00:00Z"),
    ):
        execute("INSERT INTO books (id, username, title, active_document_id, created_at, updated_at) VALUES (?, ?, ?, '', ?, ?)",
                book_id, username, title, "2026-09-01T00:00:00Z", updated)

    res = alice.get("/api/books")
    assert res.status_code == 200
    assert res.json() == [
        {"id": "book-2", "title": "Two", "updatedAt": "2026-10-03T00:00:00Z"},
        {"id": "book-3", "title": "Three", "updatedAt": "2026-10-02T00:00:00Z"},
        {"id": "book-1", "title": "My Book", "updatedAt": "2026-10-01T00:00:00Z"},
    ]
    assert signed_in("bob", "sess-2").get("/api/books").json() == [
        {"id": "book-1", "title": "Other", "updatedAt": "2026-10-04T00:00:00Z"}]

    # Saving a book moves it to the front, under the timestamp the save returned.
    saved = alice.put("/api/books/book-1", headers=HEADERS, json={"bookTitle": "My Book"})
    assert saved.status_code == 200
    listed = alice.get("/api/books").json()
    assert [b["id"] for b in listed] == ["book-1", "book-2", "book-3"]
    assert listed[0]["updatedAt"] == saved.json()["updatedAt"]


def test_create_book_stores_its_chapters_messages_and_what_it_uses(storage):
    client = signed_in()
    res = client.post("/api/books", headers=HEADERS, json={
        "id": "book-1", "title": "My Book", "activeDocumentId": "doc-2",
        "documents": [
            {"id": "doc-1", "title": "Chapter 1", "content": "<p>alpha</p>",
             "createdAt": "2026-10-01T00:00:00Z", "updatedAt": "2026-10-02T00:00:00Z"},
            {"id": "doc-2", "content": "<p>two</p>", "pinned": True},
        ],
        "messages": [
            {"id": "msg-1", "role": "user", "content": "hello", "timestamp": "2026-10-02T00:00:01Z"},
            {"id": "msg-2", "content": "hi", "timestamp": "2026-10-02T00:00:02Z", "thinking": "thought", "model": "m-1",
             "inputTokens": 12, "outputTokens": 3, "cacheHitTokens": 5, "agent": {"steps": 2},
             "reasoningItems": [{"type": "reasoning", "id": "r-1"}]},
        ],
        "activeProvider": "openai", "providerConfigs": {"openai": {"model": "m-1", "reasoningEffort": "high"}},
        "theme": "light",
    })
    assert res.status_code == 200 and res.json() == {"success": True, "id": "book-1"}

    book = client.get("/api/books/book-1").json()
    assert book["bookTitle"] == "My Book" and book["activeDocumentId"] == "doc-2"
    assert book["updatedAt"].endswith("Z")
    created = book["updatedAt"]
    assert book["documents"] == [
        {"id": "doc-1", "title": "Chapter 1", "sortOrder": 0, "createdAt": "2026-10-01T00:00:00Z",
         "updatedAt": "2026-10-02T00:00:00Z", "summary": None, "summaryContentHash": None, "revision": 1, "pinned": False},
        # No title: named by position; no dates: the book's creation time.
        {"id": "doc-2", "title": "Chapter 2", "sortOrder": 1, "createdAt": created,
         "updatedAt": created, "summary": None, "summaryContentHash": None, "revision": 1, "pinned": True},
    ]
    assert book["versions"] == []
    assert book["messages"] == [
        {"id": "msg-1", "role": "user", "content": "hello", "timestamp": "2026-10-02T00:00:01Z"},
        # No role: an assistant message.
        {"id": "msg-2", "role": "assistant", "content": "hi", "timestamp": "2026-10-02T00:00:02Z", "thinking": "thought",
         "model": "m-1", "inputTokens": 12, "outputTokens": 3, "cacheHitTokens": 5, "agent": {"steps": 2},
         "reasoningItems": [{"type": "reasoning", "id": "r-1"}]},
    ]
    assert book["activeProvider"] == "openai" and book["theme"] == "light" and book["debugMode"] is False
    assert book["providerConfigs"] == {"openai": {"model": "m-1", "reasoningEffort": "high"}}
    assert rows("SELECT active_provider, model, reasoning_effort FROM book_preferences WHERE username = 'alice' AND book_id = 'book-1'") == [
        ("openai", "m-1", "high")]

    # The chapters' text is in the content files, and the chapter route serves it.
    assert server_content.load_document_content("alice", "book-1", "doc-1") == "<p>alpha</p>"
    assert read_json(str(storage / "content" / "alice" / "book-1" / "doc-doc-2.json")) == {"content": "<p>two</p>"}
    assert client.get("/api/books/book-1/documents/doc-1").json()["content"] == "<p>alpha</p>"

    # It is listed, and it is the book a new device opens.
    assert client.get("/api/books").json() == [{"id": "book-1", "title": "My Book", "updatedAt": created}]
    assert client.get("/api/auth/session").json()["lastActiveBookId"] == "book-1"

    # The same id again is refused and changes nothing.
    res = client.post("/api/books", headers=HEADERS, json={"id": "book-1", "title": "Again"})
    assert res.status_code == 409 and res.json() == {"detail": "Book already exists."}
    assert client.get("/api/books/book-1").json()["bookTitle"] == "My Book"
    # Another user may use the id.
    assert signed_in("bob", "sess-2").post("/api/books", headers=HEADERS, json={"id": "book-1"}).status_code == 200


def test_create_book_defaults_and_refusals(storage):
    client = signed_in()
    res = client.post("/api/books", headers=HEADERS, json={})
    assert res.status_code == 200 and res.json()["success"] is True
    book_id = res.json()["id"]
    assert re.fullmatch(r"book-\d+", book_id)
    book = client.get(f"/api/books/{book_id}").json()
    assert book["bookTitle"] == "New Book" and book["activeDocumentId"] == ""
    assert book["documents"] == [] and book["messages"] == [] and book["versions"] == []
    # With chapters and no active one named, the first chapter is the active one.
    res = client.post("/api/books", headers=HEADERS, json={"id": "book-2", "documents": [{"id": "doc-9"}, {"id": "doc-8"}]})
    assert res.status_code == 200
    assert client.get("/api/books/book-2").json()["activeDocumentId"] == "doc-9"
    # An id is reduced to letters, digits, `_` and `-`.
    res = client.post("/api/books", headers=HEADERS, json={"id": "book 3!"})
    assert res.json() == {"success": True, "id": "book3"}
    res = client.post("/api/books", headers=HEADERS, json={"id": "!!!"})
    assert res.status_code == 400 and res.json() == {"detail": "Invalid bookId pattern."}
    res = client.post("/api/books", headers={**HEADERS, "content-type": "application/json"}, content=b"{not json")
    assert res.status_code == 400 and res.json() == {"detail": "Invalid JSON body."}
    # A book that does not exist reads as an empty object, not a 404.
    res = client.get("/api/books/book-none")
    assert res.status_code == 200 and res.json() == {}


def test_delete_book_removes_what_belongs_to_it_and_nothing_else(storage):
    alice = signed_in("alice", "sess-1")
    bob = signed_in("bob", "sess-2")
    chapters = [{"id": "doc-1", "title": "Chapter 1", "content": "<p>alpha</p>"},
                {"id": "doc-2", "title": "Chapter 2", "content": "<p>two</p>"}]
    settings = {"activeProvider": "openai", "providerConfigs": {"openai": {"model": "m-1"}}, "theme": "light"}
    messages = [{"id": "msg-1", "role": "user", "content": "hello"}]
    assert alice.post("/api/books", headers=HEADERS, json={"id": "book-2", "title": "Two", "documents": chapters, "messages": messages, **settings}).status_code == 200
    assert bob.post("/api/books", headers=HEADERS, json={"id": "book-1", "title": "Other", "documents": chapters, "messages": messages, **settings}).status_code == 200
    # Created last, so it is alice's last active book.
    assert alice.post("/api/books", headers=HEADERS, json={"id": "book-1", "title": "My Book", "documents": chapters, "messages": messages, **settings}).status_code == 200
    assert alice.post("/api/books/book-1/versions", headers=HEADERS, json={"id": "ver-1", "documentId": "doc-1", "content": "<p>before</p>"}).status_code == 200
    now = "2026-10-01T00:00:00Z"
    for username, book_id in (("alice", "book-1"), ("alice", "book-2"), ("bob", "book-1")):
        execute("INSERT INTO attachments (id, username, book_id, name, chars, paragraphs, sections, sort_order, created_at) VALUES ('att-1', ?, ?, 'notes.txt', 5, 1, '[]', 0, ?)",
                username, book_id, now)
        execute("INSERT INTO run_context (username, book_id, scope, state, updated_at) VALUES (?, ?, 'chat', '{}', ?)", username, book_id, now)
        execute("INSERT INTO turn_transcripts (username, book_id, message_id, transcript, created_at) VALUES (?, ?, 'msg-1', '[]', ?)", username, book_id, now)
        execute("INSERT INTO user_links (username, book_id, url, created_at) VALUES (?, ?, 'https://example.com/page', ?)", username, book_id, now)
        execute("INSERT INTO runs (id, username, book_id, status, created_at, updated_at, request) VALUES (?, ?, ?, 'done', ?, ?, '{}')",
                f"run-{username}-{book_id}", username, book_id, now, now)
        execute("INSERT INTO run_books (username, book_id, queue_held) VALUES (?, ?, 1)", username, book_id)
        folder = storage / "content" / username / book_id / "attachments"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "att-1.txt").write_text("notes", encoding="utf-8")
    assert alice.get("/api/auth/session").json()["lastActiveBookId"] == "book-1"
    assert (storage / "content" / "alice" / "book-1" / "ver-ver-1.json").exists()

    res = alice.delete("/api/books/book-1", headers=HEADERS)
    assert res.status_code == 200 and res.json() == {"success": True}

    kept = [("alice", "book-2"), ("bob", "book-1")]
    assert sorted(rows("SELECT username, id FROM books")) == kept
    # Chapters go with the book through the foreign key.
    assert sorted(rows("SELECT DISTINCT username, book_id FROM documents")) == kept
    assert len(rows("SELECT id FROM documents")) == 4
    for table in ("messages", "book_preferences", "attachments", "run_context", "turn_transcripts", "user_links", "runs", "run_books"):
        assert sorted(rows(f"SELECT username, book_id FROM {table}")) == kept, table
    # Versions have no foreign key: the route removes their rows itself.
    assert rows("SELECT id FROM versions") == []
    # The whole content directory: chapter files, version files, attachments.
    assert not (storage / "content" / "alice" / "book-1").exists()
    for username, book_id in kept:
        folder = storage / "content" / username / book_id
        assert sorted(os.listdir(folder)) == ["attachments", "doc-doc-1.json", "doc-doc-2.json"]
        assert (folder / "attachments" / "att-1.txt").read_text(encoding="utf-8") == "notes"
    # Settings are the user's, not the book's.
    assert rows("SELECT username, active_provider, theme FROM user_settings ORDER BY username") == [
        ("alice", "openai", "light"), ("bob", "openai", "light")]
    # The pointer to the deleted book is cleared; a new device falls back to the user's most recent book.
    assert rows("SELECT last_active_book_id FROM user_state WHERE username = 'alice'") == [(None,)]
    assert rows("SELECT last_active_book_id FROM user_state WHERE username = 'bob'") == [("book-1",)]
    assert alice.get("/api/auth/session").json()["lastActiveBookId"] == "book-2"

    assert alice.get("/api/books/book-1").json() == {}
    assert [b["id"] for b in alice.get("/api/books").json()] == ["book-2"]
    assert bob.get("/api/books/book-1").json()["bookTitle"] == "Other"
    assert bob.get("/api/books/book-1/documents/doc-1").json()["content"] == "<p>alpha</p>"

    # Deleting a book that is not there is still a success.
    res = alice.delete("/api/books/book-1", headers=HEADERS)
    assert res.status_code == 200 and res.json() == {"success": True}
    assert sorted(rows("SELECT username, id FROM books")) == kept


def test_delete_book_takes_its_versions_and_a_book_made_again_under_the_id_starts_without_any(storage):
    alice = signed_in("alice", "sess-1")
    bob = signed_in("bob", "sess-2")
    for client, book_id in ((alice, "book-1"), (alice, "book-2"), (bob, "book-1")):
        assert client.post("/api/books", headers=HEADERS, json={"id": book_id, "documents": [{"id": "doc-1"}]}).status_code == 200
        for version_id in ("ver-1", "ver-2"):
            res = client.post(f"/api/books/{book_id}/versions", headers=HEADERS,
                              json={"id": version_id, "documentId": "doc-1", "title": "Before edit", "content": "<p>alpha</p>"})
            assert res.status_code == 200

    assert alice.delete("/api/books/book-1", headers=HEADERS).status_code == 200

    # Only this user's versions of this book: the same ids elsewhere stay.
    assert sorted(rows("SELECT username, book_id, id FROM versions")) == [
        ("alice", "book-2", "ver-1"), ("alice", "book-2", "ver-2"), ("bob", "book-1", "ver-1"), ("bob", "book-1", "ver-2")]
    assert alice.get("/api/books/book-2/versions/ver-1").json()["content"] == "<p>alpha</p>"
    assert bob.get("/api/books/book-1/versions/ver-2").json()["content"] == "<p>alpha</p>"

    # The id is free again, and the new book does not list the old one's versions.
    assert alice.post("/api/books", headers=HEADERS, json={"id": "book-1", "documents": [{"id": "doc-1"}]}).status_code == 200
    assert alice.get("/api/books/book-1").json()["versions"] == []
    assert alice.get("/api/books/book-1/versions/ver-1").status_code == 404
    # …and a version id the old book used can be taken again.
    res = alice.post("/api/books/book-1/versions", headers=HEADERS, json={"id": "ver-1", "documentId": "doc-1", "content": "<p>two</p>"})
    assert res.status_code == 200
    assert alice.get("/api/books/book-1/versions/ver-1").json()["content"] == "<p>two</p>"


# ── Versions ──────────────────────────────────────────────────────────────────

def test_version_create_get_list_delete(storage):
    client = signed_in()
    assert client.post("/api/books", headers=HEADERS, json={"id": "book-1", "documents": [{"id": "doc-1"}]}).status_code == 200
    books_before = client.get("/api/books").json()

    older = {"id": "ver-1", "documentId": "doc-1", "title": "Before edit", "content": "<p>alpha</p>", "timestamp": "2026-10-01T00:00:00Z"}
    newer = {"id": "ver-2", "documentId": "doc-1", "title": "After edit", "content": "<p>two</p>", "timestamp": "2026-10-02T00:00:00Z"}
    for version in (older, newer):
        res = client.post("/api/books/book-1/versions", headers=HEADERS, json=version)
        assert res.status_code == 200 and res.json() == {"success": True, "id": version["id"]}
    assert sorted(rows("SELECT id, username, book_id, document_id, title, timestamp FROM versions")) == [
        ("ver-1", "alice", "book-1", "doc-1", "Before edit", "2026-10-01T00:00:00Z"),
        ("ver-2", "alice", "book-1", "doc-1", "After edit", "2026-10-02T00:00:00Z"),
    ]
    folder = storage / "content" / "alice" / "book-1"
    assert read_json(str(folder / "ver-ver-1.json")) == {"content": "<p>alpha</p>"}
    # A snapshot does not touch the book's own timestamp.
    assert client.get("/api/books").json() == books_before

    # One version, with its content.
    res = client.get("/api/books/book-1/versions/ver-1")
    assert res.status_code == 200 and res.json() == older
    # The book lists them newest first, without content.
    assert client.get("/api/books/book-1").json()["versions"] == [
        {"id": "ver-2", "documentId": "doc-1", "title": "After edit", "timestamp": "2026-10-02T00:00:00Z"},
        {"id": "ver-1", "documentId": "doc-1", "title": "Before edit", "timestamp": "2026-10-01T00:00:00Z"},
    ]

    res = client.delete("/api/books/book-1/versions/ver-1", headers=HEADERS)
    assert res.status_code == 200 and res.json() == {"success": True}
    assert rows("SELECT id FROM versions") == [("ver-2",)]
    assert not (folder / "ver-ver-1.json").exists() and (folder / "ver-ver-2.json").exists()
    res = client.get("/api/books/book-1/versions/ver-1")
    assert res.status_code == 404 and res.json() == {"detail": "Version not found."}
    assert [v["id"] for v in client.get("/api/books/book-1").json()["versions"]] == ["ver-2"]
    # Deleting it again, or one that never existed, is still a success.
    assert client.delete("/api/books/book-1/versions/ver-1", headers=HEADERS).json() == {"success": True}
    assert client.delete("/api/books/book-1/versions/ver-none", headers=HEADERS).json() == {"success": True}
    assert rows("SELECT id FROM versions") == [("ver-2",)]


def test_version_defaults_and_refusals(storage):
    client = signed_in()
    assert client.post("/api/books", headers=HEADERS, json={"id": "book-1"}).status_code == 200

    res = client.post("/api/books/book-1/versions", headers=HEADERS, json={})
    assert res.status_code == 200 and res.json()["success"] is True
    version_id = res.json()["id"]
    assert re.fullmatch(r"ver-\d+", version_id)
    version = client.get(f"/api/books/book-1/versions/{version_id}").json()
    assert version["id"] == version_id and version["documentId"] == "" and version["title"] == "Untitled Version"
    assert version["content"] == ""
    stamped = datetime.fromisoformat(version["timestamp"].replace("Z", "+00:00"))
    assert version["timestamp"].endswith("Z") and abs(datetime.now(timezone.utc) - stamped) < timedelta(minutes=1)

    # An id is reduced to letters, digits, `_` and `-`, and that is the id it is stored and fetched under.
    res = client.post("/api/books/book-1/versions", headers=HEADERS, json={"id": "ver 5!", "content": "<p>alpha</p>"})
    assert res.json() == {"success": True, "id": "ver5"}
    assert client.get("/api/books/book-1/versions/ver5").json()["content"] == "<p>alpha</p>"
    res = client.post("/api/books/book-1/versions", headers=HEADERS, json={"id": "!!!"})
    assert res.status_code == 400 and res.json() == {"detail": "Invalid versionId pattern."}
    res = client.post("/api/books/book-1/versions", headers={**HEADERS, "content-type": "application/json"}, content=b"{not json")
    assert res.status_code == 400 and res.json() == {"detail": "Invalid JSON body."}

    # A version whose content file is missing or unreadable reads as empty text.
    path = storage / "content" / "alice" / "book-1" / "ver-ver5.json"
    path.write_text("{\"content\": \"<p>al", encoding="utf-8")
    assert client.get("/api/books/book-1/versions/ver5").json()["content"] == ""
    os.remove(path)
    res = client.get("/api/books/book-1/versions/ver5")
    assert res.status_code == 200 and res.json()["content"] == ""


def test_versions_are_per_user_and_per_book(storage):
    alice = signed_in("alice", "sess-1")
    bob = signed_in("bob", "sess-2")
    for client in (alice, bob):
        assert client.post("/api/books", headers=HEADERS, json={"id": "book-1"}).status_code == 200
    assert alice.post("/api/books", headers=HEADERS, json={"id": "book-2"}).status_code == 200
    # The same version id under three (user, book) pairs.
    assert alice.post("/api/books/book-1/versions", headers=HEADERS, json={"id": "ver-1", "content": "<p>alpha</p>"}).status_code == 200
    assert alice.post("/api/books/book-2/versions", headers=HEADERS, json={"id": "ver-1", "content": "<p>two</p>"}).status_code == 200
    assert bob.post("/api/books/book-1/versions", headers=HEADERS, json={"id": "ver-1", "content": "<p>other</p>"}).status_code == 200
    assert alice.post("/api/books/book-1/versions", headers=HEADERS, json={"id": "ver-2"}).status_code == 200

    assert alice.get("/api/books/book-1/versions/ver-1").json()["content"] == "<p>alpha</p>"
    assert alice.get("/api/books/book-2/versions/ver-1").json()["content"] == "<p>two</p>"
    assert bob.get("/api/books/book-1/versions/ver-1").json()["content"] == "<p>other</p>"
    # What one user has, the other cannot read or delete.
    assert bob.get("/api/books/book-1/versions/ver-2").status_code == 404
    assert bob.delete("/api/books/book-1/versions/ver-2", headers=HEADERS).status_code == 200
    assert alice.get("/api/books/book-1/versions/ver-2").status_code == 200

    assert alice.delete("/api/books/book-1/versions/ver-1", headers=HEADERS).status_code == 200
    assert sorted(rows("SELECT username, book_id, id FROM versions")) == [
        ("alice", "book-1", "ver-2"), ("alice", "book-2", "ver-1"), ("bob", "book-1", "ver-1")]
    assert alice.get("/api/books/book-2/versions/ver-1").json()["content"] == "<p>two</p>"
    assert bob.get("/api/books/book-1/versions/ver-1").json()["content"] == "<p>other</p>"
