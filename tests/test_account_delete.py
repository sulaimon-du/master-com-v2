"""«Удалить аккаунт» (week 11 Task 2; spec Part 1; builder answers 1, 3, 4, 7, 11; BRIEF §7).

Review Focus 2: after a deletion the user's name, email, phone, Telegram and Google ids, avatar
and photos are nowhere — no row of any table, no page, no stored file — and other people's
requests, reviews and chats still render, with «Удалённый пользователь».
"""

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete as delete_rows
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import get_db
from app.core.security import hash_password
from app.core.time import utcnow
from app.models import (
    AuthSession,
    AuthToken,
    ChatMessage,
    DataRemovalRequest,
    District,
    GoogleClaim,
    ImportBlocklist,
    Job,
    JobRequest,
    JobResponse,
    MasterArea,
    MasterProfile,
    MasterSearch,
    MasterSpecialty,
    NotificationPref,
    OAuthFlow,
    PortfolioCollection,
    PortfolioPhoto,
    ProfileClaim,
    RequestPhoto,
    Review,
    SupportMessage,
    SupportThread,
    TelegramSignin,
    User,
)
from app.models.jobs import NOTIFY
from app.schemas.requests import ResponseInput
from app.services import (
    accounts,
    auth,
    chat,
    claims,
    imports,
    jobs,
    notifications,
    reviews,
    search_index,
)
from app.services import requests as request_svc
from app.services import responses as response_svc
from app.services.accounts import AccountError
from app.services.storage import get_storage, new_key
from tests import feed_support as fs
from tests.test_admin_imports import imported
from tests.test_imports_service import a_phone, admin_user
from tests.test_notifications import FakeTelegram, Mailbox, reachable
from tests.test_notifications import mail as mail
from tests.test_notifications import tg as tg

SITE_COOKIE = "mc_session"
ADMIN_COOKIE = "admin"
CSRF_COOKIE = "mc_csrf"
TOKEN = "csrf-token-for-account-delete-tests"
CLIENT_PHONE = a_phone()  # unique per run: the scans look for it in every table
REVIEW_TEXT = "Работа сделана на совесть, мастер пришёл вовремя."
CHAT_TEXT = "Здравствуйте, когда сможете прийти?"


# --- helpers ----------------------------------------------------------------------------------


@dataclass
class Person:
    """A user with unique, searchable personal data (the markers must vanish everywhere)."""

    user: User
    marker: str
    email: str
    phone: str
    telegram_id: int
    google_sub: str

    def markers(self) -> list[str]:
        """For row scans: the bare marker also catches the slug, texts and search rows."""
        return [self.marker, self.email, self.phone, str(self.telegram_id), self.google_sub]

    def identity(self) -> list[str]:
        """For pages that echo a search query: the name and contacts, not the bare marker."""
        return [f"Зарина {self.marker}", self.email, self.phone, str(self.telegram_id)]


def person(db: Session, *, admin: bool = False) -> Person:
    marker = uuid.uuid4().hex[:12]
    email = f"zarina{marker}@example.com"
    phone = a_phone()
    tid = uuid.uuid4().int % 10**12 + 10**11
    sub = f"google-{marker}"
    user = User(
        email=email,
        email_verified_at=utcnow(),
        password_hash=hash_password("correct horse 9"),
        name=f"Зарина {marker}",
        phone=phone,
        phone_verified_at=utcnow(),
        telegram_id=tid,
        google_sub=sub,
        is_admin=admin,
        locale="ru",
    )
    db.add(user)
    db.flush()
    return Person(user, marker, email, phone, tid, sub)


def own_profile(db: Session, p: Person, town_id: int) -> MasterProfile:
    """`p` becomes a published master with an avatar, a contact and a portfolio photo."""
    profile = MasterProfile(
        user_id=p.user.id,
        slug=f"zarina-{p.marker}",
        display_name=f"Зарина {p.marker}",
        headline=f"Плиточник {p.marker}",
        bio=f"О себе {p.marker}",
        contact_phone=p.phone,
        contact_telegram=f"zarina{p.marker}",
        avatar_key=new_key("a"),
        published_at=utcnow(),
    )
    db.add(profile)
    db.flush()
    db.add(MasterSpecialty(master_id=profile.id, specialty_id=fs.spec(db, "santekhnik").id))
    db.add(MasterArea(master_id=profile.id, city_id=town_id))
    collection = PortfolioCollection(master_id=profile.id, title=f"Ванная {p.marker}")
    db.add(collection)
    db.flush()
    key = new_key("p")
    db.add(
        PortfolioPhoto(
            collection_id=collection.id,
            storage_key=key,
            thumb_key=new_key("p", thumb_of=key),
            width=10,
            height=10,
        )
    )
    db.flush()
    # A "Remove my data" request about the profile keeps the person's own words (review I2).
    db.add(DataRemovalRequest(master_id=profile.id, contact=p.email, message=f"Уберите {p.marker}"))
    db.flush()
    search_index.refresh_search(db, profile)  # visible: it can respond in the feed
    return profile


def store(*keys: str | None) -> None:
    storage = get_storage()
    for key in keys:
        if key:
            storage.put(key, b"img", "image/webp")


def stored() -> set[str]:
    root: Path = get_storage().root  # type: ignore[attr-defined]
    if not root.exists():
        return set()
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}


def profile_files(db: Session, profile: MasterProfile) -> list[str]:
    keys = [profile.avatar_key]
    for photo in db.scalars(
        select(PortfolioPhoto)
        .join(PortfolioCollection)
        .where(PortfolioCollection.master_id == profile.id)
    ):
        keys += [photo.storage_key, photo.thumb_key]
    return [k for k in keys if k]


