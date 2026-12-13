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
from .common import API, TEAM, ensure, require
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


def stats(q):
    today = timezone.localdate()
    rides = q.filter(scooter__isnull=False)
    services = q.filter(vehicle__isnull=False)

    def counts(query):
        return dict(query.values_list("status").annotate(total=Count("id")))

    return {
        "rides": counts(rides),
        "services": counts(services),
        "total_rides": rides.count(),
        "total_services": services.count(),
        "converted": rides.filter(converted=True).count(),
        "upcoming": rides.filter(date__gte=today).exclude(status__in=FINISHED).count(),
        "followups": rides.filter(status__in=["new", "rescheduled"]).count(),
        "today_rides": rides.filter(date=today).exclude(status="cancelled").count(),
        "today_services": services.filter(date=today)
        .exclude(status="cancelled")
        .count(),
        "pending_pickups": services.filter(pickup__isnull=False, checkin__isnull=True)
        .exclude(status="cancelled")
        .count(),
        "active_jobs": services.filter(job__isnull=False)
        .exclude(status="accepted")
        .count(),
        "under_service": services.filter(
            status__in=["inspection", "servicing", "waiting_parts", "quality_check"]
        ).count(),
        "pending_deliveries": services.filter(delivery__isnull=False)
        .exclude(status="accepted")
        .count(),
    }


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
            schedule = []
            today = timezone.localdate()
            for b in (
                q.exclude(status__in=FINISHED)
                .filter(Q(date=today) | Q(delivery__date=today))
                .select_related("slot", "customer", "delivery__slot")
            ):
                for item in (b, getattr(b, "delivery", None)):
                    if item and item.date == today:
                        schedule.append(
                            {
                                "booking": b.pk,
                                "reference": b.reference,
                                "customer": b.customer.Username,
                                "time": item.slot.time,
                                "kind": item.slot.kind,
                                "status": b.status,
                            }
                        )
            data.update(stats(q), schedule=sorted(schedule, key=lambda i: i["time"]))
        return Response(data)

    def directory(self, request, pk=None):
        require(request.user, *TEAM)
        q = visible(request.user)
        users = User.objects.filter(userRole="customer")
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
