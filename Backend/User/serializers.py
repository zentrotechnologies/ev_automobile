from clinic.common import TEAM, ensure
from rest_framework import serializers as s

from .models import User


class Mobile(s.RegexField):
    def __init__(self, **kwargs):
        super().__init__(r"^[6-9][0-9]{9}$", **kwargs)


class Login(s.Serializer):
    email = s.CharField(required=False)
    mobileNumber = Mobile(required=False)
    password = s.CharField(trim_whitespace=False)
    fcmtoken = s.CharField(required=False, allow_blank=True)

    def validate(self, data):
        ensure(
            data.get("email") or data.get("mobileNumber"), "Enter email or mobileNumber"
        )
        return data


class EmailLogin(s.Serializer):
    email = s.EmailField(max_length=254)

    def validate_email(self, value):
        return value.lower()


class OTP(EmailLogin):
    otp = s.RegexField(r"^[0-9]{6}$")
    fcmtoken = s.CharField(required=False, allow_blank=True)


class ResetPassword(EmailLogin):
    otp = s.RegexField(r"^[0-9]{6}$")
    newPassword = s.CharField(
        min_length=8, max_length=128, trim_whitespace=False, write_only=True
    )


class Registration(s.Serializer):
    registration_token = s.CharField(max_length=1024)
    Username = s.CharField(max_length=255)
    mobileNumber = Mobile()
    address = s.CharField(required=False, allow_blank=True)
    fcmtoken = s.CharField(required=False, allow_blank=True)


class Profile(s.ModelSerializer):
    mobileNumber = Mobile(required=False)

    def validate_mobileNumber(self, value):
        ensure(
            self.instance.userRole == "customer" and self.instance.mobileNumber is None,
            "Only a missing customer mobile number can be added",
        )
        return int(value)

    class Meta:
        model = User
        fields = [
            "id",
            "Username",
            "mobileNumber",
            "email",
            "address",
            "userRole",
            "notifications",
            "photo",
        ]
        extra_kwargs = {"email": {"required": False}}
        read_only_fields = ["userRole"]

    def validate_email(self, value):
        ensure(
            value and value.lower() == (self.instance.email or "").lower(),
            "The sign-in email cannot be changed from the profile",
        )
        return self.instance.email

    def validate_Username(self, value):
        ensure(value, "Name is required")
        return value

    def to_representation(self, obj):
        data = super().to_representation(obj)
        data["photo"] = "/api/user/photo" if obj.photo else None
        return data


class Member(s.ModelSerializer):
    userRole = s.ChoiceField(choices=TEAM)
    password = s.CharField(write_only=True, min_length=8, trim_whitespace=False)
    mobileNumber = Mobile()
    Username = s.CharField(max_length=255)
    email = s.EmailField()

    class Meta:
        model = User
        fields = [
            "id",
            "Username",
            "mobileNumber",
            "email",
            "userRole",
            "isActive",
            "password",
        ]

    def validate_email(self, value):
        return value.lower()

    def create(self, data):
        return User.objects.create(**data)

    def update(self, obj, data):
        if "password" in data:
            obj.set_password(data.pop("password"))
        return super().update(obj, data)
