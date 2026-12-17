import time
from collections import Counter
from datetime import timedelta

from django.db.models import Count, Max, Q
from django.http import FileResponse, Http404, StreamingHttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import mixins
from rest_framework import serializers as fields
from rest_framework.decorators import action
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from User.jwt import userJWTAuthentication
from User.models import User
from User.serializers import Profile

from . import models as m
from . import serializers as s
from .bookings import form, search, visible
from .common import API, SALES, TEAM, ensure, require
from .sales import PENDING
from .workflow import FINISHED, business, remaining


class Crud(
    mixins.ListModelMixin,
    mixins.CreateModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    API,
):
    lookup_value_regex = "[0-9]+"

    @action(detail=True, methods=["post"], url_path="update")
    def edit(self, request, pk=None):
        return self.partial_update(request, pk=pk)


class Catalog(Crud):
    def get_queryset(self):
        q = self.serializer_class.Meta.model.objects.order_by("pk")
        return q if self.request.user.userRole == "admin" else q.filter(active=True)

    def initial(self, request, *a, **kw):
        super().initial(request, *a, **kw)
        if request.method == "POST":
            require(request.user, "admin")


class Brands(Catalog):
    serializer_class = s.Brand

    def get_queryset(self):
        return super().get_queryset().order_by("-featured", "pk")


class Scooters(Catalog):
    serializer_class = s.Scooter


class Problems(Catalog):
    serializer_class = s.Problem


class Slots(Catalog):
    serializer_class = s.Slot

    @action(detail=False)
    def available(self, request):
        p = request.query_params
        date = fields.DateField().run_validation(p.get("date"))
        config = business()
        result = []
        for slot in self.get_queryset().filter(kind=p.get("kind")).order_by("time"):
            n = remaining(slot, date, config)
            if n:
                result.append(dict(s.Slot(slot).data, remaining=n))
        return Response(result)


class Owned(Crud, mixins.DestroyModelMixin):
    @action(detail=True, methods=["post"], url_path="delete")
    def remove(self, request, pk=None):
        return self.destroy(request, pk=pk)

    def get_queryset(self):
        require(self.request.user, "customer")
        return self.serializer_class.Meta.model.objects.filter(owner=self.request.user)

    def perform_create(self, serializer):
        require(self.request.user, "customer")
        serializer.save(owner=self.request.user)


class Addresses(Owned):
    serializer_class = s.Address


class Vehicles(Owned):
    serializer_class = s.Vehicle

    def get_queryset(self):
        return super().get_queryset().filter(active=True)

    def perform_update(self, serializer):
        if serializer.instance.booking_set.exclude(status__in=FINISHED).exists():
            ensure(
                set(serializer.validated_data) <= {"odometer"},
                "Vehicle details are locked during service",
            )
        serializer.save()

    def perform_destroy(self, obj):
        obj.active = False
        obj.save()


