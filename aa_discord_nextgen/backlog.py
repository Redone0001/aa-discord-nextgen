from datetime import timedelta
from random import uniform

from django.db import router, transaction
from django.db.models import Case, IntegerField, Value, When
from django.utils import timezone

from allianceauth.services.modules.discord.app_settings import (
    DISCORD_TASKS_MAX_RETRIES,
    DISCORD_TASKS_RETRY_PAUSE,
)
from allianceauth.services.modules.discord.models import DiscordUser

from .models import PendingRoleSync, Reconciliation, SyncPriority, SyncRoute

RECONCILIATION_ID = 1
DISCORD_QUEUE = "aa_discord"


def retry_delay(attempts):
    if attempts >= DISCORD_TASKS_MAX_RETRIES:
        return None
    delay = min(900, max(1, DISCORD_TASKS_RETRY_PAUSE) * 2**attempts)
    return timedelta(seconds=delay + uniform(0, delay / 4))


def dispatch_priority():
    return Case(
        When(route=SyncRoute.REMOVE, then=Value(SyncPriority.REVOKE)),
        When(
            route=SyncRoute.ADD,
            priority=SyncPriority.REVOKE,
            then=Value(SyncPriority.CHANGE),
        ),
        default="priority",
        output_field=IntegerField(),
    )


def queue_member(user_id, priority=SyncPriority.CHANGE, *, using=None):
    using = using or router.db_for_write(PendingRoleSync)
    with transaction.atomic(using=using):
        # Lock parent rows so two producers can safely create the same work item.
        account_uid = (
            DiscordUser.objects.using(using)
            .select_for_update()
            .filter(pk=user_id)
            .values_list("uid", flat=True)
            .first()
        )
        if account_uid is None:
            return None
        job, created = (
            PendingRoleSync.objects.using(using)
            .select_for_update()
            .get_or_create(account_id=user_id, defaults={"priority": priority})
        )
        if created:
            return account_uid
        if priority == SyncPriority.RECONCILE and not job.failed:
            return account_uid
        if job.failed:
            job.queued_at = timezone.now()
        job.priority = priority if job.failed else min(job.priority, priority)
        job.route = SyncRoute.MEMBER
        job.ready_at = timezone.now()
        job.attempts = 0
        job.observed_roles = []
        job.failed_roles = []
        job.failed = False
        job.last_error = ""
        job.save(using=using)
        return account_uid


def queue_linked_member(account, state_name=None):
    queue_member(
        account.pk, using=router.db_for_write(PendingRoleSync, instance=account)
    )
    return True


def request_reconciliation(using=None):
    using = using or router.db_for_write(Reconciliation)
    Reconciliation.objects.using(using).update_or_create(
        pk=RECONCILIATION_ID, defaults={"pending": True, "last_account_id": 0}
    )


def queue_account_queryset(accounts):
    # Keep the built-in selected-users action to a single Celery message.
    for user_id in accounts.values_list("pk", flat=True).order_by("pk").iterator():
        queue_member(user_id, SyncPriority.RECONCILE, using=accounts.db)


def admit_reconciliation(state, window):
    if not state.pending:
        return
    using = state._state.db
    current = PendingRoleSync.objects.using(using).filter(failed=False).count()
    available = window - current
    if available <= 0:
        return
    ids = list(
        DiscordUser.objects.using(using)
        .filter(pk__gt=state.last_account_id)
        .order_by("pk")
        .values_list("pk", flat=True)[:available]
    )
    for user_id in ids:
        queue_member(user_id, SyncPriority.RECONCILE, using=using)
    if ids:
        state.last_account_id = ids[-1]
    if len(ids) < available:
        state.pending = False
    state.save(update_fields=["last_account_id", "pending"])
