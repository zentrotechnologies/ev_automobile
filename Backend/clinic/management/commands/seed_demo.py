from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from User.models import User, UserToken

from clinic import models as m
from clinic.serializers import Address, Vehicle
from clinic.workflow import business, record


def reset():
    if (
        not settings.EV_DEMO
        or settings.DATABASES["default"]["ENGINE"] != "django.db.backends.sqlite3"
    ):
        raise CommandError("Only the isolated demo database can be reset")
    for model in [
        m.ReferralDiscount,
        m.Referral,
        m.ReferralCode,
        m.Challenge,
        m.Sale,
        m.Lead,
        m.Booking,
        m.Vehicle,
        m.Address,
        m.Business,
        m.Brand,
        m.Scooter,
        m.Problem,
        m.Slot,
        UserToken,
        User,
    ]:
        model.objects.all().delete()


class Command(BaseCommand):
    help = "Populate the dedicated demo SQLite database"

    @transaction.atomic
    def handle(self, *args, **options):
        if (
            not settings.EV_DEMO
            or settings.DATABASES["default"]["ENGINE"] != "django.db.backends.sqlite3"
        ):
            raise CommandError("Set EV_DEMO=1")
        if User.objects.exists():
            raise CommandError("Demo already populated")
        config = business()
        config.weekdays = "0123456"
        config.contact = config.whatsapp = "9000000100"
        config.save()
        staff = []
        for i, (name, role) in enumerate(
            [
                ("admin", "admin"),
                ("team", "team"),
                ("Neha", "sales"),
                ("Rohan", "sales"),
                ("Samir", "service"),
                ("Meera", "service"),
                ("Ajay", "technician"),
                ("Sid", "technician"),
                ("Kiran", "delivery"),
            ]
        ):
            staff.append(
                User.objects.create(
                    email=name.lower() + "@example.com",
                    Username=name.title(),
                    mobileNumber=9000000100 + i,
                    userRole=role,
                    password="Demo@123",
                )
            )
        team = staff[1]
        brands = [
            m.Brand.objects.create(name=name, featured=i == 0)
            for i, name in enumerate(
                "Shree Samarth E Vehicles|Ola Electric|Ather Energy|Bajaj Chetak|TVS iQube|Hero VIDA|Ampere|Joy e-bike|Okinawa|Revolt|Other Brand".split(
                    "|"
                )
            )
        ]
        scooters = [
            m.Scooter.objects.create(name="Samarth " + name, description=description)
            for name, description in [
                (
                    "Aerox Pro",
                    "A stylish electric scooter designed for modern everyday mobility.",
                ),
                (
                    "Sathi Duet",
                    "A practical electric ride for comfortable daily commuting.",
                ),
                (
                    "Loader",
                    "A utility-focused electric vehicle for everyday transportation needs.",
                ),
                (
                    "SL Rider",
                    "A smart electric scooter built for convenient urban travel.",
                ),
            ]
        ]
        problems = [
            m.Problem.objects.create(name=name)
            for name in "General Servicing|Battery Issue|Charging Issue|Motor Issue|Controller Issue|Brake Issue|Electrical Issue|Display Issue|Vehicle Not Starting|Reduced Range|Unusual Noise|Warranty Related|Other".split(
                "|"
            )
        ]
        slots = {
            kind: [
                m.Slot.objects.create(kind=kind, time=f"{h}:00") for h in range(10, 18)
            ]
            for kind in ["ride", "pickup", "visit", "drop", "collection"]
        }
        now = timezone.now()
        today = timezone.localdate()
        users = []
        for i, name in enumerate(
            "Rahul Priya Aniket Tanvi Vivek Aditi Nikhil Sara Ashok Nisha".split()
        ):
            u = User.objects.create(
                email=name.lower() + "@example.com",
                Username=name,
                mobileNumber=9000000001 + i,
                password=None,
                userRole="customer",
                address=f"{21 + i} Baner Road, Pune",
            )
            m.Address.objects.create(
                owner=u, address=u.address, pin="411045", contact=name
            )
            brand, model = [
                (2, "450X"),
                (1, "S1 Pro"),
                (0, "Aerox Pro"),
                (3, "Chetak"),
                (4, "iQube"),
            ][i % 5]
            m.Vehicle.objects.create(
                owner=u,
                brand=brands[brand],
                model=model,
                registration=f"MH12EV{4501 + i}",
                odometer=4500 + i * 100,
            )
            users.append(u)
        for i in range(12):
            status = [
                "new",
                "confirmed",
                "rescheduled",
                "completed",
                "cancelled",
                "completed",
            ][i % 6]
            scooter = scooters[i % 4]
            b = m.Booking.objects.create(
                customer=users[i % 10],
                date=today
                + timedelta(days=-1 if status in ("completed", "cancelled") else i % 3),
                slot=slots["ride"][i % 8],
                scooter=scooter,
                snapshot={"name": scooter.name},
                assigned=staff[2 + i % 2],
                status="",
                converted=i % 6 == 5,
                reason="Plans changed" if status == "cancelled" else "",
                created=now - timedelta(days=2),
            )
            record(b, b.customer, "new")
            if status == "completed":
                record(b, team, "confirmed")
            if status != "new":
                record(b, team, status, b.reason)
        stages = "servicing new confirmed pickup_scheduled picked_up received inspection waiting_parts quality_check ready drop_requested drop_scheduled out_for_delivery pending_acceptance accepted collection accepted".split()
        for i, status in enumerate(stages):
            u = users[i % 10]
            v = u.vehicle_set.get()
            pickup = i in (3, 4, 7, 11, 12, 14)
            kind = "pickup" if pickup else "visit"
            date = today + timedelta(days=1 if i in (1, 2, 3) else -1)
            b = m.Booking.objects.create(
                customer=u,
                vehicle=v,
                snapshot=dict(Vehicle(v).data),
                slot=slots[kind][i % 8],
                date=date,
                assigned=staff[4],
                notes="Please check range and charging.",
                status="",
                created=now - timedelta(days=2),
            )
            b.problems.add(problems[i % 3])
            address = dict(Address(u.addresses.get()).data)
            address.pop("id", None)
            address.pop("owner", None)
            if pickup:
                m.Pickup.objects.create(booking=b, address=address, assigned=staff[-1])
            flow = ["new", "confirmed"]
            if pickup:
                flow += ["pickup_scheduled", "pickup_started", "picked_up"]
            flow += ["received", "job_created", "inspection", "servicing"]
            if status == "waiting_parts":
                flow.append("waiting_parts")
            flow += ["quality_check", "ready"]
            method = "collection" if i in (15, 16) else "drop"
            flow += (
                ["collection"]
                if method == "collection"
                else ["drop_requested", "drop_scheduled", "out_for_delivery"]
            )
            flow += ["pending_acceptance", "accepted"]
            for n, step in enumerate(flow):
                stamp = now - timedelta(hours=20 - n)
                if step == "received":
                    m.Checkin.objects.create(
                        booking=b,
                        received_by=team,
                        odometer=v.odometer,
                        battery=42,
                        key=True,
                        charger=True,
                        condition="Good",
                        created=stamp,
                    )
                if step == "job_created":
                    job = m.Job.objects.create(
                        booking=b,
                        technician=staff[6],
                        expected=now + timedelta(days=1),
                        labour=650,
                        spares=800,
                        update="Checking battery and wiring",
                        created=stamp,
                    )
                    task = m.Task.objects.create(
                        job=job, name="Battery inspection", technician=staff[6]
                    )
                if step == "ready":
                    task.status = "completed"
                    task.save()
                    job.ready_at = stamp
                    job.summary = job.update = (
                        "Battery inspected and charging verified."
                    )
                    job.final = 1450
                    job.save()
                if step in ("drop_requested", "collection"):
                    delivery = m.Delivery.objects.create(
                        booking=b,
                        slot=slots[method][i % 8],
                        date=today
                        if status
                        in ("accepted", "pending_acceptance", "out_for_delivery")
                        else today + timedelta(days=1),
                        address=address if method == "drop" else {},
                        assigned=staff[-1],
                        created=stamp,
                    )
                if step == "pending_acceptance":
                    h = m.Handover.objects.create(
                        delivery=delivery,
                        delivered_by=team,
                        condition="Good",
                        odometer=v.odometer + 3,
                        declaration=config.declaration,
                        created=stamp,
                    )
                if step == "accepted":
                    m.Acceptance.objects.create(
                        handover=h,
                        created=stamp,
                        proof={
                            "booked_at": b.created.isoformat(),
                            "customer_id": str(u.pk),
                            "name": u.Username,
                            "mobile": str(u.mobileNumber),
                            "vehicle": b.snapshot,
                            "booking": b.reference,
                            "job": job.reference,
                            "summary": job.summary,
                            "ready_at": job.ready_at.isoformat(),
                            "delivery": delivery.reference,
                            "method": method,
                            "address": delivery.address,
                            "handover_at": h.created.isoformat(),
                            "delivered_by": team.Username,
                            "staff_id": str(team.pk),
                            "declaration": h.declaration,
                            "confirmed": True,
                            "verification": "Demo OTP",
                            "remarks": "",
                        },
                    )
                record(
                    b,
                    u
                    if step in ("new", "drop_requested", "collection", "accepted")
                    else team,
                    step,
                    notify=step == status,
                )
                b.timeline.filter(status=step).update(created=stamp)
                if step == status:
                    break
