"""What each type of destination accepts, keeps and shows, without HTTP."""

import httpx
import pytest

from core import outbound
from core.errors import InvalidInputError
from notifications.models import AttemptOutcome
from notifications.secrets import SECRET_PREFIX
from notifications.strategies import STRATEGIES, post, webhook_answer
from tests.conftest import FakeTransport

webhook, slack, email = STRATEGIES["webhook"], STRATEGIES["slack"], STRATEGIES["email"]
SLACK_URL = "https://hooks.slack.com/services/T0123/B0456/abc"


def refused(strategy, data, previous=None) -> InvalidInputError:
    with pytest.raises(InvalidInputError) as caught:
        strategy.validate(data, previous)
    return caught.value


# --- Webhook ------------------------------------------------------------------------


def test_a_webhook_keeps_its_url_and_a_new_secret_sealed_and_shows_only_the_host():
    url = "https://hooks.example.com/T0/abc123secret?token=xyz#frag"

    checked = webhook.validate({"url": url}, None)

    assert checked.secret is not None
    assert checked.secret.startswith(SECRET_PREFIX)
    assert checked.credentials == {"url": url, "secret": checked.secret}
    assert checked.config == {"url": "https://hooks.example.com/…"}


def test_a_changed_webhook_url_keeps_its_secret_and_shows_none():
    previous = {"url": "https://old.example.com/x", "secret": "whsec_kept"}

    checked = webhook.validate({"url": "https://new.example.com/y"}, previous)

    assert checked.credentials == {
        "url": "https://new.example.com/y",
        "secret": "whsec_kept",
    }
    assert checked.secret is None


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        ("https://hooks.example.com", "https://hooks.example.com/…"),
        ("http://hooks.example.com:80/x", "http://hooks.example.com/…"),
        ("https://hooks.example.com:8443/x", "https://hooks.example.com:8443/…"),
        ("http://[2606:4700::1111]/x", "http://[2606:4700::1111]/…"),
        ("https://bücher.example/x", "https://xn--bcher-kva.example/…"),
    ],
    ids=["host only", "default port", "other port", "IPv6", "IDN"],
)
def test_the_shown_url_is_scheme_host_and_a_port_that_is_not_the_default(url, shown):
    assert webhook.validate({"url": url}, None).config["url"] == shown


@pytest.mark.parametrize(
    "url",
    ["ftp://x.example/", "https://user:pw@example.com/", "not a url", "https://"],
    ids=["ftp", "user information", "not a URL", "no host"],
)
def test_a_url_that_is_not_plain_http_is_refused(url):
    error = refused(webhook, {"url": url})

    assert (error.field, str(error)) == ("url", "Enter a valid URL.")


@pytest.mark.parametrize(
    ("host", "addresses"),
    [
        ("postgres", ["172.18.0.3"]),
        ("127.0.0.1", None),
        ("169.254.169.254", None),
        ("10.0.0.1", None),
        ("[::1]", None),
    ],
    ids=["container", "loopback", "metadata", "private", "IPv6 loopback"],
)
def test_a_private_or_internal_address_cannot_receive_alerts(dns, host, addresses):
    if addresses:
        dns[host] = addresses

    error = refused(webhook, {"url": f"http://{host}/x"})

    assert (error.field, str(error)) == ("url", "This address cannot receive alerts.")


def test_monitors_allow_list_opens_nothing_to_destinations(dns, settings):
    settings.PULSE_ALLOWED_PRIVATE_HOSTS = ["api"]
    dns["api"] = ["172.18.0.5"]

    error = refused(webhook, {"url": "http://api:8000/x"})

    assert str(error) == "This address cannot receive alerts."


def test_the_destination_allow_list_lets_its_hosts_through(dns, settings):
    settings.PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS = []
    dns["catcher"] = ["172.18.0.6"]
    url = "http://catcher:8000/hooks/x"
    assert str(refused(webhook, {"url": url})) == "This address cannot receive alerts."

    settings.PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS = ["catcher"]

    assert webhook.validate({"url": url}, None).config["url"] == "http://catcher:8000/…"


