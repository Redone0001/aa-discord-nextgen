from datetime import timedelta
from unittest.mock import Mock, patch

from django.contrib.auth.models import Group, Permission, User
from django.db import transaction
from django.test import TestCase
from django.urls import reverse
from requests.exceptions import HTTPError

from allianceauth.services.modules.discord.discord_client import DiscordClient
from allianceauth.services.modules.discord.discord_client.models import GuildMember
from allianceauth.services.modules.discord.models import DiscordUser

from aa_discord_nextgen.dispatcher import dispatch_one
from aa_discord_nextgen.models import (
    DiscordRole,
    MembershipAction,
    PendingRoleSync,
    RoleSyncHistory,
    SyncOutcome,
)

from .test_backlog import response


class SyncHistoryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(username="history-pilot")
        cls.user.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="discord", codename="access_discord"
            )
        )
        cls.account = DiscordUser.objects.create(user=cls.user, uid=300)
        cls.group = Group.objects.create(name="Fleet")
        cls.mapping = DiscordRole.objects.create(name="Fleet access", role_id="200")
        cls.mapping.groups.add(cls.group)

    def setUp(self):
        self.bot = Mock(spec=DiscordClient)
        self.bot.limits = Mock()
        self.bot.limits.cooldown.return_value = 0
        self.bot.guild_member.return_value = GuildMember({999})
        self.bot.add_guild_member_role.return_value = True
        self.bot.remove_guild_member_role.return_value = True
        generic = patch("allianceauth.services.signals.update_groups_for_user.delay")
        generic.start()
        self.addCleanup(generic.stop)

    def add_member(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.group.user_set.add(self.user)

    def remove_member(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.user.groups.remove(self.group)

    def test_group_add_and_removal_record_real_discord_confirmation_times(self):
        self.add_member()
        added = RoleSyncHistory.objects.get(action=MembershipAction.ADD)
        self.assertEqual(added.outcome, SyncOutcome.PENDING)
        self.assertEqual(added.username, "history-pilot")
        self.assertEqual(added.group_name, "Fleet")
        self.assertEqual(added.role_name, "Fleet access")
        self.assertIsNone(added.discord_updated_at)

        self.assertTrue(dispatch_one(self.bot, window=50))
        confirmed = added.auth_changed_at + timedelta(seconds=1.25)
        with patch("aa_discord_nextgen.history.timezone.now", return_value=confirmed):
            self.assertTrue(dispatch_one(self.bot, window=50))
        added.refresh_from_db()
        self.assertEqual(added.outcome, SyncOutcome.UPDATED)
        self.assertEqual(added.discord_updated_at, confirmed)
        self.assertEqual(added.completed_at, confirmed)
        self.bot.add_guild_member_role.assert_called_once_with("100", 300, 200)

        self.bot.guild_member.return_value = GuildMember({200, 999})
        self.remove_member()
        removed = RoleSyncHistory.objects.get(action=MembershipAction.REMOVE)
        self.assertEqual(removed.outcome, SyncOutcome.PENDING)
        self.assertTrue(dispatch_one(self.bot, window=50))
        confirmed = removed.auth_changed_at + timedelta(seconds=2.5)
        with patch("aa_discord_nextgen.history.timezone.now", return_value=confirmed):
            self.assertTrue(dispatch_one(self.bot, window=50))
        removed.refresh_from_db()
        self.assertEqual(removed.outcome, SyncOutcome.UPDATED)
        self.assertEqual(removed.discord_updated_at, confirmed)
        self.bot.remove_guild_member_role.assert_called_once_with("100", 300, 200)

    def test_already_present_role_is_confirmed_without_a_discord_write(self):
        self.add_member()
        self.bot.guild_member.return_value = GuildMember({200, 999})
        self.assertTrue(dispatch_one(self.bot, window=50))

        entry = RoleSyncHistory.objects.get()
        self.assertEqual(entry.outcome, SyncOutcome.ALREADY_CURRENT)
        self.assertIsNone(entry.discord_updated_at)
        self.assertIsNotNone(entry.completed_at)
        self.bot.add_guild_member_role.assert_not_called()

    def test_role_from_another_group_records_no_change(self):
        backup = Group.objects.create(name="Backup")
        self.mapping.groups.add(backup)
        self.user.groups.add(self.group, backup)
        self.remove_member()

        entry = RoleSyncHistory.objects.get()
        self.assertEqual(entry.outcome, SyncOutcome.NO_CHANGE)
        self.assertEqual(entry.action, MembershipAction.REMOVE)
        self.assertIsNone(entry.discord_updated_at)
        self.assertFalse(PendingRoleSync.objects.exists())

    def test_a_real_change_for_an_unlinked_user_is_visible(self):
        user = User.objects.create_user(username="unlinked")
        with self.captureOnCommitCallbacks(execute=True):
            user.groups.add(self.group)
        self.assertEqual(RoleSyncHistory.objects.get().outcome, SyncOutcome.UNLINKED)
        self.assertFalse(PendingRoleSync.objects.exists())

    def test_superseded_grant_is_not_marked_as_a_role_update(self):
        self.add_member()
        self.remove_member()
        self.assertTrue(dispatch_one(self.bot, window=50))

        add = RoleSyncHistory.objects.get(action=MembershipAction.ADD)
        remove = RoleSyncHistory.objects.get(action=MembershipAction.REMOVE)
        self.assertEqual(add.outcome, SyncOutcome.SUPERSEDED)
        self.assertEqual(remove.outcome, SyncOutcome.ALREADY_CURRENT)
        self.assertIsNone(add.discord_updated_at)
        self.assertIsNone(remove.discord_updated_at)
        self.bot.add_guild_member_role.assert_not_called()

    def test_failure_retains_the_error_and_does_not_invent_update_time(self):
        self.add_member()
        self.assertTrue(dispatch_one(self.bot, window=50))
        self.bot.add_guild_member_role.side_effect = HTTPError(
            "Missing Permissions", response=response(403)
        )
        with self.assertLogs("aa_discord_nextgen.dispatcher", level="ERROR"):
            self.assertTrue(dispatch_one(self.bot, window=50))

        entry = RoleSyncHistory.objects.get()
        self.assertEqual(entry.outcome, SyncOutcome.FAILED)
        self.assertIsNone(entry.discord_updated_at)
        self.assertIn("Missing Permissions", entry.detail)

    def test_rolled_back_and_nonmember_removals_do_not_create_entries(self):
        self.remove_member()
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                self.user.groups.add(self.group)
                transaction.set_rollback(True)
        self.assertFalse(RoleSyncHistory.objects.exists())

    def test_unlinking_completes_the_pending_entry_without_erasing_it(self):
        self.add_member()
        self.account.delete()
        entry = RoleSyncHistory.objects.get()
        self.assertEqual(entry.outcome, SyncOutcome.SUPERSEDED)
        self.assertIn("unlinked", entry.detail)

    def test_admin_lists_user_group_and_elapsed_time(self):
        self.add_member()
        entry = RoleSyncHistory.objects.get()
        self.assertTrue(dispatch_one(self.bot, window=50))
        confirmed = entry.auth_changed_at + timedelta(seconds=1.25)
        with patch("aa_discord_nextgen.history.timezone.now", return_value=confirmed):
            self.assertTrue(dispatch_one(self.bot, window=50))

        self.client.force_login(User.objects.create_superuser(username="admin"))
        result = self.client.get(
            reverse("admin:aa_discord_nextgen_rolesynchistory_changelist")
        )
        for value in (
            "history-pilot",
            "Fleet access",
            "Added to group",
            "Discord updated",
            "1.25 s",
        ):
            self.assertContains(result, value)