def request_photo(db: Session, request: JobRequest, position: int = 0) -> list[str]:
    key = new_key("r")
    thumb = new_key("r", thumb_of=key)
    db.add(
        RequestPhoto(
            request_id=request.id,
            storage_key=key,
            thumb_key=thumb,
            width=10,
            height=10,
            position=position,
        )
    )
    db.flush()
    return [key, thumb]


def leftovers(db: Session, needles: list[str]) -> dict[str, list[str]]:
    """Every table whose rows (as text) still contain one of `needles`."""
    db.flush()
    found: dict[str, list[str]] = {}
    tables = db.scalars(
        text(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
        )
    ).all()
    for table in tables:
        for needle in needles:
            hit = db.scalar(
                text(f'SELECT 1 FROM "{table}" AS t WHERE t::text ILIKE :n LIMIT 1'),  # noqa: S608
                {"n": f"%{needle}%"},
            )
            if hit:
                found.setdefault(table, []).append(needle)
    return found


def delete(db: Session, user: User) -> accounts.DeletedFiles:
    files = accounts.delete_account(db, get_storage(), user)
    db.flush()
    db.expire_all()
    return files


def fresh_user(db: Session, user_id: int) -> User:
    db.expire_all()
    found = db.get(User, user_id)
    assert found is not None
    return found


def job_payloads(db: Session, kind: str) -> list[dict[str, Any]]:
    return [j.payload for j in db.scalars(select(Job).where(Job.kind == kind).order_by(Job.id))]


@dataclass
class Work:
    """A completed, reviewed job and an ongoing one between a client and a master."""

    request: JobRequest  # completed, reviewed, with a chat (text + address)
    chosen: JobRequest  # master_chosen
    open: JobRequest  # open, one response
    master: User
    profile: MasterProfile
    client: User
    thread_id: int
    addresses: list[str]


def work(db: Session, client: User, master: User, profile: MasterProfile, town_id: int) -> Work:
    def one(address: str | None = None) -> JobRequest:
        request = fs.post(db, client, city_id=town_id, address=address)
        response_svc.respond(db, master, request.id, ResponseInput(message="Готов"))
        return request

    def response_id(request: JobRequest) -> int:
        return response_svc_id(db, request, profile)

    addresses = [f"ул. Рудаки {uuid.uuid4().hex[:10]}" for _ in range(3)]
    done = one(address=addresses[0])
    request_svc.choose_master(db, client, done.id, response_id(done), CLIENT_PHONE)
    thread = chat.thread_for(db, client, done.id, profile.id)
    chat.send_text(db, client, thread.id, CHAT_TEXT)
    chat.send_address(db, client, thread.id, addresses[0])
    chat.send_text(db, master, thread.id, "Буду завтра в 10.")
    request_svc.complete_request(db, client, done.id)
    reviews.create_review(db, client, done.id, 5, REVIEW_TEXT)
    chosen = one(address=addresses[1])
    request_svc.choose_master(db, client, chosen.id, response_id(chosen), CLIENT_PHONE)
    still_open = one(address=addresses[2])
    db.flush()
    return Work(done, chosen, still_open, master, profile, client, thread.id, addresses)


def response_svc_id(db: Session, request: JobRequest, profile: MasterProfile) -> int:
    from app.models import JobResponse

    return db.scalars(
        select(JobResponse.id).where(
            JobResponse.request_id == request.id, JobResponse.master_id == profile.id
        )
    ).one()


@pytest.fixture
def town(db: Session):  # type: ignore[no-untyped-def]
    return fs.city_without_districts(db)


# --- the account row and everything hanging off it --------------------------------------------


def test_the_account_row_keeps_nothing_personal(db: Session) -> None:
    p = person(db)
    user = p.user
    auth.open_session(db, user)
    auth.open_session(db, user, kind="admin")
    db.add_all(
        [
            AuthToken(
                user_id=user.id,
                purpose="reset_password",
                token_hash=uuid.uuid4().hex * 2,
                expires_at=utcnow() + timedelta(hours=1),
            ),
            OAuthFlow(
                state_hash=uuid.uuid4().hex * 2,
                nonce="n",
                code_verifier="v",
                user_id=user.id,
                expires_at=utcnow() + timedelta(minutes=5),
            ),
            GoogleClaim(user_id=user.id, email=p.email, google_sub="other-sub", google_name="З"),
            TelegramSignin(
                token_hash=uuid.uuid4().hex * 2,
                telegram_id=p.telegram_id,
                first_name=f"Зарина {p.marker}",
                expires_at=utcnow() + timedelta(minutes=5),
            ),
            NotificationPref(user_id=user.id, event="chosen", channel="email", enabled=False),
        ]
    )
    thread = SupportThread(user_id=user.id)
    db.add(thread)
    db.flush()
    db.add(SupportMessage(thread_id=thread.id, author_id=user.id, body=f"Вопрос {p.marker}"))
    db.flush()

    files = delete(db, user)

    assert files.count() == 0
    u = fresh_user(db, p.user.id)
    assert u.deleted_at is not None and not auth.is_active(u)
    assert (u.name, u.email, u.email_verified_at, u.password_hash) == (None, None, None, None)
    assert (u.phone, u.phone_verified_at, u.telegram_id, u.google_sub) == (None, None, None, None)
    for model in (AuthSession, AuthToken, OAuthFlow, GoogleClaim, NotificationPref):
        assert db.scalar(select(func.count()).where(model.user_id == u.id)) == 0  # type: ignore[attr-defined]
    assert (
        db.scalar(
            select(func.count()).select_from(SupportThread).where(SupportThread.user_id == u.id)
        )
        == 0
    )
    assert db.scalar(select(func.count()).where(TelegramSignin.telegram_id == p.telegram_id)) == 0
    assert leftovers(db, p.markers()) == {}
    # A client without a master profile adds nothing to the import blocklist.
    assert (
        db.scalar(
            select(func.count()).where(
                ImportBlocklist.value_sha256 == imports.blocklist_hmac("phone", p.phone)
            )
        )
        == 0
    )


