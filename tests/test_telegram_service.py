from datetime import timedelta

import pytest
from sqlalchemy import delete, func, select, update

from app.core.time import utcnow
from app.models.auth import AuthToken, TelegramLinkConfirm, TelegramSignin
from app.models.user import User
from app.services import auth, telegram
from app.services.auth import Outcome
from app.services.telegram import (
    bot_lang,
    issue_signin,
    mask_account,
    normalize_phone,
    sign_in_with_telegram,
    signin_preview,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("992901234567", "+992901234567"),
        ("+992 90 123-45-67", "+992901234567"),
        ("123", None),
        ("0901234567", None),
        ("+0901234567", None),
        ("", None),
        ("   ", None),
        ("+992 90 abc 4567", None),
        ("tel:992901234567", None),
    ],
)
def test_normalize_phone(raw, expected):
    assert normalize_phone(raw) == expected


def test_mask_account_name_and_email():
    assert mask_account(User(name="Ана", email="ana@gmail.com")) == "А** · a**@gmail.com"


def test_mask_account_name_only():
    assert mask_account(User(name="Ана")) == "А**"


def test_mask_account_email_only():
    assert mask_account(User(email="ana@gmail.com")) == "a**@gmail.com"


def test_mask_account_nothing():
    assert mask_account(User()) == "—"
    assert mask_account(User(name="  ", email="")) == "—"


def test_mask_account_short_values():
    assert mask_account(User(name="А")) == "А**"
    assert mask_account(User(email="a@x.tj")) == "a**@x.tj"


def test_mask_account_strips_name():
    assert mask_account(User(name="  Ана ")) == "А**"


@pytest.mark.parametrize(
    ("user", "code", "expected"),
    [
        (None, "tg", "tg"),
        (None, "en", "ru"),
        (None, None, "ru"),
        (User(locale="tg"), "ru", "tg"),
        (User(locale="ru"), "tg", "ru"),
        (User(), "tg", "tg"),
    ],
)
def test_bot_lang(user, code, expected):
    assert bot_lang(user, code) == expected


# --- Sign-in service ---------------------------------------------------------------------


def _issue(db, telegram_id=777, first_name="Ана", language_code="tg"):
    return issue_signin(
        db, telegram_id=telegram_id, first_name=first_name, language_code=language_code
    )


def _user_count(db):
    return db.scalar(select(func.count()).select_from(User))


def test_signin_creates_an_account_without_email(db):
    raw = _issue(db)
    outcome, user = sign_in_with_telegram(db, ip="1.1.1.1", raw=raw, lang="ru")
    assert outcome is Outcome.OK
    assert user.telegram_id == 777
    assert user.email is None
    assert user.name == "Ана"
    assert user.locale == "tg"


def test_signin_first_sign_in_race_uses_the_existing_account(db, monkeypatch):
    # The unlocked lookup misses the account another request has just created: the insert hits
    # the unique index, and the re-select finds the account. No error, same user.
    existing = _web_user(db, telegram_id=777)
    raw = _issue(db)
    before = _user_count(db)
    real = telegram._lock_user
    calls = []

    def lock_once_blind(db_, telegram_id):
        calls.append(telegram_id)
        return None if len(calls) == 1 else real(db_, telegram_id)

    monkeypatch.setattr(telegram, "_lock_user", lock_once_blind)
    outcome, user = sign_in_with_telegram(db, ip="1.1.1.1", raw=raw, lang="ru")
    assert outcome is Outcome.OK
    assert user is existing
    assert len(calls) == 2
    assert _user_count(db) == before


def test_signin_uses_the_site_language_for_other_telegram_languages(db):
    raw = _issue(db, language_code="en")
    _, user = sign_in_with_telegram(db, ip="1.1.1.1", raw=raw, lang="ru")
    assert user.locale == "ru"


def test_signin_finds_the_existing_account_by_telegram_id(db):
    existing = User(email="a@b.tj", name="Old", telegram_id=777)
    db.add(existing)
    db.flush()
    before = _user_count(db)
    outcome, user = sign_in_with_telegram(db, ip="1.1.1.1", raw=_issue(db), lang="ru")
    assert outcome is Outcome.OK
    assert user.id == existing.id
    assert _user_count(db) == before


