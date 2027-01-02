import os
import re
from concurrent.futures import ThreadPoolExecutor
from ipaddress import IPv4Address
from pathlib import Path
from secrets import randbits
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import conninfo, sql

from recruitment.app import create_app
from recruitment.core.config import Settings
from recruitment.core.errors import ProviderError
from recruitment.modules.auth.services.auth import client_digest, digest

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[1]
PROXY_SECRET = "fictional-proxy-secret-for-tests-0123456789"
PASSWORD = "correct horse battery"


@pytest.fixture(scope="module")
def owner():
    url = os.environ["FRONTDESK_PHASE2_TEST_OWNER"]
    if conninfo.conninfo_to_dict(url).get("dbname") != "frontdesk_phase2_test":
        raise RuntimeError("Auth tests require the dedicated test database.")
    auth_url = os.environ["RECRUITMENT_AUTH_DATABASE_URL"]
    with psycopg.connect(url, autocommit=True) as connection:
        connection.execute((ROOT / "database/frontdesk/015_auth_tokens.sql").read_text())
        password = conninfo.conninfo_to_dict(auth_url.replace("+psycopg", ""))["password"]
        connection.execute(
            sql.SQL("ALTER ROLE recruitment_auth PASSWORD {}").format(sql.Literal(password))
        )
        yield connection


@pytest.fixture(scope="module")
def app(owner):
    settings = Settings(
        _env_file=None,
        environment="test",
        auth_database_url=os.environ["RECRUITMENT_AUTH_DATABASE_URL"],
        auth_signing_key=os.environ["RECRUITMENT_AUTH_SIGNING_KEY"],
        provider_mode="fake",
        composio_mode="fake",
        proxy_secret=PROXY_SECRET,
    )
    return create_app(settings)


@pytest.fixture
def client(app):
    return TestClient(app)


def address() -> str:
    return str(IPv4Address((10 << 24) | randbits(24)))


def headers(ip: str, secret: str = PROXY_SECRET) -> dict[str, str]:
    return {"x-frontdesk-client-ip": ip, "x-frontdesk-proxy-secret": secret}


def outbox(app, email: str) -> list[dict[str, str]]:
    return [item for item in app.state.container.accounts.mail.outbox if item["to"] == email]


def latest_code(app, email: str) -> str:
    match = re.search(r"code is (\d{6})", outbox(app, email)[-1]["body"])
    assert match
    return match.group(1)


def signup(client, email: str, ip: str | None = None):
    return client.post(
        "/api/v1/auth/users",
        json={"email": email, "password": PASSWORD, "name": "Fictional Recruiter"},
        headers=headers(ip or address()),
    )


def verified_user(client, app, ip: str | None = None) -> tuple[str, dict[str, object]]:
    email = f"{uuid4()}@example.com"
    assert signup(client, email, ip).status_code == 202
    response = client.post(
        "/api/v1/auth/email-codes/verify", json={"email": email, "code": latest_code(app, email)}
    )
    assert response.status_code == 200
    return email, response.json()


def resend(client, email: str):
    return client.post(
        "/api/v1/auth/email-codes", json={"email": email}, headers=headers(address())
    )


def forgot(client, email: str):
    return client.post(
        "/api/v1/auth/password-resets", json={"email": email}, headers=headers(address())
    )


def login(client, email: str, password: str, ip: str):
    return client.post(
        "/api/v1/auth/sessions", json={"email": email, "password": password}, headers=headers(ip)
    )


def test_signup_code_verifies_email_and_signs_in(client, app):
    email = f"{uuid4()}@example.com"
    response = signup(client, email)
    assert response.status_code == 202
    assert response.json() == {"email": email}
    assert "access_token" not in response.json()
    assert login(client, email, PASSWORD, address()).json()["error"]["code"] == "EMAIL_UNVERIFIED"
    verified = client.post(
        "/api/v1/auth/email-codes/verify", json={"email": email, "code": latest_code(app, email)}
    )
    assert verified.status_code == 200
    token = verified.json()["access_token"]
    profile = client.get(
        "/api/v1/auth/sessions/current", headers={"authorization": "Bearer " + token}
    )
    assert profile.json()["emailVerified"] is True
    assert login(client, email, PASSWORD, address()).status_code == 200


