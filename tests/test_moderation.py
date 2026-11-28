"""Moderation services (spec Part 1; Review Focus 3): every action logs, hides consistently,
blocks for real and refuses stale clicks. Runs on the rolled-back `db` session."""

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core.time import utcnow
from app.models import (
    AdminAction,
    AuthSession,
    Complaint,
    JobRequest,
    MasterProfile,
    MasterSearch,
    Review,
    User,
)
from app.services import auth, feed, home, moderation, reviews, search, seo, sitemap
from app.services.moderation import ModerationError
from tests import feed_support as fs


@pytest.fixture(autouse=True)
def _alone(db: Session) -> None:
    """Only what a test creates is public (all rolled back with the test)."""
    db.execute(text("DELETE FROM master_search"))
    fs.hide_other_requests(db)
    db.execute(text("UPDATE complaints SET status = 'dismissed', resolved_at = now()"))


def admin_user(db: Session) -> User:
    row = User(
        email=f"admin-{uuid.uuid4().hex[:8]}@example.com",
        name="Админ",
        is_admin=True,
        telegram_id=int(uuid.uuid4().int % 10**9),
    )
    db.add(row)
    db.flush()
    return row


def published(db: Session) -> tuple[User, MasterProfile]:
    return fs.master(db, specs=("santekhnik",), cities=("dushanbe",))


def _request(db: Session) -> JobRequest:
    city = fs.city_without_districts(db)
    return fs.post(db, city_id=city.id)


def a_review(db: Session) -> Review:
    _, profile = published(db)
    request = _request(db)
    review = Review(
        request_id=request.id,
        master_id=profile.id,
        author_id=request.client_id,
        rating=2,
        text="Опоздал на два часа и не убрал за собой.",
    )
    db.add(review)
    db.flush()
    return review


def complaint(
    db: Session,
    *,
    profile: MasterProfile | None = None,
    request: JobRequest | None = None,
    review: Review | None = None,
    age: timedelta = timedelta(0),
) -> Complaint:
    reporter = fs.user(db, name="Жалобщик")
    row = Complaint(
        reporter_id=reporter.id,
        master_profile_id=profile.id if profile else None,
        request_id=request.id if request else None,
        review_id=review.id if review else None,
        reason="spam",
    )
    db.add(row)
    db.flush()
    if age:
        row.created_at = utcnow() - age
        db.flush()
    return row


def actions(db: Session, admin: User) -> list[tuple[str, str, int, str | None]]:
    rows = db.execute(
        select(AdminAction.action, AdminAction.target_type, AdminAction.target_id, AdminAction.note)
        .where(AdminAction.admin_id == admin.id)
        .order_by(AdminAction.id)
    ).all()
    return [tuple(r) for r in rows]  # type: ignore[misc]


def in_search(db: Session, slug: str) -> bool:
    query, _ = search.parse_query({"c": "dushanbe"})
    return slug in {m.slug for m in search.search(db, query, lang="ru").items}


def everywhere(db: Session, profile: MasterProfile, owner: User) -> dict[str, bool]:
    """Where a master can be seen by the public (Review Focus 3)."""
    landing = seo.landing(
        db, lang="ru", city="dushanbe", district=None, specialty="santekhnik", page=1
    )
    assert landing is not None
    request = _request(db)
    # The request must be in this master's area for the feed match.
    request.city_id = fs.city(db, "dushanbe").id
    db.flush()
    home_block = home.home_masters(db, lang="ru", city=None, available=None)
    found = {
        "search": in_search(db, profile.slug),
        "seo": profile.slug in {m.slug for m in landing.result.items},
        "sitemap": f"/m/{profile.slug}<".encode() in sitemap.build(db),
        "feed": owner.id in {u.id for u in feed.matching_masters(db, request, limit=50)},
        "home": profile.slug in {m.slug for m in home_block.items},
    }
    db.delete(request)
    db.flush()
    return found


ALL = {"search": True, "seo": True, "sitemap": True, "feed": True, "home": True}
NONE = dict.fromkeys(ALL, False)


# --- the audit log ----------------------------------------------------------------------------


