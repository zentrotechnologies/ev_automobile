from django.utils import timezone
from User.models import User

from . import models as m
from .common import SALES, SERVICE, ensure, require

FINISHED = ("completed", "cancelled", "accepted")
RIDE = {
    "new": ["confirmed", "rescheduled"],
    "confirmed": ["rescheduled", "completed"],
    "rescheduled": ["confirmed", "completed", "rescheduled"],
}
SERVICE_FLOW = {
    "new": ["confirmed", "rescheduled"],
    "rescheduled": ["confirmed", "rescheduled"],
    "confirmed": ["rescheduled"],
    "pickup_confirmed": ["pickup_scheduled"],
    "pickup_scheduled": ["pickup_started", "picked_up", "pickup_scheduled"],
    "pickup_started": ["picked_up"],
    "job_created": ["inspection", "servicing"],
    "inspection": ["servicing"],
    "servicing": ["waiting_parts", "quality_check"],
    "waiting_parts": ["servicing"],
    "quality_check": ["servicing", "ready"],
    "drop_requested": ["drop_confirmed", "drop_scheduled"],
    "drop_confirmed": ["drop_scheduled"],
    "drop_scheduled": ["drop_scheduled", "out_for_delivery"],
}
CANCELLABLE = (
    "new",
    "confirmed",
    "rescheduled",
    "pickup_confirmed",
    "pickup_scheduled",
)


def business():
    obj, created = m.Business.objects.get_or_create(pk=1)
    if created:
        obj.refresh_from_db()
    return obj


def remaining(slot, date, config, exclude=None):
    now = timezone.localtime()
    if (
        date < now.date()
        or (date == now.date() and slot.time <= now.time())
        or str(date.weekday()) not in config.weekdays
        or date.isoformat() in config.holidays
        or not config.opens <= slot.time < config.closes
        or not slot.active
    ):
        return 0
    if slot.kind in ("collection", "drop"):
        q = m.Delivery.objects.filter(slot=slot, date=date).exclude(booking_id=exclude)
    else:
        q = (
            m.Booking.objects.filter(slot=slot, date=date)
            .exclude(status="cancelled")
            .exclude(pk=exclude)
        )
    return max(0, slot.capacity - q.count())


def reserve(slot, date, exclude=None):
    current = m.Slot.objects.select_for_update().get(pk=slot.pk)
    ensure(
        current.time == slot.time
        and current.kind == slot.kind
        and remaining(current, date, business(), exclude),
        "Slot unavailable",
    )


def record(b, user, status, remarks="", notify=True):
    previous = b.status
    b.status = status
    b.save()
    if b.scooter_id and not previous:
        m.Lead.objects.get_or_create(booking=b, defaults={"created": b.created})
    m.Activity.objects.create(
        booking=b, actor=user, previous=previous, status=status, remarks=remarks
    )
    if not notify:
        return
    title = {
        "ready": "Your EV Is Ready!",
        "pending_acceptance": "Please Confirm Your Vehicle Delivery",
        "accepted": "Delivered & Accepted",
    }.get(status, f"{b.reference} · {status.replace('_', ' ').title()}")
    message = {
        "ready": "Your EV has been serviced. Choose collection or request doorstep delivery.",
        "pending_acceptance": "Please review and confirm receipt of your vehicle.",
    }.get(status, remarks or title)
    roles = SALES if b.scooter_id else SERVICE
    recipients = (
        User.objects.filter(userRole__in=roles, isActive=True)
        .exclude(pk=user.pk)
        .values_list("pk", flat=True)
    )
    m.Notice.objects.bulk_create(
        [
            m.Notice(user_id=pk, booking=b, title=title, message=message)
            for pk in [b.customer_id, *recipients]
        ]
    )


def change(b, u, d):
    ensure(d, "Provide an update")
    if "assigned" in d:
        require(u, "admin")
        ensure(not b.converted, "Converted leads cannot be reassigned")
    if b.scooter_id and b.converted:
        ensure(
            d.get("converted", True)
            or not m.Sale.objects.filter(lead__booking=b).exists(),
            "A recorded sale cannot be reversed here",
        )
        ensure(d.get("status") != "cancelled", "Converted leads cannot be cancelled")
    if b.scooter_id and b.status == "completed" and set(d) <= {"converted", "internal"}:
        require(u, *SALES)
    else:
        ensure(b.status not in FINISHED, "Booking closed")
    target = d.get("status", b.status)
    remarks = d.get("remarks", "")
    if u.userRole == "customer":
        ensure(
            target == "cancelled" and set(d) <= {"status", "remarks"},
            "Only cancellation is available",
        )
    if target == "cancelled":
        ensure(not d.get("converted"), "Cancelled leads cannot be converted")
        ensure(
            b.status in CANCELLABLE and remarks,
            "Cancellation requires an eligible appointment and reason",
        )
        b.reason = remarks
    elif "status" in d:
        allowed = (RIDE if b.scooter_id else SERVICE_FLOW).get(b.status, [])
        if b.status == "confirmed" and b.slot.kind == "pickup":
            allowed = allowed + ["pickup_confirmed", "pickup_scheduled"]
        ensure(target in allowed, "Invalid status transition")
    if "assigned" in d:
        ensure(
            d["assigned"].userRole in (SALES if b.scooter_id else SERVICE),
            "Invalid assignment",
        )
        if hasattr(b, "delivery"):
            recipient = b.delivery
        elif hasattr(b, "pickup") and b.status in CANCELLABLE:
            recipient = b.pickup
        else:
            recipient = b
        recipient.assigned = d["assigned"]
        recipient.save()
    if "internal" in d:
        b.internal = d["internal"]
    if "converted" in d:
        ensure(b.scooter_id, "Conversion is only available for rides")
        b.converted = d["converted"]
    if ("status" in d and target == "rescheduled") or "date" in d or "slot" in d:
        ensure(
            target
            in ("rescheduled", "pickup_scheduled", "drop_scheduled", "collection")
            and "date" in d
            and "slot" in d,
            "Select rescheduled or scheduled status, date and slot",
        )
        obj = b.delivery if hasattr(b, "delivery") else b
        ensure(d["slot"].kind == obj.slot.kind, "Slot type cannot change")
        reserve(d["slot"], d["date"], b.pk)
        obj.slot = d["slot"]
        obj.date = d["date"]
        obj.save()
    if target == "ready" and b.status != "ready":
        ensure(
            b.job.summary and not b.job.tasks.exclude(status="completed").exists(),
            "Complete tasks and enter service summary",
        )
        b.job.ready_at = timezone.now()
        b.job.save()
    record(b, u, target, remarks, "status" in d or bool(remarks) or "date" in d)