def test_the_users_claims_are_deleted(db: Session) -> None:
    p = person(db)
    profile = imported(db, phone=a_phone())
    outcome = claims.start(db, p.user, profile.id)  # a different phone: pending
    assert outcome.kind == "pending"
    delete(db, p.user)
    assert db.scalar(select(func.count()).where(ProfileClaim.user_id == p.user.id)) == 0
    assert leftovers(db, [p.phone]) == {}


def test_admins_and_inactive_accounts_are_refused(db: Session) -> None:
    admin = person(db, admin=True)
    with pytest.raises(AccountError) as exc:
        accounts.delete_account(db, get_storage(), admin.user)
    assert exc.value.code == "admin"
    assert fresh_user(db, admin.user.id).email == admin.email

    blocked = person(db)
    blocked.user.blocked_at = utcnow()
    db.flush()
    with pytest.raises(AccountError) as exc:
        accounts.delete_account(db, get_storage(), blocked.user)
    assert exc.value.code == "inactive"


# --- the client side: requests by status ------------------------------------------------------


def test_client_requests_by_status(db: Session, town, tg: FakeTelegram, mail: Mailbox) -> None:  # type: ignore[no-untyped-def]
    p = person(db)
    master, profile = fs.master(db, city_ids=(town.id,))
    reachable(master)
    w = work(db, p.user, master, profile, town.id)
    closed_address = f"ул. Закрытая {uuid.uuid4().hex[:10]}"
    closed = fs.post(db, p.user, city_id=town.id, address=closed_address)
    request_svc.close_request(db, p.user, closed.id, "closed")
    photos = request_photo(db, w.open) + request_photo(db, w.request)
    store(*photos)
    db.execute(text("DELETE FROM jobs"))

    files = delete(db, p.user)

    statuses = {
        r.id: (r.status, r.close_reason)
        for r in db.scalars(select(JobRequest).where(JobRequest.client_id == p.user.id))
    }
    assert statuses[w.open.id] == ("cancelled", "client_cancelled")
    assert statuses[w.chosen.id] == ("cancelled", "client_cancelled")
    assert statuses[w.request.id] == ("completed", None)
    assert statuses[closed.id] == ("closed", "client_closed")
    for r in db.scalars(select(JobRequest).where(JobRequest.client_id == p.user.id)):
        assert r.address is None and r.client_phone is None
    assert (
        db.scalar(
            select(func.count())
            .select_from(RequestPhoto)
            .where(RequestPhoto.request_id.in_([w.open.id, w.request.id]))
        )
        == 0
    )
    assert sorted(files.keys["request"]) == sorted(photos)
    assert set(photos) <= stored()  # files go only after the commit
    assert files.remove() == 0
    assert not set(photos) & stored()

    # The chosen master is told, as on the client's own cancel; nobody else.
    assert job_payloads(db, "request_cancelled") == [{"request_id": w.chosen.id}]
    notifications.handle_event("request_cancelled")(db, {"request_id": w.chosen.id})
    sends = [j.payload for j in db.scalars(select(Job).where(Job.kind == NOTIFY))]
    assert {(s["user_id"], s["channel"]) for s in sends} == {
        (master.id, "telegram"),
        (master.id, "email"),
    }
    for payload in sends:
        notifications.handle_notify(db, payload)
    assert len(tg.sent) == 1 and len(mail.sent) == 1
    assert p.marker not in tg.sent[0][1]["text"] and p.marker not in mail.sent[0].body

    # The address the client sent in the chat is gone; the rest of the chat stays.
    kinds = [
        (m.kind, m.sender_id)
        for m in db.scalars(
            select(ChatMessage).where(ChatMessage.thread_id == w.thread_id).order_by(ChatMessage.id)
        )
    ]
    assert kinds == [("text", p.user.id), ("text", master.id)]
    # The review stays, anonymous.
    review = db.scalars(select(Review).where(Review.request_id == w.request.id)).one()
    assert review.author_id == p.user.id and review.text == REVIEW_TEXT
    assert leftovers(db, [*p.markers(), CLIENT_PHONE, closed_address, *w.addresses]) == {}


# --- the master side: delete or anonymise -----------------------------------------------------


def test_an_unused_profile_is_deleted_with_its_files_and_blocklisted(db: Session, town) -> None:  # type: ignore[no-untyped-def]
    p = person(db)
    profile = own_profile(db, p, town.id)
    keys = profile_files(db, profile)
    assert len(keys) == 3
    store(*keys)
    profile_id = profile.id

    files = delete(db, p.user)

    assert db.get(MasterProfile, profile_id) is None
    assert db.get(MasterSearch, profile_id) is None
    assert sorted(files.keys["avatar"] + files.keys["portfolio"]) == sorted(keys)
    files.remove()
    assert not set(keys) & stored()
    hashes = set(db.scalars(select(ImportBlocklist.value_sha256)))
    assert imports.blocklist_hmac("phone", p.phone) in hashes
    assert leftovers(db, p.markers()) == {}


