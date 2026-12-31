"""Chat service: who may read and write a thread, and what a message carries (Review Focus 4)."""

import io
import re
import threading
from datetime import timedelta
from pathlib import Path

import pytest
from PIL import Image
from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.core.time import utcnow
from app.models import (
    AdminAction,
    ChatMessage,
    ChatThread,
    Complaint,
    Job,
    JobRequest,
    JobResponse,
    MasterProfile,
    User,
)
from app.schemas.requests import ResponseInput
from app.services import chat, complaints, jobs, moderation, responses
from app.services import requests as request_svc
from app.services.chat import ChatError
from app.services.complaints import ComplaintError
from app.services.storage import KEY_RE, LocalDiskStorage, get_storage
from tests import feed_support as fs
from tests.test_moderation import admin_user

PHONE = "+992901234567"
ADDRESS = "ул. Рудаки 10, кв. 5"


class Scene:
    """A request with an address and two masters who responded."""

    def __init__(self, db: Session, *, address: str | None = ADDRESS) -> None:
        town = fs.city_without_districts(db)
        self.client = fs.user(db)
        self.request = fs.post(db, self.client, city_id=town.id, address=address)
        self.a, self.a_profile = fs.master(db, city_ids=(town.id,))
        self.b, self.b_profile = fs.master(db, city_ids=(town.id,))
        for owner in (self.a, self.b):
            responses.respond(db, owner, self.request.id, ResponseInput())

    def response_id(self, db: Session, profile: MasterProfile) -> int:
        return db.scalar(
            select(JobResponse.id).where(
                JobResponse.request_id == self.request.id, JobResponse.master_id == profile.id
            )
        )

    def thread(self, db: Session, user: User, profile: MasterProfile):  # type: ignore[no-untyped-def]
        return chat.thread_for(db, user, self.request.id, profile.id)

    def choose(self, db: Session, profile: MasterProfile) -> None:
        request_svc.choose_master(
            db, self.client, self.request.id, self.response_id(db, profile), PHONE
        )


@pytest.fixture
def scene(db: Session) -> Scene:
    return Scene(db)


def _code(fn, *args, **kw) -> str:  # type: ignore[no-untyped-def]
    with pytest.raises(ChatError) as exc:
        fn(*args, **kw)
    return exc.value.code


