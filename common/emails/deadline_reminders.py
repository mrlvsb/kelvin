from datetime import datetime, timedelta

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.template.loader import render_to_string
from django.urls import reverse

from common.models import AssignedTask, Submit

from .models import Email


def reminder_windows() -> list[tuple[int, int]]:
    hours = settings.DEADLINE_REMINDER_HOURS
    if not isinstance(hours, (list, tuple)) or any(
        type(hour) is not int or hour <= 0 for hour in hours
    ):
        raise ImproperlyConfigured("DEADLINE_REMINDER_HOURS must be a list of positive integers.")
    hours = sorted(set(hours))
    # Each window closes when the next reminder becomes due, or at the deadline.
    return list(zip([0, *hours], hours))


def queue_deadline_reminders(now: datetime, windows: list[tuple[int, int]]) -> None:
    assignments = AssignedTask.objects.filter(
        assigned__lte=now, clazz__semester__active=True
    ).select_related("clazz", "task__subject")

    for lower, upper in windows:
        due_assignments = assignments.filter(
            deadline__gt=now + timedelta(hours=lower), deadline__lte=now + timedelta(hours=upper)
        )
        for assignment in due_assignments.iterator():
            reminders = Email.objects.filter(
                reminder_assignment=assignment,
                reminder_deadline=assignment.deadline,
                reminder_hours=upper,
                receiver_id=OuterRef("pk"),
            )
            submissions = Submit.objects.filter(assignment=assignment, student_id=OuterRef("pk"))
            students = assignment.clazz.students.filter(is_active=True).exclude(email="")
            students = students.filter(~Exists(reminders), ~Exists(submissions)).only("username")
            emails = []
            for student in students:
                path = reverse(
                    "task_detail",
                    kwargs={"assignment_id": assignment.pk, "login": student.username},
                )
                emails.append(
                    Email(
                        subject="Termín odevzdání úlohy / assignment deadline",
                        text=render_to_string(
                            "emails/deadline-reminder.html",
                            {
                                "assignment": assignment,
                                "url": settings.PUBLIC_URL.rstrip("/") + path,
                            },
                        ),
                        receiver=student,
                        reminder_assignment=assignment,
                        reminder_deadline=assignment.deadline,
                        reminder_hours=upper,
                    )
                )
            Email.objects.bulk_create(emails, ignore_conflicts=True)


def pending_deadline_reminders(now: datetime, windows: list[tuple[int, int]]) -> QuerySet[Email]:
    due = Q(pk__in=[])
    for lower, upper in windows:
        due |= Q(
            reminder_hours=upper,
            reminder_deadline__gt=now + timedelta(hours=lower),
            reminder_deadline__lte=now + timedelta(hours=upper),
        )

    eligible_assignments = AssignedTask.objects.filter(
        pk=OuterRef("reminder_assignment_id"),
        deadline=OuterRef("reminder_deadline"),
        assigned__lte=now,
        clazz__semester__active=True,
        clazz__students=OuterRef("receiver_id"),
    )
    submissions = Submit.objects.filter(
        assignment_id=OuterRef("reminder_assignment_id"), student_id=OuterRef("receiver_id")
    )
    return (
        Email.objects.filter(
            due,
            Exists(eligible_assignments),
            ~Exists(submissions),
            sent_at__isnull=True,
            attempt_count__lte=5,
            receiver__is_active=True,
        )
        .exclude(receiver__email="")
        .order_by("reminder_deadline", "pk")
    )