def test_a_profile_others_relied_on_is_anonymised(db: Session, town) -> None:  # type: ignore[no-untyped-def]
    p = person(db)
    profile = own_profile(db, p, town.id)
    client = fs.user(db, name="Клиентка")
    w = work(db, client, p.user, profile, town.id)
    keys = profile_files(db, profile)
    store(*keys)

    files = delete(db, p.user)

    kept = db.get(MasterProfile, profile.id)
    assert kept is not None and kept.user_id == p.user.id
    assert kept.display_name == accounts.DELETED_NAME
    assert kept.slug.startswith("deleted-") and p.marker not in kept.slug
    assert kept.headline is kept.bio is kept.avatar_key is None
    assert kept.contact_phone is kept.contact_telegram is None
    assert kept.published_at is None and kept.hidden_at is not None
    assert not kept.is_available
    assert db.scalar(select(func.count()).where(PortfolioCollection.master_id == kept.id)) == 0
    assert db.scalar(select(func.count()).where(MasterArea.master_id == kept.id)) == 0
    search = db.get(MasterSearch, kept.id)
    assert search is None or not search.is_visible
    files.remove()
    assert not set(keys) & stored()
    # The responses stay in the client's requests, without the master's words (review M1).
    said = db.scalars(select(JobResponse.message).where(JobResponse.master_id == kept.id)).all()
    assert said and set(said) == {None}
    # Other people's history is whole: the review, the completed request, the chat thread.
    assert db.scalars(select(Review).where(Review.master_id == kept.id)).one().text == REVIEW_TEXT
    assert db.get(JobRequest, w.request.id).chosen_master_id == kept.id  # type: ignore[union-attr]
    assert db.get(JobRequest, w.request.id).client_phone == CLIENT_PHONE  # type: ignore[union-attr]
    assert imports.blocklist_hmac("phone", p.phone) in set(
        db.scalars(select(ImportBlocklist.value_sha256))
    )
    assert leftovers(db, p.markers()) == {}


def test_a_claimed_import_blocklists_its_source_url(db: Session) -> None:
    phone = a_phone()
    profile = imported(db, phone=phone)
    source_url = profile.source_url
    assert source_url is not None
    user = fs.user(db, name="Импортный")
    user.phone, user.phone_verified_at = phone, utcnow()
    db.flush()
    assert claims.start(db, user, profile.id).kind == "approved"
    reviewer = fs.user(db)
    # Someone relied on it: the profile is kept (anonymised), its source link is not.
    dushanbe = fs.city(db, "dushanbe")  # where the import works (whole city)
    some = db.scalars(select(District).where(District.city_id == dushanbe.id)).first()
    assert some is not None
    request = fs.post(db, reviewer, city_id=dushanbe.id, district_id=some.id)
    response_svc.respond(db, user, request.id, ResponseInput())
    db.flush()

    delete(db, user)

    kept = db.get(MasterProfile, profile.id)
    assert kept is not None and kept.source_url is None and kept.origin == "self"
    hashes = set(db.scalars(select(ImportBlocklist.value_sha256)))
    assert imports.blocklist_hmac("phone", phone) in hashes
    assert imports.blocklist_hmac("source_url", source_url) in hashes
    assert leftovers(db, [source_url, phone]) == {}


