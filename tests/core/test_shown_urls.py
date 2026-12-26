"""A URL that may hold a secret is shown and recorded as its origin only."""

import pytest

from core.shown_urls import shown_url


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
    assert shown_url(url) == shown
    assert shown_url(shown) == shown


@pytest.mark.parametrize("url", ["http://[x]/?t=s3cr3t", "/x?t=s3cr3t", "…"])
def test_a_url_without_a_host_httpx_can_read_shows_nothing(url):
    assert shown_url(url) == "…"
