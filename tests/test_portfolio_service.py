import io
import threading
import uuid
from datetime import timedelta

import pytest
from PIL import Image
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import get_sessionmaker
from app.core.time import utcnow
from app.models import MasterProfile, PortfolioCollection, PortfolioPhoto, User
from app.services import portfolio
from app.services.images import ImageError
from app.services.masters import BasicsInput, create_profile
from app.services.portfolio import PortfolioError
from app.services.storage import LocalDiskStorage, get_storage, new_key


def _master(db: Session) -> MasterProfile:
    n = uuid.uuid4().hex[:10]
    user = User(email=f"{n}@example.com", name="Иван")
    db.add(user)
    db.flush()
    data = BasicsInput(
        display_name="Иван Петров",
        slug=f"m-{n}",
        headline=None,
        experience_years=1,
        is_available=True,
    )
    return create_profile(db, user, data)


def _png(color=(200, 30, 30), size=(64, 48)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def _code(exc: pytest.ExceptionInfo[PortfolioError]) -> str:
    return exc.value.code


def _col(db: Session, master: MasterProfile, title: str = "Кухня") -> PortfolioCollection:
    return portfolio.create_collection(db, master, title, None)


def _seed_photo(db: Session, collection_id: int, position: int, **kw) -> PortfolioPhoto:
    key = new_key("p")
    photo = PortfolioPhoto(
        collection_id=collection_id,
        storage_key=key,
        thumb_key=new_key("p", thumb_of=key),
        width=10,
        height=10,
        position=position,
        **kw,
    )
    db.add(photo)
    db.flush()
    return photo


def test_create_edit_hide_collection(db: Session) -> None:
    master = _master(db)
    col = portfolio.create_collection(db, master, "  Ванная  ", "  описание ")
    assert (col.title, col.description) == ("Ванная", "описание")
    portfolio.update_collection(db, master, col.id, title="Санузел", description="  ")
    db.refresh(col)
    assert (col.title, col.description) == ("Санузел", None)
    portfolio.set_collection_hidden(db, master, col.id, True)
    assert col.hidden_at is not None
    portfolio.set_collection_hidden(db, master, col.id, False)
    assert col.hidden_at is None


@pytest.mark.parametrize(("title", "desc", "code"), [
    ("   ", None, "title"),
    ("x" * 121, None, "title"),
    ("ok", "d" * 1001, "description"),
])  # fmt: skip
def test_collection_validation(db: Session, title: str, desc: str | None, code: str) -> None:
    master = _master(db)
    with pytest.raises(PortfolioError) as exc:
        portfolio.create_collection(db, master, title, desc)
    assert _code(exc) == code
    col = _col(db, master)
    with pytest.raises(PortfolioError) as exc:
        portfolio.update_collection(db, master, col.id, title=title, description=desc)
    assert _code(exc) == code


def test_collection_limit_30(db: Session) -> None:
    master = _master(db)
    for i in range(get_settings().limit("collections")):
        portfolio.create_collection(db, master, f"c{i}", None)
    with pytest.raises(PortfolioError) as exc:
        portfolio.create_collection(db, master, "one more", None)
    assert _code(exc) == "limit"


def test_moves_swap_positions_and_stay_dense(db: Session) -> None:
    master = _master(db)
    a, b, c = (_col(db, master, t) for t in "abc")
    assert [a.position, b.position, c.position] == [0, 1, 2]
    portfolio.move_collection(db, master, a.id, "down")
    portfolio.move_collection(db, master, c.id, "up")
    assert [x.title for x in portfolio.collections_for_owner(db, master)] == ["b", "c", "a"]
    portfolio.move_collection(db, master, b.id, "up")  # first: no-op
    portfolio.move_collection(db, master, a.id, "down")  # last: no-op
    cols = db.scalars(select(PortfolioCollection).order_by(PortfolioCollection.position)).all()
    assert sorted(x.position for x in cols if x.master_id == master.id) == [0, 1, 2]

    storage = get_storage()
    col = a
    p1, p2, p3 = (portfolio.add_photo(db, storage, master, col.id, _png()) for _ in range(3))
    assert [p1.position, p2.position, p3.position] == [0, 1, 2]
    portfolio.move_photo(db, master, p1.id, "right")
    portfolio.move_photo(db, master, p3.id, "left")
    ids = [p.id for p in portfolio.collection_photos(db, master, col.id, owner=True)]
    assert ids == [p2.id, p3.id, p1.id]
    portfolio.move_photo(db, master, p2.id, "left")  # no-op
    ids2 = [p.id for p in portfolio.collection_photos(db, master, col.id, owner=True)]
    assert ids2 == ids


def test_photo_move_skips_deleted_neighbour(db: Session) -> None:
    master = _master(db)
    col = _col(db, master)
    p1, p2, p3 = (portfolio.add_photo(db, get_storage(), master, col.id, _png()) for _ in range(3))
    portfolio.delete_photo(db, master, p2.id)
    portfolio.move_photo(db, master, p1.id, "right")
    ids = [p.id for p in portfolio.collection_photos(db, master, col.id, owner=True)]
    assert ids == [p3.id, p1.id]


def test_add_photo_writes_both_files(db: Session) -> None:
    master = _master(db)
    col = _col(db, master)
    storage = get_storage()
    photo = portfolio.add_photo(db, storage, master, col.id, _png(size=(2000, 1000)))
    assert isinstance(storage, LocalDiskStorage)
    assert storage.path(photo.storage_key).exists()
    assert storage.path(photo.thumb_key).exists()
    assert photo.thumb_key == new_key("p", thumb_of=photo.storage_key)
    assert (photo.width, photo.height) == (1600, 800)
    with pytest.raises(ImageError):
        portfolio.add_photo(db, storage, master, col.id, b"not an image")


def test_deleted_photo_excluded_and_undo_restores(db: Session) -> None:
    master = _master(db)
    col = _col(db, master)
    storage = get_storage()
    p1 = portfolio.add_photo(db, storage, master, col.id, _png())
    p2 = portfolio.add_photo(db, storage, master, col.id, _png())
    portfolio.delete_photo(db, master, p1.id)
    assert p1.deleted_at is not None
    assert [p.id for p in portfolio.collection_photos(db, master, col.id, owner=True)] == [p2.id]
    assert portfolio.collections_for_owner(db, master)[0].photo_count == 1
    assert portfolio.public_collections(db, master)[0].photo_count == 1
    with pytest.raises(PortfolioError) as exc:
        portfolio.delete_photo(db, master, p1.id)
    assert _code(exc) == "not_found"
    portfolio.undo_delete_photo(db, master, p1.id)
    assert p1.deleted_at is None
    ids = [p.id for p in portfolio.collection_photos(db, master, col.id, owner=True)]
    assert ids == [p1.id, p2.id]  # back in its old slot
    assert storage.path(p1.storage_key).exists()


def test_undo_expires_after_30_days(db: Session) -> None:
    master = _master(db)
    col = _col(db, master)
    photo = portfolio.add_photo(db, get_storage(), master, col.id, _png())
    portfolio.delete_photo(db, master, photo.id)
    photo.deleted_at = utcnow() - timedelta(days=30, minutes=1)
    db.flush()
    with pytest.raises(PortfolioError) as exc:
        portfolio.undo_delete_photo(db, master, photo.id)
    assert _code(exc) == "undo_expired"


def test_undo_refused_when_limit_full(db: Session) -> None:
    master = _master(db)
    col = _col(db, master)
    limit = get_settings().limit("photos_per_collection")
    for i in range(limit):
        _seed_photo(db, col.id, i)
    gone = _seed_photo(db, col.id, limit, deleted_at=utcnow())
    with pytest.raises(PortfolioError) as exc:
        portfolio.undo_delete_photo(db, master, gone.id)
    assert _code(exc) == "limit"
    with pytest.raises(PortfolioError) as exc:
        portfolio.add_photo(db, get_storage(), master, col.id, _png())
    assert _code(exc) == "limit"


def test_public_collections_rules(db: Session) -> None:
    master = _master(db)
    shown = _col(db, master, "shown")
    hidden = _col(db, master, "hidden")
    empty = _col(db, master, "empty")
    only_deleted = _col(db, master, "deleted")
    first = _seed_photo(db, shown.id, 0)
    _seed_photo(db, shown.id, 1)
    _seed_photo(db, shown.id, 2, hidden_at=utcnow())
    _seed_photo(db, hidden.id, 0)
    _seed_photo(db, only_deleted.id, 0, deleted_at=utcnow())
    portfolio.set_collection_hidden(db, master, hidden.id, True)
    cards = portfolio.public_collections(db, master)
    assert [c.title for c in cards] == ["shown"]
    assert cards[0].photo_count == 2
    assert cards[0].cover_thumb_url == get_storage().url(first.thumb_key)
    assert not cards[0].hidden
    owner = {c.title: c for c in portfolio.collections_for_owner(db, master)}
    assert set(owner) == {"shown", "hidden", "empty", "deleted"}
    assert owner["hidden"].hidden
    assert owner["empty"].cover_thumb_url is None
    assert owner["deleted"].photo_count == 0
    assert empty.id and only_deleted.id
    with pytest.raises(PortfolioError) as exc:
        portfolio.collection_photos(db, master, hidden.id, owner=False)
    assert _code(exc) == "not_found"
    pub = portfolio.collection_photos(db, master, shown.id, owner=False)
    assert len(pub) == 2
    assert pub[0].url == get_storage().url(first.storage_key)


def test_foreign_collection_and_photo_ids_are_not_found(db: Session) -> None:
    a, b = _master(db), _master(db)
    col = _col(db, a)
    photo = portfolio.add_photo(db, get_storage(), a, col.id, _png())
    deleted = portfolio.add_photo(db, get_storage(), a, col.id, _png())
    portfolio.delete_photo(db, a, deleted.id)
    calls = [
        lambda: portfolio.update_collection(db, b, col.id, title="x", description=None),
        lambda: portfolio.set_collection_hidden(db, b, col.id, True),
        lambda: portfolio.move_collection(db, b, col.id, "up"),
        lambda: portfolio.add_photo(db, get_storage(), b, col.id, _png()),
        lambda: portfolio.move_photo(db, b, photo.id, "left"),
        lambda: portfolio.delete_photo(db, b, photo.id),
        lambda: portfolio.undo_delete_photo(db, b, deleted.id),
        lambda: portfolio.collection_photos(db, b, col.id, owner=True),
        lambda: portfolio.collection_photos(db, b, col.id, owner=False),
    ]
    for call in calls:
        with pytest.raises(PortfolioError) as exc:
            call()
        assert _code(exc) == "not_found"
    assert portfolio.collections_for_owner(db, b) == []


def test_files_removed_when_db_write_fails(db: Session, monkeypatch) -> None:
    master = _master(db)
    col = _col(db, master)
    storage = get_storage()
    assert isinstance(storage, LocalDiskStorage)
    written: list[str] = []
    real_put = storage.put

    def put(key: str, data: bytes, content_type: str) -> None:
        real_put(key, data, content_type)
        written.append(key)

    monkeypatch.setattr(storage, "put", put)
    real_flush = db.flush

    def flush(*args, **kwargs):
        if written:
            raise IntegrityError("insert", {}, Exception("boom"))
        return real_flush(*args, **kwargs)

    monkeypatch.setattr(db, "flush", flush)
    with pytest.raises(IntegrityError):
        portfolio.add_photo(db, storage, master, col.id, _png())
    assert len(written) == 2
    assert all(not storage.path(k).exists() for k in written)


def test_photo_limit_60_with_concurrent_uploads(migrated_engine) -> None:
    factory = get_sessionmaker()
    storage = get_storage()
    limit = get_settings().limit("photos_per_collection")
    with factory() as s:
        master = _master(s)
        col = _col(s, master)
        for i in range(limit - 1):
            _seed_photo(s, col.id, i)
        s.commit()
        user_id, master_id, col_id = master.user_id, master.id, col.id
    barrier = threading.Barrier(2)
    results: list[str] = []

    def upload() -> None:
        with factory() as s:
            m = s.get(MasterProfile, master_id)
            barrier.wait()
            try:
                portfolio.add_photo(s, storage, m, col_id, _png())
                s.commit()
                results.append("ok")
            except PortfolioError as exc:
                s.rollback()
                results.append(exc.code)

    try:
        threads = [threading.Thread(target=upload) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert sorted(results) == ["limit", "ok"]
        with factory() as s:
            count = s.query(PortfolioPhoto).filter_by(collection_id=col_id).count()
            assert count == limit
    finally:
        with factory() as s:
            s.execute(delete(MasterProfile).where(MasterProfile.id == master_id))
            s.execute(delete(User).where(User.id == user_id))
            s.commit()


# --- the purge of old deleted photos (audit week 12 A3) ---------------------------------------


def _file(key: str):  # type: ignore[no-untyped-def]
    return LocalDiskStorage(get_settings().media_root).path(key)


def test_purge_removes_photos_deleted_more_than_30_days_ago_and_their_files(db: Session) -> None:
    from app.worker import periodic

    master = _master(db)
    col = _col(db, master)
    storage = get_storage()
    old, recent, live = (portfolio.add_photo(db, storage, master, col.id, _png()) for _ in range(3))
    now = utcnow()
    old.deleted_at = now - portfolio.UNDO_WINDOW - timedelta(seconds=1)
    recent.deleted_at = now - timedelta(days=29)
    db.flush()
    old_id, old_keys = old.id, (old.storage_key, old.thumb_key)
    assert periodic.purge_deleted_photos(db, now) == 1
    assert all(_file(k).exists() for k in old_keys)  # files go only after the commit
    db.commit()
    assert db.get(PortfolioPhoto, old_id) is None
    assert not any(_file(k).exists() for k in old_keys)
    for photo in (recent, live):
        assert _file(photo.storage_key).exists() and _file(photo.thumb_key).exists()
    portfolio.undo_delete_photo(db, master, recent.id)  # 29 days: still undoable


def test_a_rolled_back_purge_keeps_the_files(db: Session) -> None:
    from app.worker import periodic

    master = _master(db)
    col = _col(db, master)
    photo = portfolio.add_photo(db, get_storage(), master, col.id, _png())
    photo.deleted_at = utcnow() - timedelta(days=31)
    db.commit()
    # A savepoint rolled back drops its files even though the outer transaction commits.
    sp = db.begin_nested()
    assert periodic.purge_deleted_photos(db, utcnow()) == 1
    sp.rollback()
    db.commit()
    assert db.get(PortfolioPhoto, photo.id) is not None
    assert _file(photo.storage_key).exists() and _file(photo.thumb_key).exists()
    # The outer transaction rolled back keeps them too.
    assert periodic.purge_deleted_photos(db, utcnow()) == 1
    db.rollback()
    assert _file(photo.storage_key).exists() and _file(photo.thumb_key).exists()
    # A savepoint released hands its files to the outer commit.
    with db.begin_nested():
        assert periodic.purge_deleted_photos(db, utcnow()) == 1
    assert _file(photo.storage_key).exists()
    db.commit()
    assert not _file(photo.storage_key).exists() and not _file(photo.thumb_key).exists()


def test_the_purge_job_also_purges_deleted_photos(db: Session, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from app.worker import periodic

    called: list[object] = []
    monkeypatch.setattr(periodic, "purge_deleted_photos", lambda db, now: called.append(now))
    periodic._run_purge(db, {})
    assert len(called) == 1


def test_undo_racing_the_purge_is_a_clean_not_found(migrated_engine) -> None:
    """Review M4: the purge deletes a photo while an undo of it waits. The undo locks the photo
    row, so it waits for the purge and then finds nothing (not_found, a 404), never a failed
    UPDATE (a 500). And while an undo holds the row, the purge skips it."""
    import time

    factory = get_sessionmaker()
    with factory() as s:
        master = _master(s)
        col = _col(s, master)
        gone = _seed_photo(s, col.id, 0, deleted_at=utcnow() - timedelta(days=29))
        kept = _seed_photo(s, col.id, 1, deleted_at=utcnow() - timedelta(days=29))
        s.commit()
        user_id, master_id, gone_id, kept_id = master.user_id, master.id, gone.id, kept.id
    later = utcnow() + timedelta(days=2)  # the purge runs as if the 30 days were over
    results: list[str] = []

    def undo(photo_id: int, started: threading.Event) -> None:
        with factory() as s:
            m = s.get(MasterProfile, master_id)
            started.set()
            try:
                portfolio.undo_delete_photo(s, m, photo_id)
                s.commit()
                results.append("ok")
            except PortfolioError as exc:
                s.rollback()
                results.append(exc.code)

    try:
        from app.worker import periodic

        # 1. The purge holds the row first: the undo waits, then gets not_found.
        with factory() as holder, factory() as purge:
            # Another transaction holds `kept`, so this purge skips it and takes `gone` only.
            holder.execute(
                select(PortfolioPhoto.id).where(PortfolioPhoto.id == kept_id).with_for_update()
            )
            assert periodic.purge_deleted_photos(purge, later) == 1
            started = threading.Event()
            waiter = threading.Thread(target=undo, args=(gone_id, started))
            waiter.start()
            started.wait(5)
            time.sleep(0.3)
            assert results == []  # the undo waits for the purge's lock
            purge.commit()
            holder.rollback()
        waiter.join(10)
        assert results == ["not_found"]
        # 2. An undo holds the row: the purge skips it, and the undo succeeds.
        with factory() as undoing:
            m = undoing.get(MasterProfile, master_id)
            portfolio._photo(undoing, m, kept_id, lock=True)
            with factory() as purge:
                assert periodic.purge_deleted_photos(purge, later) == 0
                purge.commit()
            portfolio.undo_delete_photo(undoing, m, kept_id)
            undoing.commit()
        with factory() as s:
            assert s.get(PortfolioPhoto, kept_id).deleted_at is None
            assert s.get(PortfolioPhoto, gone_id) is None
    finally:
        with factory() as s:
            s.execute(delete(MasterProfile).where(MasterProfile.id == master_id))
            s.execute(delete(User).where(User.id == user_id))
            s.commit()
