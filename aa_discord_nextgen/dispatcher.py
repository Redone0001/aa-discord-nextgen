import logging
from datetime import timedelta
from random import uniform
from time import time

from django.db import router, transaction
from django.utils import timezone
from requests.exceptions import (
    ConnectionError as RequestsConnectionError,
    HTTPError,
    Timeout,
)

from allianceauth.services.modules.discord.app_settings import (
    DISCORD_GUILD_ID,
    DISCORD_TASKS_MAX_RETRIES,
    DISCORD_TASKS_RETRY_PAUSE,
)
from allianceauth.services.modules.discord.discord_client import DiscordApiBackoff

from .backlog import RECONCILIATION_ID, admit_reconciliation, dispatch_priority
from .models import PendingRoleSync, Reconciliation, SyncRoute
from .policy import has_conflicting_link, member_policy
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
    if job.attempts >= DISCORD_TASKS_MAX_RETRIES:
        return False
    attempt = job.attempts
    min_delay = min(900, max(1, DISCORD_TASKS_RETRY_PAUSE) * 2**attempt)
    delay = min_delay + uniform(0, min_delay / 4)
    job.ready_at = timezone.now() + timedelta(seconds=delay)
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
    if has_conflicting_link(job.account_id, job.account.uid, using):
        fail(
            job,
            ValueError("This Discord account is linked to multiple Auth users."),
            None,
        )
        job.save(update_fields=["failed", "last_error"])
        return
    managed, desired = member_policy(job.pk, using)
    guild_id = int(DISCORD_GUILD_ID)
    managed.discard(guild_id)
    desired.discard(guild_id)
    if not managed:
        job.delete()
        return
    if not job.account.user.has_perm("discord.access_discord"):
        desired.clear()
    role_id = None
    if job.route != SyncRoute.MEMBER:
        route, role_id = next_write(job, managed, desired)
        if route != job.route:
            save_next_step(job, managed, desired)
            return
    try:
        if not send_step(client, job, job.account.uid, role_id):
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
    if job.failed:
        job.save(update_fields=["failed", "last_error"])
        return
    save_next_step(job, managed, desired)


def dispatch_one(client, window):
    using = router.db_for_write(Reconciliation)
    with transaction.atomic(using=using):
        state, _ = (
            Reconciliation.objects.using(using)
            .select_for_update()
            .get_or_create(pk=RECONCILIATION_ID)
        )
        now = time()
        routes = [route for route in SyncRoute if client.limits.cooldown(route) <= now]
        if SyncRoute.MEMBER in routes:
            admit_reconciliation(state, window)
        job = select_job(using, routes)
        if job is None:
            return False
        advance_job(client, job, using)
        return True