def _png(size: tuple[int, int] = (64, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (10, 120, 200)).save(buf, "PNG")
    return buf.getvalue()


def _files(root: Path) -> list[Path]:
    return [p for p in root.rglob("*") if p.is_file()] if root.exists() else []


def _both_sides(db: Session, s: Scene, profile: MasterProfile, owner: User):  # type: ignore[no-untyped-def]
    return s.thread(db, s.client, profile), s.thread(db, owner, profile)


def _assert_read_only(db: Session, s: Scene, profile: MasterProfile, owner: User, reason: str):  # type: ignore[no-untyped-def]
    for user, view in zip((s.client, owner), _both_sides(db, s, profile, owner), strict=True):
        assert not view.writable and view.read_only_reason == reason
        assert not view.can_send_address
        assert _code(chat.send_text, db, user, view.id, "Привет") == "read_only"
        # Still readable: the history stays with both sides.
        chat.messages_since(db, user, view.id)


# --- the access matrix: open request ----------------------------------------------------------


def test_open_request_client_and_every_responder_can_write(db: Session, scene: Scene) -> None:
    for owner, profile in ((scene.a, scene.a_profile), (scene.b, scene.b_profile)):
        for_client, for_master = _both_sides(db, scene, profile, owner)
        assert for_client.id == for_master.id  # one thread per (request, master)
        assert for_client.writable and for_master.writable
        assert for_client.is_client and not for_master.is_client
        assert for_client.other_name == "Мастер" and for_master.other_name == "Клиент"
        # The address goes only to the chosen master (BRIEF §4.6): nobody is chosen yet.
        assert not for_client.can_send_address and not for_master.can_send_address
        chat.send_text(db, scene.client, for_client.id, "Когда сможете прийти?")
        chat.send_text(db, owner, for_master.id, "Завтра утром")
        assert chat.can_write(db, owner, db.get(ChatThread, for_master.id))
    threads = db.scalars(select(ChatThread).where(ChatThread.request_id == scene.request.id))
    assert len(threads.all()) == 2


def test_messages_carry_sender_side_and_queue_a_job(db: Session, scene: Scene) -> None:
    thread = scene.thread(db, scene.client, scene.a_profile)
    first = chat.send_text(db, scene.client, thread.id, "  Здравствуйте\r\nмастер  ")
    second = chat.send_text(db, scene.a, thread.id, "Добрый день")
    assert first.text == "Здравствуйте\nмастер"
    as_master = chat.messages_since(db, scene.a, thread.id)
    assert [(m.id, m.mine, m.sender_name) for m in as_master] == [
        (first.id, False, "Клиент"),
        (second.id, True, "Мастер"),
    ]
    assert [m.id for m in chat.messages_since(db, scene.client, thread.id, first.id)] == [second.id]
    assert chat.messages_since(db, scene.client, thread.id, second.id) == []
    queued = db.scalars(select(Job).where(Job.kind == "chat_message")).all()
    payloads = sorted(j.payload["message_id"] for j in queued)
    assert payloads == [first.id, second.id]
    assert all(set(j.payload) == {"message_id"} for j in queued)  # ids only, never content
    assert db.get(ChatThread, thread.id).last_message_at is not None


def test_text_rules(db: Session, scene: Scene) -> None:
    thread = scene.thread(db, scene.client, scene.a_profile)
    for bad in ("", "   ", "\x00", "я" * 2001):
        assert _code(chat.send_text, db, scene.client, thread.id, bad) == "text"
    assert chat.send_text(db, scene.client, thread.id, "я" * 2000).text == "я" * 2000


# --- the access matrix: outsiders and foreign ids ---------------------------------------------


def test_outsiders_get_not_found_for_every_id(db: Session, scene: Scene, tmp_path) -> None:
    thread = scene.thread(db, scene.client, scene.a_profile)
    message = chat.send_photos(db, get_storage(), scene.client, thread.id, [_png()])
    stranger = fs.user(db)
    town = fs.city_without_districts(db)
    lurker, lurker_profile = fs.master(db, city_ids=(town.id,))  # sees the request in the feed
    for user in (stranger, lurker, scene.b):  # B has a thread of their own, not A's
        assert _code(chat.thread_for, db, user, scene.request.id, scene.a_profile.id) == (
            "not_found"
        )
        assert _code(chat.thread_view, db, user, thread.id) == "not_found"
        assert _code(chat.messages_since, db, user, thread.id) == "not_found"
        assert _code(chat.mark_read, db, user, thread.id) == "not_found"
        assert _code(chat.send_text, db, user, thread.id, "hi") == "not_found"
        assert _code(chat.send_address, db, user, thread.id, ADDRESS) == "not_found"
        assert _code(chat.send_photos, db, get_storage(), user, thread.id, [_png()]) == (
            "not_found"
        )
        assert (
            _code(chat.photo_url, db, get_storage(), user, thread.id, message.id, 0) == "not_found"
        )
        assert not chat.can_write(db, user, db.get(ChatThread, thread.id))
    # A master who never responded has no thread, not even with the client.
    assert _code(chat.thread_for, db, scene.client, scene.request.id, lurker_profile.id) == (
        "not_found"
    )
    assert _code(chat.thread_for, db, lurker, scene.request.id, lurker_profile.id) == "not_found"
    for unknown in (2**62, 0):
        assert _code(chat.messages_since, db, scene.client, unknown) == "not_found"
        assert _code(chat.thread_for, db, scene.client, unknown, scene.a_profile.id) == (
            "not_found"
        )
        assert _code(chat.thread_for, db, scene.client, scene.request.id, unknown) == ("not_found")
    assert _code(chat.threads_for_request, db, scene.a, scene.request.id) == "not_found"
    assert _code(chat.threads_for_request, db, stranger, scene.request.id) == "not_found"


def test_a_photo_of_another_thread_is_not_found(db: Session, scene: Scene) -> None:
    a_thread = scene.thread(db, scene.client, scene.a_profile)
    b_thread = scene.thread(db, scene.client, scene.b_profile)
    in_a = chat.send_photos(db, get_storage(), scene.client, a_thread.id, [_png()])
    # B's own thread id with A's message id: the message is not in that thread.
    assert _code(chat.photo_url, db, get_storage(), scene.b, b_thread.id, in_a.id, 0) == "not_found"
    assert (
        _code(chat.photo_url, db, get_storage(), scene.client, b_thread.id, in_a.id, 0)
        == "not_found"
    )
    text = chat.send_text(db, scene.client, a_thread.id, "Текст")
    assert (
        _code(chat.photo_url, db, get_storage(), scene.client, a_thread.id, text.id, 0)
        == "not_found"
    )
    for index in (1, -1):
        assert (
            _code(chat.photo_url, db, get_storage(), scene.a, a_thread.id, in_a.id, index)
            == "not_found"
        )


# --- the access matrix: state changes ---------------------------------------------------------


def test_after_choosing_only_the_chosen_masters_thread_is_writable(
    db: Session, scene: Scene
) -> None:
    b_thread = scene.thread(db, scene.client, scene.b_profile)
    early = chat.send_text(db, scene.b, b_thread.id, "Могу сегодня")
    scene.choose(db, scene.a_profile)
    for view in _both_sides(db, scene, scene.a_profile, scene.a):
        assert view.writable
    _assert_read_only(db, scene, scene.b_profile, scene.b, "other_chosen")
    assert [m.id for m in chat.messages_since(db, scene.b, b_thread.id)] == [early.id]
    request_svc.complete_request(db, scene.client, scene.request.id)
    a_thread = scene.thread(db, scene.a, scene.a_profile)
    assert a_thread.writable  # through `completed`
    chat.send_text(db, scene.a, a_thread.id, "Спасибо за заказ")
    _assert_read_only(db, scene, scene.b_profile, scene.b, "other_chosen")


def test_a_withdrawn_masters_thread_is_read_only(db: Session, scene: Scene) -> None:
    thread = scene.thread(db, scene.b, scene.b_profile)
    chat.send_text(db, scene.b, thread.id, "Беру")
    responses.withdraw(db, scene.b, scene.request.id)
    _assert_read_only(db, scene, scene.b_profile, scene.b, "withdrawn")
    assert scene.thread(db, scene.a, scene.a_profile).writable
    responses.respond(db, scene.b, scene.request.id, ResponseInput())  # back again
    assert scene.thread(db, scene.b, scene.b_profile).writable


@pytest.mark.parametrize("reason", ["closed", "cancelled"])
@pytest.mark.parametrize("chosen", [False, True])
def test_after_close_or_cancel_every_thread_is_read_only(
    db: Session, scene: Scene, reason: str, chosen: bool
) -> None:
    if chosen:
        scene.choose(db, scene.a_profile)
    request_svc.close_request(db, scene.client, scene.request.id, reason)  # type: ignore[arg-type]
    _assert_read_only(db, scene, scene.a_profile, scene.a, "closed")
    _assert_read_only(db, scene, scene.b_profile, scene.b, "closed")


def test_a_blocked_side_makes_the_thread_read_only(db: Session, scene: Scene) -> None:
    thread = scene.thread(db, scene.client, scene.a_profile)
    kept = chat.send_text(db, scene.client, thread.id, "Сообщение до блокировки")
    admin = admin_user(db)
    moderation.block_user(db, admin, scene.client.id)
    view = scene.thread(db, scene.a, scene.a_profile)
    assert not view.writable and view.read_only_reason == "unavailable"
    assert _code(chat.send_text, db, scene.a, thread.id, "Ответ") == "read_only"
    assert [m.id for m in chat.messages_since(db, scene.a, thread.id)] == [kept.id]
    # The blocked person reaches nothing at all (their sessions are gone too).
    assert _code(chat.thread_view, db, scene.client, thread.id) == "not_found"
    assert _code(chat.send_text, db, scene.client, thread.id, "Ещё") == "not_found"
    moderation.unblock_user(db, admin, scene.client.id)
    moderation.block_user(db, admin, scene.a.id)
    view = scene.thread(db, scene.client, scene.a_profile)
    assert view.read_only_reason == "unavailable"
    assert _code(chat.send_text, db, scene.client, thread.id, "Где вы?") == "read_only"
    assert scene.thread(db, scene.client, scene.b_profile).writable


def test_hidden_request_or_profile_makes_the_thread_read_only(db: Session, scene: Scene) -> None:
    admin = admin_user(db)
    moderation.hide_profile(db, admin, scene.a_profile.id)
    assert scene.thread(db, scene.client, scene.a_profile).read_only_reason == "unavailable"
    assert scene.thread(db, scene.client, scene.b_profile).writable
    moderation.hide_request(db, admin, scene.request.id)
    _assert_read_only(db, scene, scene.b_profile, scene.b, "unavailable")


def test_a_deleted_user_shows_as_deleted(db: Session, scene: Scene) -> None:
    thread = scene.thread(db, scene.client, scene.a_profile)
    chat.send_text(db, scene.a, thread.id, "Здравствуйте")
    scene.a.deleted_at = utcnow()
    scene.a.name = None
    db.flush()
    view = chat.thread_view(db, scene.client, thread.id)
    assert view.other_name is None and view.other_deleted
    assert view.read_only_reason == "unavailable"
    [message] = chat.messages_since(db, scene.client, thread.id)
    assert message.sender_name is None and message.sender_deleted
    assert message.text == "Здравствуйте"  # history kept while the other account exists
    [card] = [c for c in chat.threads_for_request(db, scene.client, scene.request.id)]
    assert card.master_name is None and card.master_deleted and not card.writable


# --- the head of the page ---------------------------------------------------------------------


def test_the_head_tells_each_side_only_what_it_may_know(db: Session, scene: Scene) -> None:
    def head(user: User, profile: MasterProfile):  # type: ignore[no-untyped-def]
        return chat.header(db, user, scene.thread(db, user, profile), lang="ru")

    scene.a_profile.contact_phone = "+992900000001"
    scene.a_profile.headline = "Плиточник"
    db.flush()
    mine = head(scene.client, scene.a_profile)
    assert mine.phone == "+992900000001" and mine.about == "Плиточник"
    assert mine.slug == scene.a_profile.slug and mine.trades
    assert mine.response_id == scene.response_id(db, scene.a_profile)  # can be chosen
    assert mine.address is None  # nobody chosen: nothing to send
    theirs = head(scene.a, scene.a_profile)
    assert (theirs.phone, theirs.slug, theirs.response_id, theirs.address) == (None,) * 4

    scene.choose(db, scene.a_profile)
    mine = head(scene.client, scene.a_profile)
    assert mine.response_id is None and mine.address == ADDRESS
    theirs = head(scene.a, scene.a_profile)
    assert theirs.phone == PHONE and theirs.address is None  # the address only as a message
    other = head(scene.b, scene.b_profile)
    assert other.phone is None and other.address is None
    assert head(scene.client, scene.b_profile).address is None


def test_the_head_of_an_unavailable_master_has_no_contacts(db: Session, scene: Scene) -> None:
    scene.a_profile.contact_phone = "+992900000001"
    db.flush()
    for broken in ("hidden", "blocked", "withdrawn"):
        with db.begin_nested() as point:
            if broken == "hidden":
                scene.thread(db, scene.client, scene.a_profile)
                scene.a_profile.hidden_at = utcnow()
            elif broken == "blocked":
                scene.a.blocked_at = utcnow()
            else:
                scene.thread(db, scene.client, scene.a_profile)
                responses.withdraw(db, scene.a, scene.request.id)
            db.flush()
            view = scene.thread(db, scene.client, scene.a_profile)
            seen = chat.header(db, scene.client, view, lang="ru")
            assert (seen.phone, seen.slug, seen.response_id, seen.avatar_url) == (None,) * 4, broken
            point.rollback()
        db.expire_all()


# --- address ----------------------------------------------------------------------------------


def test_address_only_by_the_client(db: Session, scene: Scene) -> None:
    thread = scene.thread(db, scene.client, scene.a_profile)
    scene.choose(db, scene.a_profile)
    assert scene.thread(db, scene.client, scene.a_profile).can_send_address
    assert _code(chat.send_address, db, scene.a, thread.id, ADDRESS) == "address"
    message = chat.send_address(db, scene.client, thread.id, f"  {ADDRESS}\r\n")
    assert message.kind == "address" and message.text == ADDRESS
    [seen] = chat.messages_since(db, scene.a, thread.id)
    assert seen.kind == "address" and seen.text == ADDRESS
    queued = db.scalar(
        select(Job).where(
            Job.kind == "chat_message", Job.payload["message_id"].as_integer() == message.id
        )
    )
    assert ADDRESS not in str(queued.payload)


def test_a_request_without_an_address_gets_one_in_the_chat(db: Session) -> None:
    scene = Scene(db, address=None)
    scene.choose(db, scene.a_profile)
    thread = scene.thread(db, scene.client, scene.a_profile)
    assert thread.can_send_address
    for wrong in ("", "  \n ", "\x00", "я" * (request_svc.MAX_ADDRESS + 1)):
        assert _code(chat.send_address, db, scene.client, thread.id, wrong) == "address_text"
    assert chat.messages_since(db, scene.client, thread.id) == []
    assert chat.send_address(db, scene.client, thread.id, "ул. Айни 1").text == "ул. Айни 1"


def test_address_only_to_the_chosen_master(db: Session, scene: Scene) -> None:
    a = scene.thread(db, scene.client, scene.a_profile)
    b = scene.thread(db, scene.client, scene.b_profile)
    # An open request: nobody gets the address yet, though both threads are writable.
    assert a.writable and not a.can_send_address
    assert _code(chat.send_address, db, scene.client, a.id, ADDRESS) == "address"
    scene.choose(db, scene.b_profile)
    assert scene.thread(db, scene.client, scene.b_profile).can_send_address
    assert not scene.thread(db, scene.client, scene.a_profile).can_send_address
    assert _code(chat.send_address, db, scene.client, a.id, ADDRESS) == "read_only"
    assert chat.send_address(db, scene.client, b.id, ADDRESS).text == ADDRESS
    request_svc.complete_request(db, scene.client, scene.request.id)
    assert scene.thread(db, scene.client, scene.b_profile).can_send_address
    assert chat.send_address(db, scene.client, b.id, ADDRESS).kind == "address"
    assert all(m.kind != "address" for m in chat.messages_since(db, scene.a, a.id))


def test_a_withdrawn_master_never_starts_a_thread(db: Session, scene: Scene) -> None:
    responses.withdraw(db, scene.b, scene.request.id)
    for user in (scene.client, scene.b):
        assert _code(chat.thread_for, db, user, scene.request.id, scene.b_profile.id) == (
            "not_found"
        )
    assert (
        db.scalar(select(ChatThread.id).where(ChatThread.master_id == scene.b_profile.id)) is None
    )


# --- photos -----------------------------------------------------------------------------------


def test_photos_go_through_the_pipeline_under_chat_keys(db: Session, scene: Scene) -> None:
    storage = get_storage()
    assert isinstance(storage, LocalDiskStorage)
    thread = scene.thread(db, scene.client, scene.a_profile)
    message = chat.send_photos(db, storage, scene.client, thread.id, [_png(), _png((3000, 2000))])
    assert message.kind == "photo" and message.text is None and len(message.photo_keys) == 2
    for key in chat.photo_files(message):
        assert KEY_RE.fullmatch(key) and re.match(r"c/[0-9]{4}/[0-9]{2}/", key)
        with Image.open(storage.path(key)) as img:
            assert img.format == "WEBP" and max(img.size) <= 1600
    [view] = chat.messages_since(db, scene.a, thread.id)
    assert view.photo_count == 2
    url = chat.photo_url(db, storage, scene.a, thread.id, message.id, 1)
    assert url == storage.url(message.photo_keys[1])
    thumb = chat.photo_url(db, storage, scene.client, thread.id, message.id, 0, thumb=True)
    assert thumb.endswith("-t.webp")


def test_photo_count_and_bad_files_write_nothing(db: Session, scene: Scene) -> None:
    storage = get_storage()
    thread = scene.thread(db, scene.client, scene.a_profile)
    assert _code(chat.send_photos, db, storage, scene.client, thread.id, []) == "photos"
    assert _code(chat.send_photos, db, storage, scene.client, thread.id, [_png()] * 5) == "photos"
    with pytest.raises(ChatError) as exc:
        chat.send_photos(db, storage, scene.client, thread.id, [_png(), b"not an image"])
    assert exc.value.code == "image"
    assert exc.value.image_code == "type" and exc.value.file_number == 2
    assert _files(Path(storage.root)) == []
    assert db.scalar(select(ChatMessage.id).where(ChatMessage.thread_id == thread.id)) is None


def test_storage_failure_removes_written_files(db: Session, scene: Scene, tmp_path) -> None:
    class Flaky(LocalDiskStorage):
        puts = 0

        def put(self, key, data, content_type):  # type: ignore[no-untyped-def]
            self.puts += 1
            if self.puts == 3:  # the second photo
                raise OSError("disk full")
            super().put(key, data, content_type)

    storage = Flaky(tmp_path / "store")
    thread = scene.thread(db, scene.client, scene.a_profile)
    with pytest.raises(OSError):
        chat.send_photos(db, storage, scene.client, thread.id, [_png(), _png()])
    assert _files(tmp_path / "store") == []


def test_database_failure_removes_written_files(
    db: Session, scene: Scene, tmp_path, monkeypatch
) -> None:
    storage = LocalDiskStorage(tmp_path / "store")
    thread = scene.thread(db, scene.client, scene.a_profile)

    def broken(*a, **kw):  # type: ignore[no-untyped-def]
        raise RuntimeError("queue down")

    monkeypatch.setattr(jobs, "enqueue", broken)
    with pytest.raises(RuntimeError):
        chat.send_photos(db, storage, scene.client, thread.id, [_png(), _png()])
    assert _files(tmp_path / "store") == []


def test_photos_need_a_writable_thread(db: Session, scene: Scene, tmp_path) -> None:
    storage = LocalDiskStorage(tmp_path / "store")
    thread = scene.thread(db, scene.b, scene.b_profile)
    scene.choose(db, scene.a_profile)
    assert _code(chat.send_photos, db, storage, scene.b, thread.id, [_png()]) == "read_only"
    assert _files(tmp_path / "store") == []


# --- moderation -------------------------------------------------------------------------------


def test_a_hidden_message_is_a_placeholder_for_both_sides(db: Session, scene: Scene) -> None:
    thread = scene.thread(db, scene.client, scene.a_profile)
    words = chat.send_text(db, scene.a, thread.id, "Грубость")
    photo = chat.send_photos(db, get_storage(), scene.a, thread.id, [_png()])
    admin = admin_user(db)
    db.info.pop("cache_clear_on_commit", None)
    moderation.hide_message(db, admin, words.id, "оскорбление")
    moderation.hide_message(db, admin, photo.id)
    assert not db.info.get("cache_clear_on_commit")  # chat is on no public page
    for user in (scene.client, scene.a):
        views = chat.messages_since(db, user, thread.id)
        assert [(v.hidden, v.text, v.photo_count) for v in views] == [
            (True, None, 0),
            (True, None, 0),
        ]
    assert (
        _code(chat.photo_url, db, get_storage(), scene.client, thread.id, photo.id, 0)
        == "not_found"
    )
    with pytest.raises(moderation.ModerationError) as exc:
        moderation.hide_message(db, admin, words.id)
    assert exc.value.code == "stale"
    moderation.unhide_message(db, admin, words.id)
    assert chat.messages_since(db, scene.client, thread.id)[0].text == "Грубость"
    logged = db.execute(
        select(AdminAction.action, AdminAction.target_id).where(
            AdminAction.target_type == "chat_message", AdminAction.admin_id == admin.id
        )
    ).all()
    assert sorted(logged) == sorted(
        [("hide_message", words.id), ("hide_message", photo.id), ("unhide_message", words.id)]
    )


def test_reporting_a_message(db: Session, scene: Scene) -> None:
    thread = scene.thread(db, scene.client, scene.a_profile)
    rude = chat.send_text(db, scene.a, thread.id, "Грубое сообщение")
    own = chat.send_text(db, scene.client, thread.id, "Моё сообщение")

    def code(user: User, message_id: int) -> str:
        with pytest.raises(ComplaintError) as exc:
            complaints.file(db, user, "chat_message", message_id, "insult", None)
        return exc.value.code

    assert code(scene.client, own.id) == "own"
    assert code(scene.b, rude.id) == "not_found"  # not a side of this thread
    assert code(fs.user(db), rude.id) == "not_found"
    target = complaints.resolve(db, scene.client, "chat_message", rude.id)
    assert target.back_url == f"/requests/{scene.request.id}/chat/{scene.a_profile.id}"
    row = complaints.file(db, scene.client, "chat_message", rude.id, "insult", None)
    assert row.chat_message_id == rude.id
    assert code(scene.client, rude.id) == "duplicate"
    admin = admin_user(db)
    complaint_view = moderation.complaint_row(db, row.id)
    assert complaint_view.target_type == "chat_message"
    assert complaint_view.target_label == "Грубое сообщение"
    assert complaint_view.target_url == f"/admin/messages/{rude.id}"
    moderation.resolve_complaint(db, admin, row.id, "resolved", also="hide")
    assert db.get(ChatMessage, rude.id).hidden_at is not None
    assert code(scene.client, rude.id) == "not_found"  # hidden: nothing left to report
    second = chat.send_text(db, scene.client, thread.id, "Ещё")
    report = complaints.file(db, scene.a, "chat_message", second.id, "spam", None)
    moderation.resolve_complaint(db, admin, report.id, "resolved", also="block")
    assert db.get(User, scene.client.id).blocked_at is not None
    assert db.scalar(select(Complaint.id).where(Complaint.id == report.id))


# --- read markers and the client's list -------------------------------------------------------


def test_mark_read_and_the_clients_thread_list(db: Session, scene: Scene) -> None:
    a = scene.thread(db, scene.client, scene.a_profile)
    b = scene.thread(db, scene.client, scene.b_profile)
    chat.send_text(db, scene.a, a.id, "От мастера A")
    chat.send_text(db, scene.client, b.id, "От клиента к B")
    cards = {c.master_id: c for c in chat.threads_for_request(db, scene.client, scene.request.id)}
    assert cards[scene.a_profile.id].unread and not cards[scene.b_profile.id].unread
    assert all(c.writable for c in cards.values())
    chat.mark_read(db, scene.client, a.id)
    row = db.get(ChatThread, a.id)
    db.refresh(row)
    assert row.client_read_at is not None and row.master_read_at is None
    cards = {c.master_id: c for c in chat.threads_for_request(db, scene.client, scene.request.id)}
    assert not cards[scene.a_profile.id].unread
    chat.mark_read(db, scene.a, a.id)
    db.refresh(row)
    assert row.master_read_at is not None


def _markers(db: Session, thread_id: int) -> tuple:  # type: ignore[type-arg]
    row = db.get(ChatThread, thread_id)
    db.refresh(row)
    return row.client_read_at, row.master_read_at


def test_mark_read_writes_at_most_every_30_seconds(db: Session, scene: Scene) -> None:
    thread = scene.thread(db, scene.client, scene.a_profile)
    t0 = utcnow()
    assert chat.mark_read(db, scene.client, thread.id, now=t0)  # no marker yet
    assert _markers(db, thread.id)[0] == t0
    # An idle open tab polling every few seconds: no write until the marker is 30 s old.
    for later in (t0 + timedelta(seconds=5), t0 + timedelta(seconds=29, microseconds=999_999)):
        assert not chat.mark_read(db, scene.client, thread.id, now=later)
        assert _markers(db, thread.id)[0] == t0
    edge = t0 + chat.READ_MARK_EVERY
    assert chat.mark_read(db, scene.client, thread.id, now=edge)
    assert _markers(db, thread.id)[0] == edge
    # Each side has its own marker: the master's first read writes at once.
    assert chat.mark_read(db, scene.a, thread.id, now=edge + timedelta(seconds=1))
    assert _markers(db, thread.id) == (edge, edge + timedelta(seconds=1))


def test_mark_read_writes_at_once_after_a_new_message(db: Session, scene: Scene) -> None:
    thread = scene.thread(db, scene.client, scene.a_profile)
    start = utcnow() - timedelta(seconds=10)
    assert chat.mark_read(db, scene.client, thread.id, now=start)
    chat.send_text(db, scene.a, thread.id, "Новое сообщение")
    soon = utcnow()  # well within 30 s of the marker, but the message came after it
    assert chat.mark_read(db, scene.client, thread.id, now=soon)
    assert _markers(db, thread.id)[0] == soon
    cards = {c.master_id: c for c in chat.threads_for_request(db, scene.client, scene.request.id)}
    assert not cards[scene.a_profile.id].unread
    # Nothing new since: the next poll writes nothing.
    assert not chat.mark_read(db, scene.client, thread.id, now=soon + timedelta(seconds=5))


def test_mark_read_still_checks_access(db: Session, scene: Scene) -> None:
    thread = scene.thread(db, scene.client, scene.a_profile)
    assert _code(chat.mark_read, db, scene.b, thread.id) == "not_found"
    assert _markers(db, thread.id) == (None, None)


# --- a withdrawn master's way back to the thread ----------------------------------------------


def test_withdrawn_threads_list_only_threads_with_messages(db: Session, scene: Scene) -> None:
    a_thread = scene.thread(db, scene.a, scene.a_profile)
    scene.thread(db, scene.b, scene.b_profile)  # opened, never written in
    chat.send_text(db, scene.client, a_thread.id, "Когда сможете?")
    assert responses.withdrawn_threads(db, scene.a) == []  # still an active response
    responses.withdraw(db, scene.a, scene.request.id)
    responses.withdraw(db, scene.b, scene.request.id)
    cards = responses.withdrawn_threads(db, scene.a)
    assert [(c.request_id, c.master_id, c.unavailable) for c in cards] == [
        (scene.request.id, scene.a_profile.id, False)
    ]
    assert cards[0].specialties and cards[0].place
    assert responses.withdrawn_threads(db, scene.b) == []  # its thread is empty
    assert responses.withdrawn_threads(db, scene.client) == []  # not a master
    # Coming back makes it an active response again: off the withdrawn list.
    responses.respond(db, scene.a, scene.request.id, ResponseInput())
    assert responses.withdrawn_threads(db, scene.a) == []


def test_withdrawn_thread_of_a_hidden_request_shows_no_details(db: Session, scene: Scene) -> None:
    thread = scene.thread(db, scene.a, scene.a_profile)
    chat.send_text(db, scene.a, thread.id, "Готов")
    responses.withdraw(db, scene.a, scene.request.id)
    scene.request.hidden_at = utcnow()
    db.flush()
    (card,) = responses.withdrawn_threads(db, scene.a)
    assert card.unavailable and card.specialties == [] and card.place is None


# --- races: two real sessions -----------------------------------------------------------------


@pytest.fixture
def committed():  # type: ignore[no-untyped-def]
    """A scene committed for real, so two sessions can race on it; removed afterwards."""
    factory = get_sessionmaker()
    with factory() as s:
        scene = Scene(s)
        thread_id = scene.thread(s, scene.b, scene.b_profile).id
        response_a = scene.response_id(s, scene.a_profile)
        s.commit()
        ids = {
            "client": scene.client.id,
            "a": scene.a.id,
            "b": scene.b.id,
            "a_profile": scene.a_profile.id,
            "b_profile": scene.b_profile.id,
            "request": scene.request.id,
            "thread": thread_id,
            "response_a": response_a,
        }
    yield factory, ids
    with factory() as s:
        message_ids = list(
            s.scalars(select(ChatMessage.id).where(ChatMessage.thread_id == ids["thread"]))
        )
        response_ids = list(
            s.scalars(select(JobResponse.id).where(JobResponse.request_id == ids["request"]))
        )
        s.execute(
            delete(Job).where(
                or_(
                    Job.payload["request_id"].as_integer() == ids["request"],
                    Job.payload["response_id"].as_integer().in_(response_ids),
                    Job.payload["message_id"].as_integer().in_(message_ids),
                )
            )
        )
        s.execute(delete(JobRequest).where(JobRequest.id == ids["request"]))
        s.execute(
            delete(MasterProfile).where(MasterProfile.id.in_([ids["a_profile"], ids["b_profile"]]))
        )
        s.execute(delete(User).where(User.id.in_([ids["client"], ids["a"], ids["b"]])))
        s.commit()


def _in_thread(fn) -> tuple[threading.Thread, list[str]]:  # type: ignore[no-untyped-def]
    out: list[str] = []

    def run() -> None:
        try:
            fn()
            out.append("ok")
        except ChatError as exc:
            out.append(exc.code)

    t = threading.Thread(target=run)
    t.start()
    return t, out


def test_a_send_waits_for_a_choice_in_flight_and_then_is_refused(committed) -> None:  # type: ignore[no-untyped-def]
    factory, ids = committed
    chooser = factory()
    try:
        client = chooser.get(User, ids["client"])
        request_svc.choose_master(chooser, client, ids["request"], ids["response_a"], PHONE)

        def send() -> None:
            with factory() as s:
                chat.send_text(s, s.get(User, ids["b"]), ids["thread"], "Я тоже могу")
                s.commit()

        t, out = _in_thread(send)
        t.join(timeout=1)
        assert t.is_alive()  # blocked on the request row the choice holds
        chooser.commit()
        t.join(timeout=30)
        assert out == ["read_only"]
    finally:
        chooser.close()
    with factory() as s:
        assert (
            s.scalar(select(ChatMessage.id).where(ChatMessage.thread_id == ids["thread"])) is None
        )


def test_a_choice_waits_for_a_send_in_flight(committed) -> None:  # type: ignore[no-untyped-def]
    factory, ids = committed
    sender = factory()
    try:
        message = chat.send_text(sender, sender.get(User, ids["b"]), ids["thread"], "Я первый")
        message_id = message.id

        def choose() -> None:
            with factory() as s:
                client = s.get(User, ids["client"])
                request_svc.choose_master(s, client, ids["request"], ids["response_a"], PHONE)
                s.commit()

        t, out = _in_thread(choose)
        t.join(timeout=1)
        assert t.is_alive()  # the send's share lock holds the choice back
        sender.commit()
        t.join(timeout=30)
        assert out == ["ok"]
    finally:
        sender.close()
    with factory() as s:
        assert s.get(ChatMessage, message_id) is not None
        b = s.get(User, ids["b"])
        assert _code(chat.send_text, s, b, ids["thread"], "Ещё") == "read_only"


# --- an admin hiding a photo message removes its files (audit week 12 A3) ---------------------


def test_hide_message_removes_photo_files(db: Session, scene: Scene) -> None:
    root = LocalDiskStorage(get_settings().media_root).root
    thread = scene.thread(db, scene.client, scene.a_profile)
    hidden = chat.send_photos(db, get_storage(), scene.client, thread.id, [_png(), _png()])
    kept = chat.send_photos(db, get_storage(), scene.client, thread.id, [_png()])
    keys, kept_keys = chat.photo_files(hidden), chat.photo_files(kept)
    assert len(keys) == 4
    moderation.hide_message(db, admin_user(db), hidden.id)
    assert all((root / k).exists() for k in keys)  # only after the commit
    db.commit()
    assert not any((root / k).exists() for k in keys)
    assert all((root / k).exists() for k in kept_keys)


def test_a_failed_hide_keeps_the_photo_files(db: Session, scene: Scene) -> None:
    root = LocalDiskStorage(get_settings().media_root).root
    thread = scene.thread(db, scene.client, scene.a_profile)
    message = chat.send_photos(db, get_storage(), scene.client, thread.id, [_png()])
    keys = chat.photo_files(message)
    db.commit()
    moderation.hide_message(db, admin_user(db), message.id)
    db.rollback()
    db.commit()
    assert db.get(ChatMessage, message.id).hidden_at is None
    assert all((root / k).exists() for k in keys)
