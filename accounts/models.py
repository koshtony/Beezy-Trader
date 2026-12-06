"""People's accounts: emailed codes, passkeys, the stocks they follow and the portfolios they save.

Sign-in uses Django's own User (the email address is the username). A new account stays inactive until the
6-digit code sent to its email address is entered.
"""

import secrets

from django.conf import settings
from django.db import models

from market.models import Stock


def _webauthn_id() -> str:
    return secrets.token_hex(32)


class Profile(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="profile")
    # Random handle passkeys are registered under (never the database id or the email address).
    webauthn_id = models.CharField(max_length=64, unique=True, default=_webauthn_id)
    show_mine = models.BooleanField(default=True, help_text="Pages open on the stocks this person follows.")

    def __str__(self):
        return f"Profile of {self.user}"


class EmailCode(models.Model):
    """A 6-digit code sent by email, stored only as a keyed hash; it expires and allows a few attempts."""

    ACTIVATE, RESET = "activate", "reset"
    PURPOSES = [(ACTIVATE, "Activate account"), (RESET, "Reset password")]

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="email_codes")
    purpose = models.CharField(max_length=10, choices=PURPOSES)
    code_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["user", "purpose", "-created_at"])]


class Passkey(models.Model):
    """A passkey (WebAuthn credential): only its id and public key are stored."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="passkeys")
    credential_id = models.CharField(max_length=1400, unique=True)  # base64url
    public_key = models.BinaryField()
    sign_count = models.PositiveBigIntegerField(default=0)
    name = models.CharField(max_length=60, blank=True)
    transports = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.name or 'Passkey'} ({self.user})"


class Watch(models.Model):
    """A stock someone follows: pages show these first (or only)."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="watches")
    stock = models.ForeignKey(Stock, on_delete=models.CASCADE, related_name="watchers")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["stock__ticker"]
        constraints = [models.UniqueConstraint(fields=["user", "stock"], name="uniq_watch")]

    def __str__(self):
        return f"{self.user} follows {self.stock.ticker}"


class SavedPortfolio(models.Model):
    """A portfolio built in the calculator and saved: what was bought, at what price, and what was expected."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="portfolios")
    name = models.CharField(max_length=80)
    created_at = models.DateTimeField(auto_now_add=True)
    amount = models.FloatField()
    profile = models.CharField(max_length=20)
    profile_label = models.CharField(max_length=60)
    horizon = models.FloatField()
    unit = models.CharField(max_length=10)
    horizon_label = models.CharField(max_length=40)
    include_costs = models.BooleanField(default=True)
    as_of = models.DateField(null=True)  # the prices it was built with
    cash_left = models.FloatField(default=0)
    # [{"ticker", "name", "shares", "price", "cost"}]: shares bought at the price of the day it was built
    holdings = models.JSONField(default=list)
    # what the simulation expected at the end: {"median", "p5", "p95", "prob_profit", "return_median"}
    expected = models.JSONField(default=dict)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.name} ({self.user})"
