from decimal import Decimal

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models as m
from django.utils import timezone
from User.models import User

DECLARATION = "I confirm that I have received the above-mentioned electric vehicle from Shree Samarth E Vehicles."


def choices(values):
    return [(v, v) for v in values.split()]


def staff():
    return m.ForeignKey(
        User, on_delete=m.PROTECT, null=True, blank=True, related_name="+"
    )


class Named(m.Model):
    name = m.CharField(max_length=120, unique=True)
    active = m.BooleanField(default=True)

    class Meta:
        abstract = True


class Brand(Named):
    image = m.ImageField(upload_to="brands/", blank=True)
    featured = m.BooleanField(default=False)


class Problem(Named):
    pass


class Scooter(Named):
    image = m.ImageField(upload_to="scooters/", blank=True)
    description = m.CharField(max_length=255)


class Business(m.Model):
    name = m.CharField(max_length=120, default="Shree Samarth E Vehicles")
    logo = m.ImageField(upload_to="business/", blank=True)
    showroom = m.TextField(default="Pune, Maharashtra")
    centre = m.TextField(default="Pune, Maharashtra")
    contact = m.CharField(max_length=20, blank=True)
    whatsapp = m.CharField(max_length=20, blank=True)
    privacy = m.URLField(blank=True)
    terms = m.URLField(blank=True)
    declaration = m.TextField(default=DECLARATION)
    opens = m.TimeField(default="09:00")
    closes = m.TimeField(default="19:00")
    weekdays = m.CharField(max_length=7, default="012345")
    holidays = m.JSONField(default=list, blank=True)


class Slot(m.Model):
    kind = m.CharField(
        max_length=12, choices=choices("ride visit pickup drop collection")
    )
    time = m.TimeField()
    capacity = m.PositiveSmallIntegerField(default=5, validators=[MinValueValidator(1)])
    active = m.BooleanField(default=True)

    class Meta:
        unique_together = ("kind", "time")


class Address(m.Model):
    owner = m.ForeignKey(User, on_delete=m.CASCADE, related_name="addresses")
    address = m.TextField()
    landmark = m.CharField(max_length=150, blank=True)
    pin = m.CharField(max_length=6)
    contact = m.CharField(max_length=100)
    alternate = m.CharField(max_length=10, blank=True)


class Vehicle(m.Model):
    owner = m.ForeignKey(User, on_delete=m.PROTECT)
    brand = m.ForeignKey(Brand, on_delete=m.PROTECT)
    model = m.CharField(max_length=100)
    registration = m.CharField(max_length=30, blank=True)
    odometer = m.PositiveIntegerField(null=True, blank=True)
    active = m.BooleanField(default=True)


class Record(m.Model):
    created = m.DateTimeField(default=timezone.now)

    class Meta:
        abstract = True

    def ref(self, prefix):
        return f"{prefix}-{timezone.localdate(self.created).year}-{self.pk:04d}"


class Booking(Record):
    customer = m.ForeignKey(User, on_delete=m.PROTECT)
    slot = m.ForeignKey(Slot, on_delete=m.PROTECT)
    date = m.DateField()
    scooter = m.ForeignKey(Scooter, on_delete=m.PROTECT, null=True, blank=True)
    vehicle = m.ForeignKey(Vehicle, on_delete=m.PROTECT, null=True, blank=True)
    snapshot = m.JSONField(default=dict)
    problems = m.ManyToManyField(Problem, blank=True)
    notes = m.TextField(blank=True)
    assigned = staff()
    internal = m.TextField(blank=True)
    reason = m.TextField(blank=True)
    status = m.CharField(max_length=40, default="new")
    converted = m.BooleanField(default=False)

    @property
    def reference(self):
        return self.ref("TR" if self.scooter_id else "SB")

    class Meta:
        constraints = [
            m.CheckConstraint(
                condition=m.Q(vehicle__isnull=True, scooter__isnull=False)
                | m.Q(vehicle__isnull=False, scooter__isnull=True),
                name="exactly_one_vehicle_or_scooter",
            )
        ]
        indexes = [m.Index(fields=["slot", "date"]), m.Index(fields=["status"])]


class Pickup(m.Model):
    booking = m.OneToOneField(Booking, on_delete=m.CASCADE)
    address = m.JSONField()
    assigned = staff()


class Checkin(Record):
    booking = m.OneToOneField(Booking, on_delete=m.CASCADE)
    received_by = staff()
    odometer = m.PositiveIntegerField()
    battery = m.PositiveSmallIntegerField(validators=[MaxValueValidator(100)])
    condition = m.TextField()
    damage = m.TextField(blank=True)
    accessories = m.TextField(blank=True)
    key = m.BooleanField()
    charger = m.BooleanField()
    notes = m.TextField(blank=True)
    vin = m.CharField(max_length=40, blank=True)


def money():
    return m.DecimalField(
        max_digits=10, decimal_places=2, default=0, validators=[MinValueValidator(0)]
    )


class Job(Record):
    booking = m.OneToOneField(Booking, on_delete=m.CASCADE)
    technician = staff()
    priority = m.CharField(
        max_length=10, choices=choices("normal high urgent"), default="normal"
    )
    expected = m.DateTimeField()
    findings = m.TextField(blank=True)
    diagnosis = m.TextField(blank=True)
    repairs = m.TextField(blank=True)
    parts = m.TextField(blank=True)
    internal = m.TextField(blank=True)
    update = m.TextField(blank=True)
    summary = m.TextField(blank=True)
    labour = money()
    spares = money()
    other = money()
    final = money()
    ready_at = m.DateTimeField(null=True)

    @property
    def reference(self):
        return self.ref("JC")

    @property
    def estimate(self):
        return self.labour + self.spares + self.other


