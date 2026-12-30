"""Sales enquiries, test ride leads and private follow-up history."""

from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers as s
from rest_framework.decorators import action
from rest_framework.response import Response
from User.models import User
from User.serializers import Mobile

from . import models as m
from . import referrals
from .bookings import create_booking
from .common import API, SALES, ensure, require
from .serializers import RIDE_LABELS, Appointment, Change, member
from .workflow import change


def future_date(value):
    ensure(value >= timezone.localdate(), "Next follow-up cannot be in the past")


class NewLead(s.Serializer):
    name = s.CharField(max_length=255)
    mobile = Mobile()
    scooter = s.PrimaryKeyRelatedField(queryset=m.Scooter.objects.filter(active=True))
    assigned = member(SALES)
    internal = s.CharField(required=False, allow_blank=True)
    next_followup_date = s.DateField(
        required=False, allow_null=True, validators=[future_date]
    )


class LeadAppointment(Appointment):
    referral_code = s.CharField(required=False, allow_blank=True, max_length=12)
    notes = s.CharField(required=False, allow_blank=True)
    customer = s.UUIDField(required=False)


class FollowUp(s.ModelSerializer):
    next_followup_date = s.DateField(allow_null=True, validators=[future_date])
    actor_name = s.ReadOnlyField(source="actor.Username")

    class Meta:
        model = m.FollowUp
        fields = ("id", "actor_name", "created", "notes", "next_followup_date")
        read_only_fields = ("created",)


class Sale(s.ModelSerializer):
    reference = s.ReadOnlyField()
    lead_reference = s.ReadOnlyField(source="lead.reference")
    scooter_name = s.ReadOnlyField(source="scooter.name")
    actor_name = s.ReadOnlyField(source="actor.Username")
    scooter = s.PrimaryKeyRelatedField(queryset=m.Scooter.objects.filter(active=True))
    date = s.DateField(default=timezone.localdate)

    def validate_date(self, value):
        ensure(value <= timezone.localdate(), "Sale date cannot be in the future")
        return value

    class Meta:
        model = m.Sale
        fields = (
            "id",
            "reference",
            "lead",
            "lead_reference",
            "scooter",
            "scooter_name",
            "date",
            "amount",
            "notes",
            "actor_name",
        )


def leads():
    return m.Lead.objects.select_related(
        "referral__wallet",
        "booking__customer",
        "booking__slot",
        "booking__scooter",
        "booking__assigned",
        "assigned",
        "scooter",
        "sale",
    )


def by_status(status):
    return Q(booking__isnull=True, status=status) | Q(booking__status=status)


CONVERTED = Q(booking__converted=True) | Q(booking__isnull=True, converted=True)
OPEN = ~CONVERTED & ~by_status("cancelled")
PENDING = OPEN & Q(next_followup_date__isnull=False)


def card(lead, user, detail=False):
    ride = lead.booking
    source = ride or lead
    closed = source.converted or source.status == "cancelled"
    scooter = source.scooter
    status = "converted" if lead.converted and not ride else source.status
    data = {
        "id": lead.pk,
        "reference": lead.reference,
        "booking": lead.booking_id,
        "referral_code": lead.referral.wallet.code if hasattr(lead, "referral") else None,
        "name": ride.customer.Username if ride else lead.name,
        "mobile": str(ride.customer.mobileNumber)
        if ride and ride.customer.mobileNumber
        else lead.mobile,
        "scooter": scooter.pk,
        "scooter_name": (ride.snapshot.get("name") if ride else None) or scooter.name,
        "date": ride.date if ride else None,
        "time": ride.slot.time if ride else None,
        "time_label": ride.slot.time.strftime("%I:%M %p") if ride else None,
        "status": status,
        "status_label": RIDE_LABELS.get(source.status, source.status)
        if ride
        else status.title(),
        "converted": source.converted,
        "assigned": source.assigned_id,
        "assigned_name": source.assigned.Username if source.assigned_id else None,
        "can_assign": user.userRole == "admin"
        and not closed
        and source.status != "completed",
        "next_followup_date": None if closed else lead.next_followup_date,
        "sale_id": lead.sale.pk if hasattr(lead, "sale") else None,
    }
    if detail:
        data["internal"] = source.internal
        data["reason"] = source.reason
        data["followups"] = FollowUp(
            lead.followups.select_related("actor").order_by("-created", "-pk"),
            many=True,
        ).data
    return data


def locked(pk):
    lead = get_object_or_404(m.Lead.objects.select_for_update(), pk=pk)
    if lead.booking_id:
        lead.booking = m.Booking.objects.select_for_update().get(pk=lead.booking_id)
    return lead


class SalesAPI(API):
    lookup_value_regex = "[0-9]+"

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        require(request.user, *SALES)
        if request.method == "POST" and "assigned" in request.data:
            require(request.user, "admin")


