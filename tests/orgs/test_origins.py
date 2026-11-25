"""The rules for an organization's status_origins: each entry exactly as a browser
sends it in Origin, or it could never match."""

import pytest

from orgs.origins import first_problem, problem

VALID = [
    "https://acme.com",
    "https://status.acme.co.uk",
    "http://localhost:3000",
    "http://127.0.0.1:5173",
    "http://[::1]:8080",
    "https://xn--bcher-kva.example",  # bücher.example, as browsers send it
    "http://acme.com:443",  # only https's default port is 443
    "https://acme.com:80",
    "https://a.b-c.d1",
    "https://my_site.example",  # browsers allow "_" in a host name
]

REFUSED = [
    ("https://acme.com/", "a path is not allowed, not even /"),
    ("https://acme.com/status", "a path is not allowed, not even /"),
    ("https://acme.com?embed=1", "a query is not allowed"),
    ("https://acme.com#status", "a fragment is not allowed"),
    ("https://acme.com:8443/?a#b", "a path is not allowed, not even /"),
    ("https://walid@acme.com", "user info is not allowed"),
    ("https://walid:secret@acme.com", "user info is not allowed"),
    ("https://*.acme.com", "a wildcard is not allowed"),
    ("*", "a wildcard is not allowed"),
    ("https://acme.com:443", "leave out 443, the default port: browsers never send it"),
    ("http://acme.com:80", "leave out 80, the default port: browsers never send it"),
    ("https://Acme.com", "must be lowercase"),
    ("HTTPS://acme.com", "must be lowercase"),
    ("ftp://acme.com", "must start with http:// or https://"),
    ("acme.com", "must start with http:// or https://"),
    ("//acme.com", "must start with http:// or https://"),
    ("null", "must start with http:// or https://"),
    ("", "must start with http:// or https://"),
    ("https://", "not a valid host"),
    ("https://acme..com", "not a valid host"),
    ("https://-acme.com", "not a valid host"),
    ("https://acme.com.", "not a valid host"),
    ("https://acme.com ", "not a valid host"),
    ("https://bücher.example", "not a valid host"),
    ("https://" + "a" * 64 + ".com", "not a valid host"),
    ("https://" + "a." * 127 + "com", "not a valid host"),
    ("http://[0:0:0:0:0:0:0:1]", "not a valid host"),  # browsers send [::1]
    ("http://[::1", "not a valid host"),
    ("http://[fe80::1%25eth0]", "not a valid host"),
    ("http://010.0.0.1", "not a valid host"),  # browsers send 8.0.0.1
    ("http://256.0.0.1", "not a valid host"),
    ("http://example.0x1", "not a valid host"),  # browsers read it as IPv4
    ("http://[::ffff:127.0.0.1]", "not a valid host"),  # IPv4-mapped: refused,
    ("http://[::ffff:7f00:1]", "not a valid host"),  # in either form
    ("https://acme.com:", "not a valid port"),
    ("https://acme.com:0", "not a valid port"),
    ("https://acme.com:08080", "not a valid port"),
    ("https://acme.com:65536", "not a valid port"),
    ("https://acme.com:http", "not a valid port"),
    (5, "not a string"),
    (None, "not a string"),
    (["https://acme.com"], "not a string"),
]


@pytest.mark.parametrize("origin", VALID)
def test_an_origin_a_browser_sends_can_be_listed(origin):
    assert problem(origin) is None


@pytest.mark.parametrize(("origin", "expected"), REFUSED)
def test_an_origin_no_browser_sends_is_refused_saying_why(origin, expected):
    assert problem(origin) == expected


def test_an_empty_list_is_valid():
    assert first_problem([]) is None


def test_a_list_of_valid_origins_is_valid():
    assert first_problem(VALID) is None


def test_the_first_bad_entry_is_named_with_its_problem():
    entries = ["https://acme.com", "https://acme.com/", "ftp://acme.com"]

    assert (
        first_problem(entries) == "https://acme.com/: a path is not allowed, not even /"
    )


def test_a_duplicate_is_named_at_its_second_appearance():
    entries = ["https://acme.com", "http://localhost:3000", "https://acme.com"]

    assert first_problem(entries) == "https://acme.com: listed twice"


@pytest.mark.parametrize(
    ("entry", "shown"), [(5, "5"), (None, "null"), ("", '""'), ({"a": 1}, '{"a": 1}')]
)
def test_an_entry_that_is_not_a_string_or_is_empty_is_shown_as_json(entry, shown):
    assert str(first_problem([entry])).startswith(f"{shown}: ")


@pytest.mark.parametrize("value", ["https://acme.com", None, {"https://acme.com": 1}])
def test_anything_but_a_list_is_refused(value):
    assert first_problem(value) == "Expected a list of origins."
