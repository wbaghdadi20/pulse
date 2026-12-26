"""The API's WSGI application: gunicorn loads it in each of its worker processes.

https://docs.djangoproject.com/en/6.1/howto/deployment/wsgi/
"""

import os

from django.core.wsgi import get_wsgi_application

from config.celery import app as celery_app
from core.json_bodies import Request
from core.startup import check_database_at_start, check_settings_at_start

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

application = get_wsgi_application()
application.request_class = Request
celery_app.bound_publishing()

# An error raises here: the worker fails to boot, and gunicorn stops instead of
# starting another.
check_settings_at_start()
check_database_at_start()
