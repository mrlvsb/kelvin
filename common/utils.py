import io
import re
import tarfile
from datetime import timedelta

from django.core.exceptions import PermissionDenied
import nh3
from django.http import HttpRequest
from django.http.response import Http404
from django.utils import timezone

from .inbus import inbus
import django.contrib.auth.models
from functools import lru_cache
from typing import Any, NewType

import requests
from django.conf import settings
from ipware import get_client_ip


# Characters that are dangerous in HTML context and have no legitimate use in source filenames.
_UNSAFE_FILENAME_CHARS = re.compile(r'[<>"\'&;`|]')


def has_unsafe_filename(path: str) -> bool:
    """
    Returns True if any component of the path contains characters that could
    be used for XSS or shell injection attacks.
    Legitimate source files should never contain these characters.

    Uses two layers of detection:
    1. Regex for shell/HTML dangerous characters
    2. nh3.is_html() to catch any HTML syntax patterns the regex might miss
    """
    return bool(_UNSAFE_FILENAME_CHARS.search(path)) or nh3.is_html(path)


IPAddressString = NewType("IPAddressString", str)


@lru_cache()
def is_teacher(user):
    return user.groups.filter(name="teachers").exists()


def points_to_color(points, max_points):
    ratio = max(0, min(1, points / max_points))
    green = int(ratio * 200)
    red = int((1 - ratio) * 255)
    return f"#{red:02X}{green:02X}00"


def parse_time_interval(text: Any) -> timedelta:
    patterns = [
        r"(?P<seconds>\d+)\s*(s|second|seconds)",
        r"(?P<days>\d+)\s*(d|day|days)",
        r"(?P<minutes>\d+)\s*(m|min|minute|minutes)",
        r"(?P<hours>\d+)\s*(h|hour|hours)",
        r"(?P<weeks>\d+)\s*(w|week|weeks)",
    ]

    text = str(text)
    parsed = {}
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            parsed = {**parsed, **{k: int(v) for k, v in match.groupdict().items()}}
    if len(parsed) == 0:
        return timedelta(seconds=int(text))
    return timedelta(**parsed)


def inbus_search_user(login: str) -> inbus.dto.PersonSimple | None:
    return inbus.search_user(login)


def user_from_inbus_person(person: inbus.dto.PersonSimple) -> django.contrib.auth.models.User:
    """
    Returns a Django user from provided person info.

    NOTE: `username` is not set and has to be provided later on.
    """
    user = django.contrib.auth.models.User(
        first_name=person.first_name, last_name=person.second_name, email=person.email
    )

    return user


def user_from_login(login: str) -> django.contrib.auth.models.User | None:
    """
    A shotcut to calling `inbus_search_user` and `user_from_inbus_person`.
    No need to further set anything.
    """
    person = inbus_search_user(login)
    if not person:
        return None
    user = user_from_inbus_person(person)
    user.username = login.upper()
    user.save()

    return user


def get_client_ip_address(request: HttpRequest) -> IPAddressString | None:
    """
    Returns client IP address from HttpRequest instance.
    Returns None if no client IP address is available.
    """
    # Do not allow proxies or custom HTTP headers that can override the IP address
    client_ip, is_routable = get_client_ip(
        request, proxy_count=0, request_header_order=["REMOTE_ADDR"]
    )

    if client_ip is None:
        return None
    else:
        return IPAddressString(client_ip)


def assignment_ip_check(function):
    """
    Decorator that restricts access to specific IP addresses.

    The decorated function must have the following parameters:
        - request
        - assignment_id

    Access is granted if any of the following conditions are met:
        - requesting user is a teacher
        - assignment deadline has passed
        - assignment has no IP address restrictions
        - user is accessing from an allowed IP address

    IP address check is performed using:
        models.AssignedTask.is_allowed_from_ip(str)
    """

    def wrapper(*args, **kwargs):
        # this import is here to prevent cyclic dependency (.models uses is_teacher)
        from .models import AssignedTask

        request = args[0]

        if is_teacher(request.user):
            return function(*args, **kwargs)

        assignment_id = kwargs.get("assignment_id")

        try:
            assignment = AssignedTask.objects.get(pk=assignment_id)
        except AssignedTask.DoesNotExist:
            raise Http404(f"AssignedTask with id {assignment_id} not found")

        # allow after deadline
        if assignment.deadline is not None and timezone.now() > assignment.deadline:
            return function(*args, **kwargs)

        if assignment.allowed_rooms:
            ip = get_client_ip_address(request)
            if assignment.is_allowed_from_ip(ip):
                return function(*args, **kwargs)
            else:
                raise PermissionDenied("Access from this IP is not allowed")
        else:
            return function(*args, **kwargs)

    return wrapper


def download_source_to_path(source_url: str, destination_path: str) -> None:
    """
    Downloads archived content from source_url and extracts it to destination_path.
    """

    session = requests.Session()
    # Disable SSL verification in DEBUG mode (local Docker development environment).
    #
    # EXPLANATION:
    # In the local Docker development environment (DEBUG=True), the services communicate
    # via internal Docker network names (e.g. 'https://nginx').
    # The Nginx service uses self-signed certificates for HTTPS.
    # Since these certificates are not issued by a trusted Certificate Authority (CA),
    # requests would fail with an SSL error. Disabling verification allows
    # the evaluator to download submissions and upload results in this dev environment.
    if settings.DEBUG:
        session.verify = False

    response = session.get(source_url)

    if response.status_code != 200:
        raise Exception(f"Failed to download source code: {response.status_code}")

    with tarfile.open(fileobj=io.BytesIO(response.content)) as tar:
        tar.extractall(destination_path)


def build_evaluation_download_uri(request, location):
    if settings.EVALUATION_LINK_BASEURL:
        return settings.EVALUATION_LINK_BASEURL + location
    return request.build_absolute_uri(location)
