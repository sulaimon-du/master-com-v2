"""«Это я»: claiming an imported profile (week 11 Task 1; spec Part 1, builder answers 2 and 8;
R-015, R-016, R-029). Review Focus 1: a claim by the wrong person never transfers the profile,
and two decisions racing have one winner."""

import threading
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.core.time import utcnow
from app.models import (
    AdminAction,
    ImportBatch,
    ImportBlocklist,
    ImportRow,
    Job,
    MasterProfile,
    MasterSearch,
    PortfolioCollection,
    ProfileClaim,
    RateLimit,
    User,
)
from app.models.jobs import NOTIFY
from app.services import auth, claims, imports, moderation, notifications
from app.services.claims import ClaimError
from app.services.storage import get_storage, new_key
from tests import feed_support as fs
from tests.test_admin_imports import imported
from tests.test_admin_pages import ADMIN_COOKIE, SITE_COOKIE, form, make_admin
from tests.test_admin_pages import web as web
from tests.test_imports_service import a_phone, admin_user, csv_bytes, line
from tests.test_notifications import FakeTelegram, Mailbox, reachable
from tests.test_notifications import mail as mail
from tests.test_notifications import tg as tg

# --- helpers ----------------------------------------------------------------------------------


def person(db: Session, phone: str | None = None, *, verified: bool = True) -> User:
    """A signed-up user; `phone` verified through the bot unless `verified=False`."""
    user = fs.user(db, name="Алишер")
    if phone is not None:
        user.phone = phone
        user.phone_verified_at = utcnow() if verified else None
    db.flush()
    return user


def an_import(db: Session) -> tuple[MasterProfile, str]:
    phone = a_phone()
    return imported(db, phone=phone), phone


def fresh(db: Session, profile: MasterProfile) -> MasterProfile:
    db.expire_all()
    found = db.get(MasterProfile, profile.id)
    assert found is not None
    return found


def claim_rows(db: Session, profile_id: int) -> list[ProfileClaim]:
    return list(
        db.scalars(
            select(ProfileClaim)
            .where(ProfileClaim.master_id == profile_id)
            .order_by(ProfileClaim.id)
            .execution_options(populate_existing=True)
        )
    )


def jobs_of(db: Session, kind: str) -> list[dict[str, Any]]:
    return [j.payload for j in db.scalars(select(Job).where(Job.kind == kind).order_by(Job.id))]


def logged(db: Session) -> list[tuple[str, int | None, str]]:
    rows = db.execute(
        select(AdminAction.action, AdminAction.admin_id, AdminAction.target_type).order_by(
            AdminAction.id
        )
    )
    return [(a, i, t) for a, i, t in rows]


def untouched(db: Session, profile: MasterProfile, phone: str) -> None:
    """The imported profile is exactly as imported: no owner, the source phone kept."""
    p = fresh(db, profile)
    assert p.user_id is None and p.claimed_at is None
    assert p.source_phone == phone and p.contact_phone is None


def draft_of(db: Session, user: User) -> MasterProfile:
    profile = MasterProfile(user_id=user.id, slug=f"d-{uuid.uuid4().hex[:10]}", display_name="Я")
    db.add(profile)
    db.flush()
    return profile


# --- the automatic path: only an exact verified-phone match -----------------------------------


def test_a_matching_verified_phone_takes_the_profile_at_once(db: Session) -> None:
    profile, phone = an_import(db)
    profile.call_count = 4
    source_url = profile.source_url
    user = person(db, phone)
    outcome = claims.start(db, user, profile.id)
    assert (outcome.kind, outcome.call_count, outcome.slug) == ("approved", 4, profile.slug)
    p = fresh(db, profile)
    assert p.user_id == user.id and p.claimed_at is not None
    assert p.origin == "import" and p.source_url == source_url
    assert p.source_phone is None and p.contact_phone == phone
    assert p.is_available is False  # until the master edits
    assert p.published_at is not None and p.hidden_at is None
    search = db.get(MasterSearch, p.id)
    assert search is not None and search.is_visible
    [claim] = claim_rows(db, p.id)
    assert (claim.status, claim.resolved_by_id, claim.phone) == ("approved", None, phone)
    assert ("auto_approve_claim", None, "profile_claim") in logged(db)
    assert jobs_of(db, "claim_result") == [
        {"claim_id": claim.id, "user_id": user.id, "result": "approved"}
    ]
    assert jobs_of(db, "admin_alert") == []


def test_an_unverified_phone_never_transfers(db: Session) -> None:
    profile, phone = an_import(db)
    user = person(db, phone, verified=False)  # typed in, never confirmed by the bot
    assert claims.start(db, user, profile.id).kind == "need_phone"
    untouched(db, profile, phone)
    assert claim_rows(db, profile.id) == []
    assert jobs_of(db, "admin_alert") == []


def test_no_phone_at_all_asks_for_one_and_writes_nothing(db: Session) -> None:
    profile, phone = an_import(db)
    assert claims.start(db, person(db), profile.id).kind == "need_phone"
    untouched(db, profile, phone)
    assert claim_rows(db, profile.id) == []


@pytest.mark.parametrize("change", ["other_number", "last_digit"])
def test_a_different_phone_is_a_pending_claim_for_the_admin(db: Session, change: str) -> None:
    profile, phone = an_import(db)
    other = a_phone() if change == "other_number" else phone[:-1] + str((int(phone[-1]) + 1) % 10)
    user = person(db, other)
    assert claims.start(db, user, profile.id).kind == "pending"
    untouched(db, profile, phone)
    [claim] = claim_rows(db, profile.id)
    assert (claim.status, claim.user_id, claim.phone) == ("pending", user.id, other)
    assert jobs_of(db, "admin_alert") == [{"claim_id": claim.id}]
    assert jobs_of(db, "claim_result") == []


