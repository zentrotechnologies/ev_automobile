import uuid
from datetime import UTC, datetime, timedelta

import jwt
from django.conf import settings
from django.contrib.auth.models import AbstractBaseUser, BaseUserManager
from django.db import models

from helpers.models import TrackingModel


class UserManager(BaseUserManager):
    def create(self, email, password, **extra_fields):
        if not email:
            raise ValueError("User must have a valid email")
        user = self.model(email=email, **extra_fields)
        user.set_password(password)
        user.save(using=self._db)
        return user


class User(AbstractBaseUser, TrackingModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    Username = models.CharField(max_length=255, null=True, blank=True)
    textPassword = models.CharField(max_length=255, null=True, blank=True)
    mobileNumber = models.BigIntegerField(unique=True, null=True, blank=True)
    email = models.EmailField(null=True, blank=True, unique=True)
    userRole = models.CharField(max_length=255, blank=True, null=True, default="User")
    fcmToken = models.TextField(null=True, blank=True)
    address = models.TextField(blank=True)
    photo = models.ImageField(upload_to="profiles/", blank=True)
    notifications = models.BooleanField(default=True)
    objects = UserManager()

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = []

    @property
    def token(self):
        token = jwt.encode(
            {
                "id": self.id.hex,
                "jti": uuid.uuid4().hex,
                "email": self.email,
                "mobile": self.mobileNumber,
                "exp": datetime.now(UTC) + timedelta(hours=24),
            },
            settings.SECRET_KEY,
            algorithm="HS256",
        )
        return token


class UserToken(TrackingModel):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    User = models.CharField(max_length=255, null=True, blank=True)
    authToken = models.TextField(null=True, blank=True)


class AllDevices(TrackingModel):
    fcmToken = models.TextField(unique=True, null=True, blank=True)
