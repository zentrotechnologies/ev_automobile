from django.conf import settings
from django.db import transaction
from django.db.models import Prefetch, Q
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from rest_framework import mixins
from rest_framework import serializers as fields
from rest_framework.decorators import action
from rest_framework.response import Response
from User.models import User

from . import delivery_otp, referrals
from . import models as m
from . import serializers as s
from .common import API, SALES, SERVICE, TEAM, ensure, require
from .receipt import receipt
from .workflow import FINISHED, business, change, record, reserve


def visible(u):
    q = m.Booking.objects.all()
    if u.userRole == "customer":
        return q.filter(customer=u)
    require(u, *TEAM)
    if u.userRole not in SALES:
        q = q.filter(vehicle__isnull=False)
    if u.userRole not in SERVICE:
        q = q.filter(scooter__isnull=False)
    return q


def search(q, term):
    if not term:
        return q
    match = (
        Q(customer__Username__icontains=term)
        | Q(customer__mobileNumber__icontains=term)
        | Q(vehicle__registration__icontains=term)
        | Q(snapshot__registration__icontains=term)
    )
    prefix, _, number = term.upper().rpartition("-")
    if number.isdigit() and len(number) <= 12:
        match |= (
            Q(job__pk=int(number)) if prefix.startswith("JC") else Q(pk=int(number))
        )
    return q.filter(match)


def form(cls, request, obj=None, partial=False):
    f = cls(obj, data=request.data, partial=partial, context={"request": request})
    f.is_valid(raise_exception=True)
    return f


def create_booking(actor, customer, d, lead=None):
    """Reserve and record within the caller's transaction."""
    reserve(d["slot"], d["date"])
    problems = d.pop("problems", [])
    address = d.pop("address", None)
    snapshot = (
        dict(s.Vehicle(d["vehicle"]).data)
        if "vehicle" in d
        else {"name": d["scooter"].name}
    )
    pickup_member = d.pop("assigned", None) if address else None
    b = m.Booking.objects.create(customer=customer, snapshot=snapshot, status="", **d)
    b.problems.set(problems)
    if address:
        m.Pickup.objects.create(booking=b, address=address, assigned=pickup_member)
    if lead:
        lead.booking = b
        lead.save(update_fields=["booking"])
    record(
        b,
        actor,
        "new",
        "Pickup requested" if address else "Booking received",
    )
    return b


