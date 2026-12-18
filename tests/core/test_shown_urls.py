"""A URL that may hold a secret is shown and recorded as its origin and a fingerprint
of the whole."""

import pytest

from core.shown_urls import fingerprint, shown_url


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        ("https://api.example.com/health?api_key=s3cr3t", "https://api.example.com/…"),
        ("https://api.example.com/status/s3cr3t", "https://api.example.com/…"),
        ("https://api.example.com/x#s3cr3t", "https://api.example.com/…"),
        ("https://API.Example.COM/x", "https://api.example.com/…"),
        ("https://bücher.example/x?t=s3cr3t", "https://xn--bcher-kva.example/…"),
        ("https://h", "https://h/…"),
        ("http://h:8080/x?t=s3cr3t", "http://h:8080/…"),
        ("http://h:80/x", "http://h/…"),
        ("http://[2001:db8::1]:8080/x?t=s3cr3t", "http://[2001:db8::1]:8080/…"),
        ("http://user:s3cr3t@h/x", "http://h/…"),
    ],
)
def test_only_the_origin_is_shown(url, shown):
    assert shown_url(url) == {"url": shown, "url_fingerprint": fingerprint(url)}


def test_a_url_httpx_cannot_read_shows_nothing_but_its_fingerprint():
    unreadable = "http://[x]/?t=s3cr3t"

    assert shown_url(unreadable) == {
        "url": "…",
        "url_fingerprint": fingerprint(unreadable),
    }


def test_a_url_with_or_without_its_slash_differs_by_its_fingerprint_only():
    bare, slashed = shown_url("https://h"), shown_url("https://h/")

    assert bare["url"] == slashed["url"]
    assert bare["url_fingerprint"] != slashed["url_fingerprint"]
