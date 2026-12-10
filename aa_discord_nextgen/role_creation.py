import logging
from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from requests.exceptions import (
    ConnectionError as RequestsConnectionError,
    HTTPError,
    Timeout,
)

from allianceauth.services.modules.discord.app_settings import DISCORD_GUILD_ID
from allianceauth.services.modules.discord.discord_client.app_settings import (
    DISCORD_DISABLE_ROLE_CREATION,
)
from allianceauth.services.modules.discord.discord_client import DiscordApiBackoff

from .backlog import request_mapping_backfill, retry_delay
from .models import CreationRoute, DiscordRole
from .sync import RoleUpdateFailed

logger = logging.getLogger(__name__)

CREATION_LEASE = timedelta(minutes=2)


def select_role_creation(using, routes):
    eligible = Q()
    if CreationRoute.CATALOG in routes:
        eligible |= Q(draft_role_id__isnull=True, creation_probe_required=True)
    if CreationRoute.CREATE in routes:
        eligible |= Q(draft_role_id__isnull=True, creation_probe_required=False)
    if CreationRoute.RENAME in routes:
        eligible |= Q(draft_role_id__isnull=False)
    if not eligible:
        return None
    return (
        DiscordRole.objects.using(using)
        .select_for_update()
        .filter(
            eligible,
            role_id__isnull=True,
            creation_failed=False,
            creation_ready_at__lte=timezone.now(),
        )
        .order_by("creation_ready_at", "pk")
        .first()
    )


def claim_creation(mapping):
    # Persist the uncertain state before issuing a non-idempotent POST.
    mapping.creation_ready_at = timezone.now() + CREATION_LEASE
    mapping.creation_probe_required = True
    mapping.save(update_fields=["creation_ready_at", "creation_probe_required"])
    return mapping.pk, mapping.creation_ready_at


def release_creation_claim(mapping):
    mapping.creation_ready_at = timezone.now()
    mapping.creation_probe_required = False
    mapping.save(update_fields=["creation_ready_at", "creation_probe_required"])


def fail_creation(mapping, error):
    mapping.creation_failed = True
    mapping.creation_error = (str(error) or type(error).__name__)[:300]
    mapping.save(update_fields=["creation_failed", "creation_error"])
    logger.error(
        "Discord role creation failed for mapping %s: %s",
        mapping.pk,
        mapping.creation_error,
    )


def retry_creation(mapping, error):
    delay = retry_delay(mapping.creation_attempts)
    if delay is None:
        fail_creation(mapping, error)
        return
    mapping.creation_attempts += 1
    mapping.creation_ready_at = timezone.now() + delay
    mapping.save(update_fields=["creation_attempts", "creation_ready_at"])


def draft_name(mapping):
    return f"aa-role-{mapping.pk}-{mapping.creation_key.hex}"


def record_draft(mapping, role):
    if role is None:
        raise RoleUpdateFailed("Discord did not return a newly created role.")
    if role.managed or role.id <= 0 or role.id == int(DISCORD_GUILD_ID):
        fail_creation(mapping, ValueError("Discord returned an invalid draft role."))
        return
    mapping.draft_role_id = str(role.id)
    mapping.creation_attempts = 0
    mapping.creation_ready_at = timezone.now()
    mapping.creation_probe_required = False
    mapping.save(
        update_fields=[
            "draft_role_id",
            "creation_attempts",
            "creation_ready_at",
            "creation_probe_required",
        ]
    )


def recover_draft(client, mapping):
    name = draft_name(mapping)
    roles = client.guild_roles(DISCORD_GUILD_ID, use_cache=False)
    existing = [role for role in roles if role.name == name]
    if len(existing) > 1:
        fail_creation(
            mapping, ValueError(f"Unable to identify a unique draft role named {name}.")
        )
    elif existing:
        record_draft(mapping, existing[0])
    else:
        release_creation_claim(mapping)


def finish_role_creation(client, mapping):
    using = mapping._state.db
    mappings = DiscordRole.objects.using(using)
    draft_id = mapping.draft_role_id
    already_mapped = mappings.filter(role_id=draft_id).exclude(pk=mapping.pk)
    if already_mapped.exists():
        fail_creation(
            mapping, ValueError(f"Discord role {draft_id} is already mapped.")
        )
        return

    client.rename_guild_role(DISCORD_GUILD_ID, int(draft_id), mapping.name)
    try:
        with transaction.atomic(using=using):
            mappings.filter(pk=mapping.pk).update(
                role_id=draft_id,
                draft_role_id=None,
                creation_attempts=0,
                creation_error="",
            )
            mapping.role_id = draft_id
            request_mapping_backfill(mapping)
    except IntegrityError:
        if not already_mapped.exists():
            raise
        fail_creation(
            mapping, ValueError(f"Discord role {draft_id} is already mapped.")
        )


def advance_role_creation(client, mapping, *, send_create=False):
    try:
        if send_create:
            if DISCORD_DISABLE_ROLE_CREATION:
                release_creation_claim(mapping)
                fail_creation(
                    mapping, ValueError("DISCORD_DISABLE_ROLE_CREATION is enabled.")
                )
                return
            role = client.create_guild_role(
                DISCORD_GUILD_ID, draft_name(mapping), permissions="0"
            )
            record_draft(mapping, role)
        elif mapping.draft_role_id:
            finish_role_creation(client, mapping)
        else:
            recover_draft(client, mapping)
    except DiscordApiBackoff as error:
        client.limits.block("global", error.retry_after_seconds)
        if send_create:
            release_creation_claim(mapping)
    except HTTPError as error:
        status = getattr(error.response, "status_code", 0)
        if status == 429:
            if send_create:
                release_creation_claim(mapping)
            return
        if status >= 500:
            retry_creation(mapping, error)
        else:
            fail_creation(mapping, error)
    except (RequestsConnectionError, Timeout, RoleUpdateFailed) as error:
        retry_creation(mapping, error)
