"""gunicorn's settings. It reads this file from the working directory when it starts."""

from config.settings import LOGGING, WEB_CONCURRENCY

bind = "0.0.0.0:8000"
# At least one, which refuses to start and names the setting (pulse.E046): gunicorn
# itself runs with 0 and answers nobody.
workers = max(1, WEB_CONCURRENCY)
# A worker that has been silent this long is killed and replaced. "Check now" on a
# monitor with the longest timeout_s (30 s) has to fit inside it.
timeout = 60
# On SIGTERM, how long requests in flight get to finish before their workers are
# killed. gunicorn's default, written out because compose.yaml's stop_grace_period
# for api has to be longer.
graceful_timeout = 30
# The master process never loads Django, so it is handed the same logging setup.
# No access log: gunicorn writes it after the request id is gone, and
# core.middleware already logs one line per request.
logconfig_dict = LOGGING
