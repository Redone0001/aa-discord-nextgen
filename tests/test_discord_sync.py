from unittest.mock import Mock, patch

from django.contrib.auth.models import Group, Permission, User
from django.db import transaction
from django.test import TestCase
from django.urls import reverse

from allianceauth.authentication.models import State
from allianceauth.eveonline.models import EveCharacter
from allianceauth.services.modules.discord.auth_hooks import DiscordService
from allianceauth.services.modules.discord.discord_client import DiscordClient, Role
from allianceauth.services.modules.discord.discord_client.models import GuildMember
from allianceauth.services.modules.discord.discord_client.models import (
    User as DiscordIdentity,
)
from allianceauth.services.modules.discord.models import DiscordUser
from allianceauth.services.modules.discord.tasks import update_groups

from aa_discord_nextgen.dispatcher import dispatch_one
from aa_discord_nextgen.models import DiscordRole, Reconciliation, SyncPriority
from aa_discord_nextgen.tasks import sync_member_roles


class DiscordSyncTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="pilot")
        cls.user.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="discord", codename="access_discord"
            )
        )
        cls.fleet_group = Group.objects.create(name="Fleet")
        cls.discord_role = DiscordRole.objects.create(
            name="Fleet access", role_id="200"
        )
        cls.discord_role.groups.add(cls.fleet_group)
        cls.account = DiscordUser.objects.create(user_id=cls.user.pk, uid=300)

    def bot(self, member=None):
        bot = Mock(spec=DiscordClient)
        bot.limits = Mock()
        bot.limits.cooldown.return_value = 0
        bot.guild_member.return_value = member
        bot.guild_roles.return_value = {Role(200, "Fleet"), Role(500, "Member")}
        bot.remove_guild_member_role.return_value = True
        bot.add_guild_member_role.return_value = True
        bot.modify_guild_member.return_value = True
        bot.add_guild_member.return_value = True
        return bot

    @patch("aa_discord_nextgen.signals.queue_member")
    @patch("allianceauth.services.signals.update_groups_for_user.delay")
    def test_unmapped_group_does_not_queue_discord_work(
        self, generic_queue, discord_queue
    ):
        unrelated = Group.objects.create(name="Auth only")
        with self.captureOnCommitCallbacks(execute=True):
            self.user.groups.add(unrelated)
        generic_queue.assert_called_once_with(self.user.pk)
        discord_queue.assert_not_called()
        with patch(
            "allianceauth.services.modules.discord.tasks.update_groups.apply_async"
        ) as queue:
            DiscordService().update_groups(self.user)
        queue.assert_not_called()

    @patch("aa_discord_nextgen.signals.queue_member")
    @patch("allianceauth.services.signals.update_groups_for_user.delay")
    def test_mapped_group_add_and_clear_queue_after_commit(
        self, generic_queue, discord_queue
    ):
        with self.captureOnCommitCallbacks(execute=True):
            self.fleet_group.user_set.add(self.user)
            discord_queue.assert_not_called()
        discord_queue.assert_called_once_with(
            self.user.pk, SyncPriority.CHANGE, using="default"
        )
        discord_queue.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            self.user.groups.clear()
        discord_queue.assert_called_once_with(
            self.user.pk, SyncPriority.REVOKE, using="default"
        )

    @patch("aa_discord_nextgen.signals.queue_member")
    @patch("allianceauth.services.signals.update_groups_for_user.delay")
    def test_reverse_clear_reconciles_former_members(
        self, generic_queue, discord_queue
    ):
        self.user.groups.add(self.fleet_group)
        with self.captureOnCommitCallbacks(execute=True):
            self.fleet_group.user_set.clear()
        generic_queue.assert_called_once_with(self.user.pk)
        discord_queue.assert_called_once_with(
            self.user.pk, SyncPriority.REVOKE, using="default"
        )

    @patch("aa_discord_nextgen.signals.queue_member")
    def test_rolled_back_group_change_skips_queue(self, queue):
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                self.user.groups.add(self.fleet_group)
                transaction.set_rollback(True)
        queue.assert_not_called()

    @patch("aa_discord_nextgen.signals.queue_member")
    @patch("allianceauth.services.signals.update_groups_for_user.delay")
    def test_same_role_from_two_sources_skips_queue(self, generic_queue, discord_queue):
        backup_group = Group.objects.create(name="Fleet backup")
        self.discord_role.groups.add(backup_group)
        self.user.groups.add(self.fleet_group, backup_group)
        with self.captureOnCommitCallbacks(execute=True):
            self.fleet_group.user_set.remove(self.user)
        discord_queue.assert_not_called()
        with self.captureOnCommitCallbacks(execute=True):
            self.user.groups.remove(backup_group)
        discord_queue.assert_called_once_with(
            self.user.pk, SyncPriority.REVOKE, using="default"
        )

    @patch("aa_discord_nextgen.signals.queue_member")
    def test_unmapped_state_changes_skip_queue_and_leaving_mapped_state_queues(
        self, queue
    ):
        visitor = State.objects.create(name="Visitor", priority=1)
        member = State.objects.get(name="Member")
        self.discord_role.states.add(member)
        with self.captureOnCommitCallbacks(execute=True):
            self.user.profile.assign_state(visitor)
        queue.assert_not_called()
        with self.captureOnCommitCallbacks(execute=True):
            self.user.profile.assign_state(member)
        queue.assert_called_once_with(
            self.user.pk, SyncPriority.CHANGE, using="default"
        )
        queue.reset_mock()
        with self.captureOnCommitCallbacks(execute=True):
            self.user.profile.assign_state(visitor)
        queue.assert_called_once_with(
            self.user.pk, SyncPriority.REVOKE, using="default"
        )

    @patch("aa_discord_nextgen.signals.queue_member")
    def test_group_deletion_queues_revocation(self, queue):
        self.user.groups.add(self.fleet_group)
        with self.captureOnCommitCallbacks(execute=True):
            self.fleet_group.delete()
        queue.assert_called_once_with(
            self.user.pk, SyncPriority.REVOKE, using="default"
        )

    def test_automatic_role_sync_removes_only_the_mapped_role(self):
        bot = self.bot(GuildMember({200, 999}))
        sync_member_roles.run(self.user.pk)
        self.assertTrue(dispatch_one(bot, window=10))
        self.assertTrue(dispatch_one(bot, window=10))
        bot.guild_member.assert_called_once_with("100", 300)
        bot.remove_guild_member_role.assert_called_once_with("100", 300, 200)
        bot.add_guild_member_role.assert_not_called()
        bot.modify_guild_member.assert_not_called()

    def test_built_in_worker_adds_selected_roles_without_overwriting_other_roles(self):
        self.user.groups.add(self.fleet_group)
        bot = self.bot(GuildMember({999}))
        update_groups.run(self.user.pk, state_name="stale state")
        self.assertTrue(dispatch_one(bot, window=10))
        self.assertTrue(dispatch_one(bot, window=10))
        bot.add_guild_member_role.assert_called_once_with("100", 300, 200)
        bot.remove_guild_member_role.assert_not_called()
        bot.modify_guild_member.assert_not_called()

    def test_reconciled_user_only_needs_one_member_read(self):
        self.user.groups.add(self.fleet_group)
        bot = self.bot(GuildMember({200, 999}))
        self.assertTrue(self.account.update_groups())
        self.assertTrue(dispatch_one(bot, window=10))
        self.assertFalse(dispatch_one(bot, window=10))
        bot.guild_member.assert_called_once_with("100", 300)
        bot.remove_guild_member_role.assert_not_called()
        bot.add_guild_member_role.assert_not_called()

    def test_empty_configuration_skips_discord_entirely(self):
        DiscordRole.objects.all().delete()
        bot = self.bot()
        self.assertTrue(self.account.update_groups())
        self.assertTrue(dispatch_one(bot, window=10))
        bot.guild_member.assert_not_called()

    def test_oauth_skips_roles_that_discord_manages(self):
        self.account.delete()
        self.user.groups.add(self.fleet_group)
        self.discord_role.role_id = "100"
        self.discord_role.save()
        other_mapping = DiscordRole.objects.create(name="Integration", role_id="400")
        other_mapping.groups.add(self.fleet_group)
        bot = self.bot()
        bot.guild_roles.return_value = {
            Role(100, "@everyone"),
            Role(400, "Integration", managed=True),
        }
        with self.assertLogs("aa_discord_nextgen.sync", level="WARNING"):
            self.oauth_callback(bot)
        bot.add_guild_member.assert_called_once_with(
            "100", 300, "token", role_ids=[], nick=None
        )

    def oauth_callback(self, bot):
        self.user.profile.main_character = EveCharacter.objects.create(
            character_id=1234, character_name="Pilot", corporation_id=1000002
        )
        self.user.profile.save(update_fields=["main_character"])
        self.client.force_login(self.user)
        identity = Mock(spec=DiscordClient)
        identity.current_user.return_value = DiscordIdentity(300, "discordpilot", "0")
        with (
            patch("aa_discord_nextgen.integration.create_bot_client", return_value=bot),
            patch(
                "allianceauth.services.modules.discord.managers.DiscordClient",
                return_value=identity,
            ),
            patch.object(
                DiscordUser.objects,
                "_exchange_auth_code_for_token",
                return_value="token",
            ),
        ):
            response = self.client.get(reverse("discord:callback"), {"code": "code"})
        self.assertRedirects(
            response, reverse("services:services"), fetch_redirect_response=False
        )

    def test_builtin_callback_joins_with_only_mapped_roles(self):
        self.account.delete()
        self.user.groups.add(self.fleet_group, Group.objects.create(name="Auth only"))
        bot = self.bot()
        self.oauth_callback(bot)
        bot.add_guild_member.assert_called_once_with(
            "100", 300, "token", role_ids=[200], nick=None
        )
        self.assertEqual(DiscordUser.objects.get(pk=self.user.pk).uid, 300)

    def test_builtin_callback_rejects_an_account_linked_to_another_auth_user(self):
        self.account.delete()
        other_user = User.objects.create_user(username="other-pilot")
        DiscordUser.objects.create(user_id=other_user.pk, uid=300)
        bot = self.bot()
        self.oauth_callback(bot)
        bot.guild_member.assert_not_called()
        self.assertFalse(DiscordUser.objects.filter(pk=self.user.pk).exists())
        self.assertEqual(DiscordUser.objects.get(uid=300).user_id, other_user.pk)

    def test_builtin_callback_for_existing_member_can_clear_the_last_role(self):
        self.account.delete()
        bot = self.bot(GuildMember({200}))
        with self.captureOnCommitCallbacks(execute=True):
            self.oauth_callback(bot)
        bot.remove_guild_member_role.assert_not_called()
        self.assertTrue(dispatch_one(bot, window=10))
        self.assertTrue(dispatch_one(bot, window=10))
        bot.remove_guild_member_role.assert_called_once_with("100", 300, 200)
        bot.modify_guild_member.assert_not_called()
        self.assertEqual(DiscordUser.objects.get(pk=self.user.pk).uid, 300)

    def test_builtin_callback_accepts_discord_nickname_success_response(self):
        self.account.delete()
        bot = self.bot(GuildMember({999}, nick="Old name"))
        bot._api_request.return_value.status_code = 200
        bot._is_member_unknown_error.return_value = False
        with (
            patch(
                "allianceauth.services.modules.discord.managers.DISCORD_SYNC_NAMES",
                True,
            ),
            patch(
                "allianceauth.services.modules.discord.managers.user_formatted_nick",
                return_value="Pilot",
            ),
        ):
            self.oauth_callback(bot)
        bot._api_request.assert_called_once_with(
            method="patch",
            route="guilds/100/members/300",
            data={"nick": "Pilot"},
            raise_for_status=False,
        )
        self.assertEqual(DiscordUser.objects.get(pk=self.user.pk).uid, 300)

    @patch("aa_discord_nextgen.signals.queue_member")
    def test_successful_link_queues_reconciliation_after_persisting_account(
        self, queue
    ):
        self.account.delete()
        with self.captureOnCommitCallbacks(execute=True):
            self.oauth_callback(self.bot())
            queue.assert_not_called()
        queue.assert_called_once_with(self.user.pk, using="default")

    def test_admin_can_save_mapping_and_queue_reconciliation(self):
        admin = User.objects.create_superuser(username="admin")
        self.client.force_login(admin)
        model_name = "admin:aa_discord_nextgen_discordrole"
        response = self.client.post(
            reverse(model_name + "_add"),
            {
                "name": "Member role",
                "role_id": "500",
                "groups": [self.fleet_group.pk],
                "states": [],
                "_save": "Save",
            },
        )
        self.assertEqual(response.status_code, 302)
        mapping = DiscordRole.objects.get(role_id="500")
        self.assertEqual(list(mapping.groups.all()), [self.fleet_group])
        response = self.client.post(
            reverse(model_name + "_changelist"),
            {"action": "reconcile_roles", "_selected_action": [mapping.pk]},
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Reconciliation.objects.get(pk=1).pending)