class Bookings(mixins.ListModelMixin, mixins.RetrieveModelMixin, API):
    serializer_class = s.Booking
    lookup_value_regex = "[0-9]+"

    def get_queryset(self):
        q = visible(self.request.user)
        if self.action in ("retrieve", "list"):
            q = q.select_related(
                "customer",
                "lead__referral__wallet",
                "referral__wallet",
                "job__referraldiscount",
                "scooter",
                "slot",
                "assigned",
                "pickup",
                "checkin__received_by",
                "job__technician",
                "delivery__slot",
                "delivery__handover__acceptance",
                "delivery__handover__delivered_by",
            ).prefetch_related(
                "problems",
                Prefetch(
                    "timeline",
                    queryset=m.Activity.objects.select_related("actor").order_by(
                        "created", "pk"
                    ),
                ),
                "photos",
                "job__tasks",
            )
        if self.action == "list":
            p = self.request.query_params
            for key in ["status", "vehicle", "customer", "date"]:
                if p.get(key):
                    field = {
                        "date": fields.DateField(),
                        "vehicle": fields.IntegerField(
                            min_value=1, max_value=2**63 - 1
                        ),
                        "customer": fields.UUIDField(),
                    }.get(key, fields.CharField())
                    q = q.filter(**{key: field.run_validation(p[key])})
            filters = {
                "rides": {"scooter__isnull": False},
                "services": {"vehicle__isnull": False},
                "pickups": {"pickup__isnull": False},
                "jobs": {"job__isnull": False},
                "deliveries": {"delivery__isnull": False},
                "acceptances": {"status": "accepted"},
            }
            if p.get("type"):
                ensure(p["type"] in filters, "Invalid type")
                q = q.filter(**filters[p["type"]])
            if p.get("bucket") == "active":
                q = q.exclude(status__in=FINISHED)
            if p.get("bucket") == "completed":
                q = q.filter(status__in=["completed", "accepted"])
            if p.get("bucket") == "cancelled":
                q = q.filter(status="cancelled")
            q = search(q, p.get("q"))
        return q.order_by("-created")

    @action(detail=False, methods=["get"], url_path="sales_members")
    def sales_members(self, request):
        require(request.user, "admin")
        members = User.objects.filter(isActive=True, userRole__in=SALES).order_by(
            "Username", "pk"
        )
        return Response(list(members.values("id", "Username", "userRole")))

    def lock(self):
        return get_object_or_404(
            visible(self.request.user).select_for_update(), pk=self.kwargs["pk"]
        )

    def result(self, b):
        return Response(self.get_serializer(self.get_queryset().get(pk=b.pk)).data)

    @transaction.atomic
    def create(self, request):
        if "assigned" in request.data:
            require(request.user, "admin")
        if request.user.userRole == "customer":
            ensure(
                "customer" not in request.data, "Customers can only book for themselves"
            )
        d = form(s.NewBooking, request).validated_data
        customer = d.pop("customer", request.user)
        b = create_booking(request.user, customer, d)
        if b.scooter_id:
            referrals.attach(request, lead=b.lead)
        else:
            referrals.attach(request, service=b)
        return self.result(b)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def update_status(self, request, pk=None):
        b = self.lock()
        previous = b.status
        change(b, request.user, form(s.Change, request, partial=True).validated_data)
        if previous != "ready" and b.status == "ready":
            referrals.credit(service=b)
        return self.result(b)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def checkin(self, request, pk=None):
        require(request.user, *SERVICE)
        b = self.lock()
        ensure(
            (b.slot.kind == "visit" and b.status == "confirmed")
            or b.status == "picked_up",
            "Confirm arrival or complete pickup first",
        )
        f = form(s.Checkin, request)
        ensure(
            f.validated_data["odometer"] >= (b.snapshot.get("odometer") or 0),
            "Reading below booking odometer",
        )
        referrals.attach(request, service=b)
        f.save(booking=b, received_by=request.user)
        record(b, request.user, "received")
        return self.result(b)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def job(self, request, pk=None):
        require(request.user, *SERVICE)
        b = self.lock()
        ensure(b.status == "received", "Check in first. Only one job allowed")
        referrals.attach(request, service=b)
        form(s.Job, request).save(booking=b)
        record(b, request.user, "job_created")
        return self.result(b)

    @action(detail=True, methods=["post"], url_path="job/update")
    @transaction.atomic
    def edit_job(self, request, pk=None):
        require(request.user, *SERVICE)
        b = self.lock()
        f = form(s.Job, request, self.editable(b), True)
        referrals.attach(request, service=b)
        f.save()
        record(
            b,
            request.user,
            b.status,
            f.validated_data.get("update", ""),
            "update" in f.validated_data,
        )
        return self.result(b)

    def editable(self, b):
        ensure(
            b.status
            in (
                "job_created",
                "inspection",
                "servicing",
                "waiting_parts",
                "quality_check",
            ),
            "Job unavailable or closed",
        )
        return b.job

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def tasks(self, request, pk=None):
        require(request.user, *SERVICE)
        b = self.lock()
        form(s.Task, request).save(job=self.editable(b))
        record(b, request.user, b.status, notify=False)
        return self.result(b)

    @action(
        detail=True,
        methods=["post"],
        url_path=r"tasks/(?P<task_id>[0-9]+)/(?P<operation>update|delete)",
    )
    @transaction.atomic
    def task(self, request, pk=None, task_id=None, operation=None):
        require(request.user, *SERVICE)
        b = self.lock()
        task = get_object_or_404(self.editable(b).tasks, pk=task_id)
        if operation == "delete":
            task.delete()
        else:
            form(s.Task, request, task, True).save()
        record(b, request.user, b.status, notify=False)
        return self.result(b)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def redeem(self, request, pk=None):
        require(request.user, "customer")
        b = self.lock()
        referrals.redeem(b, request.user, request.data.get("amount"))
        return self.result(b)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def delivery(self, request, pk=None):
        require(request.user, "customer")
        b = self.lock()
        ensure(b.status == "ready", "Vehicle must be ready with no existing request")
        d = form(s.Return, request).validated_data
        reserve(d["slot"], d["date"])
        m.Delivery.objects.create(booking=b, **d)
        record(
            b,
            request.user,
            "collection" if d["slot"].kind == "collection" else "drop_requested",
        )
        return self.result(b)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def handover(self, request, pk=None):
        require(request.user, *SERVICE)
        b = self.lock()
        ensure(
            b.status in ("out_for_delivery", "collection"), "No delivery in progress"
        )
        f = form(s.Handover, request)
        ensure(
            f.validated_data["odometer"] >= b.checkin.odometer,
            "Odometer below check-in reading",
        )
        f.save(
            delivery=b.delivery,
            delivered_by=request.user,
            declaration=business().declaration,
        )
        record(b, request.user, "pending_acceptance")
        result = self.result(b)
        result.data["delivery_otp"] = delivery_otp.send(b)
        return result

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def resend_delivery_otp(self, request, pk=None):
        require(request.user, "customer", *SERVICE)
        b = self.lock()
        ensure(b.status == "pending_acceptance", "No pending handover")
        return Response(delivery_otp.send(b))

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def issue(self, request, pk=None):
        require(request.user, "customer")
        b = self.lock()
        ensure(b.status == "pending_acceptance", "No pending handover")
        remarks = fields.CharField(max_length=2000).run_validation(
            request.data.get("remarks")
        )
        record(b, request.user, b.status, "Issue reported: " + remarks)
        return self.result(b)

    @action(detail=True, methods=["post"])
    def accept(self, request, pk=None):
        # Commit a failed attempt before returning a validation error.
        result = self._accept(request)
        ensure(result is not None, "Invalid or expired delivery OTP")
        return result

    @transaction.atomic
    def _accept(self, request):
        require(request.user, "customer")
        b = self.lock()
        ensure(b.status == "pending_acceptance", "No pending handover")
        ensure(
            fields.BooleanField().run_validation(request.data.get("confirmed")),
            "Confirmation required",
        )
        code = fields.RegexField(r"^[0-9]{6}$").run_validation(request.data.get("otp"))
        if not delivery_otp.consume(b, code):
            return None
        h = b.delivery.handover
        u = request.user
        proof = {
            "booked_at": b.created.isoformat(),
            "customer_id": str(u.pk),
            "name": u.Username,
            "mobile": str(u.mobileNumber),
            "vehicle": b.snapshot,
            "booking": b.reference,
            "job": b.job.reference,
            "summary": b.job.summary,
            "ready_at": b.job.ready_at.isoformat(),
            "delivery": b.delivery.reference,
            "method": b.delivery.slot.kind,
            "address": b.delivery.address,
            "handover_at": h.created.isoformat(),
            "delivered_by": h.delivered_by.Username,
            "staff_id": str(h.delivered_by_id),
            "declaration": h.declaration,
            "confirmed": True,
            "verification": "Demo OTP" if settings.EV_DEMO else "Customer email OTP",
            "remarks": fields.CharField(
                allow_blank=True, max_length=2000
            ).run_validation(request.data.get("remarks", "")),
        }
        m.Acceptance.objects.create(handover=h, proof=proof)
        m.Vehicle.objects.filter(pk=b.vehicle_id).filter(
            Q(odometer__isnull=True) | Q(odometer__lt=h.odometer)
        ).update(odometer=h.odometer)
        record(b, u, "accepted")
        return self.result(b)

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def correction(self, request, pk=None):
        require(request.user, "admin")
        b = self.lock()
        ensure(b.status == "accepted", "No acceptance on record")
        remarks = fields.CharField(max_length=2000).run_validation(
            request.data.get("remarks")
        )
        record(b, request.user, b.status, "Acceptance correction: " + remarks)
        return self.result(b)

    @action(detail=True)
    def receipt(self, request, pk=None):
        b = self.get_object()
        ensure(b.status == "accepted", "Receipt unavailable")
        return receipt(b.delivery.handover.acceptance, business())

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def photos(self, request, pk=None):
        b = self.lock()
        stage = request.data.get("stage")
        ensure(b.vehicle_id and b.status not in FINISHED, "Service unavailable")
        ensure(isinstance(stage, str), "Specify photo stage")
        if request.user.userRole == "customer":
            ensure(
                stage == "problem"
                and b.status == "new"
                and b.photos.filter(stage="problem").count() < 5,
                "Up to five problem photos on new bookings",
            )
        else:
            allowed = {
                "pickup": ("pickup_started", "pickup_scheduled", "picked_up"),
                "checkin": ("received",),
                "handover": ("out_for_delivery", "collection", "pending_acceptance"),
            }
            ensure(
                stage in allowed
                and b.status in allowed[stage]
                or stage in ("inspection", "before", "after")
                and hasattr(b, "job")
                and not b.job.ready_at,
                "Invalid photo stage",
            )
        form(s.Photo, request).save(booking=b)
        return self.result(b)

    @action(detail=True, url_path=r"photos/(?P<photo_id>[0-9]+)")
    def photo(self, request, pk=None, photo_id=None):
        photo = get_object_or_404(self.get_object().photos, pk=photo_id)
        if photo.stage in ("inspection", "before", "after"):
            require(request.user, *SERVICE)
        return FileResponse(photo.image.open(), as_attachment=True)
