import logging
from time import time

from django.db import router, transaction
from django.utils import timezone
from requests.exceptions import (
    ConnectionError as RequestsConnectionError,
    HTTPError,
    Timeout,
)

from allianceauth.services.modules.discord.app_settings import DISCORD_GUILD_ID
from allianceauth.services.modules.discord.discord_client import DiscordApiBackoff

from .backlog import (
    RECONCILIATION_ID,
    admit_mapping_backfill,
    admit_reconciliation,
    dispatch_priority,
    retry_delay,
)
from .history import (
    complete_history,
    complete_matching_history,
    pending_history,
    supersede_changed_history,
)
from .models import (
    CreationRoute,
    DiscordRole,
    MembershipAction,
    PendingRoleSync,
    Reconciliation,
    SyncOutcome,
    SyncPriority,
    SyncRoute,
)
from .policy import has_conflicting_link, member_policy
from .role_creation import (
    advance_role_creation,
    claim_creation,
    release_creation_claim,
    select_role_creation,
)
from .sync import RoleUpdateFailed

logger = logging.getLogger(__name__)


def select_job(using, routes):
    return (
        PendingRoleSync.objects.using(using)
        .select_for_update()
        .filter(failed=False, ready_at__lte=timezone.now(), route__in=routes)
        .order_by(dispatch_priority(), "queued_at", "pk")
        .first()
    )


def next_write(job, managed, desired):
    current = set(job.observed_roles)
    ignored = set(job.failed_roles)
    remove = ((current & managed) - desired) - ignored
    if remove:
        return SyncRoute.REMOVE, min(remove)
    add = (desired - current) - ignored
    if add:
        return SyncRoute.ADD, min(add)
    return None, None


def finish(job):
    if job.failed_roles:
        job.failed = True
        job.save(update_fields=["failed", "failed_roles", "last_error"])
    else:
        job.delete()


def save_next_step(job, managed, desired):
    route, _ = next_write(job, managed, desired)
    if route is None:
        finish(job)
        return
    job.route = route
    job.attempts = 0
    job.save()


def fail(job, error, role_id):
    job.last_error = (str(error) or type(error).__name__)[:300]
    logger.error(
        "Discord sync for member %s on route %s: %s", job.pk, job.route, job.last_error
    )
    if role_id is None:
        job.failed = True
    else:
        job.failed_roles = [*job.failed_roles, role_id]


def defer_transient(job):
    delay = retry_delay(job.attempts)
    if delay is None:
        return False
    job.ready_at = timezone.now() + delay
    job.attempts += 1
    job.save(update_fields=["ready_at", "attempts"])
    return True


def send_step(client, job, discord_id, role_id):
    if job.route == SyncRoute.MEMBER:
        member = client.guild_member(DISCORD_GUILD_ID, discord_id)
        if member is None:
            return False
        job.observed_roles = sorted(member.roles)
        return True

    roles = set(job.observed_roles)
    if job.route == SyncRoute.REMOVE:
        result = client.remove_guild_member_role(DISCORD_GUILD_ID, discord_id, role_id)
        roles.discard(role_id)
    else:
        result = client.add_guild_member_role(DISCORD_GUILD_ID, discord_id, role_id)
        roles.add(role_id)
    if result is None:
        return False
    if not result:
        raise RoleUpdateFailed(f"Discord declined role {role_id} update")
    job.observed_roles = sorted(roles)
    return True