def test_a_profile_without_a_source_phone_goes_to_the_admin(db: Session) -> None:
    profile, phone = an_import(db)
    profile.source_phone = None
    db.flush()
    user = person(db, phone)
    assert claims.start(db, user, profile.id).kind == "pending"
    p = fresh(db, profile)
    assert p.user_id is None


@pytest.mark.parametrize("why", ["admin", "auto_hide_wrong_number", "auto_hide_removal_request"])
def test_a_hidden_profile_cannot_be_claimed(db: Session, why: str) -> None:
    profile, phone = an_import(db)
    admin = admin_user(db) if why == "admin" else None
    action = "hide_profile" if why == "admin" else why
    moderation.hide_profile(db, admin, profile.id, "x", action=action)
    with pytest.raises(ClaimError) as exc:
        claims.start(db, person(db, phone), profile.id)
    assert exc.value.code == "hidden"
    untouched(db, profile, phone)
    assert claim_rows(db, profile.id) == []


def test_an_already_claimed_profile_is_refused_to_anyone_else(db: Session) -> None:
    profile, phone = an_import(db)
    owner = person(db, phone)
    claims.start(db, owner, profile.id)
    with pytest.raises(ClaimError) as exc:
        claims.start(db, person(db, a_phone()), profile.id)
    assert exc.value.code == "claimed"
    assert fresh(db, profile).user_id == owner.id


def test_a_second_click_by_the_new_owner_just_says_it_is_theirs(db: Session) -> None:
    profile, phone = an_import(db)
    owner = person(db, phone)
    claims.start(db, owner, profile.id)
    assert claims.start(db, owner, profile.id).kind == "approved"
    assert len(claim_rows(db, profile.id)) == 1
    assert len(jobs_of(db, "claim_result")) == 1


def test_a_profile_of_a_real_master_cannot_be_claimed(db: Session) -> None:
    _, profile = fs.master(db, cities=("dushanbe",))
    with pytest.raises(ClaimError) as exc:
        claims.start(db, person(db, a_phone()), profile.id)
    assert exc.value.code == "not_found"


def test_an_unpublished_import_cannot_be_claimed(db: Session) -> None:
    profile, phone = an_import(db)
    profile.published_at = None
    db.flush()
    with pytest.raises(ClaimError) as exc:
        claims.start(db, person(db, phone), profile.id)
    assert exc.value.code == "not_found"


def test_a_blocked_user_cannot_claim(db: Session) -> None:
    profile, phone = an_import(db)
    user = person(db, phone)
    user.blocked_at = utcnow()
    db.flush()
    with pytest.raises(ClaimError) as exc:
        claims.start(db, user, profile.id)
    assert exc.value.code == "inactive"
    untouched(db, profile, phone)


def test_a_second_pending_click_files_nothing_new(db: Session) -> None:
    profile, _ = an_import(db)
    user = person(db, a_phone())
    claims.start(db, user, profile.id)
    assert claims.start(db, user, profile.id).kind == "pending"
    assert len(claim_rows(db, profile.id)) == 1
    assert len(jobs_of(db, "admin_alert")) == 1


def test_pending_claims_are_limited_per_user_per_day(db: Session) -> None:
    user = person(db, a_phone())
    for _ in range(claims.DAILY_LIMIT):
        assert claims.start(db, user, an_import(db)[0].id).kind == "pending"
    with pytest.raises(ClaimError) as exc:
        claims.start(db, user, an_import(db)[0].id)
    assert exc.value.code == "rate_limited"


# --- the user's own profile (builder answer 2) ------------------------------------------------


def test_a_disposable_draft_is_deleted_and_the_claim_proceeds(db: Session) -> None:
    profile, phone = an_import(db)
    user = person(db, phone)
    draft = draft_of(db, user)
    draft.avatar_key = new_key("a")
    db.flush()
    draft_id, key = draft.id, draft.avatar_key
    outcome = claims.start(db, user, profile.id)
    assert outcome.kind == "approved" and outcome.orphan_keys == (key,)
    db.expire_all()
    assert db.get(MasterProfile, draft_id) is None
    assert fresh(db, profile).user_id == user.id
    assert ("delete_draft", None, "master_profile") in logged(db)


def test_a_published_own_profile_sends_even_a_match_to_the_admin(db: Session) -> None:
    owner, own = fs.master(db, cities=("dushanbe",))
    profile, _ = an_import(db)
    profile.source_phone = owner.phone
    db.flush()
    assert claims.start(db, owner, profile.id).kind == "pending"
    assert fresh(db, profile).user_id is None
    assert fresh(db, own).user_id == owner.id


def test_a_draft_with_a_portfolio_is_not_disposable(db: Session) -> None:
    profile, phone = an_import(db)
    user = person(db, phone)
    draft = draft_of(db, user)
    db.add(PortfolioCollection(master_id=draft.id, title="Ванные"))
    db.flush()
    assert claims.start(db, user, profile.id).kind == "pending"
    assert fresh(db, draft).user_id == user.id
    assert fresh(db, profile).user_id is None