def test_signin_token_works_once(db):
    raw = _issue(db)
    assert sign_in_with_telegram(db, ip="1.1.1.1", raw=raw, lang="ru")[0] is Outcome.OK
    assert sign_in_with_telegram(db, ip="1.1.1.1", raw=raw, lang="ru") == (Outcome.BAD_LINK, None)


def test_signin_token_expires_after_10_minutes(db):
    assert telegram.SIGNIN_TTL.total_seconds() == 600
    raw = _issue(db)
    db.execute(update(TelegramSignin).values(expires_at=utcnow() - timedelta(seconds=1)))
    assert sign_in_with_telegram(db, ip="1.1.1.1", raw=raw, lang="ru") == (Outcome.BAD_LINK, None)
    assert signin_preview(db, raw) is None


def test_unknown_token_is_a_bad_link(db):
    assert sign_in_with_telegram(db, ip="1.1.1.1", raw="nope", lang="ru") == (
        Outcome.BAD_LINK,
        None,
    )


def test_preview_does_not_use_the_token(db):
    raw = _issue(db)
    assert signin_preview(db, raw).first_name == "Ана"
    assert signin_preview(db, raw).first_name == "Ана"
    assert sign_in_with_telegram(db, ip="1.1.1.1", raw=raw, lang="ru")[0] is Outcome.OK
    assert signin_preview(db, raw) is None


def test_blocked_account_gets_no_signin_link(db):
    db.add(User(name="B", telegram_id=777, blocked_at=utcnow()))
    db.flush()
    assert _issue(db) is None
    assert db.scalar(select(func.count()).select_from(TelegramSignin)) == 0


def test_account_blocked_after_the_link_was_issued_cannot_sign_in(db):
    user = User(name="B", telegram_id=777)
    db.add(user)
    db.flush()
    raw = _issue(db)
    user.blocked_at = utcnow()
    db.flush()
    assert sign_in_with_telegram(db, ip="1.1.1.1", raw=raw, lang="ru") == (Outcome.BAD_LINK, None)


def test_signin_links_are_limited_per_telegram_user(db):
    for _ in range(5):
        assert _issue(db) is not None
    assert _issue(db) is None
    assert _issue(db, telegram_id=778) is not None


def test_signin_attempts_are_limited_per_ip(db):
    for _ in range(30):
        sign_in_with_telegram(db, ip="9.9.9.9", raw="nope", lang="ru")
    raw = _issue(db)
    assert sign_in_with_telegram(db, ip="9.9.9.9", raw=raw, lang="ru") == (
        Outcome.RATE_LIMITED,
        None,
    )


def test_new_user_name_is_trimmed_and_empty_becomes_none(db):
    _, user = sign_in_with_telegram(
        db, ip="1.1.1.1", raw=_issue(db, first_name="  " + "я" * 100), lang="ru"
    )
    assert user.name == "я" * 80
    _, other = sign_in_with_telegram(
        db, ip="1.1.1.1", raw=_issue(db, telegram_id=5, first_name="   "), lang="ru"
    )
    assert other.name is None


def test_used_or_expired_token_creates_no_account(db):
    used = _issue(db, telegram_id=801)
    sign_in_with_telegram(db, ip="1.1.1.1", raw=used, lang="ru")
    expired = _issue(db, telegram_id=802)
    db.execute(
        update(TelegramSignin)
        .where(TelegramSignin.telegram_id == 802)
        .values(expires_at=utcnow() - timedelta(seconds=1))
    )
    db.execute(delete(User).where(User.telegram_id == 801))
    before = _user_count(db)
    assert sign_in_with_telegram(db, ip="1.1.1.1", raw=used, lang="ru")[0] is Outcome.BAD_LINK
    assert sign_in_with_telegram(db, ip="1.1.1.1", raw=expired, lang="ru")[0] is Outcome.BAD_LINK
    assert _user_count(db) == before


def test_long_language_code_is_truncated(db):
    raw = _issue(db, language_code="x" * 20)
    assert raw is not None
    stored = db.scalar(select(TelegramSignin.language_code))
    assert stored == "x" * 8


def test_unknown_site_language_falls_back_to_ru(db):
    _, user = sign_in_with_telegram(db, ip="1.1.1.1", raw=_issue(db, language_code="en"), lang="xx")
    assert user.locale == "ru"


# --- Linking and phone service -----------------------------------------------------------


def _web_user(db, **kw):
    user = User(email=kw.pop("email", "a@b.tj"), name="Ана", **kw)
    db.add(user)
    db.flush()
    return user


