from app.core.security import hash_password, hash_token, new_token, verify_password


def test_password_hash_is_argon2id_and_verifies() -> None:
    stored = hash_password("correct horse 9")
    assert stored.startswith("$argon2id$")
    assert "correct horse 9" not in stored
    assert verify_password(stored, "correct horse 9")
    assert not verify_password(stored, "wrong horse 9")


def test_unknown_account_is_refused_without_a_hash() -> None:
    assert verify_password(None, "anything at all") is False


def test_tokens_are_random_and_only_their_hash_is_stored() -> None:
    a, b = new_token(), new_token()
    assert a != b
    assert len(a) >= 43  # 256 bits, URL-safe base64
    assert hash_token(a) != a
    assert len(hash_token(a)) == 64


def test_at_most_four_hashes_run_at_once(monkeypatch) -> None:
    """a1 M7: 64 MiB each, so a burst of sign-ins must not fill the 4 GB server."""
    import threading
    import time

    from app.core import security

    lock, running, peak = threading.Lock(), 0, 0

    class Slow:
        def verify(self, _hash: str, _password: str) -> bool:
            nonlocal running, peak
            with lock:
                running += 1
                peak = max(peak, running)
            time.sleep(0.02)
            with lock:
                running -= 1
            return True

        def hash(self, _password: str) -> str:
            return "h"

    monkeypatch.setattr(security, "_hasher", Slow())
    security._dummy_hash.cache_clear()
    try:
        # Every second one is an unknown account, which must neither skip the limit nor deadlock.
        threads = [
            threading.Thread(target=verify_password, args=(None if i % 2 else "h", "x"))
            for i in range(16)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        assert not any(t.is_alive() for t in threads)
    finally:
        security._dummy_hash.cache_clear()
    assert peak == security.MAX_PARALLEL_HASHES
