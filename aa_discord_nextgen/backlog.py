from datetime import timedelta
from random import uniform

from django.contrib.auth.models import User
from django.db import router, transaction
from django.db.models import Case, IntegerField, Q, Value, When
from django.utils import timezone

from allianceauth.authentication.models import UserProfile
from allianceauth.services.modules.discord.app_settings import (
    DISCORD_TASKS_MAX_RETRIES,
    DISCORD_TASKS_RETRY_PAUSE,
)
from allianceauth.services.modules.discord.models import DiscordUser

from .models import (
    MappingBackfill,
    PendingRoleSync,
    Reconciliation,
    SyncPriority,
    SyncRoute,
)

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
        if priority >= SyncPriority.BACKFILL and not job.failed:
            if priority < job.priority:
                job.priority = priority
                job.save(update_fields=["priority"])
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


def request_mapping_backfill(mapping, *, group_ids=None, state_ids=None):
    if not mapping.role_id:
        return
    all_sources = group_ids is None and state_ids is None
    if not (all_sources or group_ids or state_ids):
        return

    using = mapping._state.db or router.db_for_write(MappingBackfill)
    with transaction.atomic(using=using):
        job, _ = (
            MappingBackfill.objects.using(using)
            .select_for_update()
            .get_or_create(mapping_id=mapping.pk)
        )
        job.all_sources = job.all_sources or all_sources
        if job.all_sources:
            job.group_ids = []
            job.state_ids = []
        else:
            job.group_ids = sorted(set(job.group_ids).union(group_ids or ()))
            job.state_ids = sorted(set(job.state_ids).union(state_ids or ()))
        # A newly included source may contain accounts below the cursor.
        job.last_account_id = 0
        job.save(
            update_fields=["all_sources", "group_ids", "state_ids", "last_account_id"]
        )


def backfill_accounts(job, using):
    groups = job.mapping.groups.using(using)
    states = job.mapping.states.using(using)
    if not job.all_sources:
        groups = groups.filter(pk__in=job.group_ids)
        states = states.filter(pk__in=job.state_ids)
    group_members = (
        User.groups.through.objects.using(using)
        .filter(group_id__in=groups.values("pk"))
        .values("user_id")
    )
    state_members = (
        UserProfile.objects.using(using)
        .filter(state_id__in=states.values("pk"))
        .values("user_id")
    )
    return DiscordUser.objects.using(using).filter(
        Q(pk__in=group_members) | Q(pk__in=state_members)
    )


def queue_account_batch(accounts, last_account_id, available, priority):
    ids = list(
        accounts.filter(pk__gt=last_account_id)
        .order_by("pk")
        .values_list("pk", flat=True)[:available]
    )
    for user_id in ids:
        queue_member(user_id, priority, using=accounts.db)
    return ids


def available_slots(using, window):
    active = PendingRoleSync.objects.using(using).filter(failed=False).count()
    return window - active


def admit_mapping_backfill(using, window):
    job = (
        MappingBackfill.objects.using(using)
        .select_for_update()
        .order_by("queued_at", "pk")
        .first()
    )
    if job is None:
        return
    if not job.mapping.role_id:
        job.delete()
        return
    available = available_slots(using, window)
    if available <= 0:
        return
    ids = queue_account_batch(
        backfill_accounts(job, using),
        job.last_account_id,
        available,
        SyncPriority.BACKFILL,
    )
    if len(ids) < available:
        job.delete()
    else:
        job.last_account_id = ids[-1]
        job.save(update_fields=["last_account_id"])


def admit_reconciliation(state, window):
    if not state.pending:
        return
    using = state._state.db
    available = available_slots(using, window)
    if available <= 0:
        return
    ids = queue_account_batch(
        DiscordUser.objects.using(using),
        state.last_account_id,
        available,
        SyncPriority.RECONCILE,
    )
    if ids:
        state.last_account_id = ids[-1]
    if len(ids) < available:
        state.pending = False
    state.save(update_fields=["last_account_id", "pending"])
