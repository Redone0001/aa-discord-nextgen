from http import HTTPStatus
from importlib.metadata import version

from django.core.exceptions import ImproperlyConfigured
from django.db import router

from allianceauth.services.modules.discord import managers, tasks
from allianceauth.services.modules.discord.app_settings import DISCORD_GUILD_ID
from allianceauth.services.modules.discord.auth_hooks import DiscordService
from allianceauth.services.modules.discord.core import create_bot_client
from allianceauth.services.modules.discord.discord_client import DiscordClient, RolesSet
from allianceauth.services.modules.discord.discord_client.models import GuildMember
from allianceauth.services.modules.discord.models import DiscordUser

from .backlog import queue_account_queryset, queue_linked_member, request_reconciliation
from .policy import has_conflicting_link, member_policy
from .sync import assignable_roles
from .transport import correct_native_backoff


class LinkClient:
    """Adapt only the bot calls made by the built-in OAuth account manager."""

    def __init__(self, is_rate_limited=True):
        self.client = create_bot_client(is_rate_limited=is_rate_limited)

    def calculate_roles(self, user, discord_uid):
        using = router.db_for_write(DiscordUser, instance=user)
        if has_conflicting_link(user.pk, discord_uid, using):
            raise ConnectionError(
                "This Discord account is already linked to another Auth user."
            )
        self.member = self.client.guild_member(DISCORD_GUILD_ID, discord_uid)
        if self.member is not None:
            # The link's post-save hook queues role work for existing members.
            return RolesSet([]), False

        _, desired = member_policy(user.pk, using)
        roles = assignable_roles(self.client, DISCORD_GUILD_ID, desired)
        return RolesSet(roles), None

    def add_guild_member(
        self, guild_id, user_id, access_token, role_ids=None, nick=None
    ):
        created = self.client.add_guild_member(
            guild_id, user_id, access_token, role_ids=role_ids, nick=nick
        )
        if created is not None:
            return created

        # Discord can report that the user joined between the lookup and the PUT.
        self.member = self.client.guild_member(guild_id, user_id)
        return self.modify_guild_member(guild_id, user_id, nick=nick)

    def modify_guild_member(self, guild_id, user_id, role_ids=None, nick=None):
        if self.member is None:
            return None
        if nick and self.member.nick != GuildMember.sanitize_nick(nick):
            return self.update_nickname(guild_id, user_id, nick)
        return True

    def update_nickname(self, guild_id, user_id, nick):
        # The built-in helper expects 204. Discord returns 200 for this PATCH.
        response = self.client._api_request(
            method="patch",
            route=f"guilds/{guild_id}/members/{user_id}",
            data={"nick": GuildMember.sanitize_nick(nick)},
            raise_for_status=False,
        )
        if self.client._is_member_unknown_error(response):
            return None
        response.raise_for_status()
        return response.status_code in (HTTPStatus.OK, HTTPStatus.NO_CONTENT)


def calculate_link_roles(user, client, discord_uid):
    return client.calculate_roles(user, discord_uid)


def skip_generic_group_update(self, user):
    """Group and state receivers enqueue the narrower Discord-only refresh."""


def queue_bulk_role_sync(accounts):
    all_accounts = not accounts.query.has_filters()
    if all_accounts:
        request_reconciliation(using=accounts.db)
    else:
        queue_account_queryset(accounts)


def queue_all_roles(self):
    request_reconciliation()


def install():
    if version("allianceauth").split(".", 1)[0] != "5":
        raise ImproperlyConfigured("Discord Role Sync requires Alliance Auth 5.x.")

    # Keep OAuth, account records, access validation and explicit bulk tasks in Auth.
    managers.create_bot_client = LinkClient
    managers.calculate_roles_for_user = calculate_link_roles
    DiscordService.update_groups = skip_generic_group_update
    DiscordService.update_all_groups = queue_all_roles
    DiscordUser.update_groups = queue_linked_member
    tasks._bulk_update_groups_for_users = queue_bulk_role_sync
    DiscordClient._handle_new_api_backoff = correct_native_backoff