def _link_token_id(db, user):
    raw = telegram.issue_link(db, user)
    preview = telegram.link_preview(db, raw)
    return raw, preview.token_id


# --- Linking: the bot's "Yes" sends a code; the owner types it on the site (A7, review I1) --


def _confirm(db, user, telegram_id=777):
    """Link started by `user` on the site, then "Yes" in the bot by `telegram_id`.
    Returns (raw link token, code)."""
    raw, token_id = _link_token_id(db, user)
    outcome, code = telegram.issue_link_confirm(db, token_id=token_id, telegram_id=telegram_id)
    assert outcome is Outcome.OK
    return raw, code


def _finish(db, user, raw, code, ip="9.9.9.9"):
    return telegram.finish_link(db, user=user, link_raw=raw, code=code, ip=ip)


def _wrong(code):
    return f"{(int(code) + 1) % 10**8:08d}"


def _link_used(db, user):
    return db.scalar(
        select(AuthToken.used_at).where(
            AuthToken.user_id == user.id, AuthToken.purpose == "tg_link"
        )
    )


def test_bot_yes_links_nothing_and_returns_an_8_digit_code(db):
    user = _web_user(db)
    raw, token_id = _link_token_id(db, user)
    assert telegram.link_preview(db, raw).account == "А** · a**@b.tj"
    outcome, code = telegram.issue_link_confirm(db, token_id=token_id, telegram_id=777)
    assert outcome is Outcome.OK
    assert len(code) == 8 and code.isdigit()
    assert user.telegram_id is None
    assert _link_used(db, user) is None  # the site step spends it
    row = db.scalar(select(TelegramLinkConfirm))
    assert code not in row.code_hash and len(row.code_hash) == 64  # stored hashed
    assert (row.telegram_id, row.link_token_id) == (777, token_id)


def test_code_hash_is_bound_to_link_token_and_telegram_id():
    assert telegram._code_hash(1, 777, "12345678") != telegram._code_hash(2, 777, "12345678")
    assert telegram._code_hash(1, 777, "12345678") != telegram._code_hash(1, 778, "12345678")


def test_normalize_link_code():
    assert telegram.normalize_link_code(" 1234 5678 ") == "12345678"
    assert telegram.normalize_link_code("1234-5678") == "12345678"
    for bad in ("", "1234567", "123456789", "abcdefgh", "١٢٣٤٥٦٧٨"):
        assert telegram.normalize_link_code(bad) is None


def test_owner_finishes_the_link_with_the_code(db):
    user = _web_user(db)
    raw, code = _confirm(db, user)
    assert _finish(db, user, raw, code) is Outcome.OK
    assert user.telegram_id == 777
    assert _link_used(db, user) is not None


def test_owner_can_verify_the_phone_in_the_bot_after_linking(db):
    """Review test gap 2: after the site link, `/start phone` verifies on the owner's account."""
    user = _web_user(db)
    raw, code = _confirm(db, user)
    assert _finish(db, user, raw, code) is Outcome.OK
    assert _verify(db, telegram_id=777, contact=777) is Outcome.OK
    assert user.phone == "+992901234567" and user.phone_verified_at is not None


def test_victim_taps_yes_but_the_attackers_session_cannot_finish_without_the_code(db):
    """The phishing scenario (audit-1 I2): the attacker sends their `link_` URL, the victim taps
    "Yes". The code goes to the victim's own chat; the attacker's session (which owns the link
    token) only has guesses, and five wrong ones burn the link token."""
    attacker = _web_user(db, email="a@b.tj")
    raw, code = _confirm(db, attacker, telegram_id=777)  # code: in the victim's Telegram
    for _ in range(telegram.LINK_CODE_MAX_WRONG - 1):
        assert _finish(db, attacker, raw, _wrong(code)) is Outcome.WRONG_CODE
    assert _finish(db, attacker, raw, _wrong(code)) is Outcome.CODE_LOCKED
    assert _link_used(db, attacker) is not None  # burned
    # Even the right code is useless now.
    assert _finish(db, attacker, raw, code) is Outcome.BAD_LINK
    assert attacker.telegram_id is None
    assert telegram.link_in_progress(db, 777) is False
    assert _verify(db, telegram_id=777, contact=777) is Outcome.NOT_LINKED


