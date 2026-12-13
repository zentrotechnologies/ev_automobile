import jwt
from django.conf import settings
from django.core.exceptions import ValidationError
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed

from .models import User, UserToken


class userJWTAuthentication(BaseAuthentication):
    def authenticate_header(self, request):
        return "Bearer"

    def authenticate(self, request):
        header = get_authorization_header(request).split()
        if not header:
            return None
        if len(header) != 2 or header[0].lower() not in (b"bearer", b"jwt", b"token"):
            raise AuthenticationFailed("Expected Bearer token")
        try:
            token = header[1].decode("ascii")
            data = jwt.decode(
                token,
                settings.SECRET_KEY,
                algorithms=["HS256"],
                options={"require": ["exp", "id", "email"]},
            )
            user = User.objects.get(id=data["id"], email=data["email"], isActive=True)
        except (
            jwt.InvalidTokenError,
            User.DoesNotExist,
            ValidationError,
            UnicodeError,
            ValueError,
        ):
            raise AuthenticationFailed("Invalid or expired token")
        if not UserToken.objects.filter(
            User=str(user.pk), authToken=token, isActive=True
        ).exists():
            raise AuthenticationFailed("Session expired")
        return user, token