def test_on_approval_other_pending_claims_are_rejected_with_a_notice(db: Session) -> None:
    profile, phone = an_import(db)
    loser = person(db, a_phone())
    claims.start(db, loser, profile.id)
    winner = person(db, phone)
    claims.start(db, winner, profile.id)
    lost, won = claim_rows(db, profile.id)
    assert (lost.status, won.status) == ("rejected", "approved")
    assert lost.resolution_note == f"claim #{won.id}"
    results = {(p["user_id"], p["result"]) for p in jobs_of(db, "claim_result")}
    assert results == {(loser.id, "rejected"), (winner.id, "approved")}


# --- the admin's side -------------------------------------------------------------------------


def a_pending(db: Session) -> tuple[MasterProfile, str, User, ProfileClaim]:
    profile, phone = an_import(db)
    user = person(db, a_phone())
    claims.start(db, user, profile.id)
    [claim] = claim_rows(db, profile.id)
    return profile, phone, user, claim


def test_admin_approve_transfers_although_the_phones_differ(db: Session) -> None:
    profile, _, user, claim = a_pending(db)
    other = person(db, a_phone())
    claims.start(db, other, profile.id)
    admin = admin_user(db)
    claims.approve(db, admin, claim.id, duplicate=False, note="паспорт показал")
    p = fresh(db, profile)
    assert p.user_id == user.id and p.source_phone is None and p.contact_phone == user.phone
    first, second = claim_rows(db, profile.id)
    assert (first.status, first.resolved_by_id, first.resolution_note) == (
        "approved",
        admin.id,
        "паспорт показал",
    )
    assert second.status == "rejected"
    assert ("approve_claim", admin.id, "profile_claim") in logged(db)
    results = {(p["user_id"], p["result"]) for p in jobs_of(db, "claim_result")}
    assert results == {(user.id, "approved"), (other.id, "rejected")}


def test_admin_approve_refuses_a_user_who_has_a_real_profile(db: Session) -> None:
    owner, _ = fs.master(db, cities=("dushanbe",))
    profile, _ = an_import(db)
    claims.start(db, owner, profile.id)
    [claim] = claim_rows(db, profile.id)
    with pytest.raises(ClaimError) as exc:
        claims.approve(db, admin_user(db), claim.id, duplicate=False)
    assert exc.value.code == "has_profile"


def test_approve_as_duplicate_deletes_the_import_and_adds_its_calls(db: Session) -> None:
    owner, own = fs.master(db, cities=("dushanbe",))
    own.call_count = 2
    profile, _ = an_import(db)
    profile.call_count = 5
    db.flush()
    claims.start(db, owner, profile.id)
    other = person(db, a_phone())
    claims.start(db, other, profile.id)
    claim = claim_rows(db, profile.id)[0]
    profile_id, admin = profile.id, admin_user(db)
    source_url, source_phone = profile.source_url, profile.source_phone
    assert source_url is not None and source_phone is not None
    blocklist = db.scalar(select(func.count()).select_from(ImportBlocklist))
    claims.approve(db, admin, claim.id, duplicate=True, note=None)
    db.expire_all()
    assert db.get(MasterProfile, profile_id) is None
    assert db.get(MasterProfile, own.id).call_count == 7  # type: ignore[union-attr]
    assert claim_rows(db, profile_id) == []  # gone with the profile
    # R-030: the listing's URL and phone are blocklisted (the person is on the site).
    assert db.scalar(select(func.count()).select_from(ImportBlocklist)) == blocklist + 2  # type: ignore[operator]
    hashes = set(db.scalars(select(ImportBlocklist.value_sha256)))
    assert imports.blocklist_hmac("source_url", source_url) in hashes
    assert imports.blocklist_hmac("phone", source_phone) in hashes
    acts = logged(db)
    assert ("approve_claim_duplicate", admin.id, "profile_claim") in acts
    assert ("delete_profile", admin.id, "master_profile") in acts
    results = {(p["user_id"], p["result"]) for p in jobs_of(db, "claim_result")}
    assert results == {(owner.id, "merged"), (other.id, "rejected")}


def _merged(db: Session) -> tuple[User, str, str]:
    """A user with a real profile whose claim on an import was approved as a duplicate; the
    import's source URL and phone (the user's verified phone differs)."""
    owner, _ = fs.master(db, cities=("dushanbe",))
    profile, phone = an_import(db)
    url = profile.source_url
    assert url is not None and owner.phone != phone
    claims.start(db, owner, profile.id)
    [claim] = claim_rows(db, profile.id)
    claims.approve(db, admin_user(db), claim.id, duplicate=True)
    db.flush()
    return owner, url, phone


def _preview(db: Session, *lines: str) -> list[tuple[str, str | None]]:
    batch = imports.preview(db, admin_user(db), "again.csv", csv_bytes(*lines))
    return [
        (r.status, r.error_code)
        for r in db.scalars(
            select(ImportRow).where(ImportRow.batch_id == batch.id).order_by(ImportRow.id)
        )
    ]


def test_a_merged_listing_is_never_imported_again(db: Session) -> None:
    """Review I2: the same URL or the same phone in a later import is refused."""
    _, url, phone = _merged(db)
    assert _preview(db, line(url=url), line(phone=phone)) == [("blocked", "blocklist")] * 2


def test_a_merged_listing_stays_blocked_after_the_account_is_deleted(db: Session) -> None:
    from app.services import accounts
    from app.services.storage import get_storage as storage

    owner, url, phone = _merged(db)
    accounts.delete_account(db, storage(), owner)
    db.flush()
    assert _preview(db, line(url=url), line(phone=phone)) == [("blocked", "blocklist")] * 2