def test_a_new_yes_does_not_reset_the_wrong_code_count(db):
    attacker = _web_user(db)
    raw, token_id = _link_token_id(db, attacker)
    for _ in range(telegram.LINK_CODE_MAX_WRONG - 1):
        _, code = telegram.issue_link_confirm(db, token_id=token_id, telegram_id=777)
        assert _finish(db, attacker, raw, _wrong(code)) is Outcome.WRONG_CODE
    _, code = telegram.issue_link_confirm(db, token_id=token_id, telegram_id=777)
    assert _finish(db, attacker, raw, _wrong(code)) is Outcome.CODE_LOCKED


def test_a_typo_that_is_not_a_code_is_not_counted(db):
    user = _web_user(db)
    raw, code = _confirm(db, user)
    for _ in range(10):
        assert _finish(db, user, raw, "12ab") is Outcome.WRONG_CODE
    assert _finish(db, user, raw, code) is Outcome.OK


def test_the_code_must_be_typed_in_the_session_that_owns_the_link(db):
    owner = _web_user(db, email="a@b.tj")
    other = _web_user(db, email="v@b.tj")
    raw, code = _confirm(db, owner)
    assert _finish(db, other, raw, code) is Outcome.WRONG_ACCOUNT
    assert other.telegram_id is None
    assert _finish(db, owner, raw, code) is Outcome.OK  # nothing burned for the owner


def test_replayed_code_is_a_bad_link(db):
    user = _web_user(db)
    raw, code = _confirm(db, user)
    assert _finish(db, user, raw, code) is Outcome.OK
    assert _finish(db, user, raw, code) is Outcome.BAD_LINK


def test_expired_code_is_refused_and_a_new_yes_gives_a_new_one(db):
    user = _web_user(db)
    raw, token_id = _link_token_id(db, user)
    _, code = telegram.issue_link_confirm(db, token_id=token_id, telegram_id=777)
    db.execute(update(TelegramLinkConfirm).values(expires_at=utcnow() - timedelta(seconds=1)))
    assert _finish(db, user, raw, code) is Outcome.WRONG_CODE
    assert user.telegram_id is None
    _, fresh = telegram.issue_link_confirm(db, token_id=token_id, telegram_id=777)
    assert _finish(db, user, raw, fresh) is Outcome.OK


def test_expired_link_token_kills_the_code(db):
    user = _web_user(db)
    raw, code = _confirm(db, user)
    db.execute(update(AuthToken).values(expires_at=utcnow() - timedelta(seconds=1)))
    assert _finish(db, user, raw, code) is Outcome.BAD_LINK
    assert user.telegram_id is None


def test_code_for_a_different_link_token_is_wrong(db):
    user = _web_user(db)
    raw_a, code_a = _confirm(db, user)
    raw_b, code_b = _confirm(db, user, telegram_id=778)
    if code_a == code_b:  # one in 10^8
        return
    assert _finish(db, user, raw_b, code_a) is Outcome.WRONG_CODE
    assert user.telegram_id is None
    assert _finish(db, user, raw_a, code_a) is Outcome.OK
    assert user.telegram_id == 777


def test_code_before_any_yes_is_wrong(db):
    user = _web_user(db)
    raw, _ = _link_token_id(db, user)
    assert _finish(db, user, raw, "12345678") is Outcome.WRONG_CODE


def test_code_attempts_are_limited_per_ip(db):
    for i in range(telegram.LINK_CODE_IP_LIMIT):
        user = _web_user(db, email=f"u{i}@b.tj")
        raw, _ = _link_token_id(db, user)
        _finish(db, user, raw, "12345678", ip="5.5.5.5")
    user = _web_user(db)
    raw, code = _confirm(db, user)
    assert _finish(db, user, raw, code, ip="5.5.5.5") is Outcome.RATE_LIMITED
    assert user.telegram_id is None
    assert _finish(db, user, raw, code, ip="6.6.6.6") is Outcome.OK


def test_code_lives_10_minutes_and_never_beyond_the_link_token(db):
    user = _web_user(db)
    _confirm(db, user)
    row = db.scalar(select(TelegramLinkConfirm))
    assert row.expires_at - row.created_at <= timedelta(minutes=10, seconds=1)
    db.execute(delete(TelegramLinkConfirm))
    db.execute(update(AuthToken).values(expires_at=utcnow() + timedelta(minutes=2)))
    token_id = db.scalar(select(AuthToken.id))
    telegram.issue_link_confirm(db, token_id=token_id, telegram_id=777)
    row = db.scalar(select(TelegramLinkConfirm))
    assert row.expires_at <= db.scalar(select(AuthToken.expires_at))


