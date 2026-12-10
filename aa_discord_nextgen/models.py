from uuid import uuid4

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
    name = models.CharField(
        max_length=100,
        help_text="Label in Auth and name for a new Discord role.",
    )
    role_id = models.CharField(
        "Discord role ID",
        max_length=20,
        unique=True,
        blank=True,
        null=True,
        validators=[
            RegexValidator(r"\A[1-9][0-9]{0,19}\Z", "Enter a Discord role ID."),
            validate_snowflake,
        ],
        help_text="Paste an existing role ID or leave it blank to create a role.",
    )
    groups = models.ManyToManyField("auth.Group", blank=True)
    states = models.ManyToManyField("authentication.State", blank=True)
    creation_key = models.UUIDField(default=uuid4, editable=False)
    draft_role_id = models.CharField(max_length=20, null=True, editable=False)
    creation_probe_required = models.BooleanField(default=False, editable=False)
    creation_ready_at = models.DateTimeField(default=timezone.now, editable=False)
    creation_attempts = models.PositiveSmallIntegerField(default=0, editable=False)
    creation_failed = models.BooleanField(default=False, editable=False)
    creation_error = models.CharField(max_length=300, blank=True, editable=False)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if self.role_id == "":
            self.role_id = None
        super().save(*args, **kwargs)


class SyncRoute(models.TextChoices):
    MEMBER = "member", "Read member"
    REMOVE = "remove", "Remove role"
    ADD = "add", "Add role"


class CreationRoute(models.TextChoices):
    CATALOG = "catalog", "Read guild roles"
    CREATE = "create_role", "Create role"
    RENAME = "rename_role", "Rename role"


class SyncPriority(models.IntegerChoices):
    REVOKE = 0, "Access removal"
    CHANGE = 10, "Membership change"
    BACKFILL = 15, "Mapping backfill"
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


class MappingBackfill(models.Model):
    mapping = models.OneToOneField(
        DiscordRole, on_delete=models.CASCADE, primary_key=True
    )
    all_sources = models.BooleanField(default=False)
    group_ids = models.JSONField(default=list, blank=True)
    state_ids = models.JSONField(default=list, blank=True)
    last_account_id = models.PositiveBigIntegerField(default=0)
    queued_at = models.DateTimeField(default=timezone.now)


class MembershipAction(models.TextChoices):
    ADD = "add", "Added to group"
    REMOVE = "remove", "Removed from group"


class SyncOutcome(models.TextChoices):
    PENDING = "pending", "Pending"
    UPDATED = "updated", "Discord updated"
    ALREADY_CURRENT = "current", "Discord already matched"
    NO_CHANGE = "no_change", "Role eligibility unchanged"
    UNLINKED = "unlinked", "Discord account not linked"
    SUPERSEDED = "superseded", "Superseded"
    FAILED = "failed", "Failed"


class RoleSyncHistory(models.Model):
    auth_user_id = models.PositiveBigIntegerField()
    username = models.CharField(max_length=150)
    discord_uid = models.CharField(max_length=20, blank=True)
    group_name = models.CharField(max_length=150)
    role_id = models.CharField(max_length=20)
    role_name = models.CharField(max_length=100)
    action = models.CharField(max_length=6, choices=MembershipAction)
    outcome = models.CharField(
        max_length=10, choices=SyncOutcome, default=SyncOutcome.PENDING
    )
    auth_changed_at = models.DateTimeField(db_index=True)
    completed_at = models.DateTimeField(null=True)
    discord_updated_at = models.DateTimeField(null=True)
    detail = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ["-auth_changed_at", "-pk"]
        verbose_name = "sync history entry"
        verbose_name_plural = "sync history"
        default_permissions = ("view",)
        indexes = [models.Index(fields=["auth_user_id", "outcome", "discord_uid"])]

    def __str__(self):
        return f"{self.username} / {self.group_name} / {self.role_name}"
