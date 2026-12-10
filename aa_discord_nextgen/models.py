from django.core.exceptions import ValidationError
from django.core.validators import RegexValidator
from django.db import models
from django.utils import timezone


def validate_snowflake(value):
    if (
        len(value) == 20
        and value.isascii()
        and value.isdecimal()
        and int(value) >= 2**64
    ):
        raise ValidationError("Enter a Discord ID smaller than 2⁶⁴.")


class DiscordRole(models.Model):
    name = models.CharField(max_length=100, help_text="Label for this mapping in Auth.")
    role_id = models.CharField(
        "Discord role ID",
        max_length=20,
        unique=True,
        validators=[
            RegexValidator(r"\A[1-9][0-9]{0,19}\Z", "Enter a Discord role ID."),
            validate_snowflake,
        ],
        help_text="Copy the ID of an existing role from the configured Discord server.",
    )
    groups = models.ManyToManyField("auth.Group", blank=True)
    states = models.ManyToManyField("authentication.State", blank=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class SyncRoute(models.TextChoices):
    MEMBER = "member", "Read member"
    REMOVE = "remove", "Remove role"
    ADD = "add", "Add role"


class SyncPriority(models.IntegerChoices):
    REVOKE = 0, "Access removal"
    CHANGE = 10, "Membership change"
    RECONCILE = 20, "Reconciliation"


class PendingRoleSync(models.Model):
    account = models.OneToOneField(
        "discord.DiscordUser", on_delete=models.CASCADE, primary_key=True
    )
    route = models.CharField(max_length=8, choices=SyncRoute, default=SyncRoute.MEMBER)
    priority = models.PositiveSmallIntegerField(
        choices=SyncPriority, default=SyncPriority.CHANGE
    )
    queued_at = models.DateTimeField(default=timezone.now)
    ready_at = models.DateTimeField(default=timezone.now)
    attempts = models.PositiveSmallIntegerField(default=0)
    observed_roles = models.JSONField(default=list, blank=True)
    failed_roles = models.JSONField(default=list, blank=True)
    failed = models.BooleanField(default=False)
    last_error = models.CharField(max_length=300, blank=True)

    class Meta:
        indexes = [models.Index(fields=["failed", "route", "priority", "queued_at"])]
        verbose_name = "Pending role sync"


class Reconciliation(models.Model):
    """Cursor for a requested full reconciliation and lock for the dispatcher."""

    pending = models.BooleanField(default=False)
    last_account_id = models.PositiveBigIntegerField(default=0)
