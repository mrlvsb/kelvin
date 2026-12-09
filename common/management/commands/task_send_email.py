from datetime import timedelta

from django.core.management.base import BaseCommand
from common.task_creator import create_repeatable_task


class Command(BaseCommand):
    """
    Periodically send queued e-mail and upcoming assignment deadline reminders.
    """

    def handle(self, *args, **opts):
        create_repeatable_task(
            "email-send",
            "common.emails.try_send_email_from_queue",
            interval=timedelta(seconds=30),
            queue="default",
        )