def test_log_inserts_one_row(db: Session) -> None:
    admin = admin_user(db)
    row = moderation.log(db, admin, "hide_profile", "master_profile", 7, "дубль")
    assert row.id is not None
    assert actions(db, admin) == [("hide_profile", "master_profile", 7, "дубль")]


def test_every_action_writes_admin_actions(db: Session) -> None:
    admin = admin_user(db)
    owner, profile = published(db)
    request = _request(db)
    review = a_review(db)
    moderation.hide_profile(db, admin, profile.id, "  фейк  ")
    moderation.unhide_profile(db, admin, profile.id)
    moderation.hide_request(db, admin, request.id, "спам")
    moderation.unhide_request(db, admin, request.id)
    moderation.hide_review(db, admin, review.id)
    moderation.unhide_review(db, admin, review.id)
    moderation.block_user(db, admin, owner.id, "мошенник")
    moderation.unblock_user(db, admin, owner.id)
    assert actions(db, admin) == [
        ("hide_profile", "master_profile", profile.id, "фейк"),
        ("unhide_profile", "master_profile", profile.id, None),
        ("hide_request", "request", request.id, "спам"),
        ("unhide_request", "request", request.id, None),
        ("hide_review", "review", review.id, None),
        ("unhide_review", "review", review.id, None),
        ("block_user", "user", owner.id, "мошенник"),
        ("unblock_user", "user", owner.id, None),
    ]


def test_a_too_long_note_is_refused_and_nothing_changes(db: Session) -> None:
    admin = admin_user(db)
    _, profile = published(db)
    with pytest.raises(ModerationError) as exc:
        moderation.hide_profile(db, admin, profile.id, "x" * (moderation.MAX_NOTE + 1))
    assert exc.value.code == "bad_input"
    assert profile.hidden_at is None
    assert actions(db, admin) == []


# --- hiding a profile: gone from every public list at once (Review Focus 3) -------------------


def test_hidden_profile_is_gone_from_search_seo_sitemap_feed_and_home(db: Session) -> None:
    admin = admin_user(db)
    owner, profile = published(db)
    assert everywhere(db, profile, owner) == ALL
    published_at = profile.published_at

    moderation.hide_profile(db, admin, profile.id)
    assert everywhere(db, profile, owner) == NONE
    assert db.get(MasterSearch, profile.id).is_visible is False  # type: ignore[union-attr]

    moderation.unhide_profile(db, admin, profile.id)
    assert everywhere(db, profile, owner) == ALL
    assert profile.published_at == published_at  # its place in "newest" is kept


def test_unhide_republishes_a_profile_unpublished_while_hidden(db: Session) -> None:
    from app.services import masters

    admin = admin_user(db)
    _, profile = published(db)
    moderation.hide_profile(db, admin, profile.id)
    masters.refresh_publication(db, profile)  # the owner edits while hidden
    assert profile.published_at is None
    moderation.unhide_profile(db, admin, profile.id)
    assert profile.published_at is not None
    assert in_search(db, profile.slug)


def test_hiding_twice_is_stale(db: Session) -> None:
    admin = admin_user(db)
    _, profile = published(db)
    moderation.hide_profile(db, admin, profile.id)
    with pytest.raises(ModerationError) as exc:
        moderation.hide_profile(db, admin, profile.id)
    assert exc.value.code == "stale"
    with pytest.raises(ModerationError):
        moderation.unhide_request(db, admin, _request(db).id)
    assert len(actions(db, admin)) == 1


def test_unknown_targets_are_not_found(db: Session) -> None:
    admin = admin_user(db)
    for call in (
        moderation.hide_profile,
        moderation.hide_request,
        moderation.hide_review,
        moderation.block_user,
    ):
        with pytest.raises(ModerationError) as exc:
            call(db, admin, 2**62, None)
        assert exc.value.code == "not_found"


