"""The browser mark: how a ban tells a neighbour from the offender (R-033).

One mobile operator address serves many people and a site never sees a device's MAC address, so
a ban looks at the address and the browser together. The mark is a signed cookie with a random
id and, after a sign-in, the account that signed in (as an HMAC, never the id itself). It is
given only when it is needed: at a sign-in, and when a person presses "Continue" on the page of
a banned address.

It opens no account and proves nothing except that this browser was here before (a robot written
for this site can get a mark too, then it is banned by the mark):
- a marked browser passes a site ban of its address, until it scans the site itself;
- it passes a ban from the password sign-in only for the account it signed in to last, so
  an attacker's own account does not help them guess other people's passwords.
"""

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.core.config import get_settings
from app.core.time import utcnow

# As long as a session can live, so a signed-in browser always has its mark.
TTL = timedelta(days=90)


def _hmac(message: str) -> str:
    key = get_settings().secret_key.get_secret_value().encode()
    return hmac.new(key, f"known_browser:{message}".encode(), hashlib.sha256).hexdigest()


def _account(browser_id: str, user_id: int) -> str:
    return _hmac(f"account:{browser_id}:{user_id}")


@dataclass(frozen=True)
class Browser:
    id: str
    account: str  # empty before the first sign-in

    def knows(self, user_id: int) -> bool:
        """Was the last sign-in in this browser to the account?"""
        return hmac.compare_digest(self.account, _account(self.id, user_id))


def sign(*, user_id: int | None = None, now: datetime | None = None) -> str:
    """A new mark, with the account that has just signed in."""
    browser_id = secrets.token_hex(16)
    account = _account(browser_id, user_id) if user_id is not None else ""
    body = f"{browser_id}.{account}.{int((now or utcnow()).timestamp())}"
    return f"{body}.{_hmac(f'mark:{body}')}"


def read(value: str | None, *, now: datetime | None = None) -> Browser | None:
    """The browser, or None when the mark is missing, not ours or too old."""
    body, _, tag = (value or "").rpartition(".")
    if not hmac.compare_digest(_hmac(f"mark:{body}").encode(), tag.encode()):
        return None
    browser_id, account, issued = body.split(".")  # signed by us, so it has our shape
    age = (now or utcnow()).timestamp() - int(issued)
    return Browser(browser_id, account) if 0 <= age <= TTL.total_seconds() else None