def advance_job(client, job, using):
    discord_uid = job.account.uid
    history = pending_history(job.account_id, using, discord_uid=discord_uid)
    if has_conflicting_link(job.account_id, discord_uid, using):
        fail(
            job,
            ValueError("This Discord account is linked to multiple Auth users."),
            None,
        )
        complete_history(history, SyncOutcome.FAILED, detail=job.last_error)
        job.save(update_fields=["failed", "last_error"])
        return
    managed, desired = member_policy(job.pk, using)
    guild_id = int(DISCORD_GUILD_ID)
    managed.discard(guild_id)
    desired.discard(guild_id)
    if not managed:
        supersede_changed_history(history, managed, desired)
        job.delete()
        return
    if not job.account.user.has_perm("discord.access_discord"):
        desired.clear()
    supersede_changed_history(history, managed, desired)
    role_id = None
    if job.route != SyncRoute.MEMBER:
        route, role_id = next_write(job, managed, desired)
        if route != job.route:
            complete_matching_history(history, job.observed_roles)
            save_next_step(job, managed, desired)
            return
    try:
        if not send_step(client, job, discord_uid, role_id):
            complete_history(
                history, SyncOutcome.FAILED, detail="Discord member could not be found."
            )
            job.delete()
            return
    except DiscordApiBackoff as error:
        client.limits.block("global", error.retry_after_seconds)
        return
    except HTTPError as error:
        status = getattr(error.response, "status_code", 0)
        if status == 429:
            return
        if status >= 500 and defer_transient(job):
            return
        fail(job, error, role_id)
    except (RequestsConnectionError, Timeout, RoleUpdateFailed) as error:
        if defer_transient(job):
            return
        fail(job, error, role_id)
    else:
        if job.route == SyncRoute.MEMBER:
            complete_matching_history(history, job.observed_roles)
        else:
            action = (
                MembershipAction.ADD
                if job.route == SyncRoute.ADD
                else MembershipAction.REMOVE
            )
            complete_history(
                history.filter(role_id=str(role_id), action=action), SyncOutcome.UPDATED
            )
        save_next_step(job, managed, desired)
        return

    if job.failed:
        complete_history(history, SyncOutcome.FAILED, detail=job.last_error)
        job.save(update_fields=["failed", "last_error"])
        return
    complete_history(
        history.filter(role_id=str(role_id)), SyncOutcome.FAILED, detail=job.last_error
    )
    save_next_step(job, managed, desired)


def lock_dispatcher(using):
    state, _ = (
        Reconciliation.objects.using(using)
        .select_for_update()
        .get_or_create(pk=RECONCILIATION_ID)
    )
    return state


def submit_claimed_creation(client, using, claim):
    mapping_id, ready_at = claim
    with transaction.atomic(using=using, durable=True):
        lock_dispatcher(using)
        mapping = (
            DiscordRole.objects.using(using)
            .select_for_update()
            .filter(
                pk=mapping_id,
                role_id__isnull=True,
                creation_probe_required=True,
                creation_ready_at=ready_at,
            )
            .first()
        )
        if mapping is None:
            return
        if client.limits.cooldown(CreationRoute.CREATE) > time():
            release_creation_claim(mapping)
        else:
            advance_role_creation(client, mapping, send_create=True)


def dispatch_one(client, window):
    using = router.db_for_write(Reconciliation)
    with transaction.atomic(using=using, durable=True):
        state = lock_dispatcher(using)
        now = time()
        routes = [route for route in SyncRoute if client.limits.cooldown(route) <= now]
        if SyncRoute.MEMBER in routes:
            admit_mapping_backfill(using, window)
            admit_reconciliation(state, window)
        job = select_job(using, routes)
        if job and (
            job.route == SyncRoute.REMOVE
            or (job.route == SyncRoute.MEMBER and job.priority == SyncPriority.REVOKE)
        ):
            advance_job(client, job, using)
            return True

        creation_routes = {
            route for route in CreationRoute if client.limits.cooldown(route) <= now
        }
        mapping = select_role_creation(using, creation_routes)
        if mapping:
            if mapping.draft_role_id or mapping.creation_probe_required:
                advance_role_creation(client, mapping)
                return True
            claim = claim_creation(mapping)
        elif job:
            advance_job(client, job, using)
            return True
        else:
            return False
    submit_claimed_creation(client, using, claim)
    return True
