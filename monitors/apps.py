from django.apps import AppConfig


class MonitorsConfig(AppConfig):
    name = "monitors"

    def ready(self) -> None:
        from notifications import messages, router

        from . import alerting, routes

        for kind in alerting.KINDS:
            messages.register(kind, alerting.render)
        router.register(routes)
