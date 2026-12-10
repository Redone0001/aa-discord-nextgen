import logging

from django.core.cache import cache

logger = logging.getLogger(__name__)


class RoleUpdateFailed(ConnectionError):
    """Discord rejected a role change without returning an HTTP error."""


def assignable_roles(client, guild_id, role_ids):
    if not role_ids:
        return []

    catalog = client.guild_roles(guild_id)
    unknown = role_ids.difference(role.id for role in catalog)
    if unknown and cache.add(
        f"aa_discord_nextgen:guild-roles-refresh:{guild_id}", True, timeout=60
    ):
        catalog = client.guild_roles(guild_id, use_cache=False)
    roles = [
        role
        for role in catalog
        if role.id in role_ids and not role.managed and role.id != int(guild_id)
    ]
    unavailable = role_ids.difference(role.id for role in roles)
    if unavailable:
        logger.warning(
            "Discord roles are missing or managed by Discord in guild %s: %s",
            guild_id,
            sorted(unavailable),
        )
    return roles