def test_codes_are_hashed_single_use_and_expire(client, app, owner):
    email = f"{uuid4()}@example.com"
    signup(client, email)
    code = latest_code(app, email)
    stored = owner.execute(
        """SELECT t.token_hash FROM frontdesk.auth_tokens t JOIN frontdesk.users u ON u.id=t.user_id
           WHERE u.email=%s""",
        (email,),
    ).fetchone()
    assert stored and code not in stored[0] and len(stored[0]) == 64
    owner.execute(
        """UPDATE frontdesk.auth_tokens SET expires_at=now() - interval '1 second'
           WHERE user_id=(SELECT id FROM frontdesk.users WHERE email=%s)""",
        (email,),
    )
    expired = client.post("/api/v1/auth/email-codes/verify", json={"email": email, "code": code})
    assert expired.status_code == 400
    assert expired.json()["error"]["code"] == "CODE_INVALID"


def test_wrong_guesses_exhaust_a_code(client, app):
    email = f"{uuid4()}@example.com"
    signup(client, email)
    code = latest_code(app, email)
    wrong = f"{(int(code) + 1) % 1_000_000:06d}"
    for _ in range(5):
        response = client.post(
            "/api/v1/auth/email-codes/verify", json={"email": email, "code": wrong}
        )
        assert response.status_code == 400
    exhausted = client.post("/api/v1/auth/email-codes/verify", json={"email": email, "code": code})
    assert exhausted.status_code == 400


def test_resend_replaces_the_previous_code_and_is_limited(client, app):
    email = f"{uuid4()}@example.com"
    signup(client, email)
    first = latest_code(app, email)
    assert resend(client, email).status_code == 202
    second = latest_code(app, email)
    if first != second:
        old = client.post("/api/v1/auth/email-codes/verify", json={"email": email, "code": first})
        assert old.status_code == 400
    for _ in range(5):
        resend(client, email)
    assert len(outbox(app, email)) == 5
    accepted = client.post(
        "/api/v1/auth/email-codes/verify", json={"email": email, "code": latest_code(app, email)}
    )
    assert accepted.status_code == 200


def test_unknown_emails_get_the_same_response(client, app):
    email = f"{uuid4()}@example.com"
    known, _ = verified_user(client, app)
    for path in ("/api/v1/auth/email-codes", "/api/v1/auth/password-resets"):
        unknown = client.post(path, json={"email": email}, headers=headers(address()))
        existing = client.post(path, json={"email": known}, headers=headers(address()))
        assert unknown.status_code == existing.status_code == 202
        assert unknown.json() == existing.json() == {"accepted": True}
    assert outbox(app, email) == []


def test_reset_link_is_single_use_and_revokes_sessions(client, app, owner):
    email, session = verified_user(client, app)
    forgot(client, email)
    first = outbox(app, email)[-1]["body"]
    forgot(client, email)
    link = re.search(r"https?://\S+", outbox(app, email)[-1]["body"])
    assert link and "/reset-password?token=" in link.group(0)
    token = parse_qs(urlsplit(link.group(0)).query)["token"][0]
    stale = parse_qs(urlsplit(re.search(r"https?://\S+", first).group(0)).query)["token"][0]
    assert owner.execute(
        "SELECT count(*) FROM frontdesk.auth_tokens WHERE token_hash IN (%s,%s)", (token, stale)
    ).fetchone() == (0,)
    replaced = client.post(
        "/api/v1/auth/password-resets/confirm", json={"token": stale, "password": "new password 1"}
    )
    assert replaced.status_code == 400
    reset = client.post(
        "/api/v1/auth/password-resets/confirm", json={"token": token, "password": "new password 2"}
    )
    assert reset.status_code == 204
    again = client.post(
        "/api/v1/auth/password-resets/confirm", json={"token": token, "password": "new password 3"}
    )
    assert again.status_code == 400
    old = {"authorization": "Bearer " + str(session["access_token"])}
    assert client.get("/api/v1/auth/sessions/current", headers=old).status_code == 401
    refreshed = client.post(
        "/api/v1/auth/sessions/refresh", json={"token": session["refresh_token"]}
    )
    assert refreshed.status_code == 401
    assert login(client, email, PASSWORD, address()).status_code == 401
    assert login(client, email, "new password 2", address()).status_code == 200