class Leads(SalesAPI):
    serializer_class = NewLead

    def list(self, request):
        q = leads().order_by("-created", "-pk")
        params = request.query_params
        status = params.get("status", "all")
        if status == "converted":
            q = q.filter(CONVERTED)
        elif status != "all":
            ensure(status in RIDE_LABELS, "Invalid lead status")
            q = q.filter(by_status(status))
            if status == "new":
                q = q.filter(OPEN)
        if params.get("followup"):
            today = timezone.localdate()
            filters = {
                "pending": Q(),
                "today": Q(next_followup_date=today),
                "overdue": Q(next_followup_date__lt=today),
                "upcoming": Q(next_followup_date__gt=today),
            }
            key = params["followup"]
            ensure(key in filters, "Invalid follow-up filter")
            q = q.filter(PENDING, filters[key]).order_by("next_followup_date", "pk")
        if params.get("next_followup_date"):
            q = q.filter(
                PENDING,
                next_followup_date=s.DateField().run_validation(
                    params["next_followup_date"]
                ),
            )
        if term := params.get("q"):
            q = q.filter(
                Q(name__icontains=term)
                | Q(mobile__icontains=term)
                | Q(booking__customer__Username__icontains=term)
                | Q(booking__customer__mobileNumber__icontains=term)
            )
        return Response([card(obj, request.user) for obj in q])

    def retrieve(self, request, pk=None):
        return Response(card(get_object_or_404(leads(), pk=pk), request.user, True))

    @transaction.atomic
    def create(self, request):
        form = NewLead(data=request.data)
        form.is_valid(raise_exception=True)
        obj = m.Lead.objects.create(created_by=request.user, **form.validated_data)
        referrals.attach(request, lead=obj)
        return Response(card(obj, request.user, True))

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def book_appointment(self, request, pk=None):
        lead = locked(pk)
        ensure(not lead.booking_id, "Ride already booked. Reschedule the existing ride.")
        ensure(not lead.converted and lead.status == "new", "Lead closed")
        ensure(lead.scooter.active, "Scooter unavailable")
        form = LeadAppointment(data=request.data)
        form.is_valid(raise_exception=True)
        d = form.validated_data
        ensure(set(request.data) == set(d), "Use date, slot, notes, optional customer and referral_code")
        d.pop("referral_code", None)
        referrals.attach(request, lead=lead)
        ensure(d["slot"].kind == "ride", "Select a test ride slot")
        if "customer" in d:
            customer = get_object_or_404(
                User,
                pk=d.pop("customer"),
                userRole="customer",
                isActive=True,
                mobileNumber=lead.mobile,
            )
        else:
            # Keep walk-ins separate from login accounts and future registration.
            customer = User(Username=lead.name, userRole="customer", isActive=False)
            customer.set_unusable_password()
            customer.save()
        d.update(scooter=lead.scooter, assigned=lead.assigned, internal=lead.internal)
        create_booking(request.user, customer, d, lead)
        return self.retrieve(request, pk)

    @action(detail=True, methods=["post"], url_path="update")
    @transaction.atomic
    def edit(self, request, pk=None):
        lead = locked(pk)
        form = Change(data=request.data, partial=True)
        form.is_valid(raise_exception=True)
        data = form.validated_data
        ensure(data and set(request.data) == set(data), "Provide valid lead fields")
        source = lead.booking or lead
        ensure(source.status != "cancelled" and not source.converted, "Lead closed")
        if lead.booking_id:
            change(source, request.user, data)
        else:
            ensure(
                set(data) <= {"internal", "assigned", "converted", "status", "remarks"},
                "No test ride on this lead",
            )
            if "status" in data:
                ensure(
                    data["status"] == "cancelled",
                    "Book a test ride before changing its status",
                )
                ensure(
                    data.get("remarks") and not data.get("converted"),
                    "Provide a cancellation reason",
                )
                lead.status = "cancelled"
                lead.reason = data["remarks"]
            else:
                ensure("remarks" not in data, "Use internal for private notes")
            for key in ("internal", "assigned", "converted"):
                if key in data:
                    setattr(lead, key, data[key])
            lead.save()
        return self.retrieve(request, pk)

    @action(detail=True, methods=["get", "post"])
    def followups(self, request, pk=None):
        if request.method == "GET":
            lead = get_object_or_404(m.Lead, pk=pk)
            return Response(
                FollowUp(
                    lead.followups.select_related("actor").order_by("-created", "-pk"),
                    many=True,
                ).data
            )
        form = FollowUp(data=request.data)
        form.is_valid(raise_exception=True)
        with transaction.atomic():
            lead = locked(pk)
            source = lead.booking or lead
            ensure(not source.converted and source.status != "cancelled", "Lead closed")
            entry = form.save(lead=lead, actor=request.user)
            lead.next_followup_date = entry.next_followup_date
            lead.save(update_fields=["next_followup_date"])
        return Response(form.data)


class Sales(SalesAPI):
    serializer_class = Sale

    def list(self, request):
        q = m.Sale.objects.select_related("lead__booking", "actor", "scooter").order_by(
            "-date", "-pk"
        )
        if request.query_params.get("lead"):
            q = q.filter(
                lead_id=s.IntegerField(min_value=1, max_value=2**63 - 1).run_validation(
                    request.query_params["lead"]
                )
            )
        return Response(Sale(q, many=True).data)

    @transaction.atomic
    def create(self, request):
        form = Sale(data=request.data)
        form.is_valid(raise_exception=True)
        lead = locked(form.validated_data["lead"].pk)
        source = lead.booking or lead
        ensure(source.status != "cancelled", "Cannot sell against a cancelled lead")
        ensure(not m.Sale.objects.filter(lead=lead).exists(), "Sale already recorded")
        referrals.attach(request, lead=lead)
        form.save(lead=lead, actor=request.user)
        referrals.credit(lead=lead)
        source.converted = True
        source.save(update_fields=["converted"])
        lead.next_followup_date = None
        lead.save(update_fields=["next_followup_date"])
        return Response(form.data)
