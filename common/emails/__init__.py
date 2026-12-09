import datetime
import functools
import logging
from typing import Callable, TYPE_CHECKING

from django.conf import settings
from django.contrib.auth.models import User
from django.core.mail import get_connection, send_mail
from django.db import transaction
from django.http import HttpRequest
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags

from .models import Email

if TYPE_CHECKING:
    from common.models import Submit


def send_email_points_assigned(
    request: HttpRequest, sender: User, student: User, submit: "Submit", points: float | None
):
    # When points is None, the teacher removed the point assignment
    # We currently do not send an e-mail in this case
    if points is not None:
        content = render_to_string(
            "emails/points-assigned.html",
            context=dict(
                teacher=sender,
                student=student,
                submit=submit,
                points=format_points(points),
                max_points=submit.assignment.max_points,
                url=request.build_absolute_uri(
                    reverse(
                        "task_detail",
                        kwargs=dict(assignment_id=submit.assignment.pk, login=student.username),
                    )
                ),
            ),
        )

        Email.create(subject="Obodování úlohy / solution scored", text=content, receiver=student)


logger = logging.getLogger(__name__)


def attempt_email(email: Email, handle_email: Callable[[Email], None]) -> None:
    # Count failed attempts so an undeliverable message does not block the queue.
    email.attempt_count += 1
    try:
        logger.info(f"Trying to send e-mail to {email.receiver.email}")
        handle_email(email)
        email.sent_at = datetime.datetime.now(datetime.UTC)
        logger.info("E-mail successfully sent")
    except BaseException:
        logger.exception("Failure while sending e-mail")
    email.save(update_fields=["attempt_count", "sent_at"])


def with_email_to_send(handle_email: Callable[[Email], None]):
    """
    Tries to pop a single e-mail from the database and pass it to the closure.
    If the closure doesn't raise an exception, we assume that sending of the e-mail succeeded,
    and the e-mail will be marked as sent in the database.
    If an exception is thrown, the e-mail will not be marked as sent.

    If there is no e-mail to send, the closure will not be called.

    Also ensures that we do not send an e-mail too often.
    """

    # Make sure that we do not send an e-mail more often than once every ten seconds
    # This can be relevant especially when Kelvin is being restarted and multiple jobs have been
    # queued up.
    emails = Email.objects.filter(reminder_assignment__isnull=True)
    last_sent_email = emails.filter(sent_at__isnull=False).order_by("-sent_at").first()
    now = datetime.datetime.now(datetime.UTC)
    if last_sent_email is not None and (now - last_sent_email.sent_at) < datetime.timedelta(
        seconds=10
    ):
        logger.warning(
            f"Trying to send e-mail too often. Last e-mail sent at {last_sent_email.sent_at}"
        )
        return

    with transaction.atomic(durable=True):
        email = (
            emails.filter(sent_at__isnull=True, attempt_count__lte=5)
            .order_by("created_at")
            # Ensure that we lock the selected row when handling the e-mail, and skip already
            # skipped rows.
            .select_for_update(skip_locked=True)
            .first()
        )
        if email:
            attempt_email(email, handle_email)


def suppress_failure(func):
    """
    If the passed function fails, do not throw, and only log the error.
    """

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        # noinspection broad-exception
        try:
            return func(*args, **kwargs)
        except BaseException:
            logger.exception(f"Repeatable task {func.__qualname__} failed")

    return wrapper


def send_email(email: Email, *, connection=None) -> None:
    logger.info(f"Sending an e-mail with subject `{email.subject}` to `{email.receiver.email}`")
    send_mail(
        f"[Kelvin] {email.subject}",
        message=strip_tags(email.text),
        html_message=email.text,
        from_email=settings.DEFAULT_FROM_EMAIL,
        recipient_list=[email.receiver.email],
        fail_silently=False,
        connection=connection,
    )


@suppress_failure
def try_send_deadline_reminders() -> None:
    from .deadline_reminders import (
        pending_deadline_reminders,
        queue_deadline_reminders,
        reminder_windows,
    )

    windows = reminder_windows()
    if not windows:
        return

    queue_deadline_reminders(timezone.now(), windows)
    reminder_ids = list(
        pending_deadline_reminders(timezone.now(), windows).values_list("pk", flat=True)[:100]
    )
    if not reminder_ids:
        return

    with get_connection() as connection:
        send = functools.partial(send_email, connection=connection)
        for reminder_id in reminder_ids:
            with transaction.atomic():
                # Check that the reminder is still current before retrying or sending it.
                email = (
                    pending_deadline_reminders(timezone.now(), windows)
                    .select_related("receiver")
                    .select_for_update(of=("self",), skip_locked=True)
                    .filter(pk=reminder_id)
                    .first()
                )
                if email:
                    attempt_email(email, send)


# If this job fails, and Django then fails to send an error e-mail about it, the job would get
# descheduled. Instead, just log the error.
@suppress_failure
def try_send_email_from_queue():
    with_email_to_send(send_email)
    try_send_deadline_reminders()


def format_points(points: float) -> str:
    """Formats points so that they are rendered as an integer if they do not
    have a decimal part."""
    return f"{points:.2f}".rstrip("0").rstrip(".")