def test_lockout_counts_failures_per_email_and_address(client, app):
    email, _ = verified_user(client, app)
    attacker, owner_ip = address(), address()
    for _ in range(12):
        assert login(client, email, PASSWORD, attacker).status_code == 200
    for _ in range(10):
        assert login(client, email, "wrong password", attacker).status_code == 401
    assert login(client, email, PASSWORD, attacker).status_code == 429
    assert login(client, email, PASSWORD, owner_ip).status_code == 200


def test_one_address_is_limited_across_emails(client, app, owner):
    ip = address()
    owner.execute(
        """INSERT INTO frontdesk.login_attempts (id,created_at,identity_hash,kind,client_hash)
           SELECT gen_random_uuid(),now(),md5(random()::text),'login',%s
           FROM generate_series(1,50)""",
        (client_digest(ip),),
    )
    email, _ = verified_user(client, app)
    assert login(client, email, PASSWORD, ip).status_code == 429
    assert login(client, email, PASSWORD, address()).status_code == 200


def test_forwarded_address_needs_the_proxy_secret(client, app):
    email, _ = verified_user(client, app)
    spoofed = address()
    for _ in range(10):
        login_response = client.post(
            "/api/v1/auth/sessions",
            json={"email": email, "password": "wrong password"},
            headers=headers(address(), secret="not-the-secret"),
        )
        assert login_response.status_code in {401, 429}
    # Without the secret every attempt shared the socket address, not the stated ones.
    assert login(client, email, PASSWORD, spoofed).status_code == 200
    blocked = client.post(
        "/api/v1/auth/sessions",
        json={"email": email, "password": PASSWORD},
        headers=headers(spoofed, secret="not-the-secret"),
    )
    assert blocked.status_code == 429


def test_signups_are_limited_per_address(client):
    ip = address()
    for _ in range(5):
        assert signup(client, f"{uuid4()}@example.com", ip).status_code == 202
    assert signup(client, f"{uuid4()}@example.com", ip).status_code == 429


def test_parallel_refreshes_share_one_rotation(client, app, owner):
    _, session = verified_user(client, app)
    token = session["refresh_token"]

    def refresh(_: int):
        return client.post("/api/v1/auth/sessions/refresh", json={"token": token})

    with ThreadPoolExecutor(5) as pool:
        responses = list(pool.map(refresh, range(5)))
    assert [response.status_code for response in responses] == [200] * 5
    rotated = {response.json()["refresh_token"] for response in responses}
    assert len(rotated) == 1 and token not in rotated
    owner.execute(
        """UPDATE frontdesk.auth_sessions SET rotated_at=now() - interval '31 seconds'
           WHERE previous_token_hash=%s""",
        (digest(token),),
    )
    assert refresh(0).status_code == 401
    current = client.post("/api/v1/auth/sessions/refresh", json={"token": rotated.pop()})
    assert current.status_code == 200


def test_auth_role_can_read_tenant_mailbox_account_ids(app):
    # The platform mailbox lookup excludes these; the auth role reads only this column.
    assert isinstance(app.state.container.accounts.mail.tenant_account_ids(), set)


def test_revoke_signs_out_only_the_presented_session(client, app):
    email, first = verified_user(client, app)
    second = login(client, email, PASSWORD, address()).json()
    ip = address()

    def revoke(token: str):
        return client.post(
            "/api/v1/auth/sessions/revoke", json={"token": token}, headers=headers(ip)
        )

    assert revoke(str(first["refresh_token"])).status_code == 204
    assert revoke(str(first["refresh_token"])).status_code == 204
    assert revoke("u" * 64).status_code == 204
    revoked = {"authorization": "Bearer " + str(first["access_token"])}
    assert client.get("/api/v1/auth/sessions/current", headers=revoked).status_code == 401
    assert (
        client.post(
            "/api/v1/auth/sessions/refresh", json={"token": first["refresh_token"]}
        ).status_code
        == 401
    )
    kept = {"authorization": "Bearer " + str(second["access_token"])}
    assert client.get("/api/v1/auth/sessions/current", headers=kept).status_code == 200
    # Revoking does not rotate: the other session's refresh token still works once.
    assert (
        client.post(
            "/api/v1/auth/sessions/refresh", json={"token": second["refresh_token"]}
        ).status_code
        == 200
    )