def test_deletion_fails_closed_without_the_blocklist_secret(
    db: Session, town, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    p = person(db)
    own_profile(db, p, town.id)
    monkeypatch.setenv("BLOCKLIST_SECRET", "")
    get_settings.cache_clear()
    with pytest.raises(AccountError) as exc:
        accounts.delete_account(db, get_storage(), p.user)
    assert exc.value.code == "try_later"
    u = fresh_user(db, p.user.id)
    assert u.deleted_at is None and u.email == p.email
    assert job_payloads(db, "admin_alert")[-1] == {"deletion_user_id": p.user.id}
    # The alert fits while the account still exists.
    admin = admin_user(db)
    admin.telegram_id = uuid.uuid4().int % 10**12
    db.flush()
    notifications.fan_out_admin_alert(db, {"deletion_user_id": p.user.id})
    sends = [
        j.payload
        for j in db.scalars(select(Job).where(Job.kind == NOTIFY))
        if j.payload.get("deletion_user_id") == p.user.id
    ]
    assert sends and all(s["user_id"] == admin.id for s in sends)
    assert notifications._admin_alert_message(db, sends[0]) is not None
    # The worker cannot see the site's secret (R-021), so the alert never depends on it.
    monkeypatch.setenv("BLOCKLIST_SECRET", "b" * 40)
    get_settings.cache_clear()
    assert notifications._admin_alert_message(db, sends[0]) is not None
    monkeypatch.setenv("BLOCKLIST_SECRET", "")
    get_settings.cache_clear()

    # Without a master profile nothing needs the blocklist: the deletion goes ahead.
    plain = person(db)
    delete(db, plain.user)
    assert fresh_user(db, plain.user.id).deleted_at is not None


def test_removal_tells_pending_claimants(db: Session) -> None:
    """Carry-forward fix: approving "Remove my data" rejects the pending claims with a notice."""
    profile = imported(db, phone=a_phone())
    claimant = fs.user(db)
    claimant.phone, claimant.phone_verified_at = a_phone(), utcnow()
    db.flush()
    assert claims.start(db, claimant, profile.id).kind == "pending"
    claim_id = db.scalars(select(ProfileClaim.id).where(ProfileClaim.user_id == claimant.id)).one()
    removal = imports.request_removal(db, profile.slug, ip="1.2.3.4", contact=None, message=None)
    db.execute(text("DELETE FROM jobs WHERE kind = 'claim_result'"))
    imports.approve_removal(db, admin_user(db), removal.id)
    assert job_payloads(db, "claim_result") == [
        {"claim_id": claim_id, "user_id": claimant.id, "result": "rejected"}
    ]


# --- the session must be fresh ----------------------------------------------------------------


def test_the_session_age_helper(db: Session) -> None:
    user = fs.user(db)
    raw = auth.open_session(db, user)
    assert auth.session_opened_recently(db, raw)
    assert not auth.session_opened_recently(db, None)
    assert not auth.session_opened_recently(db, "not-a-session")
    assert not auth.session_opened_recently(db, raw, kind="admin")
    row = db.scalars(select(AuthSession).where(AuthSession.user_id == user.id)).one()
    row.created_at = utcnow() - timedelta(minutes=16)
    db.flush()
    assert not auth.session_opened_recently(db, raw)


# --- the pages --------------------------------------------------------------------------------


@pytest.fixture
def web(client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    db.execute(text("DELETE FROM master_search"))
    fs.hide_other_requests(db)
    monkeypatch.setattr(jobs, "enqueue", lambda *a, **k: None)
    client.app.dependency_overrides[get_db] = lambda: db  # type: ignore[attr-defined]
    client.cookies.set(CSRF_COOKIE, TOKEN)
    yield client
    client.app.dependency_overrides.pop(get_db, None)  # type: ignore[attr-defined]


def as_user(
    web: TestClient, db: Session, user: User | None, *, age: timedelta | None = None
) -> None:
    web.cookies.delete(SITE_COOKIE)
    if user is not None:
        web.cookies.set(SITE_COOKIE, auth.open_session(db, user))
        if age is not None:
            db.execute(
                text("UPDATE auth_sessions SET created_at = :t WHERE user_id = :u"),
                {"t": utcnow() - age, "u": user.id},
            )
    db.commit()  # a savepoint


def form(**data: str) -> dict[str, str]:
    return {**data, "csrf_token": TOKEN}


def test_guests_go_to_sign_in(web: TestClient, db: Session) -> None:
    as_user(web, db, None)
    for r in (
        web.get("/account/delete"),
        web.post("/account/delete", data=form(confirm="УДАЛИТЬ")),
    ):
        assert r.status_code == 303
        assert r.headers["location"] == "/signin?next=/account/delete"


def test_an_old_session_must_sign_in_again(web: TestClient, db: Session) -> None:
    p = person(db)
    as_user(web, db, p.user, age=timedelta(minutes=16))
    r = web.get("/account/delete")
    assert r.status_code == 303
    assert r.headers["location"] == "/signin?next=/account/delete&notice=reauth"
    r = web.post("/account/delete", data=form(confirm="УДАЛИТЬ"))
    assert r.status_code == 303 and "notice=reauth" in r.headers["location"]
    assert fresh_user(db, p.user.id).deleted_at is None
    page = web.get(r.headers["location"]).text
    assert "15 минут" in page and 'value="/account/delete"' in page


def test_the_confirmation_page_and_the_typed_word(web: TestClient, db: Session) -> None:
    p = person(db)
    as_user(web, db, p.user)
    assert 'id="account-delete-link"' in web.get("/account").text
    page = web.get("/account/delete")
    assert page.status_code == 200 and 'id="account-delete-form"' in page.text
    assert "УДАЛИТЬ" in page.text and page.headers["cache-control"] == "no-store"
    for typed in ("", "удалить нет", "DELETE"):
        r = web.post("/account/delete", data=form(confirm=typed))
        assert r.status_code == 422
    assert fresh_user(db, p.user.id).deleted_at is None
    # Without the CSRF token nothing happens.
    r = web.post("/account/delete", data={"confirm": "УДАЛИТЬ"})
    assert r.status_code == 403
    assert fresh_user(db, p.user.id).deleted_at is None


def test_delete_through_the_page_signs_out(web: TestClient, db: Session, town) -> None:  # type: ignore[no-untyped-def]
    p = person(db)
    profile = own_profile(db, p, town.id)
    keys = profile_files(db, profile)
    store(*keys)
    as_user(web, db, p.user)
    r = web.post("/account/delete", data=form(confirm="  удалить "))
    assert r.status_code == 303
    assert r.headers["location"] == "/signin?notice=account_deleted"
    assert 'mc_session=""' in r.headers["set-cookie"] or "Max-Age=0" in r.headers["set-cookie"]
    u = fresh_user(db, p.user.id)
    assert u.deleted_at is not None and u.email is None
    assert db.scalar(select(func.count()).where(AuthSession.user_id == u.id)) == 0
    assert not set(keys) & stored()
    assert "Аккаунт удалён" in web.get("/signin?notice=account_deleted").text
    assert web.get("/account").status_code == 303  # the old cookie is dead
    assert leftovers(db, p.markers()) == {}


def test_the_page_refuses_an_admin(web: TestClient, db: Session) -> None:
    p = person(db, admin=True)
    as_user(web, db, p.user)
    page = web.get("/account/delete")
    assert page.status_code == 200 and 'id="account-delete-refused"' in page.text
    assert 'id="account-delete-form"' not in page.text
    r = web.post("/account/delete", data=form(confirm="УДАЛИТЬ"))
    assert r.status_code == 403
    assert fresh_user(db, p.user.id).deleted_at is None


def test_the_page_says_try_later_without_the_secret(
    web: TestClient, db: Session, town, monkeypatch: pytest.MonkeyPatch
) -> None:  # type: ignore[no-untyped-def]
    p = person(db)
    own_profile(db, p, town.id)
    as_user(web, db, p.user)
    monkeypatch.setenv("BLOCKLIST_SECRET", "")
    get_settings.cache_clear()
    r = web.post("/account/delete", data=form(confirm="УДАЛИТЬ"))
    assert r.status_code == 503 and "Попробуйте позже" in r.text
    assert "BLOCKLIST_SECRET" not in r.text
    assert fresh_user(db, p.user.id).deleted_at is None


def test_other_peoples_pages_still_render_after_a_client_deletes(
    web: TestClient, db: Session, town
) -> None:  # type: ignore[no-untyped-def]
    p = person(db)
    master, profile = fs.master(db, city_ids=(town.id,))
    w = work(db, p.user, master, profile, town.id)
    as_user(web, db, p.user)
    assert web.post("/account/delete", data=form(confirm="УДАЛИТЬ")).status_code == 303
    needles = [*p.markers(), CLIENT_PHONE, *w.addresses]

    as_user(web, db, None)
    page = web.get(f"/m/{profile.slug}")
    assert page.status_code == 200
    assert REVIEW_TEXT in page.text and "Удалённый пользователь" in page.text
    as_user(web, db, master)
    for url in (
        f"/requests/{w.request.id}",
        f"/requests/{w.chosen.id}",
        f"/requests/{w.request.id}/chat/{profile.id}",
        f"/m/{profile.slug}",
    ):
        r = web.get(url)
        assert r.status_code == 200, url
        assert not [n for n in needles if n in r.text], url
    chat_page = web.get(f"/requests/{w.request.id}/chat/{profile.id}").text
    assert CHAT_TEXT in chat_page and "Удалённый пользователь" in chat_page


def test_other_peoples_pages_still_render_after_a_master_deletes(
    web: TestClient, db: Session, town
) -> None:  # type: ignore[no-untyped-def]
    p = person(db)
    profile = own_profile(db, p, town.id)
    old_slug = profile.slug
    client = fs.user(db, name="Клиентка")
    w = work(db, client, p.user, profile, town.id)
    as_user(web, db, p.user)
    assert web.post("/account/delete", data=form(confirm="УДАЛИТЬ")).status_code == 303
    needles = p.markers()

    as_user(web, db, None)
    assert web.get(f"/m/{old_slug}").status_code == 404
    search = web.get("/search", params={"q": p.marker})  # the query itself is echoed back
    assert search.status_code == 200
    assert not [n for n in [*p.identity(), old_slug] if n in search.text]
    as_user(web, db, client)
    for url in (
        f"/requests/{w.request.id}",
        f"/requests/{w.open.id}",
        f"/requests/{w.request.id}/chat/{profile.id}",
        "/requests/mine",
    ):
        r = web.get(url)
        assert r.status_code == 200, url
        assert not [n for n in needles if n in r.text], url
    assert "Удалённый пользователь" in web.get(f"/requests/{w.request.id}/chat/{profile.id}").text


def test_admin_pages_show_no_personal_data(web: TestClient, db: Session) -> None:
    p = person(db)
    as_user(web, db, p.user)
    assert web.post("/account/delete", data=form(confirm="УДАЛИТЬ")).status_code == 303
    admin = User(
        email=f"boss-{uuid.uuid4().hex[:8]}@example.com",
        name="Босс",
        is_admin=True,
        telegram_id=uuid.uuid4().int % 10**9,
    )
    db.add(admin)
    db.flush()
    web.cookies.set(ADMIN_COOKIE, auth.open_session(db, admin, kind="admin"))
    db.commit()
    detail = web.get(f"/admin/users/{p.user.id}")
    assert detail.status_code == 200 and "Удалённый пользователь" in detail.text
    found = web.get("/admin/users", params={"q": p.marker})
    assert found.status_code == 200
    assert not [n for n in p.markers() if n in detail.text]
    assert not [n for n in p.identity() if n in found.text]


def test_a_source_url_that_no_longer_canonicalises_is_blocklisted_as_stored(
    db: Session,
) -> None:
    """Review M3: never skip the blocklist; hash the stored text when it cannot be cleaned."""
    phone = a_phone()
    profile = imported(db, phone=phone)
    user = fs.user(db, name="Импортный")
    user.phone, user.phone_verified_at = phone, utcnow()
    db.flush()
    assert claims.start(db, user, profile.id).kind == "approved"
    odd = f"  not a link {uuid.uuid4().hex}  "
    profile.source_url = odd
    db.flush()
    with pytest.raises(ValueError):
        imports.blocklist_hmac("source_url", odd)
    delete(db, user)
    hashes = set(db.scalars(select(ImportBlocklist.value_sha256)))
    assert imports.blocklist_hmac("source_url", odd, raw=True) in hashes
    assert imports.blocklist_hmac("phone", phone) in hashes


def test_a_request_cannot_be_created_by_an_account_deleted_meanwhile(db: Session, town) -> None:  # type: ignore[no-untyped-def]
    """Review M6: the request service re-reads the account under a share lock."""
    client = fs.user(db)
    db.execute(text("UPDATE users SET deleted_at = now() WHERE id = :u"), {"u": client.id})
    assert client.deleted_at is None  # the caller's copy is stale
    with pytest.raises(request_svc.RequestError) as exc:
        fs.post(db, client, city_id=town.id, address="ул. Новая 1")
    assert exc.value.code == "inactive"


def test_the_refused_deletion_alert_repeats_daily(db: Session, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    p = person(db)
    monkeypatch.setenv("BLOCKLIST_SECRET", "")
    get_settings.cache_clear()
    admin = admin_user(db)
    admin.telegram_id = uuid.uuid4().int % 10**12
    db.flush()
    notifications.fan_out_admin_alert(db, {"deletion_user_id": p.user.id})
    keys = [
        j.dedupe_key
        for j in db.scalars(select(Job).where(Job.kind == NOTIFY))
        if j.payload.get("deletion_user_id") == p.user.id
    ]
    today = utcnow().date().isoformat()
    assert keys and all(k and k.endswith(f":{today}:{admin.id}:telegram") for k in keys)


# --- review I1: a rotation that is not a sign-in keeps the sign-in time -----------------------


def test_a_rotation_keeps_the_sign_in_time(db: Session) -> None:
    user, other = fs.user(db), fs.user(db)
    raw = auth.open_session(db, user)
    db.execute(
        text("UPDATE auth_sessions SET created_at = :t WHERE user_id = :u"),
        {"t": utcnow() - timedelta(hours=2), "u": user.id},
    )
    rotated = auth.open_session(db, user, replace=raw, signed_in=False)
    assert not auth.session_opened_recently(db, rotated)
    assert not auth.session_opened_recently(db, raw)  # the old cookie is gone
    # Someone else's cookie, or none, gives no sign-in time to carry: stale.
    foreign = auth.open_session(db, other)
    assert not auth.session_opened_recently(
        db, auth.open_session(db, user, replace=foreign, signed_in=False)
    )
    assert not auth.session_opened_recently(db, auth.open_session(db, user, signed_in=False))
    # A real sign-in is fresh again.
    assert auth.session_opened_recently(db, auth.open_session(db, user, replace=rotated))


def test_creating_a_master_profile_does_not_make_an_old_session_fresh(
    web: TestClient, db: Session
) -> None:
    p = person(db)
    as_user(web, db, p.user, age=timedelta(hours=1))
    r = web.post(
        "/master/onboarding/basics",
        data=form(display_name="Зарина", slug=f"z-{p.marker}", headline="Плиточник"),
    )
    assert r.status_code == 303
    assert "mc_session=" in r.headers["set-cookie"]  # rotated (R-011)
    rotated = r.headers["set-cookie"].split("mc_session=")[1].split(";")[0]
    web.cookies.clear()
    web.cookies.set(CSRF_COOKIE, TOKEN)
    web.cookies.set(SITE_COOKIE, rotated)
    r = web.get("/account/delete")
    assert r.status_code == 303 and "notice=reauth" in r.headers["location"]
    r = web.post("/account/delete", data=form(confirm="УДАЛИТЬ"))
    assert r.status_code == 303 and "notice=reauth" in r.headers["location"]
    assert fresh_user(db, p.user.id).deleted_at is None


# --- lock order against chat (whole-branch review I1) ------------------------------------------


def _waiting_on_a_lock(factory, pid: int) -> bool:  # type: ignore[no-untyped-def]
    with factory() as s:
        return bool(
            s.scalar(
                text("SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid = :p"),
                {"p": pid},
            )
        )


def test_deletion_takes_the_clients_requests_before_the_user_row() -> None:
    """Chat locks request → profile → users (FOR SHARE). Deletion must lock the client's
    requests before the user row, or a chat send and a deletion on the same request deadlock.
    T1 holds the request FOR SHARE as chat does; the deletion then waits on the request without
    holding the user, so T1 can still take the user FOR SHARE; once T1 commits, the deletion
    completes. Two real sessions; `lock_timeout` turns a wrong order into an error, not a hang."""
    import threading

    from app.core.db import get_sessionmaker

    factory = get_sessionmaker()
    with factory() as s:
        town = fs.city_without_districts(s)
        client = fs.user(s, name="Клиентка")
        request = fs.post(s, client, city_id=town.id)
        s.commit()
        client_id, request_id = client.id, request.id
    chatting = factory()
    out: list[str] = []
    pids: list[int] = []

    def deleting() -> None:
        try:
            with factory() as s:
                pids.append(s.scalar(text("SELECT pg_backend_pid()")))  # type: ignore[arg-type]
                s.execute(text("SET LOCAL lock_timeout = '20s'"))
                accounts.delete_account(s, get_storage(), s.get(User, client_id))  # type: ignore[arg-type]
                s.commit()
            out.append("ok")
        except Exception as exc:
            out.append(type(exc).__name__)

    try:
        chatting.execute(text("SET LOCAL lock_timeout = '5s'"))
        chatting.execute(text("SELECT id FROM requests WHERE id = :r FOR SHARE"), {"r": request_id})
        t = threading.Thread(target=deleting)
        t.start()
        for _ in range(200):  # until the deletion waits on the request T1 holds
            if pids and _waiting_on_a_lock(factory, pids[0]):
                break
            t.join(timeout=0.05)
        assert t.is_alive() and pids and _waiting_on_a_lock(factory, pids[0])
        # Chat's next step: the users FOR SHARE. The deletion must not hold the client yet.
        locked = chatting.execute(
            text("SELECT id FROM users WHERE id = :u FOR SHARE"), {"u": client_id}
        ).all()
        assert len(locked) == 1
        chatting.commit()
        t.join(timeout=30)
        assert out == ["ok"]  # no deadlock, no lock timeout
        with factory() as s:
            gone = s.get(User, client_id)
            assert gone is not None and gone.deleted_at is not None
            cancelled = s.get(JobRequest, request_id)
            assert cancelled is not None and cancelled.status == "cancelled"
    finally:
        chatting.close()
        with factory() as s:
            s.execute(delete_rows(Job).where(Job.payload["request_id"].as_integer() == request_id))
            s.execute(delete_rows(JobRequest).where(JobRequest.id == request_id))
            s.execute(delete_rows(User).where(User.id == client_id))
            s.commit()


# --- profile creation against deletion (whole-branch review M5) --------------------------------


def test_a_deleted_account_cannot_create_a_master_profile(db: Session) -> None:
    from app.services import masters
    from app.services.masters import BasicsInput, MasterError

    p = person(db)
    delete(db, p.user)
    data = BasicsInput(
        display_name="Зарина",
        slug=f"z-{p.marker}",
        headline=None,
        experience_years=None,
        is_available=True,
    )
    with pytest.raises(MasterError) as exc:
        masters.create_profile(db, fresh_user(db, p.user.id), data)
    assert exc.value.code == "inactive"
    assert db.scalar(select(MasterProfile).where(MasterProfile.user_id == p.user.id)) is None


def test_a_deletion_waits_for_a_profile_being_created_and_removes_it() -> None:
    """Two real sessions: the profile insert holds the user FOR SHARE, the deletion waits for
    it, then finds the new profile and deletes it (nothing is left owned by a deleted user)."""
    import threading

    from app.core.db import get_sessionmaker
    from app.services import masters
    from app.services.masters import BasicsInput

    factory = get_sessionmaker()
    with factory() as s:
        user = fs.user(s, name="Будущий мастер")
        s.commit()
        user_id = user.id
    creating = factory()
    out: list[str] = []
    pids: list[int] = []

    def deleting() -> None:
        try:
            with factory() as s:
                pids.append(s.scalar(text("SELECT pg_backend_pid()")))  # type: ignore[arg-type]
                s.execute(text("SET LOCAL lock_timeout = '20s'"))
                accounts.delete_account(s, get_storage(), s.get(User, user_id))  # type: ignore[arg-type]
                s.commit()
            out.append("ok")
        except Exception as exc:
            out.append(type(exc).__name__)

    try:
        masters.create_profile(
            creating,
            creating.get(User, user_id),  # type: ignore[arg-type]
            BasicsInput(
                display_name="Мастер",
                slug=f"m-{uuid.uuid4().hex[:10]}",
                headline=None,
                experience_years=None,
                is_available=True,
            ),
        )
        creating.flush()
        t = threading.Thread(target=deleting)
        t.start()
        for _ in range(200):
            if pids and _waiting_on_a_lock(factory, pids[0]):
                break
            t.join(timeout=0.05)
        assert t.is_alive() and pids and _waiting_on_a_lock(factory, pids[0])
        creating.commit()
        t.join(timeout=30)
        assert out == ["ok"]
        with factory() as s:
            gone = s.get(User, user_id)
            assert gone is not None and gone.deleted_at is not None
            assert s.scalar(select(MasterProfile).where(MasterProfile.user_id == user_id)) is None
    finally:
        creating.close()
        with factory() as s:
            s.execute(delete_rows(MasterProfile).where(MasterProfile.user_id == user_id))
            s.execute(delete_rows(User).where(User.id == user_id))
            s.commit()


# --- admin notes on the user's claims (whole-branch review M6, R-030) --------------------------


def _claim_notes(db: Session, claim_ids: list[int]) -> dict[int, list[str | None]]:
    from app.models import AdminAction

    db.expire_all()
    notes: dict[int, list[str | None]] = {}
    for target, note in db.execute(
        select(AdminAction.target_id, AdminAction.note)
        .where(AdminAction.target_type == "profile_claim", AdminAction.target_id.in_(claim_ids))
        .order_by(AdminAction.id)
    ):
        notes.setdefault(target, []).append(note)
    return notes


def test_admin_notes_on_the_users_claims_are_blanked_and_the_rows_kept(db: Session) -> None:
    from app.models import ProfileClaim as Claim

    admin = admin_user(db)
    note = f"паспорт показал, {uuid.uuid4().hex[:8]}"
    # A claim approved by an admin (the profile is now the user's) ...
    p = person(db)
    approved = imported(db, phone=a_phone())
    claims.start(db, p.user, approved.id)
    first = db.scalars(select(Claim.id).where(Claim.master_id == approved.id)).one()
    claims.approve(db, admin, first, duplicate=False, note=note)
    # ... and someone else's claim, rejected with a note: not the deleted user's, it stays.
    other = fs.user(db, name="Другой")
    other.phone, other.phone_verified_at = a_phone(), utcnow()
    elsewhere = imported(db, phone=a_phone())
    claims.start(db, other, elsewhere.id)
    others = db.scalars(select(Claim.id).where(Claim.master_id == elsewhere.id)).one()
    claims.reject(db, admin, others, note=note)
    db.flush()
    assert _claim_notes(db, [first, others]) == {first: [note], others: [note]}
    delete(db, fresh_user(db, p.user.id))
    assert _claim_notes(db, [first, others]) == {first: [None], others: [note]}


def test_admin_notes_on_a_merged_claim_are_blanked_too(db: Session) -> None:
    """A merge deletes the claim with the imported profile; the `claim_result` notice still
    names the claimant, so the note is found and blanked on deletion."""
    from app.models import ProfileClaim as Claim

    owner, _ = fs.master(db, cities=("dushanbe",))
    profile = imported(db, phone=a_phone())
    claims.start(db, owner, profile.id)
    claim_id = db.scalars(select(Claim.id).where(Claim.master_id == profile.id)).one()
    note = f"это он, {uuid.uuid4().hex[:8]}"
    claims.approve(db, admin_user(db), claim_id, duplicate=True, note=note)
    db.flush()
    assert db.get(Claim, claim_id) is None
    assert _claim_notes(db, [claim_id]) == {claim_id: [note]}
    delete(db, fresh_user(db, owner.id))
    assert _claim_notes(db, [claim_id]) == {claim_id: [None]}


# --- the anonymised master's name in the viewer's language (whole-branch review M3) -----------


def test_a_deleted_master_is_named_in_the_viewers_language(
    web: TestClient, db: Session, town
) -> None:  # type: ignore[no-untyped-def]
    p = person(db)
    profile = own_profile(db, p, town.id)
    client = fs.user(db, name="Клиентка")
    w = work(db, client, p.user, profile, town.id)
    as_user(web, db, p.user)
    assert web.post("/account/delete", data=form(confirm="УДАЛИТЬ")).status_code == 303
    db.expire_all()
    kept = db.get(MasterProfile, profile.id)
    assert kept is not None and kept.display_name == ""  # nothing in Russian is stored
    as_user(web, db, client)
    web.cookies.set("mc_lang", "tg")
    for url in (
        f"/requests/{w.chosen.id}",  # the chosen master's card
        f"/requests/{w.request.id}",  # the chat list on the client's request
        f"/requests/{w.request.id}/chat/{profile.id}",
    ):
        r = web.get(url)
        assert r.status_code == 200, url
        assert "Корбари нестшуда" in r.text, url
        assert "Удалённый пользователь" not in r.text, url
    web.cookies.set("mc_lang", "ru")
    assert "Удалённый пользователь" in web.get(f"/requests/{w.chosen.id}").text
