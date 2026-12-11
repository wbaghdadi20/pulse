from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.utils import timezone

from core import mail

TIMEOUT_S = 10


class Command(BaseCommand):
    help = (
        "Send one test message through the relay PULSE_EMAIL_* name, now, and print "
        "its answer. Not recorded, and outside the mail limits."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--to", required=True, help="One address, such as yours.")

    def handle(self, *args: Any, **options: Any) -> None:
        body = (
            f"A test message from Pulse, sent through {settings.PULSE_EMAIL_HOST} at "
            f"{timezone.now():%Y-%m-%d %H:%M:%S} UTC. Nothing needs doing."
        )
        try:
            sent = mail.transport(
                options["to"], "[Pulse] test", body, timeout=TIMEOUT_S
            )
        except mail.MailOff as exc:
            raise CommandError(str(exc)) from None
        except mail.MailRefused as exc:
            raise CommandError(f"MailRefused: {exc.code} {exc.text}") from None
        except (mail.MailError, ValueError) as exc:
            raise CommandError(f"{type(exc).__name__}: {exc}") from None
        if sent.reply_code is None:
            self.stdout.write(f"accepted by {settings.MAILERS['default']['BACKEND']}")
        else:
            self.stdout.write(f"relay answered {sent.reply_code} {sent.reply_text}")
        self.stdout.write(f"Message-ID: {sent.message_id}")
