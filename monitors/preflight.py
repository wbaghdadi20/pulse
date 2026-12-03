from urllib.parse import urlsplit

from django.db.backends.utils import CursorWrapper

from orgs.preflight import Check


def holds_credentials(url: str) -> bool:
    """The rule of monitors.0017, which this check stands in for: an @ in the
    authority, or, in a URL urlsplit cannot read, anywhere (httpx may still read
    credentials in it)."""
    try:
        return "@" in urlsplit(url).netloc
    except ValueError:
        return "@" in url


def _credentials_in_urls(cursor: CursorWrapper) -> list[int]:
    cursor.execute(
        "SELECT id, url FROM monitors WHERE strpos(url, '@') > 0 ORDER BY id"
    )
    return [pk for pk, url in cursor.fetchall() if holds_credentials(url)]


CREDENTIALS_IN_URLS = Check(
    migration=("monitors", "0017_no_credentials_in_urls"),
    problem="a user name or password in its URL",
    find=_credentials_in_urls,
)
