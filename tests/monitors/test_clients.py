"""The webhook client, against a real socket on loopback (`server`, tests/loopback.py):
what matters is how many TCP connections it opens, and a mocked transport has none
to count."""

from core import outbound
from monitors import clients


def test_each_client_is_built_once_per_process():
    assert clients.webhook_client() is clients.webhook_client()
    assert outbound.client() is not clients.webhook_client()


def test_the_webhook_client_reuses_its_connection(server):
    for _ in range(3):
        clients.webhook_client().get(server.url)

    assert server.connections == 1


def test_the_webhook_client_takes_its_timeout_from_settings(settings):
    settings.PULSE_WEBHOOK_TIMEOUT_S = 9
    clients.webhook_client.cache_clear()
    try:
        timeout = clients.webhook_client().timeout
    finally:
        clients.webhook_client.cache_clear()

    assert timeout.connect == timeout.read == 9
