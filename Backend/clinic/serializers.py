from django.utils import timezone
from rest_framework import serializers as s
from User.models import User
from User.serializers import Mobile, Profile

from . import models as m
from .common import SALES, SERVICE, ensure, require


def model_form(entity, included="__all__", readonly=()):
    class Form(s.ModelSerializer):
        class Meta:
            model = entity
            fields = included

            read_only_fields = readonly

    Form.__name__ = entity.__name__ + "Serializer"
    return Form


Brand = model_form(m.Brand)
Scooter = model_form(m.Scooter)
Problem = model_form(m.Problem)


class Address(model_form(m.Address, readonly=("owner",))):
    owner = s.UUIDField(source="owner_id", read_only=True)
    pin = s.RegexField(r"^[1-9][0-9]{5}$")
    alternate = Mobile(required=False, allow_blank=True)


class Business(model_form(m.Business)):
    holidays = s.ListField(child=s.DateField(), required=False)

    def validate_holidays(self, values):
        return [v.isoformat() for v in values]

    def validate_weekdays(self, value):
        ensure(set(value) <= set("0123456"), "Use 0 Monday to 6 Sunday")
        return value

    def validate(self, data):
        ensure(
            data.get("opens", self.instance.opens)
            < data.get("closes", self.instance.closes),
            "Invalid business hours",
        )
        return data


class Slot(model_form(m.Slot)):
    def validate(self, data):
        if self.instance and (
            self.instance.booking_set.exists() or self.instance.delivery_set.exists()
        ):
            for k in ("kind", "time"):
                ensure(
                    k not in data or data[k] == getattr(self.instance, k),
                    "Deactivate a used slot and create a new one",
                )
        return data


class Vehicle(model_form(m.Vehicle, readonly=("owner", "active"))):
    owner = s.UUIDField(source="owner_id", read_only=True)
    brand = s.PrimaryKeyRelatedField(queryset=m.Brand.objects.filter(active=True))
    brand_name = s.CharField(source="brand.name", read_only=True)

    def validate_registration(self, v):
        return v.upper()


def member(roles=SERVICE):
    return s.PrimaryKeyRelatedField(
        queryset=User.objects.filter(isActive=True, userRole__in=roles), required=False
    )


class Appointment(s.Serializer):
    slot = s.PrimaryKeyRelatedField(queryset=m.Slot.objects.filter(active=True))
    date = s.DateField()


class NewBooking(Appointment):
    customer = s.PrimaryKeyRelatedField(
        pk_field=s.UUIDField(),
        queryset=User.objects.filter(userRole="customer", isActive=True),
        required=False,
    )
    assigned = member((*SALES, *SERVICE))
    scooter = s.PrimaryKeyRelatedField(
        queryset=m.Scooter.objects.filter(active=True), required=False
    )
    vehicle = s.PrimaryKeyRelatedField(
        queryset=m.Vehicle.objects.filter(active=True, brand__active=True),
        required=False,
    )
    problems = s.PrimaryKeyRelatedField(
        queryset=m.Problem.objects.filter(active=True), many=True, required=False
    )
    notes = s.CharField(required=False, allow_blank=True)
    address = Address(required=False)

    def validate(self, d):
        actor = self.context["request"].user
        kind = d["slot"].kind
        roles = SALES if kind == "ride" else SERVICE
        if actor.userRole != "customer":
            require(actor, *roles)
            ensure("customer" in d, "Select a customer")
        if "assigned" in d:
            ensure(d["assigned"].userRole in roles, "Invalid team member")
        if kind == "ride":
            ensure(
                "scooter" in d and "vehicle" not in d and not d.get("problems"),
                "Choose a scooter for a ride",
            )
        else:
            ensure(
                kind in ("visit", "pickup")
                and d.get("vehicle")
                and "scooter" not in d
                and d["vehicle"].owner_id == d.get("customer", actor).pk
                and d.get("problems"),
                "Select your vehicle and problems",
            )
        ensure(
            (kind == "pickup") == ("address" in d), "Address required only for pickup"
        )
        return d


class Return(Appointment):
    address = Address(required=False)
    instructions = s.CharField(required=False, allow_blank=True)

    def validate(self, d):
        ensure(
            d["slot"].kind in ("drop", "collection")
            and (d["slot"].kind == "drop") == ("address" in d),
            "Choose collection or drop with address",
        )
        return d


class Checkin(model_form(m.Checkin, readonly=("booking", "created", "received_by"))):
    received_name = s.CharField(source="received_by.Username", read_only=True)


class Task(model_form(m.Task, readonly=("job",))):
    technician = member()


