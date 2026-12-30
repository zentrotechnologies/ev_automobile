"""Run with EV_DEMO=1. All writes go to Django's temporary test DB."""

import json
import re
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from clinic import models as m
from clinic.test_collection import Collection as Collection
from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIClient
from User.models import User


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class Workflows(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo")

    def setUp(self):
        cache.clear()
        self.customer = self.session("9000000001")
        self.team = self.session("team@example.com")
        self.admin = self.session("admin@example.com")

    def api_code(self, result):
        """Check transport and envelope independently before comparing business codes."""
        self.assertEqual(result.status_code, 200)
        meta = result.data["response"]
        code = meta.get("code", 200)
        self.assertEqual(meta["n"], int(code < 400))
        self.assertEqual(meta["status"], "success" if code < 400 else "error")
        self.assertTrue(meta["msg"].strip())
        return code

    def test_mobile_response_codes(self):
        from django.db import IntegrityError
        from rest_framework.exceptions import Throttled
        from clinic.views import Screens

        for exc, code in [(IntegrityError(), 409), (Throttled(wait=30), 429)]:
            with patch.object(Screens, "dashboard", side_effect=exc):
                result = self.admin.get("/api/home")
            self.assertEqual(self.api_code(result), code)
            if code == 429:
                self.assertEqual(result["Retry-After"], "30")
        denied = APIClient().get("/api/home")
        self.assertEqual(self.api_code(denied), 401)
        self.assertEqual(denied["WWW-Authenticate"], "Bearer")
        invalid = self.admin.post("/api/brands", {})
        self.assertEqual(self.api_code(invalid), 400)
        self.assertIn("name", invalid.data["response"]["msg"])
        self.assertIn("name", invalid.data["data"])
        created = self.admin.post("/api/brands", {"name": "Test brand"})
        self.assertEqual(self.api_code(created), 201)
        self.assertEqual(created.data["response"]["msg"], "Created successfully")

    def email_code(self, email):
        r = APIClient().post("/api/user/login", {"email": email})
        self.assertEqual(self.api_code(r), 200, r.data)
        self.assertEqual(mail.outbox[-1].to, [email.lower()])
        code = re.search(r"\b[0-9]{6}\b", mail.outbox[-1].body).group()
        self.assertNotIn(code, str(r.data))
        return code

    def session(self, key):
        client = APIClient()
        if "@" in key:
            r = client.post("/api/user/login", {"email": key, "password": "Demo@123"})
        else:
            email = User.objects.get(mobileNumber=key).email
            r = client.post(
                "/api/user/login", {"email": email, "otp": self.email_code(email)}
            )
        self.assertEqual(self.api_code(r), 200, r.data)
        client.credentials(HTTP_AUTHORIZATION="Bearer " + r.data["data"]["token"])
        return client

    def booking(self, status):
        return f"/api/bookings/{m.Booking.objects.filter(status=status, vehicle__isnull=False).first().pk}"

    def test_login_logout_rotation(self):
        other = self.session("9000000001")
        self.assertEqual(self.api_code(self.customer.get("/api/home")), 401)
        self.assertEqual(self.api_code(other.post("/api/user/logout")), 200)
        self.assertEqual(self.api_code(other.get("/api/home")), 401)
        self.assertEqual(self.api_code(APIClient().get("/api/bookings")), 401)
        self.assertEqual(
            self.api_code(
                APIClient().post(
                    "/api/user/login", {"mobileNumber": "9000000100", "otp": "123456"}
                )
            ),
            400,
        )

    def test_registration_cannot_grant_admin(self):
        r = APIClient().post(
            "/api/user/login",
            {
                "mobileNumber": "9888888888",
                "email": "nina@example.com",
                "otp": self.email_code("nina@example.com"),
                "Username": "Nina",
                "userRole": "admin",
            },
        )
        self.assertFalse(r.data["data"]["is_registered"])
        self.assertNotIn("token", r.data["data"])
        self.assertFalse(User.objects.filter(email="nina@example.com").exists())
        token = r.data["data"]["registration_token"]
        body = {
            "registration_token": token,
            "Username": "Nina",
            "mobileNumber": "9888888888",
            "email": "other@example.com",
            "userRole": "admin",
        }
        client = APIClient()
        url = "/api/user/register"
        self.assertEqual(
            self.api_code(
                client.post(url, {**body, "registration_token": token + "x"})
            ),
            400,
        )
        self.assertEqual(
            self.api_code(client.post(url, {**body, "mobileNumber": "9000000001"})), 400
        )
        self.assertEqual(self.api_code(client.post(url, {**body, "Username": ""})), 400)
        del body["registration_token"]
        self.assertEqual(self.api_code(client.post(url, body)), 400)
        client.credentials(HTTP_AUTHORIZATION="Bearer " + token + "x")
        self.assertEqual(self.api_code(client.post(url, body)), 400)
        client.credentials(HTTP_AUTHORIZATION="Bearer " + token)
        r = client.post(url, body)
        self.assertEqual(self.api_code(r), 200, r.data)
        self.assertTrue(r.data["data"]["is_registered"])
        self.assertTrue(r.data["data"]["profile_complete"])
        self.assertEqual(r.data["data"]["user_email"], "nina@example.com")
        self.assertEqual(self.api_code(client.post(url, body)), 400)
        client.credentials(HTTP_AUTHORIZATION="Bearer " + r.data["data"]["token"])
        self.assertEqual(self.api_code(client.get("/api/home")), 200)
        self.assertEqual(r.data["data"]["user_role"], "customer")
        self.assertEqual(
            self.api_code(self.customer.post("/api/user/createuser", {})), 403
        )
        self.assertEqual(self.api_code(self.team.get("/api/reports")), 403)
        self.assertEqual(
            self.api_code(self.customer.post("/api/brands", {"name": "Test"})), 403
        )

    def test_registration_expiry(self):
        email = "new@example.com"
        payload = {"email": email, "otp": self.email_code(email)}
        c = APIClient()
        result = c.post("/api/user/login", payload)
        self.assertEqual(self.api_code(c.post("/api/user/login", payload)), 400)
        token = result.data["data"]["registration_token"]
        m.Challenge.objects.update(expires=timezone.now() - timedelta(seconds=1))
        self.assertEqual(
            self.api_code(
                c.post(
                    "/api/user/register",
                    {
                        "registration_token": token,
                        "Username": "Riya",
                        "mobileNumber": "9123456789",
                    },
                )
            ),
            400,
        )
        self.assertFalse(User.objects.filter(email=email).exists())

    def test_missing_mobile_profile(self):
        email = "rahul@example.com"
        User.objects.filter(email=email).update(mobileNumber=None)
        c = APIClient()
        result = c.post(
            "/api/user/login", {"email": email, "otp": self.email_code(email)}
        )
        data = result.data["data"]
        self.assertTrue(data["is_registered"])
        self.assertFalse(data["profile_complete"])
        c.credentials(HTTP_AUTHORIZATION="Bearer " + data["token"])
        url = "/api/user/currentUserDetails/update"
        update = c.post(
            url,
            {
                "Username": "Correct Name",
                "mobileNumber": "9123456789",
                "address": "Pune",
            },
        )
        self.assertEqual(self.api_code(update), 200, update.data)
        self.assertEqual(str(update.data["data"]["mobileNumber"]), "9123456789")
        self.assertEqual(
            self.api_code(c.post(url, {"mobileNumber": "9123456790"})), 400
        )
        result = c.post(
            "/api/user/login", {"email": email, "otp": self.email_code(email)}
        )
        self.assertTrue(result.data["data"]["profile_complete"])
        self.assertEqual(result.data["data"]["user_name"], "Correct Name")

    def test_staff_scope_and_deactivation(self):
        sales = self.session("neha@example.com")
        self.assertEqual(sales.get(self.booking("ready")).status_code, 404)
        self.assertEqual(sales.get("/api/bookings?type=services").data["data"], [])
        user = User.objects.get(email="neha@example.com")
        r = self.admin.post(
            f"/api/user/members/{user.pk}/update", {"isActive": False}, format="json"
        )
        self.assertEqual(self.api_code(r), 200, r.data)
        self.assertEqual(self.api_code(sales.get("/api/home")), 401)

    def test_history_and_notes(self):
        b = m.Booking.objects.get(status="servicing")
        url = f"/api/bookings/{b.pk}"
        r = self.team.post(
            url + "/job/update",
            {
                "internal": "Hidden",
                "diagnosis": "Internal diagnosis",
                "update": "Ready for inspection",
            },
        )
        self.assertEqual(self.api_code(r), 200, r.data)
        data = self.customer.get(url).data["data"]
        self.assertNotIn("internal", data)
        self.assertNotIn("diagnosis", data["job"])
        self.assertEqual(data["job"]["update"], "Ready for inspection")
        self.assertEqual(
            self.api_code(self.customer.post(url + "/job/update", {"summary": "x"})),
            403,
        )
        self.assertEqual(
            self.api_code(self.customer.post(f"/api/vehicles/{b.vehicle_id}/delete")),
            200,
        )
        self.assertEqual(
            self.customer.get(url).data["data"]["snapshot"]["model"], "450X"
        )

    def test_capacity_and_holiday(self):
        slot = m.Slot.objects.filter(kind="ride").first()
        slot.capacity = 1
        slot.save()
        date = timezone.localdate() + timedelta(days=7)
        data = {
            "slot": slot.pk,
            "scooter": m.Scooter.objects.first().pk,
            "date": date.isoformat(),
        }
        self.assertEqual(self.api_code(self.customer.post("/api/bookings", data)), 200)
        self.assertEqual(self.api_code(self.customer.post("/api/bookings", data)), 400)
        data["date"] = (date + timedelta(days=1)).isoformat()
        self.assertEqual(
            self.api_code(
                self.admin.post(
                    "/api/business/update", {"holidays": [data["date"]]}, format="json"
                )
            ),
            200,
        )
        self.assertEqual(self.api_code(self.customer.post("/api/bookings", data)), 400)
        data["date"] = "2000-01-01"
        self.assertEqual(self.api_code(self.customer.post("/api/bookings", data)), 400)

    def test_job_controls(self):
        url = self.booking("received")
        self.assertEqual(
            self.api_code(
                self.team.post(url + "/update_status", {"status": "accepted"})
            ),
            400,
        )
        body = {"expected": (timezone.now() + timedelta(days=1)).isoformat()}
        self.assertEqual(self.api_code(self.team.post(url + "/job", body)), 200)
        self.assertEqual(self.api_code(self.team.post(url + "/job", body)), 400)
        self.assertEqual(
            self.api_code(self.team.post(url + "/update_status", {"status": "ready"})),
            400,
        )
        self.assertEqual(
            self.api_code(
                self.team.post(
                    self.booking("waiting_parts") + "/update_status",
                    {"status": "servicing"},
                )
            ),
            200,
        )

    @override_settings(
        EV_DEMO=False, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend"
    )
    def test_delivery_email(self):
        b = m.Booking.objects.get(status="collection")
        owner = self.session(str(b.customer.mobileNumber))
        url = f"/api/bookings/{b.pk}"
        resend = url + "/resend_delivery_otp"
        accept = url + "/accept"
        body = {
            "odometer": b.checkin.odometer,
            "condition": "Good",
            "remarks": "Keys returned",
        }
        self.assertEqual(self.api_code(owner.post(resend, {})), 400)
        with patch("clinic.delivery_otp.send_mail", side_effect=OSError):
            self.assertEqual(
                self.api_code(self.team.post(url + "/handover", body)), 503
            )
        b.refresh_from_db()
        self.assertEqual(b.status, "collection")
        with patch("clinic.delivery_otp.secrets.randbelow", return_value=123):
            result = self.team.post(url + "/handover", body)
        self.assertEqual(self.api_code(result), 200, result.data)
        self.assertEqual(mail.outbox[-1].to, [b.customer.email])
        self.assertIn("000123", mail.outbox[-1].body)
        self.assertNotIn("000123", str(result.data))
        self.assertEqual(self.api_code(owner.post(resend, {})), 400)
        self.assertEqual(self.api_code(owner.post(accept, {"confirmed": True})), 400)

        def confirm(code):
            return self.api_code(owner.post(accept, {"confirmed": True, "otp": code}))

        for _ in range(5):
            self.assertEqual(confirm("123456"), 400)
        self.assertEqual(confirm("000123"), 400)
        m.Challenge.objects.update(expires=timezone.now() + timedelta(seconds=230))
        with patch("clinic.delivery_otp.secrets.randbelow", return_value=456):
            self.assertEqual(self.api_code(self.team.post(resend, {})), 200)
        self.assertEqual(confirm("000123"), 400)
        m.Challenge.objects.update(expires=timezone.now() - timedelta(seconds=1))
        self.assertEqual(confirm("000456"), 400)
        self.assertEqual(self.api_code(owner.post(resend, {})), 200)
        code = re.search(r"\b[0-9]{6}\b", mail.outbox[-1].body).group()
        self.assertEqual(confirm(code), 200)
        self.assertEqual(confirm(code), 400)
        self.assertEqual(self.api_code(owner.post(resend, {})), 400)

    def test_acceptance(self):
        b = m.Booking.objects.get(status="pending_acceptance")
        url = f"/api/bookings/{b.pk}"
        owner = self.session(str(b.customer.mobileNumber))
        body = {"otp": "123456", "confirmed": True}
        self.assertEqual(self.customer.post(url + "/accept", body).status_code, 404)
        self.assertEqual(self.api_code(self.team.post(url + "/accept", body)), 403)
        self.assertEqual(
            self.api_code(owner.post(url + "/issue", {"remarks": "Missing charger"})),
            200,
        )
        b.refresh_from_db()
        self.assertEqual(b.status, "pending_acceptance")
        self.assertEqual(
            self.api_code(
                owner.post(url + "/accept", {"otp": "999999", "confirmed": True})
            ),
            400,
        )
        self.assertEqual(
            self.api_code(
                owner.post(url + "/accept", {"otp": "123456", "confirmed": False})
            ),
            400,
        )
        self.assertEqual(self.api_code(owner.post(url + "/accept", body)), 200)
        self.assertEqual(self.api_code(owner.post(url + "/accept", body)), 400)
        self.assertEqual(self.customer.get(url + "/receipt").status_code, 404)
        receipt = self.team.get(url + "/receipt")
        self.assertTrue(b"".join(receipt.streaming_content).startswith(b"%PDF"))
        owner.post("/api/user/currentUserDetails/update", {"Username": "Edited"})
        self.assertNotEqual(
            m.Acceptance.objects.get(handover=b.delivery.handover).proof["name"],
            "Edited",
        )

    def test_sales_dates_and_booking_permissions(self):
        today = timezone.localdate()
        ride = m.Booking.objects.filter(scooter__isnull=False, status="new").first()
        lead = ride.lead
        url = f"/api/leads/{lead.pk}"
        m.Lead.objects.filter(pk=lead.pk).update(
            next_followup_date=today - timedelta(days=1)
        )
        self.assertEqual(
            self.admin.get("/api/leads?followup=overdue").json()["data"][0]["id"],
            lead.pk,
        )
        self.assertEqual(self.team.get("/api/home").json()["data"]["followups"], 1)
        self.assertEqual(
            self.admin.get("/api/leads?next_followup_date=" + str(today)).json()[
                "data"
            ],
            [],
        )
        self.assertEqual(
            self.api_code(
                self.team.post(
                    url + "/update", {"status": "cancelled", "remarks": "Changed plans"}
                )
            ),
            200,
        )
        self.assertEqual(
            self.team.get("/api/leads?followup=pending").json()["data"], []
        )
        self.assertEqual(
            self.api_code(
                self.admin.post(
                    "/api/sales",
                    {"lead": lead.pk, "scooter": ride.scooter_id, "amount": "2000"},
                )
            ),
            400,
        )
        sales = self.session("neha@example.com")
        service = m.Booking.objects.get(status="pickup_scheduled")
        member = str(User.objects.get(email="team@example.com").pk)
        self.assertEqual(
            self.api_code(sales.post(url + "/update", {"assigned": member})), 403
        )
        self.assertEqual(
            self.api_code(
                self.team.post(
                    f"/api/bookings/{service.pk}/update_status", {"assigned": member}
                )
            ),
            403,
        )
        self.assertEqual(
            self.api_code(
                self.admin.post(
                    f"/api/bookings/{service.pk}/update_status", {"assigned": member}
                )
            ),
            200,
        )

    def test_walkin_followups_sale(self):
        today = timezone.localdate()
        scooter = m.Scooter.objects.first().pk
        body = {
            "name": "Walk in",
            "mobile": "9998887776",
            "scooter": scooter,
            "next_followup_date": today.isoformat(),
        }
        count = User.objects.count()
        result = self.team.post("/api/leads", body, format="json")
        self.assertEqual(self.api_code(result), 200, result.data)
        lead = result.data["data"]["id"]
        self.assertEqual(User.objects.count(), count)
        url = f"/api/leads/{lead}"
        self.assertEqual(self.api_code(self.customer.get(url)), 403)
        self.assertEqual(self.api_code(self.customer.get("/api/sales")), 403)
        self.assertEqual(
            self.team.get("/api/home").data["data"]["sales_overview"][
                "pending_followups"
            ],
            1,
        )
        self.assertEqual(
            self.team.get("/api/leads?followup=today").data["data"][0]["id"], lead
        )
        entry = {
            "notes": "Call after lunch",
            "next_followup_date": (today - timedelta(days=1)).isoformat(),
        }
        self.assertEqual(self.api_code(self.team.post(url + "/followups", entry)), 400)
        entry["next_followup_date"] = (today + timedelta(days=2)).isoformat()
        self.assertEqual(self.api_code(self.team.post(url + "/followups", entry)), 200)
        self.assertEqual(
            self.admin.get(url + "/followups").data["data"][0]["notes"], entry["notes"]
        )
        self.assertEqual(
            self.team.get("/api/leads?followup=upcoming").data["data"][0]["id"], lead
        )
        self.assertEqual(
            self.api_code(
                self.team.post(
                    url + "/followups",
                    {"notes": "No further contact", "next_followup_date": None},
                    format="json",
                )
            ),
            200,
        )
        self.assertEqual(self.team.get("/api/leads?followup=pending").data["data"], [])
        self.team.post(url + "/followups", entry)
        sale = {"lead": lead, "amount": "75000.00", "scooter": scooter}
        self.assertEqual(
            self.api_code(self.team.post("/api/sales", {**sale, "amount": "0"})), 400
        )
        r = self.team.post("/api/sales", sale)
        self.assertEqual(self.api_code(r), 200, r.data)
        self.assertEqual(self.api_code(self.team.post("/api/sales", sale)), 400)
        self.assertEqual(
            self.team.get("/api/sales").data["data"][0]["amount"], "75000.00"
        )
        self.assertTrue(self.team.get(url).data["data"]["converted"])
        self.assertEqual(self.api_code(self.team.post(url + "/followups", entry)), 400)
        self.assertEqual(self.team.get("/api/leads?followup=pending").data["data"], [])
        self.assertEqual(
            self.team.get("/api/leads?status=converted").data["data"][0]["id"], lead
        )

    def test_lead_admin_assignment(self):
        staff = self.admin.get("/api/bookings/sales_members").json()["data"]
        self.assertTrue(all(u["userRole"] in ("sales", "admin", "team") for u in staff))
        self.assertEqual(
            self.api_code(self.team.get("/api/bookings/sales_members")), 403
        )
        target = next(u["id"] for u in staff if u["userRole"] == "sales")
        assign = {"assigned": target}
        body = {
            "name": "Test",
            "mobile": "8887776665",
            "scooter": m.Scooter.objects.first().pk,
            **assign,
        }
        self.assertEqual(self.api_code(self.team.post("/api/leads", body)), 403)
        walkin = self.admin.post("/api/leads", body).json()["data"]
        self.assertEqual(walkin["assigned"], target)
        self.assertEqual(
            self.api_code(self.team.post(f"/api/leads/{walkin['id']}/update", assign)),
            403,
        )
        ride = next(
            x
            for x in self.team.get("/api/leads?status=new").json()["data"]
            if x["booking"]
        )
        url = f"/api/leads/{ride['id']}"
        old = f"/api/bookings/{ride['booking']}"
        for path in (url + "/update", old + "/update_status"):
            self.assertEqual(
                self.api_code(self.team.post(path, {**assign, "status": "confirmed"})),
                403,
            )
            self.assertEqual(self.api_code(self.admin.post(path, assign)), 200)
        self.assertTrue(self.admin.get(url).json()["data"]["can_assign"])
        self.assertFalse(self.team.get(url).json()["data"]["can_assign"])
        for status in ("confirmed", "completed"):
            self.assertEqual(
                self.api_code(self.team.post(url + "/update", {"status": status})), 200
            )
        result = self.team.post(
            url + "/followups",
            {
                "notes": "Private offer",
                "next_followup_date": timezone.localdate().isoformat(),
            },
        )
        self.assertEqual(self.api_code(result), 200, result.data)
        self.assertNotIn("Private offer", str(self.team.get(old).json()))
        self.assertEqual(
            self.api_code(self.team.post(url + "/update", {"converted": True})), 200
        )
        self.assertEqual(
            self.team.get("/api/leads?followup=pending").json()["data"], []
        )
        User.objects.filter(email="team@example.com").update(userRole="service")
        self.assertEqual(self.api_code(self.team.get("/api/leads")), 403)
        self.assertEqual(self.api_code(self.team.get("/api/sales")), 403)

    def test_operations_dashboard(self):
        m.Booking.objects.filter(status="pickup_scheduled").update(
            date=timezone.localdate()
        )
        for client in (self.admin, self.team):
            response = client.get("/api/home")
            self.assertEqual(self.api_code(response), 200, response.data)
            data = response.json()["data"]
            self.assertEqual(
                data["sales_overview"],
                {
                    "new_test_ride_leads": 2,
                    "today_test_rides": 2,
                    "pending_followups": 0,
                    "completed_rides": 4,
                },
            )
            self.assertEqual(
                data["ev_clinic_overview"],
                {
                    "new_bookings": 1,
                    "pickups": 2,
                    "in_service": 4,
                    "ready": 1,
                    "deliveries": 5,
                    "completed": 2,
                },
            )
            self.assertEqual(data["total_rides"], 12)
            self.assertEqual(data["total_services"], 17)
            schedule = data["schedule"]
            times = [row["time"] for row in schedule]
            self.assertEqual(times, sorted(times))
            by_kind = {row["kind"]: row for row in schedule}
            self.assertEqual(by_kind["pickup"]["status_label"], "Assigned")
            self.assertEqual(by_kind["ride"]["kind_label"], "Test Ride")
            self.assertIsNone(by_kind["ride"]["job_card_reference"])
            self.assertEqual(by_kind["drop"]["kind_label"], "Delivery")
            self.assertTrue(by_kind["drop"]["job_card_reference"].startswith("JC-"))
            for row in schedule:
                self.assertTrue(row["vehicle_name"])
                self.assertRegex(row["time_label"], r"^\d{2}:\d{2} (AM|PM)$")
                self.assertNotIn(row["status"], ("completed", "cancelled", "accepted"))

    def test_dashboard_visibility_and_empty_counts(self):
        customer = self.customer.get("/api/home").data["data"]
        self.assertNotIn("sales_overview", customer)
        self.assertNotIn("ev_clinic_overview", customer)
        for role, hidden in (
            ("sales", "ev_clinic_overview"),
            ("service", "sales_overview"),
        ):
            User.objects.filter(email="team@example.com").update(userRole=role)
            data = self.team.get("/api/home").data["data"]
            self.assertTrue(all(value == 0 for value in data[hidden].values()))
            self.assertTrue(
                all(
                    (row["kind"] == "ride") == (role == "sales")
                    for row in data["schedule"]
                )
            )
        m.Booking.objects.all().delete()
        data = self.admin.get("/api/home").data["data"]
        self.assertEqual(data["schedule"], [])
        for group, size in (("sales_overview", 4), ("ev_clinic_overview", 6)):
            self.assertEqual(len(data[group]), size)
            self.assertEqual(set(data[group].values()), {0})

    def test_inbox_stream(self):
        stream = self.customer.get("/api/notifications/stream")
        it = iter(stream.streaming_content)
        self.assertIn(b"retry:", next(it))
        self.assertIn(b"data:", next(it))
        stream.close()
        self.customer.post("/api/notifications/read_all")
        self.assertEqual(
            self.customer.get("/api/notifications").data["data"]["unread"], 0
        )

    def test_photos(self):
        import io

        from PIL import Image

        buf = io.BytesIO()
        Image.new("RGB", (12, 12)).save(buf, format="PNG")
        b = m.Booking.objects.get(status="new", vehicle__isnull=False)
        client = self.session(str(b.customer.mobileNumber))
        with tempfile.TemporaryDirectory() as tmp, override_settings(MEDIA_ROOT=tmp):
            for i in range(6):
                photo = SimpleUploadedFile(
                    "test.png", buf.getvalue(), content_type="image/png"
                )
                r = client.post(
                    f"/api/bookings/{b.pk}/photos", {"image": photo, "stage": "problem"}
                )
                self.assertEqual(self.api_code(r), 200 if i < 5 else 400, r.data)
            url = f"/api/bookings/{b.pk}/photos/{b.photos.first().pk}"
            self.assertEqual(self.customer.get(url).status_code, 404)
            self.team.get(url).close()

    @override_settings(EV_DEMO=False)
    def test_production_otp(self):
        client = APIClient()
        payload = {"email": "RAHUL@example.com"}
        payload["otp"] = self.email_code(payload["email"])
        self.assertEqual(
            self.api_code(client.post("/api/user/login", {"email": payload["email"]})),
            400,
        )
        self.assertEqual(
            self.api_code(
                client.post(
                    "/api/user/login", {**payload, "email": "other@example.com"}
                )
            ),
            400,
        )
        self.assertEqual(self.api_code(client.post("/api/user/login", payload)), 200)
        self.assertEqual(self.api_code(client.post("/api/user/login", payload)), 400)

    def test_get_post_contract(self):
        for method in ["PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"]:
            result = self.customer.generic(method, "/api/user/currentUserDetails")
            self.assertEqual(result.status_code, 405)
        self.assertEqual(
            self.customer.get("/api/user/currentUserDetails/update").status_code, 405
        )
        self.assertEqual(
            self.api_code(self.customer.post("/api/business/update", {"contact": "x"})),
            403,
        )
        address = self.customer.get("/api/addresses").data["data"][0]["id"]
        path = f"/api/addresses/{address}"
        self.assertEqual(
            self.api_code(self.customer.post(path + "/update", {"landmark": "Temple"})),
            200,
        )
        self.assertEqual(self.customer.get(path + "/delete").status_code, 405)
        self.assertEqual(self.api_code(self.customer.post(path + "/delete")), 200)
        self.assertEqual(self.customer.get(path).status_code, 404)

    def test_task_post_actions(self):
        b = m.Booking.objects.get(status="servicing")
        task = b.job.tasks.first()
        path = f"/api/bookings/{b.pk}/tasks/{task.pk}"
        self.assertEqual(self.api_code(self.customer.post(path + "/delete")), 403)
        self.assertEqual(
            self.api_code(self.team.post(path + "/update", {"status": "completed"})),
            200,
        )
        task.refresh_from_db()
        self.assertEqual(task.status, "completed")
        self.assertEqual(self.api_code(self.team.post(path + "/delete")), 200)
        self.assertFalse(b.job.tasks.filter(pk=task.pk).exists())

    def test_team_appointments(self):
        owner = User.objects.get(mobileNumber=9000000001)
        day = (timezone.localdate() + timedelta(days=35)).isoformat()

        def slot(kind):
            return m.Slot.objects.filter(kind=kind).first().pk

        url = "/api/bookings"
        ride = {
            "customer": str(owner.pk),
            "date": day,
            "slot": slot("ride"),
            "scooter": m.Scooter.objects.first().pk,
        }
        visit = {
            "customer": str(owner.pk),
            "date": day,
            "slot": slot("visit"),
            "vehicle": m.Vehicle.objects.get(owner=owner).pk,
            "problems": [m.Problem.objects.first().pk],
        }
        self.assertEqual(self.api_code(self.customer.post(url, ride)), 400)
        self.assertEqual(
            self.api_code(self.team.post(url, dict(ride, assigned=str(owner.pk)))), 403
        )
        self.assertEqual(
            self.api_code(
                self.team.post(
                    url,
                    dict(
                        visit, vehicle=m.Vehicle.objects.exclude(owner=owner).first().pk
                    ),
                    format="json",
                )
            ),
            400,
        )
        self.assertEqual(
            self.api_code(
                self.session("neha@example.com").post(url, visit, format="json")
            ),
            403,
        )
        self.assertEqual(
            self.api_code(self.session("samir@example.com").post(url, ride)), 403
        )
        for client in (self.admin, self.team):
            for payload in (
                ride,
                visit,
                dict(
                    visit,
                    slot=slot("pickup"),
                    address={
                        "address": "Main Road",
                        "contact": "Rahul",
                        "pin": "411045",
                    },
                ),
            ):
                r = client.post(url, payload, format="json")
                self.assertEqual(self.api_code(r), 200, r.data)
                pk = r.data["data"]["id"]
                b = m.Booking.objects.get(pk=pk)
                self.assertEqual(b.customer, owner)
                self.assertEqual(hasattr(b, "pickup"), "address" in payload)
                self.assertEqual(self.api_code(self.customer.get(f"{url}/{pk}")), 200)
                end = f"{url}/{pk}/update_status"
                for change in (
                    {"status": "confirmed"},
                    {"status": "rescheduled", "date": day, "slot": payload["slot"]},
                    {"status": "cancelled", "remarks": "Requested"},
                ):
                    result = client.post(end, change)
                    self.assertEqual(self.api_code(result), 200, result.data)

    def test_walkin_appointment(self):
        member = User.objects.get(email="team@example.com")
        day = (timezone.localdate() + timedelta(days=35)).isoformat()
        lead = self.admin.post(
            "/api/leads",
            {
                "name": "Walk In",
                "mobile": "9876543210",
                "scooter": m.Scooter.objects.first().pk,
                "internal": "private",
                "assigned": str(member.pk),
                "next_followup_date": day,
            },
        ).data["data"]
        base = f"/api/leads/{lead['id']}"
        url = base + "/book_appointment"
        ride = {"date": day, "slot": m.Slot.objects.filter(kind="ride").first().pk}
        count = m.Lead.objects.count()
        self.assertEqual(self.api_code(self.customer.post(url, ride)), 403)
        self.assertEqual(
            self.api_code(self.team.post(url, dict(ride, assigned=str(member.pk)))), 403
        )
        self.assertEqual(
            self.api_code(self.team.post(url, dict(ride, date="2020-01-01"))), 400
        )
        self.assertEqual(
            self.api_code(
                self.team.post(
                    url, dict(ride, slot=m.Slot.objects.filter(kind="visit").first().pk)
                )
            ),
            400,
        )
        self.assertEqual(
            self.team.post(
                url,
                dict(ride, customer=str(User.objects.get(mobileNumber=9000000001).pk)),
            ).status_code,
            404,
        )
        self.assertFalse(User.objects.filter(Username="Walk In").exists())
        result = self.team.post(url, ride)
        self.assertEqual(self.api_code(result), 200, result.data)
        data = result.data["data"]
        self.assertEqual(m.Lead.objects.count(), count)
        for key in ("assigned", "internal", "mobile", "next_followup_date", "id"):
            self.assertEqual(data[key], lead[key])
        self.assertFalse(m.Booking.objects.get(pk=data["booking"]).customer.isActive)
        self.assertEqual(self.api_code(self.admin.post(url, ride)), 400)
        for status in ("confirmed", "completed"):
            self.assertEqual(
                self.api_code(self.team.post(base + "/update", {"status": status})), 200
            )

    def test_postman_routes(self):
        def requests(group):
            for item in group["item"]:
                if "item" in item:
                    yield from requests(item)
                else:
                    yield item["request"]

        path = Path(__file__).with_name("EV-Automobile.postman_collection.json")
        for req in requests(json.loads(path.read_text(encoding="utf8"))):
            self.assertIn(req["method"], ("GET", "POST"))
            url = req["url"].split("?")[0].replace("{{baseUrl}}", "/api")
            url = re.sub(
                r"\{\{(customerId|member|teamId)\}\}",
                "00000000-0000-4000-8000-000000000001",
                url,
            )
            url = re.sub(r"\{\{\w+\}\}", "1", url)
            view = resolve(url).func
            self.assertIn(req["method"].lower(), view.actions, url)
            self.assertEqual(set(view.cls.http_method_names), {"get", "post"})

    def reset_code(self, email):
        response = APIClient().post("/api/user/forgotpassword", {"email": email})
        self.assertEqual(self.api_code(response), 200, response.data)
        self.assertEqual(mail.outbox[-1].to, [email])
        self.assertIn("password reset", mail.outbox[-1].subject)
        self.assertNotIn("otp", response.data["data"])
        return re.search(r"\b[0-9]{6}\b", mail.outbox[-1].body).group()

    def test_reset_password(self):
        client = APIClient()
        url = "/api/user/resetpassword"
        for email, session in (
            ("admin@example.com", self.admin),
            ("team@example.com", self.team),
        ):
            code = self.reset_code(email)
            body = {"email": email, "otp": code, "newPassword": "New-Scooter!726"}
            self.assertEqual(
                self.api_code(client.post(url, {**body, "newPassword": "12345678"})),
                400,
            )
            result = client.post(url, body, format="json")
            self.assertEqual(self.api_code(result), 200, result.data)
            self.assertTrue(result.data["data"]["password_reset"])
            self.assertEqual(self.api_code(client.post(url, body)), 400)
            self.assertEqual(
                self.api_code(session.get("/api/user/currentUserDetails")), 401
            )
            for password, status in (("Demo@123", 400), (body["newPassword"], 200)):
                self.assertEqual(
                    self.api_code(
                        client.post(
                            "/api/user/login", {"email": email, "password": password}
                        )
                    ),
                    status,
                )

    def test_reset_isolation(self):
        client = APIClient()
        User.objects.filter(email="admin@example.com").update(isActive=False)
        count = len(mail.outbox)
        for email in ("admin@example.com", "rahul@example.com", "missing@example.com"):
            response = client.post("/api/user/forgotpassword", {"email": email})
            self.assertEqual(self.api_code(response), 200)
            self.assertEqual(
                response.data["data"],
                {"channel": "email", "expires_in": 300, "resend_after": 60},
            )
        self.assertEqual(len(mail.outbox), count)
        email = "team@example.com"
        login_code = self.email_code(email)
        body = {"email": email, "otp": login_code, "newPassword": "New-Scooter!726"}
        self.assertEqual(
            self.api_code(client.post("/api/user/resetpassword", body)), 400
        )

    def test_reset_limits(self):
        client = APIClient()
        email = "team@example.com"
        code = self.reset_code(email)
        self.assertEqual(
            self.api_code(client.post("/api/user/forgotpassword", {"email": email})),
            400,
        )
        url = "/api/user/resetpassword"
        body = {"email": email, "otp": code, "newPassword": "New-Scooter!726"}
        wrong = f"{(int(code) + 1) % 1000000:06d}"
        for _ in range(5):
            self.assertEqual(
                self.api_code(client.post(url, {**body, "otp": wrong})), 400
            )
        self.assertEqual(self.api_code(client.post(url, body)), 400)
        body["email"] = "admin@example.com"
        body["otp"] = self.reset_code(body["email"])
        m.Challenge.objects.update(expires=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.api_code(client.post(url, body)), 400)

    def test_shared_login_contract(self):
        client = APIClient()
        endpoint = "/api/user/login"
        for legacy in ("sendotp", "verifyotp"):
            self.assertEqual(client.post("/api/user/" + legacy, {}).status_code, 404)
        email = "rahul@example.com"
        response = client.post(endpoint, {"email": email})
        self.assertEqual(response.data["data"]["channel"], "email")
        self.assertNotIn("token", response.data["data"])
        code = re.search(r"\b[0-9]{6}\b", mail.outbox[-1].body).group()
        self.assertEqual(
            self.api_code(
                client.post(endpoint, {"email": email, "otp": code, "password": "x"})
            ),
            400,
        )
        customer = client.post(
            endpoint, {"email": email, "otp": code, "userRole": "admin"}
        )
        self.assertEqual(customer.data["data"]["user_role"], "customer")
        for role in ("admin", "team"):
            staff = client.post(
                endpoint, {"email": role + "@example.com", "password": "Demo@123"}
            )
            self.assertEqual(staff.data["data"]["user_role"], role)
            self.assertTrue(staff.data["data"]["token"])

    def test_email_attempts(self):
        email = "rahul@example.com"
        code = self.email_code(email)
        bad = "000000" if code != "000000" else "111111"
        for _ in range(5):
            self.assertEqual(
                self.api_code(
                    APIClient().post("/api/user/login", {"email": email, "otp": bad})
                ),
                400,
            )
        self.assertEqual(
            self.api_code(
                APIClient().post("/api/user/login", {"email": email, "otp": code})
            ),
            400,
        )

    def test_email_failure(self):
        with patch("User.views.send_mail", side_effect=OSError):
            self.assertEqual(
                self.api_code(
                    APIClient().post("/api/user/login", {"email": "test@example.com"})
                ),
                503,
            )
        self.assertFalse(m.Challenge.objects.exists())

    def test_email_expiry_and_staff_isolation(self):
        for email in ["team@example.com", "rahul@example.com"]:
            code = self.email_code(email)
            if email.startswith("rahul"):
                m.Challenge.objects.update(
                    expires=timezone.now() - timedelta(seconds=1)
                )
            self.assertEqual(
                self.api_code(
                    APIClient().post("/api/user/login", {"email": email, "otp": code})
                ),
                400,
            )

    def test_admin_catalog_and_staff(self):
        for resource, data in [
            ("brands", {"name": "Demo EV"}),
            ("scooters", {"name": "Commuter", "description": "City rides"}),
            ("slots", {"time": "09:15", "kind": "visit", "capacity": 1}),
            ("problems", {"name": "Tyre issue"}),
        ]:
            url = "/api/" + resource
            r = self.admin.post(url, data, format="json")
            self.assertEqual(self.api_code(r), 201, r.data)
            detail = url + "/" + str(r.data["data"]["id"])
            self.assertEqual(
                self.api_code(
                    self.admin.post(
                        detail + "/update", {"active": False}, format="json"
                    )
                ),
                200,
            )
            self.assertEqual(self.customer.get(detail).status_code, 404)
        new = {
            "email": "new@example.com",
            "mobileNumber": "9876543210",
            "password": "Example123!",
            "userRole": "service",
            "Username": "New",
        }
        r = self.admin.post("/api/user/createuser", new, format="json")
        self.assertEqual(self.api_code(r), 201, r.data)
        r = APIClient().post(
            "/api/user/login",
            {"mobileNumber": new["mobileNumber"], "password": new["password"]},
        )
        self.assertEqual(self.api_code(r), 200, r.data)
        self.assertIsNone(User.objects.get(email=new["email"]).textPassword)

    def test_reject_other_vehicle_and_duplicate_delivery(self):
        b = m.Booking.objects.get(status="ready")
        future = (timezone.localdate() + timedelta(days=5)).isoformat()
        r = self.customer.post(
            "/api/bookings",
            {
                "slot": m.Slot.objects.filter(kind="visit").first().pk,
                "date": future,
                "vehicle": b.vehicle_id,
                "problems": [1],
            },
            format="json",
        )
        self.assertEqual(self.api_code(r), 400)
        owner = self.session(str(b.customer.mobileNumber))
        url = f"/api/bookings/{b.pk}/delivery"
        payload = {
            "date": future,
            "slot": m.Slot.objects.filter(kind="collection").first().pk,
        }
        self.assertEqual(self.api_code(owner.post(url, payload)), 200)
        self.assertEqual(self.api_code(owner.post(url, payload)), 400)

    def test_reset_demo(self):
        self.assertEqual(
            self.api_code(self.team.post("/api/demo/reset", {"confirm": "RESET DEMO"})),
            403,
        )
        self.assertEqual(self.api_code(self.admin.post("/api/demo/reset", {})), 400)
        r = self.admin.post("/api/demo/reset", {"confirm": "RESET DEMO"})
        self.assertEqual(self.api_code(r), 200)
        self.assertEqual(m.Booking.objects.count(), 29)

    def referral_code(self, client):
        result = client.post("/api/referrals/generate", {})
        self.assertEqual(self.api_code(result), 200)
        return result.data["data"]["referral_code"]

    def balance(self):
        return self.customer.get("/api/referrals/wallet").data["data"]["balance"]

    def test_referral_permissions_and_walkins(self):
        path = "/api/referrals/"
        self.assertEqual(self.api_code(self.team.post(path + "generate", {})), 403)
        self.assertEqual(self.api_code(self.team.get(path + "report")), 403)
        self.assertEqual(self.api_code(self.team.get(path + "wallet")), 403)
        self.assertIsNone(
            self.customer.get(path + "my-code").data["data"]["referral_code"]
        )
        code = self.referral_code(self.customer)
        self.assertEqual(code, self.referral_code(self.customer))
        other = self.session("9000000002")
        second = self.referral_code(other)
        self.assertNotEqual(code, second)
        self.assertEqual(
            self.api_code(
                self.team.post(path + "validate", {"referral_code": code.lower()})
            ),
            200,
        )
        self.assertEqual(
            self.api_code(
                self.team.post(path + "validate", {"referral_code": "wrong"})
            ),
            400,
        )
        scooter = m.Scooter.objects.first().pk
        data = {
            "name": "New customer",
            "mobile": "9000000001",
            "scooter": scooter,
            "referral_code": code,
        }
        before = m.Lead.objects.count()
        self.assertEqual(self.api_code(self.admin.post("/api/leads", data)), 400)
        data["mobile"] = "9876501234"
        self.assertEqual(
            self.api_code(
                self.team.post("/api/leads", {**data, "referral_code": "bad"})
            ),
            400,
        )
        self.assertEqual(before, m.Lead.objects.count())
        for i in range(2):
            lead = self.team.post("/api/leads", data).data["data"]
            self.assertEqual(lead["referral_code"], code)
            key = lead["id"]
            if not i:
                ride = self.admin.post(
                    f"/api/leads/{key}/book_appointment",
                    {
                        "slot": m.Slot.objects.filter(kind="ride").first().pk,
                        "date": (timezone.localdate() + timedelta(days=30)).isoformat(),
                    },
                )
                self.assertEqual(self.api_code(ride), 200)
                self.assertEqual(ride.data["data"]["referral_code"], code)
            self.assertEqual(
                self.api_code(
                    self.team.post(f"/api/leads/{key}/update", {"converted": True})
                ),
                200,
            )
            self.assertEqual(self.balance(), f"{500 * i}.00")
            sale = {"lead": key, "scooter": scooter, "amount": "75000.00"}
            self.assertEqual(
                self.api_code(
                    self.team.post("/api/sales", {**sale, "referral_code": second})
                ),
                400,
            )
            self.assertEqual(self.api_code(self.team.post("/api/sales", sale)), 200)
            self.assertEqual(self.api_code(self.team.post("/api/sales", sale)), 400)
            self.assertEqual(self.balance(), f"{500 * (i + 1)}.00")
        history = self.customer.get(path + "history").data["data"]
        self.assertEqual(len(history), 2)
        self.assertNotIn(data["mobile"], str(history))
        self.assertEqual(other.get(path + "history").data["data"], [])
        self.assertEqual(len(self.admin.get(path + "report").data["data"]), 2)

    def test_referral_ride_booking(self):
        code = self.referral_code(self.customer)
        ride = {
            "scooter": m.Scooter.objects.first().pk,
            "slot": m.Slot.objects.filter(kind="ride").first().pk,
            "date": (timezone.localdate() + timedelta(days=31)).isoformat(),
            "referral_code": code,
        }
        self.assertEqual(self.api_code(self.customer.post("/api/bookings", ride)), 403)
        for number, expected in [(9000000001, 400), (9000000002, 200)]:
            ride["customer"] = str(User.objects.get(mobileNumber=number).pk)
            result = self.team.post("/api/bookings", ride)
            self.assertEqual(self.api_code(result), expected)
        self.assertEqual(result.data["data"]["referral_code"], code)
        lead = m.Lead.objects.get(booking_id=result.data["data"]["id"])
        self.assertEqual(lead.referral.wallet.code, code)
        self.assertEqual(self.balance(), "0.00")

    def test_service_referrals_and_bills(self):
        code = self.referral_code(self.customer)
        tech = self.session("ajay@example.com")
        b = m.Booking.objects.get(status="confirmed", vehicle__isnull=False)
        path = f"/api/bookings/{b.pk}"
        checkin = {
            "odometer": 9000,
            "battery": 60,
            "key": True,
            "charger": True,
            "condition": "Good",
            "referral_code": code,
        }
        self.assertEqual(self.api_code(tech.post(path + "/checkin", checkin)), 200)
        job = {
            "expected": (timezone.now() + timedelta(days=1)).isoformat(),
            "final": "2000.00",
        }
        self.assertEqual(self.api_code(tech.post(path + "/job", job)), 200)
        for status in ["servicing", "quality_check"]:
            self.assertEqual(
                self.api_code(tech.post(path + "/update_status", {"status": status})),
                200,
            )
        self.assertEqual(
            self.api_code(tech.post(path + "/update_status", {"status": "ready"})), 400
        )
        self.assertEqual(self.balance(), "0.00")
        self.assertEqual(
            self.api_code(tech.post(path + "/job/update", {"summary": "Complete"})), 200
        )
        self.assertEqual(
            self.api_code(tech.post(path + "/update_status", {"status": "ready"})), 200
        )
        self.assertEqual(
            self.api_code(tech.post(path + "/update_status", {"status": "ready"})), 400
        )
        self.assertEqual(self.balance(), "50.00")
        repeat = m.Booking.objects.get(status="quality_check")
        repeat.customer = b.customer
        repeat.vehicle = b.vehicle
        repeat.save()
        repeat.job.tasks.update(status="completed")
        repeat_path = f"/api/bookings/{repeat.pk}"
        self.assertEqual(
            self.api_code(
                tech.post(
                    repeat_path + "/job/update",
                    {"summary": "OK", "referral_code": code},
                )
            ),
            200,
        )
        self.assertEqual(
            self.api_code(
                tech.post(repeat_path + "/update_status", {"status": "ready"})
            ),
            200,
        )
        self.assertEqual(self.balance(), "100.00")
        self.assertEqual(
            self.customer.post(path + "/redeem", {"amount": 10}).status_code, 404
        )
        bill = m.Booking.objects.get(status="ready", customer__mobileNumber=9000000010)
        bill.customer = User.objects.get(mobileNumber=9000000001)
        bill.save()
        url = f"/api/bookings/{bill.pk}/redeem"
        self.assertEqual(self.api_code(self.admin.post(url, {"amount": 10})), 403)
        for amount in ["0", "-1", "1.111", "101", "2000"]:
            self.assertEqual(
                self.api_code(self.customer.post(url, {"amount": amount})), 400
            )
        for _ in range(2):
            result = self.customer.post(url, {"amount": "60.50"})
            self.assertEqual(self.api_code(result), 200)
            job = result.data["data"]["job"]
            self.assertEqual(job["referral_discount"], "60.50")
            self.assertEqual(job["gross_total"], "1450.00")
            self.assertEqual(job["final"], "1389.50")
        self.assertEqual(self.api_code(self.customer.post(url, {"amount": "20"})), 400)
        self.assertEqual(self.balance(), "39.50")
        self.assertEqual(m.ReferralDiscount.objects.count(), 1)
        history = self.customer.get("/api/referrals/history").data["data"]
        self.assertEqual(history[0]["amount"], "-60.50")

    def test_cancelled_service_referral_and_retry(self):
        code = self.referral_code(self.customer)
        vehicle = m.Vehicle.objects.exclude(owner__mobileNumber=9000000001).first()
        body = {
            "customer": str(vehicle.owner_id),
            "vehicle": vehicle.pk,
            "problems": [m.Problem.objects.first().pk],
            "date": (timezone.localdate() + timedelta(days=30)).isoformat(),
            "slot": m.Slot.objects.filter(kind="visit").first().pk,
            "referral_code": code,
        }
        response = self.team.post("/api/bookings", body, format="json")
        self.assertEqual(self.api_code(response), 200)
        booking = response.data["data"]
        self.assertEqual(booking["referral_code"], code)
        path = f"/api/bookings/{booking['id']}/update_status"
        self.assertEqual(
            self.api_code(
                self.team.post(
                    path, {"status": "cancelled", "remarks": "Customer request"}
                )
            ),
            200,
        )
        self.assertEqual(self.balance(), "0.00")
        self.assertFalse(m.Referral.objects.filter(earned_at__isnull=False).exists())