class Notices(mixins.ListModelMixin, API):
    serializer_class = s.model_form(m.Notice)
    lookup_value_regex = "[0-9]+"

    def get_queryset(self):
        return m.Notice.objects.filter(
            user=self.request.user, booking__in=visible(self.request.user)
        ).order_by("-id")

    def list(self, request):
        q = self.get_queryset()
        after = fields.IntegerField(min_value=0, max_value=2**63 - 1).run_validation(
            request.query_params.get("after", 0)
        )
        return Response(
            {
                "unread": q.filter(read=False).count(),
                "items": self.get_serializer(q.filter(id__gt=after), many=True).data,
            }
        )

    @action(detail=False)
    def stream(self, request):
        ensure(request.user.notifications, "Live notifications disabled in profile")
        after = fields.IntegerField(min_value=0, max_value=2**63 - 1).run_validation(
            request.headers.get("Last-Event-ID", request.query_params.get("after", 0))
        )

        def events():
            cursor = after
            yield "retry: 2000\n\n"
            for _ in range(15):
                try:
                    user, _ = userJWTAuthentication().authenticate(request)
                except AuthenticationFailed:
                    return
                if user.userRole != request.user.userRole or not user.notifications:
                    return
                for notice in (
                    self.get_queryset().filter(pk__gt=cursor).order_by("id")[:100]
                ):
                    cursor = notice.pk
                    yield f"id: {cursor}\ndata: {JSONRenderer().render(self.get_serializer(notice).data).decode()}\n\n"
                time.sleep(2)

        return StreamingHttpResponse(
            events(),
            content_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @action(detail=True, methods=["post"])
    def read(self, request, pk=None):
        obj = self.get_object()
        obj.read = True
        obj.save()
        return Response([])

    @action(detail=False, methods=["post"])
    def read_all(self, request):
        return Response(
            {"updated": self.get_queryset().filter(read=False).update(read=True)}
        )


def stats(q, today=None):
    today = today or timezone.localdate()
    rides = q.filter(scooter__isnull=False)
    services = q.filter(vehicle__isnull=False)

    def counts(query):
        return dict(query.values_list("status").annotate(total=Count("id")))

    ride_counts = counts(rides)
    service_counts = counts(services)
    return {
        "rides": ride_counts,
        "services": service_counts,
        "total_rides": sum(ride_counts.values()),
        "total_services": sum(service_counts.values()),
        "followups": ride_counts.get("new", 0) + ride_counts.get("rescheduled", 0),
        "under_service": sum(
            service_counts.get(status, 0)
            for status in ("inspection", "servicing", "waiting_parts", "quality_check")
        ),
        **rides.aggregate(
            converted=Count("id", filter=Q(converted=True)),
            upcoming=Count("id", filter=Q(date__gte=today) & ~Q(status__in=FINISHED)),
            today_rides=Count("id", filter=Q(date=today) & ~Q(status="cancelled")),
        ),
        **services.aggregate(
            today_services=Count("id", filter=Q(date=today) & ~Q(status="cancelled")),
            pending_pickups=Count(
                "id",
                filter=Q(pickup__isnull=False, checkin__isnull=True)
                & ~Q(status="cancelled"),
            ),
            active_jobs=Count(
                "id", filter=Q(job__isnull=False) & ~Q(status="accepted")
            ),
            pending_deliveries=Count(
                "id", filter=Q(delivery__isnull=False) & ~Q(status="accepted")
            ),
        ),
    }


def dashboard_cards(totals):
    rides, services = totals["rides"], totals["services"]
    return {
        "sales_overview": {
            "new_test_ride_leads": rides.get("new", 0),
            "today_test_rides": totals["today_rides"],
            "pending_followups": totals["pending_followups"],
            "completed_rides": rides.get("completed", 0),
        },
        "ev_clinic_overview": {
            "new_bookings": services.get("new", 0),
            "pickups": totals["pending_pickups"],
            "in_service": totals["under_service"],
            "ready": services.get("ready", 0),
            "deliveries": totals["pending_deliveries"],
            "completed": services.get("accepted", 0),
        },
    }


SCHEDULE_LABELS = {
    "ride": "Test Ride",
    "visit": "Clinic Visit",
    "pickup": "Pickup",
    "drop": "Delivery",
    "collection": "Collection",
}


def daily_schedule(q, today):
    schedule = []
    bookings = (
        q.exclude(status__in=FINISHED)
        .filter(Q(date=today) | Q(delivery__date=today))
        .select_related(
            "slot",
            "customer",
            "delivery__slot",
            "pickup",
            "job",
            "scooter",
            "vehicle__brand",
        )
        .order_by("pk")
    )
    for b in bookings:
        if b.scooter_id:
            vehicle = b.snapshot.get("name") or b.scooter.name
        else:
            brand = b.snapshot.get("brand_name") or b.vehicle.brand.name
            model = b.snapshot.get("model") or b.vehicle.model
            vehicle = f"{brand} {model}"
        job = getattr(b, "job", None)
        for item in (b, getattr(b, "delivery", None)):
            if not item or item.date != today:
                continue
            kind = item.slot.kind
            status_label = b.status.replace("_", " ").title()
            if (
                kind == "pickup"
                and getattr(getattr(b, "pickup", None), "assigned_id", None)
                and b.status
                in (
                    "new",
                    "confirmed",
                    "rescheduled",
                    "pickup_confirmed",
                    "pickup_scheduled",
                )
            ):
                status_label = "Assigned"
            schedule.append(
                {
                    "booking": b.pk,
                    "reference": b.reference,
                    "customer": b.customer.Username,
                    "time": item.slot.time,
                    "kind": kind,
                    "status": b.status,
                    "vehicle_name": vehicle,
                    "job_card_reference": job.reference if job else None,
                    "time_label": item.slot.time.strftime("%I:%M %p"),
                    "kind_label": SCHEDULE_LABELS[kind],
                    "status_label": status_label,
                }
            )
    return sorted(schedule, key=lambda entry: entry["time"])


class Screens(API):
    def config(self, request):
        obj = business()
        if request.method == "POST":
            require(request.user, "admin")
            form(s.Business, request, obj, True).save()
        return Response(s.Business(obj, context={"request": request}).data)

    def dashboard(self, request):
        u = request.user
        q = visible(u)
        data = {
            "profile": Profile(u).data,
            "unread": m.Notice.objects.filter(
                user=u, read=False, booking__in=q
            ).count(),
        }
        if u.userRole == "customer":
            active = (
                q.filter(vehicle__isnull=False)
                .exclude(status__in=FINISHED)
                .order_by("-created")
            )
            data["active"] = s.Booking(
                active, many=True, context={"request": request}
            ).data
        else:
            today = timezone.localdate()
            totals = stats(q, today)
            # Count scheduled contacts, including walk-ins and completed test rides.
            pending = (
                m.Lead.objects.filter(PENDING)
                if u.userRole in SALES
                else m.Lead.objects.none()
            )
            totals["followups"] = totals["pending_followups"] = pending.count()
            data.update(
                totals, **dashboard_cards(totals), schedule=daily_schedule(q, today)
            )
        return Response(data)

    def directory(self, request, pk=None):
        require(request.user, *TEAM)
        q = visible(request.user)
        users = User.objects.filter(userRole="customer", isActive=True)
        if request.user.userRole not in ("admin", "team"):
            users = users.filter(pk__in=q.values("customer"))
        term = request.query_params.get("q")
        if term:
            users = users.filter(
                Q(Username__icontains=term)
                | Q(mobileNumber__icontains=term)
                | Q(vehicle__registration__icontains=term)
                | Q(pk__in=search(q, term).values("customer"))
            ).distinct()
        results = []
        if pk:
            users = [get_object_or_404(users, pk=pk)]
        for u in users:
            history = q.filter(customer=u)
            cars = m.Vehicle.objects.filter(owner=u, active=True)
            if request.user.userRole not in ("admin", "team"):
                cars = cars.filter(pk__in=history.values("vehicle"))
            row = dict(
                Profile(u).data,
                vehicles=s.Vehicle(cars, many=True).data,
                rides=history.filter(scooter__isnull=False).count(),
                services=history.filter(vehicle__isnull=False).count(),
                active_jobs=history.filter(job__isnull=False)
                .exclude(status="accepted")
                .count(),
                last_service=history.aggregate(last=Max("job__ready_at"))["last"],
            )
            row.pop("photo", None)
            if pk:
                row["history"] = s.Booking(
                    history, many=True, context={"request": request}
                ).data
            results.append(row)
        return Response(results[0] if pk else results)

    def reports(self, request):
        require(request.user, "admin")
        p = request.query_params
        today = timezone.localdate()
        start = {
            "today": today,
            "week": today - timedelta(days=today.weekday()),
            "month": today.replace(day=1),
        }.get(p.get("period"))
        q = m.Booking.objects.all()
        if p.get("from"):
            start = fields.DateField().run_validation(p["from"])
        if start:
            q = q.filter(created__date__gte=start)
        if p.get("to"):
            q = q.filter(created__date__lte=fields.DateField().run_validation(p["to"]))
        rides = q.filter(scooter__isnull=False)
        services = q.filter(vehicle__isnull=False)
        durations = [
            (b.job.ready_at - b.checkin.created).total_seconds() / 3600
            for b in services.filter(job__ready_at__isnull=False).select_related(
                "job", "checkin"
            )
        ]
        return Response(
            dict(
                stats(q),
                scooters=Counter(
                    rides.values_list("snapshot__name", flat=True)
                ).most_common(),
                rides_by_date=Counter(
                    str(v) for v in rides.values_list("date", flat=True)
                ),
                brands=Counter(services.values_list("snapshot__brand_name", flat=True)),
                problems=Counter(
                    services.values_list("problems__name", flat=True)
                ).most_common(),
                pickups=q.filter(pickup__isnull=False).count(),
                drops=q.filter(delivery__slot__kind="drop").count(),
                average_hours=sum(durations) / len(durations) if durations else None,
            )
        )

    def asset(self, request, folder, filename):
        if folder not in ("brands", "scooters", "business"):
            raise Http404
        from django.conf import settings

        file = settings.MEDIA_ROOT / folder / filename
        if not file.is_file():
            raise Http404
        return FileResponse(file.open("rb"), as_attachment=True)