def test_unknown_link_token_is_a_bad_link(db):
    user = _web_user(db)
    assert _finish(db, user, "nope", "12345678") is Outcome.BAD_LINK


def test_a_new_yes_burns_the_previous_code(db):
    user = _web_user(db)
    raw, token_id = _link_token_id(db, user)
    first = telegram.issue_link_confirm(db, token_id=token_id, telegram_id=777)[1]
    second = telegram.issue_link_confirm(db, token_id=token_id, telegram_id=777)[1]
    if first != second:
        assert _finish(db, user, raw, first) is Outcome.WRONG_CODE
    assert _finish(db, user, raw, second) is Outcome.OK


def test_bot_yes_with_a_bad_token_is_a_bad_link(db):
    user = _web_user(db)
    _, token_id = _link_token_id(db, user)
    db.execute(update(AuthToken).values(expires_at=utcnow() - timedelta(seconds=1)))
    assert telegram.issue_link_confirm(db, token_id=token_id, telegram_id=777) == (
        Outcome.BAD_LINK,
        None,
    )
    assert telegram.issue_link_confirm(db, token_id=987654321, telegram_id=777) == (
        Outcome.BAD_LINK,
        None,
    )


def test_other_purpose_token_cannot_be_confirmed_as_a_link(db):
    user = _web_user(db)
    raw = auth._issue_token(db, user, "confirm_email", timedelta(hours=1))
    token_id = db.scalar(select(AuthToken.id).where(AuthToken.purpose == "confirm_email"))
    assert telegram.issue_link_confirm(db, token_id=token_id, telegram_id=777) == (
        Outcome.BAD_LINK,
        None,
    )
    assert db.scalar(select(func.count()).select_from(TelegramLinkConfirm)) == 0
    assert _finish(db, user, raw, "12345678") is Outcome.BAD_LINK


def test_blocked_account_gets_no_code_and_cannot_finish(db):
    user = _web_user(db)
    _, token_id = _link_token_id(db, user)
    user.blocked_at = utcnow()
    db.flush()
    assert telegram.issue_link_confirm(db, token_id=token_id, telegram_id=777) == (
        Outcome.BAD_LINK,
        None,
    )
    other = _web_user(db, email="o@b.tj")
    raw, code = _confirm(db, other)
    other.blocked_at = utcnow()
    db.flush()
    assert _finish(db, other, raw, code) is Outcome.BAD_LINK
    assert other.telegram_id is None


def test_telegram_linked_to_another_account_is_refused_in_the_bot(db):
    _web_user(db, email="x@b.tj", telegram_id=777)
    user = _web_user(db)
    _, token_id = _link_token_id(db, user)
    assert telegram.issue_link_confirm(db, token_id=token_id, telegram_id=777) == (
        Outcome.TELEGRAM_TAKEN,
        None,
    )
    assert _link_used(db, user) is not None  # refused confirmations use up the token (R-021)


def test_account_with_a_different_telegram_is_refused_in_the_bot(db):
    user = _web_user(db, telegram_id=555)
    _, token_id = _link_token_id(db, user)
    assert telegram.issue_link_confirm(db, token_id=token_id, telegram_id=777) == (
        Outcome.TELEGRAM_OTHER_LINKED,
        None,
    )
    assert user.telegram_id == 555


def test_same_telegram_again_is_already_linked(db):
    user = _web_user(db, telegram_id=777)
    _, token_id = _link_token_id(db, user)
    assert telegram.issue_link_confirm(db, token_id=token_id, telegram_id=777) == (
        Outcome.ALREADY,
        None,
    )


def test_telegram_taken_between_the_bot_and_the_site_is_refused(db):
    user = _web_user(db)
    raw, code = _confirm(db, user)
    _web_user(db, email="x@b.tj", telegram_id=777)
    assert _finish(db, user, raw, code) is Outcome.TELEGRAM_TAKEN
    assert user.telegram_id is None


def test_account_linked_elsewhere_between_the_bot_and_the_site_is_refused(db):
    user = _web_user(db)
    raw, code = _confirm(db, user)
    user.telegram_id = 555
    db.flush()
    assert _finish(db, user, raw, code) is Outcome.TELEGRAM_OTHER_LINKED
    assert user.telegram_id == 555