@pytest.mark.parametrize(
    "address", ["127.0.0.1", "169.254.169.254", "100.100.100.200", "fd00:ec2::254"]
)
def test_a_listed_host_on_an_address_nothing_opens_gets_no_alert(
    dns, settings, monkeypatch, address
):
    """Refused when it is saved, and when it moved there since."""
    settings.PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS = ["catcher"]
    dns["catcher"] = [address]
    sent: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200)

    client = httpx.Client(transport=FakeTransport(answer), trust_env=False)
    monkeypatch.setattr(outbound, "client", lambda: client)
    url = "http://catcher:8000/hooks/x"

    assert str(refused(webhook, {"url": url})) == "This address cannot receive alerts."
    outcome = post(url, {}, b"{}", 5, webhook_answer)

    assert (outcome.result, outcome.error) == (
        AttemptOutcome.BLOCKED,
        "blocked_address",
    )
    assert sent == []


def test_a_host_that_does_not_resolve_is_refused(dns):
    dns["nowhere.example"] = []

    error = refused(webhook, {"url": "https://nowhere.example/x"})

    assert (error.field, str(error)) == ("url", "This host does not resolve.")


def test_no_refusal_repeats_the_url(dns):
    dns["nowhere.example"] = []
    for url in ["https://nowhere.example/abc123secret", "ftp://x/abc123secret"]:
        assert "abc123secret" not in str(refused(webhook, {"url": url}))


def test_a_url_of_2048_characters_is_taken_and_one_more_is_not():
    base = "https://hooks.example.com/"
    url = base + "a" * (2048 - len(base))

    webhook.validate({"url": url}, None)
    assert refused(webhook, {"url": url + "a"}).field == "url"


# --- Slack --------------------------------------------------------------------------


def test_a_slack_url_is_sealed_and_shown_without_its_token():
    checked = slack.validate({"url": SLACK_URL}, None)

    assert checked.credentials == {"url": SLACK_URL}
    assert checked.secret is None
    assert checked.config == {"url": "https://hooks.slack.com/services/T0123/B0456/…"}


@pytest.mark.parametrize(
    "url",
    [
        "https://hooks.slack.com/other/x",
        "https://example.com/services/T/B/x",
        "https://hooks.slack.com/services/T/B",
        "https://hooks.slack.com/services/T/B/x/y",
        "https://hooks.slack.com/services/T/B/x?a=1",
        "https://hooks.slack.com/services/T/B/x/",
        "https://hooks.slack.com/services/T/B/x-y",
    ],
    ids=[
        "another path",
        "another host",
        "two parts",
        "four parts",
        "a query",
        "a trailing slash",
        "not alphanumeric",
    ],
)
def test_a_url_off_the_slack_base_is_refused(url):
    error = refused(slack, {"url": url})

    assert (error.field, str(error)) == (
        "url",
        "This is not a Slack incoming webhook URL.",
    )


def test_the_slack_base_is_a_setting(dns, settings):
    settings.PULSE_SLACK_WEBHOOK_BASE = "http://catcher:8000/slack/"
    settings.PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS = ["catcher"]
    dns["catcher"] = ["172.18.0.6"]

    checked = slack.validate({"url": "http://catcher:8000/slack/T/B/x"}, None)

    assert checked.config["url"] == "http://catcher:8000/slack/T/B/…"


# --- Email --------------------------------------------------------------------------


def test_an_address_is_kept_in_clear_with_its_domain_lowercased(mail_on):
    checked = email.validate({"to": "A@Example.TEST"}, None)

    assert checked.config == {"to": "A@example.test"}
    assert checked.credentials is None
    assert checked.secret is None


def test_email_is_refused_while_mail_is_off():
    error = refused(email, {"to": "oncall@acme.test"})

    assert (error.field, str(error)) == ("type", "Email is not set up on this Pulse.")


@pytest.mark.parametrize(
    "to",
    [
        "not-an-address",
        "a@b.test\r\nBcc: c@d.test",
        '"Name" <a@b.test>',
        "a" * 245 + "@acme.test",
    ],
    ids=["not an address", "a header", "a display name", "255 characters"],
)
def test_a_bad_address_is_refused(mail_on, to):
    error = refused(email, {"to": to})

    assert (error.field, str(error)) == ("to", "Enter a valid email address.")


def test_every_type_names_its_fields():
    assert {name: s.fields for name, s in STRATEGIES.items()} == {
        "webhook": {"url"},
        "slack": {"url"},
        "email": {"to"},
    }


def test_shown_is_what_an_answer_may_carry():
    config = webhook.validate({"url": "https://h.example/secret"}, None).config

    assert webhook.shown(config) == config
    assert email.shown({"to": "a@acme.test"}) == {"to": "a@acme.test"}