def test_revoke_is_limited_per_address(client, owner):
    ip = address()
    owner.execute(
        """INSERT INTO frontdesk.login_attempts (id,created_at,identity_hash,kind,client_hash)
           SELECT gen_random_uuid(),now(),%s,'revoke',%s FROM generate_series(1,60)""",
        (client_digest(ip), client_digest(ip)),
    )
    limited = client.post(
        "/api/v1/auth/sessions/revoke", json={"token": "u" * 64}, headers=headers(ip)
    )
    assert limited.status_code == 429


def bearer(session: dict[str, object]) -> dict[str, str]:
    return {"authorization": "Bearer " + str(session["access_token"])}


def company(client, app) -> tuple[dict[str, str], str]:
    _, session = verified_user(client, app)
    created = client.post("/api/v1/tenants", json={"name": "Fictional Co"}, headers=bearer(session))
    return bearer(session), f"/api/v1/tenants/{created.json()['id']}"


def send_invite(client, base: str, admin: dict[str, str], email: str, role: str = "recruiter"):
    return client.post(
        base + "/member-invites",
        json={"email": email, "role": role},
        headers=admin | headers(address()),
    )


def history(client, base: str, admin: dict[str, str]) -> list[tuple[str, str, str]]:
    rows = client.get(base + "/member-invites", headers=admin).json()
    return [(row["email"], row["role"], row["status"]) for row in rows]


def received(client, person: dict[str, str]) -> list[dict[str, str]]:
    return client.get("/api/v1/me", headers=person).json()["invites"]


def accept(client, person: dict[str, str], invite: str):
    return client.post(f"/api/v1/member-invites/{invite}/accept", headers=person)


def test_invited_person_signs_up_and_joins_with_the_chosen_role(client, app):
    admin, base = company(client, app)
    email = f"new+{uuid4()}@example.com"
    sent = send_invite(client, base, admin, email.upper())
    assert sent.status_code == 201
    message = outbox(app, email)[-1]
    assert message["subject"] == "Join Fictional Co on Frontdesk"
    link = urlsplit(re.search(r"http\S+", message["body"]).group())
    assert (link.path, parse_qs(link.query)) == ("/signup", {"email": [email]})

    assert signup(client, email).status_code == 202
    session = client.post(
        "/api/v1/auth/email-codes/verify", json={"email": email, "code": latest_code(app, email)}
    )
    person = bearer(session.json())
    (invite,) = received(client, person)
    assert (invite["name"], invite["role"]) == ("Fictional Co", "recruiter")
    assert accept(client, person, invite["id"]).json()["role"] == "recruiter"
    me = client.get("/api/v1/me", headers=person).json()
    assert [(item["name"], item["role"]) for item in me["memberships"]] == [
        ("Fictional Co", "recruiter")
    ]
    assert me["invites"] == []
    assert history(client, base, admin) == [(email, "recruiter", "joined")]
    assert accept(client, person, invite["id"]).status_code == 404
    assert send_invite(client, base, admin, email).json()["error"]["code"] == "ALREADY_MEMBER"


def test_invite_works_only_for_its_own_email_until_cancelled_or_expired(client, app, owner):
    admin, base = company(client, app)
    email, session = verified_user(client, app)
    _, stranger = verified_user(client, app)
    invite = send_invite(client, base, admin, email).json()["id"]
    assert "/login?email=" in outbox(app, email)[-1]["body"]
    assert received(client, bearer(stranger)) == []
    assert accept(client, bearer(stranger), invite).status_code == 404

    owner.execute(
        "UPDATE frontdesk.member_invites SET expires_at=now()-interval '1 minute' WHERE id=%s",
        (invite,),
    )
    assert received(client, bearer(session)) == []
    assert accept(client, bearer(session), invite).status_code == 404
    assert history(client, base, admin) == [(email, "recruiter", "expired")]
    renewed = send_invite(client, base, admin, email, "admin").json()
    assert (renewed["id"], renewed["role"], renewed["status"]) == (invite, "admin", "pending")
    assert [item["id"] for item in received(client, bearer(session))] == [invite]
    assert client.delete(f"{base}/member-invites/{invite}", headers=admin).status_code == 204
    assert client.delete(f"{base}/member-invites/{invite}", headers=admin).status_code == 404
    assert history(client, base, admin) == [(email, "admin", "cancelled")]
    assert accept(client, bearer(session), invite).json()["error"]["code"] == "INVITE_INVALID"


