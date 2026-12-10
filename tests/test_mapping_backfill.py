from unittest.mock import Mock, call, patch

from django.contrib.auth.models import Group, Permission, User
from django.test import TestCase
from django.urls import reverse

from allianceauth.authentication.models import State, UserProfile
from allianceauth.services.modules.discord.discord_client.models import (
    GuildMember,
    Role,
)
from allianceauth.services.modules.discord.models import DiscordUser

from aa_discord_nextgen.backlog import (
    queue_member,
    request_mapping_backfill,
    request_reconciliation,
)
from aa_discord_nextgen.dispatcher import dispatch_one
from aa_discord_nextgen.models import (
    DiscordRole,
    MappingBackfill,
    PendingRoleSync,
    Reconciliation,
    SyncPriority,
    SyncRoute,
)
from aa_discord_nextgen.transport import BacklogClient


class MappingBackfillTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser(username="admin")
        cls.group = Group.objects.create(name="Fleet")
        cls.state = State.objects.get(name="Member")
        cls.permission = Permission.objects.get(
            content_type__app_label="discord", codename="access_discord"
        )

    def setUp(self):
        self.client.force_login(self.admin)
        self.bot = Mock(spec=BacklogClient)
        self.bot.limits = Mock()
        self.bot.limits.cooldown.return_value = 0
        self.bot.guild_member.return_value = GuildMember({999})
        self.bot.add_guild_member_role.return_value = True
        self.bot.create_guild_role.return_value = Role(500, "Draft")

    def pilot(self, uid, *, groups=(), state=None, linked=True):
        user = User.objects.create_user(username=f"pilot-{uid}")
        user.user_permissions.add(self.permission)
        user.groups.set(groups)
        if state is not None:
            UserProfile.objects.filter(user=user).update(state=state)
        if linked:
            DiscordUser.objects.create(user=user, uid=uid)
        return user

    def save_mapping(self, *, role_id, groups, states=(), mapping=None):
        url = (
            reverse("admin:aa_discord_nextgen_discordrole_change", args=[mapping.pk])
            if mapping
            else reverse("admin:aa_discord_nextgen_discordrole_add")
        )
        result = self.client.post(
            url,
            {
                "name": "Fleet access",
                "role_id": role_id,
                "groups": [group.pk for group in groups],
                "states": [state.pk for state in states],
                "_save": "Save",
            },
        )
        self.assertEqual(result.status_code, 302)
        return DiscordRole.objects.get(name="Fleet access")

    def assert_synced(self, role_id, members, *, window=50):
        with patch("celery.app.task.Task.apply_async") as publish:
            for _ in range(len(members) * 2):
                self.assertTrue(dispatch_one(self.bot, window))
                self.assertLessEqual(PendingRoleSync.objects.count(), window)
            self.assertFalse(dispatch_one(self.bot, window))
        publish.assert_not_called()
        self.assertEqual(
            self.bot.guild_member.call_args_list, [call("100", uid) for uid in members]
        )
        self.assertEqual(
            self.bot.add_guild_member_role.call_args_list,
            [call("100", uid, role_id) for uid in members],
        )
        self.assertFalse(PendingRoleSync.objects.exists())
        self.assertFalse(MappingBackfill.objects.exists())
        self.assertFalse(Reconciliation.objects.get(pk=1).pending)

    def test_ready_mapping_syncs_only_linked_members_of_its_group_or_state(self):
        self.pilot(300, groups=[self.group])
        self.pilot(301, state=self.state)
        self.pilot(302, groups=[self.group], state=self.state)
        self.pilot(303)
        self.pilot(304, groups=[self.group], linked=False)
        self.save_mapping(role_id="200", groups=[self.group], states=[self.state])
        self.bot.guild_member.assert_not_called()
        self.assertFalse(PendingRoleSync.objects.exists())

        self.assert_synced(200, [300, 301, 302], window=1)

    def test_blank_mapping_starts_sync_only_after_created_role_is_ready(self):
        self.pilot(300, groups=[self.group])
        self.pilot(301)
        mapping = self.save_mapping(role_id="", groups=[self.group])

        self.assertTrue(dispatch_one(self.bot, window=50))
        self.assertFalse(MappingBackfill.objects.exists())
        self.assertTrue(dispatch_one(self.bot, window=50))
        mapping.refresh_from_db()
        self.assertEqual(mapping.role_id, "500")
        self.assertTrue(MappingBackfill.objects.filter(mapping=mapping).exists())
        self.bot.guild_member.assert_not_called()

        self.assert_synced(500, [300])

    def test_editing_ready_mapping_syncs_members_of_only_new_sources(self):
        original = Group.objects.create(name="Original group")
        self.pilot(300, groups=[original])
        self.pilot(301, groups=[self.group], state=self.state)
        self.pilot(302, state=self.state)
        self.pilot(303)
        mapping = DiscordRole.objects.create(name="Fleet access", role_id="200")
        mapping.groups.add(original)

        self.save_mapping(
            role_id="200",
            groups=[original, self.group],
            states=[self.state],
            mapping=mapping,
        )
        self.assert_synced(200, [301, 302])

    def test_changing_role_id_syncs_members_of_current_sources(self):
        self.pilot(300, groups=[self.group])
        self.pilot(301)
        mapping = DiscordRole.objects.create(name="Fleet access", role_id="200")
        mapping.groups.add(self.group)

        self.save_mapping(role_id="201", groups=[self.group], mapping=mapping)
        self.assert_synced(201, [300])

    def test_admin_can_sync_existing_mappings_selectively(self):
        other_group = Group.objects.create(name="Other group")
        self.pilot(300, groups=[self.group])
        self.pilot(301, groups=[other_group])
        mapping = DiscordRole.objects.create(name="Fleet access", role_id="200")
        mapping.groups.add(self.group)
        other = DiscordRole.objects.create(name="Other access", role_id="201")
        other.groups.add(other_group)

        result = self.client.post(
            reverse("admin:aa_discord_nextgen_discordrole_changelist"),
            {"action": "sync_mapping_members", "_selected_action": [mapping.pk]},
        )
        self.assertEqual(result.status_code, 302)
        self.assert_synced(200, [300])

    def test_backfill_shares_window_and_fills_next_slot_before_reconciliation(self):
        existing = self.pilot(300)
        self.pilot(301)
        target = self.pilot(302, groups=[self.group])
        self.save_mapping(role_id="200", groups=[self.group])
        queue_member(existing.pk, SyncPriority.RECONCILE)
        request_reconciliation()

        self.assertTrue(dispatch_one(self.bot, window=1))
        self.assertFalse(PendingRoleSync.objects.exists())
        self.assertTrue(dispatch_one(self.bot, window=1))
        self.assertEqual(PendingRoleSync.objects.get().pk, target.pk)
        self.assertEqual(
            self.bot.guild_member.call_args_list, [call("100", 300), call("100", 302)]
        )

    def test_backfill_keeps_an_existing_job_step_and_retry(self):
        target = self.pilot(300, groups=[self.group])
        mapping = DiscordRole.objects.create(name="Fleet access", role_id="200")
        mapping.groups.add(self.group)
        queue_member(target.pk, SyncPriority.RECONCILE)
        PendingRoleSync.objects.filter(pk=target.pk).update(
            route=SyncRoute.ADD, observed_roles=[999], attempts=2
        )
        request_mapping_backfill(mapping)
        self.bot.limits.cooldown.side_effect = lambda route: (
            float("inf") if route == SyncRoute.ADD else 0
        )

        self.assertFalse(dispatch_one(self.bot, window=50))
        job = PendingRoleSync.objects.get()
        self.assertEqual(job.priority, SyncPriority.BACKFILL)
        self.assertEqual(job.route, SyncRoute.ADD)
        self.assertEqual(job.attempts, 2)
        self.assertEqual(job.observed_roles, [999])
        self.bot.guild_member.assert_not_called()
