"""Delivery codes are issued and consumed while the booking is locked."""

import logging
import secrets
from datetime import timedelta
from smtplib import SMTPException

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.core.mail import send_mail
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.utils.http import urlsafe_base64_encode
from rest_framework.exceptions import APIException

from .common import ensure
from .models import Challenge

logger = logging.getLogger(__name__)


class DeliveryEmailUnavailable(APIException):
    status_code = 503
    default_detail = "Could not send the delivery email. Please try again later."


def identity(booking):
    customer = booking.customer
    ensure(customer.email and customer.isActive, "An active customer email is required")
    return f"{booking.pk}:{customer.pk}:{customer.email}"


def key(subject):
    digest = salted_hmac("vehicle.delivery", subject, algorithm="sha256").digest()
    return urlsafe_base64_encode(digest)[:10]


def send(booking):
    info = {"channel": "email", "expires_in": 300, "resend_after": 60}
    if settings.EV_DEMO:
        return {"channel": "demo"}
    subject = identity(booking)
    now = timezone.now()
    challenge, _ = Challenge.objects.select_for_update().get_or_create(
        mobile=key(subject), defaults={"expires": now, "digest": ""}
    )
    ensure(
        challenge.expires <= now + timedelta(seconds=240),
        "Wait 60 seconds before requesting another code",
    )
    code = f"{secrets.randbelow(1000000):06d}"
    challenge.digest = make_password(f"delivery:{subject}:{code}")
    challenge.expires = now + timedelta(seconds=300)
    challenge.attempts = 0
    challenge.save()
    # Raise inside the caller's transaction so a failed resend preserves the old code.
    if settings.EMAIL_BACKEND == "django.core.mail.backends.smtp.EmailBackend" and (
        not settings.EMAIL_HOST or not settings.DEFAULT_FROM_EMAIL
    ):
        raise DeliveryEmailUnavailable("Email delivery is not configured.")
    try:
        sent = send_mail(
            f"Confirm vehicle delivery {booking.reference}",
            f"Your vehicle delivery code is {code}. It expires in 5 minutes. "
            "Enter it in the app only after receiving your vehicle. "
            "Do not share it with anyone, including staff.",
            settings.DEFAULT_FROM_EMAIL,
            [booking.customer.email],
            fail_silently=False,
        )
    except (SMTPException, OSError, ValueError) as exc:
        logger.error(
            "Delivery email failed for booking %s (%s)", booking.pk, type(exc).__name__
        )
        raise DeliveryEmailUnavailable() from exc
    if sent != 1:
        raise DeliveryEmailUnavailable()
    return info


def consume(booking, code):
    if settings.EV_DEMO:
        return code == "123456"
    subject = identity(booking)
    challenge = (
        Challenge.objects.select_for_update()
        .filter(mobile=key(subject), expires__gt=timezone.now(), attempts__lt=5)
        .first()
    )
    if not challenge:
        return False
    if check_password(f"delivery:{subject}:{code}", challenge.digest):
        challenge.delete()
        return True
    challenge.attempts += 1
    challenge.save(update_fields=["attempts"])
    return False
