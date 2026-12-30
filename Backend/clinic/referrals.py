"""Referral attribution, earned INR credits and customer-authorized bill discounts."""

import secrets
from decimal import Decimal

from django.db.models import Sum
from django.utils import timezone
from rest_framework import serializers
from rest_framework.decorators import action
from rest_framework.response import Response

from . import models as m
from .common import API, SALES, ensure, require

SALE_REWARD = 500
SERVICE_REWARD = 50
SERVICE_ENTRY = ("admin", "team", "service", "technician")
ZERO = Decimal("0.00")


def new_code():
    return "EV" + "".join(
        secrets.choice("23456789ABCDEFGHJKLMNPQRSTUVWXYZ") for _ in range(10)
    )


def lookup(raw):
    code = serializers.CharField(max_length=12).run_validation(raw).upper()
    wallet = (
        m.ReferralCode.objects.select_related("owner")
        .filter(code=code, owner__isActive=True, owner__userRole="customer")
        .first()
    )
    ensure(wallet, "Invalid or inactive referral code")
    return wallet


def attach(request, *, lead=None, service=None):
    """Called inside the transaction that creates or locks the source."""
    raw = request.data.get("referral_code")
    if raw is None or raw == "":
        return
    require(request.user, *(SALES if lead else SERVICE_ENTRY))
    wallet = lookup(raw)
    if lead:
        customer = lead.booking.customer if lead.booking_id else None
        mobile = lead.mobile or (customer and customer.mobileNumber)
    else:
        ensure(service.vehicle_id, "A service booking is required")
        customer = service.customer
        mobile = customer.mobileNumber
    ensure(
        not customer or wallet.owner_id != customer.pk, "Self-referrals are not allowed"
    )
    if not customer or not customer.isActive:
        ensure(
            wallet.owner.mobileNumber,
            "Referrer must add a mobile number before a walk-in referral",
        )
    ensure(
        not mobile or str(wallet.owner.mobileNumber) != str(mobile),
        "Self-referrals are not allowed",
    )
    entry, _ = m.Referral.objects.get_or_create(
        lead=lead,
        service=service,
        defaults={"wallet": wallet, "entered_by": request.user},
    )
    ensure(entry.wallet_id == wallet.pk, "This referral code cannot be replaced")


def credit(*, lead=None, service=None):
    """Only invoked when a sale is saved or a service first reaches ready."""
    pending = m.Referral.objects.filter(lead=lead, service=service, earned_at=None)
    wallet_id = pending.values_list("wallet_id", flat=True).first()
    if wallet_id is None:
        return
    m.ReferralCode.objects.select_for_update().get(pk=wallet_id)
    pending.update(
        amount=SALE_REWARD if lead else SERVICE_REWARD, earned_at=timezone.now()
    )


def totals(wallet):
    earned = (
        m.Referral.objects.filter(wallet=wallet).aggregate(value=Sum("amount"))["value"]
        or ZERO
    )
    spent = (
        m.ReferralDiscount.objects.filter(wallet=wallet).aggregate(value=Sum("amount"))[
            "value"
        ]
        or ZERO
    )
    return earned, spent


def wallet_data(wallet):
    earned, spent = totals(wallet) if wallet else (ZERO, ZERO)
    return {
        "referral_code": wallet.code if wallet else None,
        "currency": "INR",
        "total_earned": f"{earned:.2f}",
        "total_redeemed": f"{spent:.2f}",
        "balance": f"{earned - spent:.2f}",
        "sale_reward": SALE_REWARD,
        "service_reward": SERVICE_REWARD,
    }


def redeem(booking, user, raw):
    require(user, "customer")
    ensure(
        booking.customer_id == user.pk and booking.vehicle_id,
        "Select your own service bill",
    )
    amount = serializers.DecimalField(
        max_digits=10, decimal_places=2, min_value=Decimal("0.01")
    ).run_validation(raw)
    wallet = m.ReferralCode.objects.select_for_update().filter(owner=user).first()
    ensure(wallet, "No referral credits available")
    previous = m.ReferralDiscount.objects.filter(job__booking=booking).first()
    if previous:
        ensure(previous.amount == amount, "Discount already applied to this bill")
        return
    ensure(
        booking.status
        in (
            "ready",
            "collection",
            "drop_requested",
            "drop_confirmed",
            "drop_scheduled",
            "out_for_delivery",
        ),
        "Redeem after service is ready and before handover",
    )
    job = booking.job
    ensure(amount <= job.final, "Discount exceeds the service bill")
    earned, spent = totals(wallet)
    ensure(amount <= earned - spent, "Insufficient referral credits")
    m.ReferralDiscount.objects.create(wallet=wallet, job=job, amount=amount)
    job.final -= amount
    job.save(update_fields=["final"])


def history(wallet=None):
    credits = m.Referral.objects.filter(earned_at__isnull=False).select_related(
        "wallet"
    )
    discounts = m.ReferralDiscount.objects.select_related("wallet")
    if wallet is not None:
        credits = credits.filter(wallet=wallet)
        discounts = discounts.filter(wallet=wallet)
    rows = []
    for entry in credits:
        row = {
            "id": f"credit-{entry.pk}",
            "referral_code": entry.wallet.code,
            "kind": "sale" if entry.lead_id else "service",
            "amount": f"{entry.amount:.2f}",
            "created": entry.earned_at,
        }
        if wallet is None:
            row.update(
                referrer=entry.wallet.owner_id,
                entered_by=entry.entered_by_id,
                lead=entry.lead_id,
                booking=entry.service_id,
            )
        rows.append(row)
    for discount in discounts.select_related("job"):
        row = {
            "id": f"discount-{discount.pk}",
            "referral_code": discount.wallet.code,
            "kind": "discount",
            "amount": f"{-discount.amount:.2f}",
            "created": discount.created,
            "booking": discount.job.booking_id,
        }
        if wallet is None:
            row["referrer"] = discount.wallet.owner_id
        rows.append(row)
    return sorted(rows, key=lambda row: row["created"], reverse=True)


class Referrals(API):
    @action(detail=False, methods=["post"])
    def generate(self, request):
        require(request.user, "customer")
        wallet, _ = m.ReferralCode.objects.get_or_create(
            owner=request.user, defaults={"code": new_code}
        )
        return Response(wallet_data(wallet))

    @action(detail=False, url_path="my-code")
    def my_code(self, request):
        require(request.user, "customer")
        code = (
            m.ReferralCode.objects.filter(owner=request.user)
            .values_list("code", flat=True)
            .first()
        )
        return Response({"referral_code": code})

    @action(detail=False, methods=["post"])
    def validate(self, request):
        require(request.user, *SALES, *SERVICE_ENTRY)
        wallet = lookup(request.data.get("referral_code"))
        return Response({"valid": True, "referral_code": wallet.code})

    @action(detail=False)
    def wallet(self, request):
        require(request.user, "customer")
        return Response(
            wallet_data(m.ReferralCode.objects.filter(owner=request.user).first())
        )

    @action(detail=False)
    def history(self, request):
        require(request.user, "customer")
        wallet = m.ReferralCode.objects.filter(owner=request.user).first()
        return Response(history(wallet) if wallet else [])

    @action(detail=False)
    def report(self, request):
        require(request.user, "admin")
        return Response(history())