def test_bot_yes_is_limited_per_telegram_user(db):
    for _ in range(20):
        telegram.issue_link_confirm(db, token_id=1, telegram_id=777)
    user = _web_user(db)
    _, token_id = _link_token_id(db, user)
    assert telegram.issue_link_confirm(db, token_id=token_id, telegram_id=777) == (
        Outcome.RATE_LIMITED,
        None,
    )


# --- No new account through Telegram sign-in while a link is in progress (review I1) -------


def test_signin_creates_no_account_while_a_link_of_that_telegram_is_in_progress(db):
    user = _web_user(db)
    raw, code = _confirm(db, user, telegram_id=777)
    signin = _issue(db, telegram_id=777)
    before = _user_count(db)
    assert sign_in_with_telegram(db, ip="1.1.1.1", raw=signin, lang="ru") == (
        Outcome.LINK_PENDING,
        None,
    )
    assert _user_count(db) == before
    assert signin_preview(db, signin) is not None  # the sign-in link is not used up
    # Once the link is finished, the same sign-in link opens the linked account.
    assert _finish(db, user, raw, code) is Outcome.OK
    assert sign_in_with_telegram(db, ip="1.1.1.1", raw=signin, lang="ru") == (Outcome.OK, user)


def test_link_in_progress_ends_with_the_link_token(db):
    user = _web_user(db)
    _confirm(db, user, telegram_id=777)
    assert telegram.link_in_progress(db, 777) is True
    assert telegram.link_in_progress(db, 778) is False
    db.execute(update(TelegramLinkConfirm).values(expires_at=utcnow() - timedelta(seconds=1)))
    assert telegram.link_in_progress(db, 777) is True  # "Yes" again gives a new code
    db.execute(update(AuthToken).values(expires_at=utcnow() - timedelta(seconds=1)))
    assert telegram.link_in_progress(db, 777) is False
    raw = _issue(db, telegram_id=777)
    outcome, created = sign_in_with_telegram(db, ip="1.1.1.1", raw=raw, lang="ru")
    assert outcome is Outcome.OK and created.telegram_id == 777


def test_signin_of_an_already_linked_telegram_is_not_blocked(db):
    user = _web_user(db, telegram_id=777)
    other = _web_user(db, email="o@b.tj")
    _, token_id = _link_token_id(db, other)
    db.add(
        TelegramLinkConfirm(
            code_hash="x" * 64,
            link_token_id=token_id,
            telegram_id=777,
            expires_at=utcnow() + timedelta(minutes=5),
        )
    )
    db.flush()
    raw = _issue(db, telegram_id=777)
    assert sign_in_with_telegram(db, ip="1.1.1.1", raw=raw, lang="ru") == (Outcome.OK, user)


def test_link_preview_does_not_use_the_token(db):
    user = _web_user(db)
    raw, _ = _link_token_id(db, user)
    assert telegram.link_preview(db, raw) is not None
    assert _link_used(db, user) is None


def test_link_preview_unknown_token_is_none(db):
    assert telegram.link_preview(db, "nope") is None


def test_callback_data_round_trip(db):

    data = telegram.link_callback_data(42, 777)
    assert data.startswith("l:42:")
    assert len(data.encode()) <= 64
    assert telegram.token_id_from_callback(data, 777) == 42


def test_callback_data_from_another_telegram_user_is_rejected():
    data = telegram.link_callback_data(42, 777)
    assert telegram.token_id_from_callback(data, 888) is None


@pytest.mark.parametrize(
    "data",
    [
        "",
        "x",
        "l:",
        "l:42",
        "l:42:",
        "l:abc:0123456789abcdef",
        "l:42:short",
        "x:42:0123456789abcdef",
        "l:42:0123456789abcdef",
        "l:42:" + "g" * 16,
        "l:42:0123456789abcdef:extra",
        "l:-1:0123456789abcdef",
        "l:" + "1" * 5000 + ":" + "a" * 16,
        "l:" + "1" * 20 + ":" + "a" * 16,
        "l:" + "9" * 19 + ":" + "a" * 16,
    ],
)
def test_malformed_callback_data_is_none(data):
    assert telegram.token_id_from_callback(data, 777) is None


def test_link_start_is_limited_per_user_and_per_ip(db):
    for _ in range(10):
        assert telegram.allow_link_start(db, user_id=1, ip="1.1.1.1")
    assert not telegram.allow_link_start(db, user_id=1, ip="2.2.2.2")
    for i in range(30):
        assert telegram.allow_link_start(db, user_id=100 + i, ip="3.3.3.3")
    assert not telegram.allow_link_start(db, user_id=999, ip="3.3.3.3")


