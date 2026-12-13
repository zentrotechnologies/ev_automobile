import logging
import secrets
from datetime import timedelta
from smtplib import SMTPException

from clinic.common import API, TEAM, ensure, require
from clinic.models import Challenge
from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.core.mail import get_connection, send_mail
from django.db import transaction
from django.http import FileResponse, Http404
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.utils.http import urlsafe_base64_encode
from rest_framework import mixins
from rest_framework.exceptions import APIException
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle

from .models import User, UserToken
from .serializers import OTP, EmailLogin, Login, Member, Profile

logger = logging.getLogger(__name__)


def revoke(user):
    UserToken.objects.filter(User=str(user.pk), isActive=True).update(isActive=False)


def session(user, data):
    revoke(user)
    user.fcmToken = data.get("fcmtoken")
    user.last_login = timezone.now()
    user.save()
    token = user.token
    UserToken.objects.create(User=str(user.pk), authToken=token)
    return Response(
        {
            "token": token,
            "user_id": str(user.pk),
            "user_name": user.Username,
            "user_role": user.userRole,
            "user_email": user.email,
            "user_mobile": user.mobileNumber,
        }
    )


class EmailUnavailable(APIException):
    status_code = 503
    default_detail = "Could not send the sign-in email. Please try again later."


def challenge_key(email):
    # Reuse the existing 10-character challenge key column. Bind the
    # password hash to the full email as well, independently of this index.
    digest = salted_hmac("customer.email.login", email, algorithm="sha256").digest()
    return urlsafe_base64_encode(digest)[:10]


class Auth(API):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "auth"

    def check_throttles(self, request):
        # Keep email sends on the stricter OTP quota, even on the shared route.
        if request.method == "POST" and isinstance(request.data, dict):
            if "otp" not in request.data and "password" not in request.data:
                self.throttle_scope = "otp"
        super().check_throttles(request)

    def login(self, request):
        if "password" in request.data:
            ensure("otp" not in request.data, "Provide either password or OTP")
            return self._password_login(request)
        if "otp" in request.data:
            return self._verify_email_code(request)
        return self._send_email_code(request)

    @transaction.atomic
    def _password_login(self, request):
        form = Login(data=request.data)
        form.is_valid(raise_exception=True)
        d = form.validated_data
        key = d.get("mobileNumber") or d["email"]
        query = (
            {"mobileNumber": key}
            if key.isdigit() and len(key) == 10
            else {"email__iexact": key}
        )
        u = (
            User.objects.select_for_update()
            .filter(**query, isActive=True, userRole__in=TEAM)
            .first()
        )
        ensure(u and u.check_password(d["password"]), "Invalid staff credentials")
        return session(u, d)

    def _send_email_code(self, request):
        form = EmailLogin(data=request.data)
        form.is_valid(raise_exception=True)
        email = form.validated_data["email"]
        if settings.EMAIL_BACKEND == "django.core.mail.backends.smtp.EmailBackend" and (
            not settings.EMAIL_HOST or not settings.DEFAULT_FROM_EMAIL
        ):
            raise EmailUnavailable("Email delivery is not configured.")
        code = f"{secrets.randbelow(1000000):06d}"
        key = challenge_key(email)
        with transaction.atomic():
            obj, _ = Challenge.objects.select_for_update().get_or_create(
                mobile=key, defaults={"expires": timezone.now(), "digest": ""}
            )
            ensure(
                obj.expires <= timezone.now() + timedelta(minutes=4),
                "Wait 60 seconds before requesting another code",
            )
            obj.expires = timezone.now() + timedelta(minutes=5)
            obj.digest = make_password(f"{email}:{code}")
            obj.attempts = 0
            obj.save()
        stage = "connection or authentication"
        try:
            with get_connection() as connection:
                stage = "message submission"
                sent = send_mail(
                    "Shree Samarth E Vehicles sign-in code",
                    f"Your sign-in code is {code}. It expires in 5 minutes. "
                    "Do not share this code. If you did not request it, ignore this email.",
                    settings.DEFAULT_FROM_EMAIL,
                    [email],
                    fail_silently=False,
                    connection=connection,
                )
                if sent != 1:
                    raise SMTPException("Message not accepted")
        except (SMTPException, OSError, ValueError) as exc:
            # SMTP exception messages may include addresses or message content.
            logger.error(
                "OTP email failed during %s on %s:%s (%s, SMTP status %s)",
                stage,
                settings.EMAIL_HOST,
                settings.EMAIL_PORT,
                type(exc).__name__,
                getattr(exc, "smtp_code", "unavailable"),
            )
            Challenge.objects.filter(pk=obj.pk, digest=obj.digest).delete()
            raise EmailUnavailable() from exc
        return Response({"channel": "email", "expires_in": 300, "resend_after": 60})

    def _verify_email_code(self, request):
        form = OTP(data=request.data)
        form.is_valid(raise_exception=True)
        d = form.validated_data
        email = d["email"]
        with transaction.atomic():
            obj = (
                Challenge.objects.select_for_update()
                .filter(
                    mobile=challenge_key(email),
                    expires__gt=timezone.now(),
                    attempts__lt=5,
                )
                .first()
            )
            if obj and check_password(f"{email}:{d['otp']}", obj.digest):
                u = User.objects.select_for_update().filter(email__iexact=email).first()
                if not u:
                    ensure(d.get("Username"), "Username is required for registration")
                    u = User(
                        Username=d["Username"],
                        mobileNumber=d.get("mobileNumber"),
                        email=email,
                        address=d.get("address", ""),
                        userRole="customer",
                    )
                    u.set_unusable_password()
                    u.save()
                ensure(
                    u.isActive and u.userRole == "customer",
                    "Customer login unavailable",
                )
                obj.delete()
                return session(u, d)
            if obj:
                obj.attempts += 1
                obj.save(update_fields=["attempts"])
        # Raise after the transaction so failed attempts are committed.
        ensure(False, "Invalid or expired OTP")


class Account(API):
    @transaction.atomic
    def profile(self, request):
        u = request.user
        if request.method == "PATCH":
            form = Profile(u, data=request.data, partial=True)
            form.is_valid(raise_exception=True)
            form.save()
        return Response(Profile(u).data)

    def photo(self, request):
        if not request.user.photo:
            raise Http404
        return FileResponse(request.user.photo.open())

    def logout(self, request):
        UserToken.objects.filter(authToken=request.auth).update(isActive=False)
        User.objects.filter(pk=request.user.pk).update(fcmToken=None)
        return Response([])

    @transaction.atomic
    def password(self, request):
        u = request.user
        require(u, *TEAM)
        new = request.data.get("password")
        ensure(
            isinstance(new, str)
            and len(new) >= 8
            and u.check_password(str(request.data.get("oldPassword", ""))),
            "Check old password and provide 8+ characters",
        )
        u.set_password(new)
        u.save()
        revoke(u)
        return Response([])


class Members(
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.UpdateModelMixin,
    mixins.RetrieveModelMixin,
    API,
):
    serializer_class = Member

    def initial(self, request, *a, **kw):
        super().initial(request, *a, **kw)
        require(request.user, *(TEAM if request.method == "GET" else ("admin",)))

    def get_queryset(self):
        q = User.objects.filter(userRole__in=TEAM)
        return q if self.request.user.userRole == "admin" else q.filter(isActive=True)

    @transaction.atomic
    def perform_update(self, serializer):
        ensure(serializer.instance != self.request.user, "Use profile for your account")
        revoke(serializer.save())