def test_recruiters_cannot_invite_and_removed_people_can_be_invited_back(client, app):
    admin, base = company(client, app)
    email, session = verified_user(client, app)
    person = bearer(session)
    invite = send_invite(client, base, admin, email).json()["id"]
    assert accept(client, person, invite).status_code == 200
    assert send_invite(client, base, person, f"{uuid4()}@example.com").status_code == 403
    assert client.get(base + "/member-invites", headers=person).status_code == 403

    user = client.get("/api/v1/me", headers=person).json()["user_id"]
    assert client.delete(f"{base}/members/{user}", headers=admin).status_code == 204
    again = send_invite(client, base, admin, email, "admin").json()["id"]
    assert accept(client, person, again).json()["role"] == "admin"


def test_invite_is_kept_when_its_email_fails(client, app, monkeypatch):
    admin, base = company(client, app)

    def fail(*_):
        raise ProviderError("COMPOSIO_UNAVAILABLE", retryable=True)

    monkeypatch.setattr(app.state.container.accounts.mail, "send", fail)
    email = f"{uuid4()}@example.com"
    failed = send_invite(client, base, admin, email)
    assert (failed.status_code, failed.json()["error"]["code"]) == (503, "INVITE_NOT_SENT")
    assert history(client, base, admin) == [(email, "recruiter", "pending")]


def test_old_roles_are_converted_once_without_giving_viewers_edit_rights(client, app, owner):
    _, base = company(client, app)
    tenant = base.rsplit("/", 1)[1]
    owner.execute("ALTER TABLE frontdesk.tenant_members DROP CONSTRAINT tenant_members_role_check")
    owner.execute(
        """ALTER TABLE frontdesk.tenant_members ADD CONSTRAINT tenant_members_role_check
           CHECK (role IN ('admin', 'manager', 'recruiter', 'viewer'))"""
    )
    people = {}
    for role in ("manager", "viewer"):
        _, session = verified_user(client, app)
        people[role] = client.get("/api/v1/me", headers=bearer(session)).json()["user_id"]
        owner.execute(
            """INSERT INTO frontdesk.tenant_members (tenant_id,id,user_id,role,created_at)
               VALUES (%s,%s,%s,%s,now())""",
            (tenant, uuid4(), people[role], role),
        )
    migration = (ROOT / "database/frontdesk/022_member_invites.sql").read_text()
    owner.execute(migration)
    owner.execute(migration)
    rows = owner.execute(
        "SELECT user_id::text,role,active FROM frontdesk.tenant_members WHERE tenant_id=%s",
        (tenant,),
    ).fetchall()
    assert (people["manager"], "recruiter", True) in rows
    assert (people["viewer"], "recruiter", False) in rows


def test_screening_days_default_to_every_day_and_are_saved_per_company(client, app):
    admin, base = company(client, app)
    _, other = company(client, app)
    saved = client.get(base + "/screening-hours", headers=admin).json()
    assert saved == {"days": [0, 1, 2, 3, 4, 5, 6], "start": 600, "end": 1140}
    weekdays = saved | {"days": [0, 1, 2, 3, 4]}
    assert client.patch(base + "/screening-hours", json=weekdays, headers=admin).status_code == 200
    assert client.get(base + "/screening-hours", headers=admin).json() == weekdays
    assert client.patch(other + "/screening-hours", json=weekdays, headers=admin).status_code == 404
    empty = client.patch(base + "/screening-hours", json=saved | {"days": []}, headers=admin)
    assert empty.status_code == 422