def test_hidden_request_leaves_the_feed(db: Session) -> None:
    admin = admin_user(db)
    city = fs.city_without_districts(db)
    owner, _ = fs.master(db, specs=("santekhnik",), city_ids=(city.id,))
    request = fs.post(db, city_id=city.id)
    eligible = feed.eligible_master(db, owner)
    assert eligible is not None
    assert feed.matching_request(db, eligible, request.id) is not None
    moderation.hide_request(db, admin, request.id)
    assert feed.matching_request(db, eligible, request.id) is None
    moderation.unhide_request(db, admin, request.id)
    assert feed.matching_request(db, eligible, request.id) is not None


def test_hide_and_unhide_review_recompute_the_rating(db: Session, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    admin = admin_user(db)
    review = a_review(db)
    calls: list[int] = []
    monkeypatch.setattr(reviews, "recompute", lambda _db, master_id: calls.append(master_id))
    moderation.hide_review(db, admin, review.id)
    assert review.hidden_at is not None
    moderation.unhide_review(db, admin, review.id)
    assert review.hidden_at is None
    assert calls == [review.master_id, review.master_id]


# --- blocking ---------------------------------------------------------------------------------


def test_block_ends_both_session_kinds_and_drops_the_profile(db: Session) -> None:
    admin = admin_user(db)
    owner, profile = published(db)
    owner.telegram_id = 99_000_111
    site = auth.open_session(db, owner)
    auth.open_session(db, owner, kind="admin")
    assert everywhere(db, profile, owner) == ALL

    moderation.block_user(db, admin, owner.id)
    sessions = db.scalar(
        select(func.count()).select_from(AuthSession).where(AuthSession.user_id == owner.id)
    )
    assert sessions == 0
    assert auth.user_for_session(db, site) is None
    assert everywhere(db, profile, owner) == NONE

    moderation.unblock_user(db, admin, owner.id)
    assert owner.blocked_at is None
    assert everywhere(db, profile, owner) == ALL


def test_block_twice_is_stale_and_admins_are_protected(db: Session) -> None:
    admin = admin_user(db)
    other_admin = admin_user(db)
    user = fs.user(db)
    moderation.block_user(db, admin, user.id)
    with pytest.raises(ModerationError) as exc:
        moderation.block_user(db, admin, user.id)
    assert exc.value.code == "stale"
    for target in (admin, other_admin):
        with pytest.raises(ModerationError) as exc:
            moderation.block_user(db, admin, target.id)
        assert exc.value.code == "protected"
    with pytest.raises(ModerationError) as exc:
        moderation.unblock_user(db, admin, fs.user(db).id)
    assert exc.value.code == "stale"


# --- complaints -------------------------------------------------------------------------------


def test_resolve_with_hide_hides_the_target_and_logs_both(db: Session) -> None:
    admin = admin_user(db)
    owner, profile = published(db)
    row = complaint(db, profile=profile)
    moderation.resolve_complaint(db, admin, row.id, "resolved", "подтвердилось", "hide")
    assert row.status == "resolved"
    assert row.resolved_by_id == admin.id
    assert row.resolved_at is not None
    assert row.resolution_note == "подтвердилось"
    assert profile.hidden_at is not None
    assert everywhere(db, profile, owner) == NONE
    assert actions(db, admin) == [
        ("hide_profile", "master_profile", profile.id, "подтвердилось"),
        ("resolve_complaint", "complaint", row.id, "подтвердилось"),
    ]


@pytest.mark.parametrize("kind", ["request", "review"])
def test_resolve_with_hide_works_for_requests_and_reviews(db: Session, kind: str) -> None:
    admin = admin_user(db)
    target: JobRequest | Review = _request(db) if kind == "request" else a_review(db)
    row = complaint(db, **{kind: target})  # type: ignore[arg-type]
    moderation.resolve_complaint(db, admin, row.id, "resolved", None, "hide")
    assert target.hidden_at is not None


def test_resolve_with_block_blocks_the_owner(db: Session) -> None:
    admin = admin_user(db)
    review = a_review(db)
    row = complaint(db, review=review)
    moderation.resolve_complaint(db, admin, row.id, "resolved", None, "block")
    author = db.get(User, review.author_id)
    assert author is not None and author.blocked_at is not None
    assert [a[0] for a in actions(db, admin)] == ["block_user", "resolve_complaint"]


def test_resolve_with_hide_of_an_already_hidden_target_still_resolves(db: Session) -> None:
    admin = admin_user(db)
    _, profile = published(db)
    moderation.hide_profile(db, admin, profile.id)
    row = complaint(db, profile=profile)
    moderation.resolve_complaint(db, admin, row.id, "resolved", None, "hide")
    assert row.status == "resolved"
    assert [a[0] for a in actions(db, admin)] == ["hide_profile", "resolve_complaint"]


def test_block_on_an_unclaimed_profile_has_no_owner(db: Session) -> None:
    admin = admin_user(db)
    profile = MasterProfile(
        user_id=None,
        slug=f"imp-{uuid.uuid4().hex[:8]}",
        display_name="Импортированный",
        origin="import",
        source_url="https://example.com/x",
        imported_at=utcnow(),
    )
    db.add(profile)
    db.flush()
    row = complaint(db, profile=profile)
    with pytest.raises(ModerationError) as exc:
        moderation.resolve_complaint(db, admin, row.id, "resolved", None, "block")
    assert exc.value.code == "no_owner"
    page = moderation.open_complaints(db)
    assert [c.can_block for c in page.items if c.id == row.id] == [False]


def test_dismiss_logs_and_cannot_hide_or_block(db: Session) -> None:
    admin = admin_user(db)
    _, profile = published(db)
    row = complaint(db, profile=profile)
    for bad in (("dismissed", "hide"), ("dismissed", "block"), ("open", None), ("x", None)):
        with pytest.raises(ModerationError) as exc:
            moderation.resolve_complaint(db, admin, row.id, bad[0], None, bad[1])  # type: ignore[arg-type]
        assert exc.value.code == "bad_input"
    moderation.resolve_complaint(db, admin, row.id, "dismissed", "не подтвердилось")
    assert row.status == "dismissed"
    assert profile.hidden_at is None
    assert actions(db, admin) == [("dismiss_complaint", "complaint", row.id, "не подтвердилось")]


def test_resolving_twice_is_stale(db: Session) -> None:
    admin = admin_user(db)
    _, profile = published(db)
    row = complaint(db, profile=profile)
    moderation.resolve_complaint(db, admin, row.id, "resolved")
    with pytest.raises(ModerationError) as exc:
        moderation.resolve_complaint(db, admin, row.id, "dismissed")
    assert exc.value.code == "stale"
    with pytest.raises(ModerationError) as exc:
        moderation.resolve_complaint(db, admin, 2**62, "resolved")
    assert exc.value.code == "not_found"


def test_queue_is_open_only_oldest_first_twenty_a_page(db: Session) -> None:
    admin = admin_user(db)
    _, profile = published(db)
    rows = [complaint(db, profile=profile, age=timedelta(hours=100 - i)) for i in range(23)]
    newest_first_id = complaint(db, profile=profile, age=timedelta(hours=200))
    moderation.resolve_complaint(db, admin, rows[0].id, "dismissed")

    first = moderation.open_complaints(db, 1)
    assert first.total == 23
    assert first.has_next
    assert [c.id for c in first.items] == [newest_first_id.id] + [r.id for r in rows[1:20]]
    second = moderation.open_complaints(db, 2)
    assert not second.has_next
    assert [c.id for c in second.items] == [r.id for r in rows[20:]]
    assert second.items[0].reporter_name == "Жалобщик"
    assert second.items[0].target_url == f"/admin/profiles/{profile.id}"


# --- read side --------------------------------------------------------------------------------


def test_user_search_by_email_phone_and_name_with_wildcards_escaped(db: Session) -> None:
    owner, _ = published(db)
    tag = uuid.uuid4().hex[:6]
    named = fs.user(db, name=f"Зарина{tag}_100%")
    fs.user(db, name=f"Зарина{tag} 1000")  # matches only if `_` and `%` were wildcards
    assert owner.email is not None and owner.phone is not None
    assert [u.id for u in moderation.search_users(db, owner.email.upper()).items] == [owner.id]
    assert [u.id for u in moderation.search_users(db, owner.phone[1:]).items] == [owner.id]
    assert [u.id for u in moderation.search_users(db, f"зарина{tag}_100%").items] == [named.id]


def test_dashboard_counts_and_last_twenty_actions(db: Session) -> None:
    admin = admin_user(db)
    _, profile = published(db)
    complaint(db, profile=profile)
    for i in range(25):
        moderation.log(db, admin, "hide_profile", "master_profile", i + 1)
    view = moderation.dashboard(db)
    assert view.open_complaints == 1
    assert len(view.actions) == moderation.RECENT_ACTIONS
    assert view.actions[0].admin_name == "Админ"
    assert view.actions[0].target_url == "/admin/profiles/25"


def test_details_hide_address_and_phone_of_a_request(db: Session) -> None:
    request = _request(db)
    request.address = "ул. Секретная, 1"
    db.flush()
    view = moderation.request_detail(db, request.id)
    assert view is not None
    assert "address" not in view.model_dump()
    assert "client_phone" not in view.model_dump()


# --- fix round 1: cache on commit, system actions, NUL ------------------------------------------


def test_a_committed_hide_clears_the_cache_a_rollback_does_not(db: Session) -> None:
    from app.services import cache

    admin = admin_user(db)
    _, profile = published(db)
    db.commit()  # a savepoint release on this session: nothing to clear yet
    assert f"/m/{profile.slug}<".encode() in sitemap.cached(db)

    moderation.hide_profile(db, admin, profile.id)
    db.rollback()
    assert ("sitemap",) in cache._entries  # rolled back: the cache stays
    db.commit()
    assert ("sitemap",) in cache._entries  # and the dropped flag does not fire later

    moderation.hide_profile(db, admin, profile.id)
    db.commit()  # a plain commit, no admin route involved
    assert ("sitemap",) not in cache._entries
    assert f"/m/{profile.slug}<".encode() not in sitemap.cached(db)


def test_a_savepoint_inside_keeps_the_flag_for_the_outer_commit(db: Session) -> None:
    from app.services import cache

    admin = admin_user(db)
    _, profile = published(db)
    sitemap.cached(db)
    with db.begin_nested():
        moderation.hide_profile(db, admin, profile.id)
    assert ("sitemap",) in cache._entries
    db.commit()
    assert ("sitemap",) not in cache._entries


def test_system_hide_logs_without_an_admin_and_shows_as_system(db: Session) -> None:
    owner, profile = published(db)
    moderation.hide_profile(db, None, profile.id, "жалоба #1", action="auto_hide_wrong_number")
    assert profile.hidden_at is not None
    assert everywhere(db, profile, owner) == NONE
    row = db.scalars(select(AdminAction).order_by(AdminAction.id.desc()).limit(1)).one()
    assert (row.admin_id, row.action, row.target_id) == (None, "auto_hide_wrong_number", profile.id)
    moderation.log(db, None, "auto_hide_removal_request", "master_profile", profile.id)
    view = moderation.dashboard(db)
    assert [a.admin_name for a in view.actions[:2]] == [None, None]
    assert view.actions[0].action == "auto_hide_removal_request"


def test_system_action_names_have_labels() -> None:
    import json
    from pathlib import Path

    locales = Path(__file__).resolve().parents[1] / "app" / "locales"
    for name in ("ru.json", "tg.json"):
        catalog = json.loads((locales / name).read_text(encoding="utf-8"))
        assert "admin.system" in catalog
        for action in moderation.SYSTEM_ACTIONS:
            assert f"admin.action.{action}" in catalog


def test_nul_in_a_note_is_bad_input_and_in_a_search_is_dropped(db: Session) -> None:
    admin = admin_user(db)
    _, profile = published(db)
    with pytest.raises(ModerationError) as exc:
        moderation.hide_profile(db, admin, profile.id, "a\x00b")
    assert exc.value.code == "bad_input"
    named = fs.user(db, name="Нуль")
    assert [u.id for u in moderation.search_users(db, "Ну\x00ль").items] == [named.id]