def test_a_merge_fails_closed_without_the_blocklist_secret(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.config import get_settings

    owner, _ = fs.master(db, cities=("dushanbe",))
    profile, _ = an_import(db)
    claims.start(db, owner, profile.id)
    [claim] = claim_rows(db, profile.id)
    admin = admin_user(db)
    monkeypatch.setenv("BLOCKLIST_SECRET", "")
    get_settings.cache_clear()
    with pytest.raises(ClaimError) as exc:
        claims.approve(db, admin, claim.id, duplicate=True)
    assert exc.value.code == "no_secret"
    assert fresh(db, profile).id == profile.id
    assert claim_rows(db, profile.id)[0].status == "pending"


def test_duplicate_needs_an_own_profile(db: Session) -> None:
    _, _, _, claim = a_pending(db)
    with pytest.raises(ClaimError) as exc:
        claims.approve(db, admin_user(db), claim.id, duplicate=True)
    assert exc.value.code == "no_profile"


def test_admin_approve_deletes_a_disposable_draft_first(db: Session) -> None:
    profile, _, user, claim = a_pending(db)
    draft = draft_of(db, user)
    draft_id = draft.id
    claims.approve(db, admin_user(db), claim.id, duplicate=False)
    db.expire_all()
    assert db.get(MasterProfile, draft_id) is None
    assert fresh(db, profile).user_id == user.id


@pytest.mark.parametrize("duplicate", [False, True])
def test_admin_cannot_approve_while_the_profile_is_hidden(db: Session, duplicate: bool) -> None:
    profile, _, _, claim = a_pending(db)
    admin = admin_user(db)
    moderation.hide_profile(db, admin, profile.id)
    with pytest.raises(ClaimError) as exc:
        claims.approve(db, admin, claim.id, duplicate=duplicate)
    assert exc.value.code == "hidden"
    assert fresh(db, profile).user_id is None


def test_admin_cannot_approve_for_a_blocked_user(db: Session) -> None:
    profile, phone, user, claim = a_pending(db)
    user.blocked_at = utcnow()
    db.flush()
    with pytest.raises(ClaimError) as exc:
        claims.approve(db, admin_user(db), claim.id, duplicate=False)
    assert exc.value.code == "inactive"
    untouched(db, profile, phone)


def test_reject_keeps_the_profile_and_tells_the_user(db: Session) -> None:
    profile, phone, user, claim = a_pending(db)
    admin = admin_user(db)
    claims.reject(db, admin, claim.id, "не похоже")
    [row] = claim_rows(db, profile.id)
    assert (row.status, row.resolved_by_id, row.resolution_note) == (
        "rejected",
        admin.id,
        "не похоже",
    )
    untouched(db, profile, phone)
    assert ("reject_claim", admin.id, "profile_claim") in logged(db)
    assert jobs_of(db, "claim_result") == [
        {"claim_id": claim.id, "user_id": user.id, "result": "rejected"}
    ]


def test_a_decided_claim_is_stale(db: Session) -> None:
    _, _, _, claim = a_pending(db)
    admin = admin_user(db)
    claims.reject(db, admin, claim.id)
    for decide in (
        lambda: claims.approve(db, admin, claim.id, duplicate=False),
        lambda: claims.approve(db, admin, claim.id, duplicate=True),
        lambda: claims.reject(db, admin, claim.id),
    ):
        with pytest.raises(ClaimError) as exc:
            decide()
        assert exc.value.code == "stale"


def test_a_missing_claim_is_not_found_and_a_bad_note_is_refused(db: Session) -> None:
    admin = admin_user(db)
    with pytest.raises(ClaimError) as exc:
        claims.approve(db, admin, 2**62, duplicate=False)
    assert exc.value.code == "not_found"
    _, _, _, claim = a_pending(db)
    with pytest.raises(ClaimError) as exc:
        claims.reject(db, admin, claim.id, "a\x00b")
    assert exc.value.code == "bad_input"


def test_the_admin_list_shows_both_phones_source_and_account_age(db: Session) -> None:
    db.execute(delete(ProfileClaim).where(ProfileClaim.status == "pending"))
    profile, phone, user, claim = a_pending(db)
    [row] = claims.pending_claims(db).items
    assert (row.id, row.source_phone, row.user_phone) == (claim.id, phone, user.phone)
    assert row.source_url == profile.source_url and row.phones_match is False
    assert row.account_age_days == 0 and row.own_profile_id is None


# --- notifications ----------------------------------------------------------------------------


def test_claim_result_reaches_the_user_without_private_data(
    db: Session, tg: FakeTelegram, mail: Mailbox
) -> None:
    profile, phone = an_import(db)
    user = reachable(person(db, phone))
    db.flush()
    claims.start(db, user, profile.id)
    [payload] = jobs_of(db, "claim_result")
    notifications.fan_out_claim_result(db, payload)
    sends = [j.payload for j in db.scalars(select(Job).where(Job.kind == NOTIFY))]
    assert sorted(p["channel"] for p in sends if p["event"] == "claim_result") == [
        "email",
        "telegram",
    ]
    for p in sends:
        notifications.handle_notify(db, p)
    assert len(tg.sent) == 1 and len(mail.sent) == 1
    text = tg.sent[0][1]["text"] + mail.sent[0].body
    assert "Профиль ваш" in text and "/master/edit" in text
    assert phone not in text and phone[4:] not in text
    assert profile.display_name not in text


def test_claim_result_is_dropped_for_a_blocked_user_or_an_opt_out(
    db: Session, tg: FakeTelegram, mail: Mailbox
) -> None:
    _, _, user, claim = a_pending(db)
    reachable(user)
    claims.reject(db, admin_user(db), claim.id)
    [payload] = jobs_of(db, "claim_result")
    notifications.save_prefs(db, user.id, {("claim_result", "email")})
    notifications.fan_out_claim_result(db, payload)
    sends = [j.payload for j in db.scalars(select(Job).where(Job.kind == NOTIFY))]
    assert [p["channel"] for p in sends if p["event"] == "claim_result"] == ["email"]
    user.blocked_at = utcnow()
    db.flush()
    for p in sends:
        notifications.handle_notify(db, p)
    assert tg.sent == [] and mail.sent == []


def test_a_pending_claim_alerts_admins_until_it_is_decided(
    db: Session, tg: FakeTelegram, mail: Mailbox
) -> None:
    db.execute(delete(Job))
    db.execute(User.__table__.update().where(User.is_admin.is_(True)).values(is_admin=False))
    admin = reachable(make_admin(db), email=False)
    _, _, _, claim = a_pending(db)
    [payload] = jobs_of(db, "admin_alert")
    notifications.fan_out_admin_alert(db, payload)
    [send] = [j.payload for j in db.scalars(select(Job).where(Job.kind == NOTIFY))]
    assert send["claim_id"] == claim.id and send["user_id"] == admin.id
    notifications.handle_notify(db, send)
    [(_, sent)] = tg.sent
    assert "/admin/claims" in sent["text"] and claim.phone not in sent["text"]
    claims.reject(db, admin, claim.id)
    tg.sent.clear()
    notifications.handle_notify(db, send)
    assert tg.sent == []


# --- a pending removal request, a lost phone, a wrong-number complaint ------------------------


def removal_then_unhide(db: Session, profile: MasterProfile) -> None:
    """A pending "Remove my data" request on a profile an admin has shown again meanwhile."""
    from app.services import imports

    ip = f"198.51.100.{uuid.uuid4().int % 250 + 1}"
    imports.request_removal(db, profile.slug, ip=ip, contact=None, message=None)
    moderation.unhide_profile(db, admin_user(db), profile.id)
    assert fresh(db, profile).hidden_at is None


def test_a_pending_removal_blocks_the_claim_even_when_unhidden(db: Session) -> None:
    profile, phone = an_import(db)
    removal_then_unhide(db, profile)
    with pytest.raises(ClaimError) as exc:
        claims.start(db, person(db, phone), profile.id)
    assert exc.value.code == "removal_pending"
    untouched(db, profile, phone)
    assert claim_rows(db, profile.id) == []


@pytest.mark.parametrize("duplicate", [False, True])
def test_a_pending_removal_blocks_the_admin_approve(db: Session, duplicate: bool) -> None:
    owner, _ = fs.master(db, cities=("dushanbe",))
    profile, phone = an_import(db)
    user = owner if duplicate else person(db, a_phone())
    claims.start(db, user, profile.id)
    [claim] = claim_rows(db, profile.id)
    removal_then_unhide(db, profile)
    with pytest.raises(ClaimError) as exc:
        claims.approve(db, admin_user(db), claim.id, duplicate=duplicate)
    assert exc.value.code == "removal_pending"
    untouched(db, profile, phone)


@pytest.mark.parametrize("duplicate", [False, True])
def test_admin_approve_refuses_a_claimant_without_a_verified_phone(
    db: Session, duplicate: bool
) -> None:
    owner, _ = fs.master(db, cities=("dushanbe",))
    profile, phone = an_import(db)
    user = owner if duplicate else person(db, a_phone())
    claims.start(db, user, profile.id)
    [claim] = claim_rows(db, profile.id)
    user.phone_verified_at = None
    db.flush()
    with pytest.raises(ClaimError) as exc:
        claims.approve(db, admin_user(db), claim.id, duplicate=duplicate)
    assert exc.value.code == "phone_unverified"
    untouched(db, profile, phone)
    assert claim_rows(db, profile.id)[0].status == "pending"


def test_a_wrong_number_after_a_claim_does_not_hide_the_owned_profile(db: Session) -> None:
    from app.services import complaints
    from app.services.complaints import ComplaintError

    profile, phone = an_import(db)
    owner = person(db, phone)
    claims.start(db, owner, profile.id)
    with pytest.raises(ComplaintError) as exc:
        complaints.file(db, person(db), "master_profile", profile.id, "wrong_number", None)
    assert exc.value.code == "wrong_number"
    p = fresh(db, profile)
    assert p.hidden_at is None and p.user_id == owner.id


# --- races: two real sessions -----------------------------------------------------------------


@pytest.fixture
def committed():  # type: ignore[no-untyped-def]
    """An imported profile, its phone's owner (A) and a pending claim by B, committed for real;
    everything removed afterwards."""
    from app.core.db import get_sessionmaker

    factory = get_sessionmaker()
    with factory() as s:
        profile, phone = an_import(s)
        a = person(s, phone)
        b = person(s, a_phone())
        claims.start(s, b, profile.id)
        [claim] = claim_rows(s, profile.id)
        admin = admin_user(s)
        s.commit()
        ids = {"profile": profile.id, "a": a.id, "b": b.id, "claim": claim.id, "admin": admin.id}
        ids["batch_admin"] = s.scalar(
            select(ImportBatch.admin_id)
            .join(ImportRow, ImportRow.batch_id == ImportBatch.id)
            .where(ImportRow.master_id == profile.id)
        )
    yield factory, ids
    with factory() as s:
        users = [ids["a"], ids["b"], ids["admin"], ids["batch_admin"]]
        claim_ids = list(s.scalars(select(ProfileClaim.id).where(ProfileClaim.user_id.in_(users))))
        s.execute(delete(Job).where(Job.payload["claim_id"].as_integer().in_(claim_ids)))
        s.execute(delete(ProfileClaim).where(ProfileClaim.id.in_(claim_ids)))
        s.execute(
            delete(AdminAction).where(
                AdminAction.admin_id.in_(users)
                | (
                    (AdminAction.target_type == "profile_claim")
                    & AdminAction.target_id.in_(claim_ids)
                )
                | (
                    (AdminAction.target_type == "master_profile")
                    & (AdminAction.target_id == ids["profile"])
                )
            )
        )
        s.execute(delete(MasterProfile).where(MasterProfile.id == ids["profile"]))
        s.execute(delete(ImportBatch).where(ImportBatch.admin_id == ids["batch_admin"]))
        from app.core.security import hash_token

        s.execute(
            delete(RateLimit).where(
                RateLimit.key_hash.in_([hash_token(f"claim:{u}") for u in users])
            )
        )
        s.execute(delete(User).where(User.id.in_(users)))
        s.commit()


def _in_thread(factory, run) -> tuple[threading.Thread, list[str]]:  # type: ignore[no-untyped-def]
    out: list[str] = []

    def body() -> None:
        try:
            with factory() as s:
                out.append(run(s))
                s.commit()
        except ClaimError as exc:
            out.append(exc.code)
        except Exception as exc:
            out.append(type(exc).__name__)

    t = threading.Thread(target=body)
    t.start()
    return t, out


def test_the_phone_owner_waits_for_an_admin_approve_in_flight(committed) -> None:  # type: ignore[no-untyped-def]
    factory, ids = committed
    deciding = factory()
    try:
        admin = deciding.get(User, ids["admin"])
        claims.approve(deciding, admin, ids["claim"], duplicate=False)
        t, out = _in_thread(
            factory, lambda s: claims.start(s, s.get(User, ids["a"]), ids["profile"]).kind
        )
        t.join(timeout=1)
        assert t.is_alive()  # waits on the import lock the approve holds
        deciding.commit()
        t.join(timeout=30)
        assert out == ["claimed"]  # one winner: B; no deadlock, no 500
    finally:
        deciding.close()
    with factory() as s:
        assert s.get(MasterProfile, ids["profile"]).user_id == ids["b"]  # type: ignore[union-attr]


def test_an_admin_approve_waits_for_the_phone_owner_in_flight(committed) -> None:  # type: ignore[no-untyped-def]
    factory, ids = committed
    claiming = factory()
    try:
        assert claims.start(claiming, claiming.get(User, ids["a"]), ids["profile"]).kind == (
            "approved"
        )
        t, out = _in_thread(
            factory,
            lambda s: (
                claims.approve(s, s.get(User, ids["admin"]), ids["claim"], duplicate=False).kind
            ),
        )
        t.join(timeout=1)
        assert t.is_alive()
        claiming.commit()
        t.join(timeout=30)
        assert out == ["stale"]  # B's claim was rejected by A's transfer
    finally:
        claiming.close()
    with factory() as s:
        assert s.get(MasterProfile, ids["profile"]).user_id == ids["a"]  # type: ignore[union-attr]
        claim = s.get(ProfileClaim, ids["claim"])
        assert claim is not None and claim.status == "rejected"


def test_a_wrong_number_waits_for_a_claim_in_flight_and_hides_nothing(committed) -> None:  # type: ignore[no-untyped-def]
    """M3: the complaint takes the import lock first, so it waits for the claim and then sees
    an owned profile: no deadlock, no hide of the new owner's profile."""
    from app.services import complaints
    from app.services.complaints import ComplaintError

    factory, ids = committed
    claiming = factory()
    out: list[str] = []

    def file_complaint() -> None:
        try:
            with factory() as s:
                complaints.file(
                    s, s.get(User, ids["b"]), "master_profile", ids["profile"], "wrong_number", None
                )
                s.commit()
            out.append("ok")
        except ComplaintError as exc:
            out.append(exc.code)
        except Exception as exc:
            out.append(type(exc).__name__)

    try:
        assert claims.start(claiming, claiming.get(User, ids["a"]), ids["profile"]).kind == (
            "approved"
        )
        t = threading.Thread(target=file_complaint)
        t.start()
        t.join(timeout=1)
        assert t.is_alive()  # waits on the import lock the claim holds
        claiming.commit()
        t.join(timeout=30)
        assert out == ["wrong_number"]
    finally:
        claiming.close()
    with factory() as s:
        profile = s.get(MasterProfile, ids["profile"])
        assert profile is not None and profile.user_id == ids["a"] and profile.hidden_at is None


# --- web: the user's pages --------------------------------------------------------------------


def as_user(web: TestClient, db: Session, user: User) -> User:
    web.cookies.delete(SITE_COOKIE)
    web.cookies.set(SITE_COOKIE, auth.open_session(db, user))
    db.commit()  # a savepoint
    return user


def test_the_profile_page_links_to_the_claim(web: TestClient, db: Session) -> None:
    profile, _ = an_import(db)
    html = web.get(f"/m/{profile.slug}").text
    assert f'href="/m/{profile.slug}/claim"' in html and "Это я" in html


def test_a_guest_goes_to_sign_in_and_back(web: TestClient, db: Session) -> None:
    profile, phone = an_import(db)
    r = web.get(f"/m/{profile.slug}/claim")
    assert r.status_code == 303
    assert r.headers["location"] == f"/signin?next=/m/{profile.slug}/claim"
    r = web.post(f"/m/{profile.slug}/claim", data=form())
    assert r.status_code == 303 and r.headers["location"].startswith("/signin")
    untouched(db, profile, phone)


def test_a_post_without_csrf_is_refused(web: TestClient, db: Session) -> None:
    profile, phone = an_import(db)
    as_user(web, db, person(db, phone))
    r = web.post(f"/m/{profile.slug}/claim", data={})
    assert r.status_code == 403
    untouched(db, profile, phone)


def test_without_a_phone_the_page_sends_to_the_bot(web: TestClient, db: Session) -> None:
    profile, _ = an_import(db)
    as_user(web, db, person(db))
    r = web.get(f"/m/{profile.slug}/claim")
    assert r.status_code == 200 and 'id="claim-need-phone"' in r.text
    assert r.headers["x-robots-tag"] == "noindex, nofollow"
    assert f'action="/m/{profile.slug}/claim"' not in r.text
    assert profile.source_phone not in r.text  # type: ignore[operator]


def test_a_match_on_the_page_hands_over_and_shows_the_calls(web: TestClient, db: Session) -> None:
    profile, phone = an_import(db)
    profile.call_count = 3
    db.flush()
    user = as_user(web, db, person(db, phone))
    page = web.get(f"/m/{profile.slug}/claim").text
    assert f'action="/m/{profile.slug}/claim"' in page
    r = web.post(f"/m/{profile.slug}/claim", data=form())
    assert r.status_code == 303 and r.headers["location"] == f"/m/{profile.slug}/claim"
    page = web.get(f"/m/{profile.slug}/claim").text
    assert "Профиль ваш" in page and "звонили 3 раз" in page and 'href="/master/edit"' in page
    assert fresh(db, profile).user_id == user.id


def test_a_transfer_on_the_page_rotates_the_session_and_keeps_the_sign_in_time(
    web: TestClient, db: Session
) -> None:
    """Review M1: becoming the owner of a profile is a privilege change (R-011)."""
    from datetime import timedelta

    from sqlalchemy import text

    from app.core.security import hash_token
    from app.models import AuthSession

    profile, phone = an_import(db)
    user = as_user(web, db, person(db, phone))
    old = web.cookies.get(SITE_COOKIE)
    assert old is not None
    signed_in = utcnow() - timedelta(hours=1)
    db.execute(
        text("UPDATE auth_sessions SET created_at = :t WHERE user_id = :u"),
        {"t": signed_in, "u": user.id},
    )
    db.commit()
    r = web.post(f"/m/{profile.slug}/claim", data=form())
    assert r.status_code == 303 and fresh(db, profile).user_id == user.id
    assert "mc_session=" in r.headers["set-cookie"] and "mc_csrf=" in r.headers["set-cookie"]
    rotated = r.headers["set-cookie"].split("mc_session=")[1].split(";")[0]
    assert rotated and rotated != old
    db.expire_all()
    by_hash = {
        s.token_hash: s
        for s in db.scalars(select(AuthSession).where(AuthSession.user_id == user.id))
    }
    assert hash_token(old) not in by_hash  # the old session ID is useless now
    new = by_hash[hash_token(rotated)]
    assert abs((new.created_at - signed_in).total_seconds()) < 1  # not made fresh


def test_a_pending_claim_on_the_page_keeps_the_session(web: TestClient, db: Session) -> None:
    profile, _ = an_import(db)
    as_user(web, db, person(db, a_phone()))
    r = web.post(f"/m/{profile.slug}/claim", data=form())
    assert r.status_code == 303 and "mc_session=" not in r.headers.get("set-cookie", "")


def test_a_mismatch_on_the_page_says_the_admin_will_check(web: TestClient, db: Session) -> None:
    profile, phone = an_import(db)
    as_user(web, db, person(db, a_phone()))
    web.post(f"/m/{profile.slug}/claim", data=form())
    page = web.get(f"/m/{profile.slug}/claim").text
    assert 'id="claim-pending"' in page and "администратор" in page
    untouched(db, profile, phone)


def test_someone_else_cannot_open_the_claim_of_a_taken_profile(
    web: TestClient, db: Session
) -> None:
    profile, phone = an_import(db)
    claims.start(db, person(db, phone), profile.id)
    db.commit()
    as_user(web, db, person(db, a_phone()))
    assert web.get(f"/m/{profile.slug}/claim").status_code == 404
    r = web.post(f"/m/{profile.slug}/claim", data=form())
    assert r.status_code == 409 and "Этот профиль уже подтверждён" in r.text  # M2: in words
    assert 'action="/m/' not in r.text


def test_a_refused_claim_on_a_hidden_profile_says_why_without_the_name(
    web: TestClient, db: Session
) -> None:
    profile, phone = an_import(db)
    as_user(web, db, person(db, phone))
    moderation.hide_profile(db, admin_user(db), profile.id)
    db.commit()
    r = web.post(f"/m/{profile.slug}/claim", data=form())
    assert r.status_code == 409 and "Профиль сейчас скрыт" in r.text
    assert profile.display_name not in r.text
    assert r.headers["x-robots-tag"] == "noindex, nofollow"
    untouched(db, profile, phone)


def test_a_refused_claim_on_a_real_masters_profile_stays_404(web: TestClient, db: Session) -> None:
    _, profile = fs.master(db, cities=("dushanbe",))
    as_user(web, db, person(db, a_phone()))
    assert web.post(f"/m/{profile.slug}/claim", data=form()).status_code == 404


def test_a_profile_made_meanwhile_is_told_in_its_own_words(
    web: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M1: the user's own profile appears between the check and the transfer (outside the import
    lock); the unique index refuses, and the user is not told an admin will look at it."""
    owner, own = fs.master(db, cities=("dushanbe",))
    profile, _ = an_import(db)
    profile.source_phone = owner.phone
    db.flush()
    as_user(web, db, owner)
    monkeypatch.setattr(claims, "_own_profile", lambda db, user: None)  # the check saw none
    r = web.post(f"/m/{profile.slug}/claim", data=form())
    assert r.status_code == 409
    assert "откройте его или попробуйте снова" in r.text
    assert "Заявку проверит администратор" not in r.text and 'id="claim-pending"' not in r.text
    assert claim_rows(db, profile.id) == []  # no pending claim was left behind
    assert fresh(db, profile).user_id is None and fresh(db, own).user_id == owner.id


def test_the_draft_avatar_file_is_deleted_after_the_commit(web: TestClient, db: Session) -> None:
    profile, phone = an_import(db)
    user = person(db, phone)
    draft = draft_of(db, user)
    key = new_key("a")
    get_storage().put(key, b"RIFF....WEBP", "image/webp")
    draft.avatar_key = key
    db.flush()
    as_user(web, db, user)
    assert web.post(f"/m/{profile.slug}/claim", data=form()).status_code == 303
    assert not get_storage().path(key).exists()  # type: ignore[attr-defined]


# --- web: the admin screen --------------------------------------------------------------------


@pytest.fixture
def admin_web(web: TestClient, db: Session) -> User:
    user = make_admin(db)
    web.cookies.set(ADMIN_COOKIE, auth.open_session(db, user, kind="admin"))
    db.commit()
    return user


def test_the_admin_screen_warns_about_a_lost_phone_and_refuses(
    web: TestClient, db: Session, admin_web: User
) -> None:
    profile, phone, user, claim = a_pending(db)
    user.phone_verified_at = None
    db.commit()
    html = web.get("/admin/claims").text
    assert 'data-warning="phone"' in html and "больше не подтверждён" in html
    r = web.post(f"/admin/claims/{claim.id}/approve", data=form(note=""))
    assert r.status_code == 409 and "больше не подтверждён" in r.text
    untouched(db, profile, phone)


def test_the_admin_screen_shows_the_claim(web: TestClient, db: Session, admin_web: User) -> None:
    profile, phone, user, claim = a_pending(db)
    db.commit()
    html = web.get("/admin/claims").text
    assert f'id="claim-{claim.id}"' in html
    assert phone in html and user.phone in html  # type: ignore[operator]
    assert profile.source_url in html  # type: ignore[operator]
    assert "Номера не совпадают" in html


def test_the_admin_approves_and_a_second_click_is_stale(
    web: TestClient, db: Session, admin_web: User
) -> None:
    profile, _, user, claim = a_pending(db)
    db.commit()
    r = web.post(f"/admin/claims/{claim.id}/approve", data=form(note=""))
    assert r.status_code == 303 and r.headers["location"] == "/admin/claims?done=claim_approved"
    assert fresh(db, profile).user_id == user.id
    r = web.post(f"/admin/claims/{claim.id}/reject", data=form(note=""))
    assert r.status_code == 409 and "Это уже сделано" in r.text


def test_the_admin_rejects_and_a_missing_claim_is_no_longer_pending(
    web: TestClient, db: Session, admin_web: User
) -> None:
    profile, phone, _, claim = a_pending(db)
    db.commit()
    r = web.post(f"/admin/claims/{claim.id}/reject", data=form(note="нет"))
    assert r.status_code == 303 and r.headers["location"].endswith("done=claim_rejected")
    untouched(db, profile, phone)
    r = web.post("/admin/claims/999999999/reject", data=form())
    assert r.status_code == 409 and "Это уже сделано" in r.text


@pytest.mark.parametrize("action", ["approve", "approve-duplicate", "reject"])
def test_a_decision_after_the_claimant_deleted_the_account_is_a_friendly_409(
    web: TestClient, db: Session, admin_web: User, action: str
) -> None:
    """Review M2: the admin had the list open while the claimant deleted their account (which
    deletes their claims): the list comes back with "no longer pending", not a bare 404."""
    from app.services import accounts

    profile, phone, user, claim = a_pending(db)
    accounts.delete_account(db, get_storage(), user)
    db.commit()
    r = web.post(f"/admin/claims/{claim.id}/{action}", data=form(note=""))
    assert r.status_code == 409 and "Это уже сделано" in r.text
    assert 'role="alert"' in r.text and f'id="claim-{claim.id}"' not in r.text  # the list
    untouched(db, profile, phone)


def test_a_site_user_cannot_reach_the_admin_claims(web: TestClient, db: Session) -> None:
    _, _, _, claim = a_pending(db)
    as_user(web, db, person(db))
    assert web.get("/admin/claims").status_code == 404
    assert web.post(f"/admin/claims/{claim.id}/approve", data=form()).status_code == 404
    assert db.get(ProfileClaim, claim.id).status == "pending"  # type: ignore[union-attr]