class Task(m.Model):
    job = m.ForeignKey(Job, on_delete=m.CASCADE, related_name="tasks")
    name = m.CharField(max_length=120)
    description = m.TextField(blank=True)
    technician = staff()
    status = m.CharField(
        max_length=16, choices=choices("pending working completed"), default="pending"
    )
    notes = m.TextField(blank=True)


class Delivery(Record):
    booking = m.OneToOneField(Booking, on_delete=m.CASCADE)
    slot = m.ForeignKey(Slot, on_delete=m.PROTECT)
    date = m.DateField()
    address = m.JSONField(default=dict, blank=True)
    instructions = m.TextField(blank=True)
    assigned = staff()

    @property
    def reference(self):
        return self.ref("DR")


class Handover(Record):
    delivery = m.OneToOneField(Delivery, on_delete=m.CASCADE)
    delivered_by = staff()
    condition = m.TextField()
    odometer = m.PositiveIntegerField()
    remarks = m.TextField(blank=True)
    declaration = m.TextField()


class Acceptance(Record):
    handover = m.OneToOneField(Handover, on_delete=m.CASCADE)
    proof = m.JSONField()

    @property
    def reference(self):
        return self.ref("DA")


class Activity(Record):
    booking = m.ForeignKey(Booking, on_delete=m.CASCADE, related_name="timeline")
    actor = staff()
    previous = m.CharField(max_length=40, blank=True)
    status = m.CharField(max_length=40)
    remarks = m.TextField(blank=True)


class Notice(Record):
    user = m.ForeignKey(User, on_delete=m.CASCADE)
    booking = m.ForeignKey(Booking, on_delete=m.CASCADE)
    title = m.CharField(max_length=140)
    message = m.TextField()
    read = m.BooleanField(default=False)


class Photo(Record):
    booking = m.ForeignKey(Booking, on_delete=m.CASCADE, related_name="photos")
    stage = m.CharField(
        max_length=20,
        choices=choices("problem pickup checkin inspection before after handover"),
    )
    image = m.ImageField(upload_to="private/%Y/%m/")


class Challenge(m.Model):
    mobile = m.CharField(max_length=10, unique=True)
    digest = m.CharField(max_length=255)
    expires = m.DateTimeField()
    attempts = m.PositiveSmallIntegerField(default=0)


class Lead(Record):
    # Test rides keep their contact, assignment, status and notes on Booking.
    booking = m.OneToOneField(Booking, null=True, blank=True, on_delete=m.CASCADE)
    name = m.CharField(max_length=255, blank=True)
    mobile = m.CharField(max_length=10, blank=True, db_index=True)
    scooter = m.ForeignKey(Scooter, null=True, blank=True, on_delete=m.PROTECT)
    assigned = staff()
    internal = m.TextField(blank=True)
    status = m.CharField(max_length=20, default="new")
    converted = m.BooleanField(default=False)
    reason = m.TextField(blank=True)
    created_by = staff()
    next_followup_date = m.DateField(null=True, blank=True, db_index=True)

    @property
    def reference(self):
        return self.booking.reference if self.booking_id else self.ref("LD")


class FollowUp(Record):
    lead = m.ForeignKey(Lead, related_name="followups", on_delete=m.CASCADE)
    actor = staff()
    notes = m.TextField()
    next_followup_date = m.DateField(null=True, blank=True)


class Sale(Record):
    lead = m.OneToOneField(Lead, on_delete=m.PROTECT)
    scooter = m.ForeignKey(Scooter, on_delete=m.PROTECT)
    amount = m.DecimalField(
        max_digits=12, decimal_places=2, validators=[MinValueValidator(Decimal("0.01"))]
    )
    date = m.DateField(db_index=True)
    notes = m.TextField(blank=True)
    actor = staff()

    @property
    def reference(self):
        return self.ref("SL")


class ReferralCode(Record):
    owner = m.OneToOneField(User, on_delete=m.PROTECT)
    code = m.CharField(max_length=12, unique=True)


class Referral(Record):
    """One attribution per lead or service, credited only when earned."""

    wallet = m.ForeignKey(ReferralCode, on_delete=m.PROTECT)
    entered_by = m.ForeignKey(User, on_delete=m.PROTECT)
    lead = m.OneToOneField(Lead, null=True, on_delete=m.PROTECT)
    service = m.OneToOneField(Booking, null=True, on_delete=m.PROTECT)
    amount = money()
    earned_at = m.DateTimeField(null=True)

    class Meta:
        constraints = (
            m.CheckConstraint(
                condition=(
                    m.Q(lead__isnull=False, service__isnull=True)
                    | m.Q(lead__isnull=True, service__isnull=False)
                ),
                name="referral_one_source",
            ),
            m.CheckConstraint(
                condition=(
                    m.Q(earned_at__isnull=True, amount=0)
                    | m.Q(earned_at__isnull=False, amount__gt=0)
                ),
                name="referral_credit_requires_event",
            ),
        )


class ReferralDiscount(Record):
    wallet = m.ForeignKey(ReferralCode, on_delete=m.PROTECT)
    job = m.OneToOneField(Job, on_delete=m.PROTECT)
    amount = money()

    class Meta:
        constraints = (
            m.CheckConstraint(
                condition=m.Q(amount__gt=0), name="positive_referral_discount"
            ),
        )