class Job(model_form(m.Job, readonly=("booking", "created", "ready_at"))):
    technician_name = s.CharField(
        source="technician.Username", default=None, read_only=True
    )
    technician = member()
    tasks = Task(many=True, required=False)
    reference = s.ReadOnlyField()
    estimate = s.DecimalField(max_digits=12, decimal_places=2, read_only=True)

    def to_representation(self, obj):
        data = super().to_representation(obj)
        discount = getattr(obj, "referraldiscount", None)
        amount = discount.amount if discount else 0
        data["referral_discount"] = f"{amount:.2f}"
        data["gross_total"] = f"{obj.final + amount:.2f}"
        return data

    def validate_expected(self, v):
        ensure(v > timezone.now(), "Expected completion must be in the future")
        return v

    def create(self, data):
        tasks = data.pop("tasks", [])
        obj = super().create(data)
        for task in tasks:
            m.Task.objects.create(job=obj, **task)
        return obj

    def update(self, obj, data):
        ensure("tasks" not in data, "Use task actions to edit tasks")
        return super().update(obj, data)


class Handover(
    model_form(
        m.Handover, readonly=("delivery", "delivered_by", "created", "declaration")
    )
):
    staff_name = s.CharField(source="delivered_by.Username", read_only=True)
    acceptance = model_form(m.Acceptance, ["id", "reference", "created", "proof"])(
        read_only=True
    )


class Delivery(model_form(m.Delivery)):
    reference = s.ReadOnlyField()
    handover = Handover(read_only=True)
    schedule = Slot(source="slot", read_only=True)


class Change(s.Serializer):
    status = s.CharField(required=False)
    assigned = member((*SALES, *SERVICE))
    internal = s.CharField(required=False, allow_blank=True)
    remarks = s.CharField(required=False, allow_blank=True, max_length=2000)
    converted = s.BooleanField(required=False)
    slot = s.PrimaryKeyRelatedField(
        queryset=m.Slot.objects.filter(active=True), required=False
    )
    date = s.DateField(required=False)


class Activity(model_form(m.Activity)):
    actor_name = s.CharField(source="actor.Username", default=None, read_only=True)


RIDE_LABELS = {
    "new": "New Booking",
    "confirmed": "Confirmed",
    "completed": "Test Ride Completed",
    "cancelled": "Cancelled",
    "rescheduled": "Rescheduled",
}


class Booking(model_form(m.Booking)):
    reference = s.ReadOnlyField()
    customer = Profile(read_only=True)
    schedule = Slot(source="slot", read_only=True)
    assigned_name = s.CharField(
        source="assigned.Username", read_only=True, default=None
    )
    pickup = model_form(m.Pickup)(read_only=True)
    checkin = Checkin(read_only=True)
    job = Job(read_only=True)
    delivery = Delivery(read_only=True)
    timeline = Activity(many=True, read_only=True)
    problem_names = s.SlugRelatedField(
        source="problems", slug_field="name", many=True, read_only=True
    )
    photos = s.SerializerMethodField()

    def get_photos(self, obj):
        return [
            {"stage": p.stage, "url": f"/api/bookings/{obj.pk}/photos/{p.pk}"}
            for p in obj.photos.all()
            if p.stage not in ("inspection", "before", "after")
            or self.context["request"].user.userRole != "customer"
        ]

    def to_representation(self, obj):
        d = super().to_representation(obj)
        d["customer"].pop("photo", None)
        if self.context["request"].user.userRole != "customer":
            source = getattr(obj, "lead", None) if obj.scooter_id else obj
            referral = getattr(source, "referral", None)
            d["referral_code"] = referral.wallet.code if referral else None
        if obj.scooter_id:
            if not obj.customer.isActive and hasattr(obj, "lead"):
                d["customer"]["mobileNumber"] = obj.lead.mobile
            d["status_label"] = RIDE_LABELS.get(obj.status, obj.status)
            d["scooter_name"] = obj.snapshot.get("name") or obj.scooter.name
            d["time_label"] = obj.slot.time.strftime("%I:%M %p")
        if self.context["request"].user.userRole == "customer":
            for k in ("internal", "converted"):
                d.pop(k, None)
            if d["job"]:
                for k in ("tasks", "internal", "diagnosis", "parts", "repairs"):
                    d["job"].pop(k, None)
            if d["checkin"]:
                d["checkin"].pop("notes", None)
        return d


class Photo(model_form(m.Photo, readonly=("created", "booking"))):
    def validate_image(self, image):
        ensure(
            image.size <= 5 * 1024 * 1024
            and image.content_type in ("image/jpeg", "image/png", "image/webp"),
            "Upload JPEG, PNG or WebP up to 5 MB",
        )
        return image