def _verify(db, telegram_id=777, contact=777, phone="992901234567"):
    return telegram.verify_phone(
        db, telegram_id=telegram_id, contact_user_id=contact, phone_number=phone
    )


def test_own_contact_verifies_the_phone(db):
    user = _web_user(db, telegram_id=777)
    assert _verify(db) is Outcome.OK
    assert user.phone == "+992901234567"
    assert user.phone_verified_at is not None


def test_someone_elses_contact_is_refused(db):
    user = _web_user(db, telegram_id=777)
    assert _verify(db, contact=999) is Outcome.NOT_OWN_CONTACT
    assert user.phone is None


def test_contact_without_user_id_is_refused(db):
    user = _web_user(db, telegram_id=777)
    assert _verify(db, contact=None) is Outcome.NOT_OWN_CONTACT
    assert user.phone is None


def test_unlinked_telegram_cannot_verify(db):
    assert _verify(db) is Outcome.NOT_LINKED


def test_blocked_account_cannot_verify(db):
    user = _web_user(db, telegram_id=777, blocked_at=utcnow())
    assert _verify(db) is Outcome.NOT_LINKED
    assert user.phone is None


def test_unparsable_phone_is_invalid(db):
    user = _web_user(db, telegram_id=777)
    assert _verify(db, phone="abc") is Outcome.PHONE_INVALID
    assert user.phone is None


def test_phone_verified_elsewhere_is_refused(db):
    _web_user(db, email="x@b.tj", phone="+992901234567", phone_verified_at=utcnow())
    user = _web_user(db, telegram_id=777)
    assert _verify(db) is Outcome.PHONE_TAKEN
    assert user.phone is None


def test_phone_unverified_elsewhere_does_not_block(db):
    _web_user(db, email="x@b.tj", phone="+992901234567")
    user = _web_user(db, telegram_id=777)
    assert _verify(db) is Outcome.OK
    assert user.phone_verified_at is not None


def test_changing_a_verified_phone_needs_support(db):
    user = _web_user(db, telegram_id=777, phone="+992900000001", phone_verified_at=utcnow())
    assert _verify(db) is Outcome.PHONE_CHANGE_NEEDS_SUPPORT
    assert user.phone == "+992900000001"


def test_same_phone_again_is_already(db):
    _web_user(db, telegram_id=777, phone="+992901234567", phone_verified_at=utcnow())
    assert _verify(db) is Outcome.ALREADY


def test_unverified_own_phone_gets_verified(db):
    user = _web_user(db, telegram_id=777, phone="+992900000001")
    assert _verify(db) is Outcome.OK
    assert user.phone == "+992901234567"
    assert user.phone_verified_at is not None


def test_phone_taken_race_is_phone_taken_not_error(db, monkeypatch):
    # The pre-check sees nothing, the unique index catches the other account.
    _web_user(db, email="x@b.tj", phone="+992901234567", phone_verified_at=utcnow())
    user = _web_user(db, telegram_id=777)
    monkeypatch.setattr(telegram, "_phone_verified_elsewhere", lambda *a, **k: False)
    assert _verify(db) is Outcome.PHONE_TAKEN
    assert user.phone is None
    assert user.phone_verified_at is None


def test_verify_phone_is_limited_per_telegram_user(db):
    _web_user(db, telegram_id=777)
    for _ in range(20):
        _verify(db, contact=999)
    assert _verify(db) is Outcome.RATE_LIMITED


def test_telegram_taken_race_is_telegram_taken_not_error(db, monkeypatch):
    # The pre-check misses, the unique index catches the account that holds the ID.
    user = _web_user(db)
    raw, code = _confirm(db, user)
    _web_user(db, email="x@b.tj", telegram_id=777)
    monkeypatch.setattr(telegram, "_telegram_taken", lambda *a, **k: False)
    assert _finish(db, user, raw, code) is Outcome.TELEGRAM_TAKEN
    assert user.telegram_id is None


def test_user_by_telegram_id(db):
    user = User(name="A", telegram_id=4242)
    db.add(user)
    db.flush()
    assert telegram.user_by_telegram_id(db, 4242) is user
    assert telegram.user_by_telegram_id(db, 4243) is None
