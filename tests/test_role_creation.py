from time import time
from unittest.mock import Mock, patch

from django.contrib.auth.models import Group, Permission, User
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from requests.exceptions import HTTPError, Timeout

from allianceauth.services.modules.discord.discord_client.models import (
    GuildMember,
    Role,
)
from allianceauth.services.modules.discord.models import DiscordUser

from aa_discord_nextgen.backlog import queue_member
from aa_discord_nextgen.dispatcher import dispatch_one
from aa_discord_nextgen.models import (
    CreationRoute,
    DiscordRole,
    PendingRoleSync,
    SyncPriority,
)
from aa_discord_nextgen.policy import member_policy
from aa_discord_nextgen.transport import BacklogClient, RouteLimits

from .test_backlog import response


class RoleCreationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.bot = Mock(spec=BacklogClient)
        self.bot.limits = RouteLimits(token="role-creation-tests")
        self.bot.guild_roles.return_value = set()
        self.bot.create_guild_role.side_effect = lambda guild_id, name, **kwargs: Role(
            500, name
        )
        self.group = Group.objects.create(name="Fleet")

    def new_role(self, name="Fleet access"):
        mapping = DiscordRole.objects.create(name=name, role_id="")
        mapping.groups.add(self.group)
        return mapping

    def draft_name(self, mapping):
        return f"aa-role-{mapping.pk}-{mapping.creation_key.hex}"

    def test_admin_can_save_blank_role_id_and_worker_saves_created_id(self):
        self.client.force_login(User.objects.create_superuser(username="admin"))
        with patch.object(BacklogClient, "create_guild_role") as create:
            result = self.client.post(
                reverse("admin:aa_discord_nextgen_discordrole_add"),
                {
                    "name": "Fleet access",
                    "role_id": "",
                    "groups": [self.group.pk],
                    "_save": "Save",
                },
            )
        self.assertEqual(result.status_code, 302)
        create.assert_not_called()
        mapping = DiscordRole.objects.get(name="Fleet access")
        self.assertIsNone(mapping.role_id)
        self.assertEqual(member_policy(123, "default"), (set(), set()))

        self.assertTrue(dispatch_one(self.bot, window=50))
        mapping.refresh_from_db()
        self.assertIsNone(mapping.role_id)
        self.assertEqual(mapping.draft_role_id, "500")
        self.bot.create_guild_role.assert_called_once_with(
            "100", self.draft_name(mapping), permissions="0"
        )
        self.assertTrue(dispatch_one(self.bot, window=50))
        mapping.refresh_from_db()
        self.assertEqual(mapping.role_id, "500")
        self.assertIsNone(mapping.draft_role_id)
        self.assertEqual(list(mapping.groups.all()), [self.group])
        self.bot.rename_guild_role.assert_called_once_with("100", 500, "Fleet access")
        self.assertFalse(dispatch_one(self.bot, window=50))

    def test_worker_recovers_an_existing_draft_after_an_interrupted_post(self):
        mapping = self.new_role()
        with (
            patch(
                "aa_discord_nextgen.dispatcher.submit_claimed_creation",
                side_effect=RuntimeError("Worker interrupted"),
            ),
            self.assertRaisesMessage(RuntimeError, "Worker interrupted"),
        ):
            dispatch_one(self.bot, window=50)
        mapping.refresh_from_db()
        self.assertTrue(mapping.creation_probe_required)
        self.assertFalse(dispatch_one(self.bot, window=50))
        DiscordRole.objects.filter(pk=mapping.pk).update(
            creation_ready_at=timezone.now()
        )
        self.bot.guild_roles.return_value = {
            Role(500, self.draft_name(mapping)),
            Role(900, mapping.name),
        }
        self.assertTrue(dispatch_one(self.bot, window=50))
        self.assertTrue(dispatch_one(self.bot, window=50))
        self.bot.create_guild_role.assert_not_called()
        self.bot.rename_guild_role.assert_called_once_with("100", 500, mapping.name)
        mapping.refresh_from_db()
        self.assertEqual(mapping.role_id, "500")

    def test_transient_post_failure_is_retried_after_checking_for_draft(self):
        mapping = self.new_role()
        self.bot.create_guild_role.side_effect = Timeout()
        self.assertTrue(dispatch_one(self.bot, window=50))
        self.assertFalse(dispatch_one(self.bot, window=50))
        mapping.refresh_from_db()
        self.assertEqual(mapping.creation_attempts, 1)

        DiscordRole.objects.filter(pk=mapping.pk).update(
            creation_ready_at=timezone.now()
        )
        self.bot.guild_roles.return_value = {Role(500, self.draft_name(mapping))}
        self.assertTrue(dispatch_one(self.bot, window=50))
        self.assertTrue(dispatch_one(self.bot, window=50))
        self.bot.create_guild_role.assert_called_once()
        mapping.refresh_from_db()
        self.assertEqual(mapping.role_id, "500")

    def test_creation_has_its_own_cooldown(self):
        self.new_role()
        self.bot.limits.observe(
            CreationRoute.CREATE, response(429, {"Retry-After": "65"})
        )
        self.assertFalse(dispatch_one(self.bot, window=50))
        self.bot.guild_roles.assert_not_called()
        self.bot.create_guild_role.assert_not_called()

    def test_expired_claim_can_create_after_shared_catalog_bucket_opens(self):
        mapping = self.new_role()
        DiscordRole.objects.filter(pk=mapping.pk).update(creation_probe_required=True)
        bucket = {"X-RateLimit-Bucket": "shared"}
        self.bot.limits.observe(CreationRoute.CREATE, response(headers=bucket))

        def exhaust_bucket(*args, **kwargs):
            self.bot.limits.observe(
                CreationRoute.CATALOG,
                response(
                    headers={
                        **bucket,
                        "X-RateLimit-Remaining": "0",
                        "X-RateLimit-Reset-After": "65",
                    }
                ),
            )
            return set()

        self.bot.guild_roles.side_effect = exhaust_bucket
        self.assertTrue(dispatch_one(self.bot, window=50))
        self.assertFalse(dispatch_one(self.bot, window=50))
        self.bot.create_guild_role.assert_not_called()
        cache.delete(
            self.bot.limits.cooldown_key(
                self.bot.limits.bucket_key(CreationRoute.CREATE)
            )
        )
        self.assertTrue(dispatch_one(self.bot, window=50))
        self.bot.guild_roles.assert_called_once()
        self.bot.create_guild_role.assert_called_once()

    def test_role_creation_respects_auth_disable_setting(self):
        mapping = self.new_role()
        with (
            patch(
                "aa_discord_nextgen.role_creation.DISCORD_DISABLE_ROLE_CREATION", True
            ),
            self.assertLogs("aa_discord_nextgen.role_creation", level="ERROR"),
        ):
            self.assertTrue(dispatch_one(self.bot, window=50))
        mapping.refresh_from_db()
        self.assertTrue(mapping.creation_failed)
        self.assertIn("DISCORD_DISABLE_ROLE_CREATION", mapping.creation_error)
        self.bot.create_guild_role.assert_not_called()

    def test_rename_error_can_retry_the_same_role_id_in_admin(self):
        mapping = self.new_role()
        self.assertTrue(dispatch_one(self.bot, window=50))
        self.bot.rename_guild_role.side_effect = HTTPError(
            "Missing Permissions", response=response(403)
        )
        with self.assertLogs("aa_discord_nextgen.role_creation", level="ERROR"):
            self.assertTrue(dispatch_one(self.bot, window=50))
        mapping.refresh_from_db()
        self.assertIsNone(mapping.role_id)
        self.assertTrue(mapping.creation_failed)
        self.assertIn("Missing Permissions", mapping.creation_error)
        self.assertFalse(dispatch_one(self.bot, window=50))

        self.client.force_login(User.objects.create_superuser(username="admin"))
        result = self.client.post(
            reverse("admin:aa_discord_nextgen_discordrole_changelist"),
            {"action": "retry_role_creation", "_selected_action": [mapping.pk]},
        )
        self.assertEqual(result.status_code, 302)
        self.bot.rename_guild_role.side_effect = None
        self.assertTrue(dispatch_one(self.bot, window=50))
        self.bot.create_guild_role.assert_called_once()
        mapping.refresh_from_db()
        self.assertEqual(mapping.role_id, "500")

    def test_multiple_blank_mappings_and_an_existing_id_are_valid(self):
        first = self.new_role()
        second = DiscordRole.objects.create(name="Second blank")
        existing = DiscordRole.objects.create(name="Already linked", role_id="900")
        self.assertIsNone(first.role_id)
        self.assertIsNone(second.role_id)
        self.assertEqual(member_policy(123, "default"), ({900}, set()))
        self.assertTrue(dispatch_one(self.bot, window=50))
        self.bot.create_guild_role.assert_called_once_with(
            "100", self.draft_name(first), permissions="0"
        )
        existing.refresh_from_db()
        self.assertEqual(existing.role_id, "900")

    def test_revoke_has_priority_over_role_creation(self):
        self.new_role()
        DiscordRole.objects.create(name="Already linked", role_id="900")
        user = User.objects.create_user(username="pilot")
        user.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="discord", codename="access_discord"
            )
        )
        DiscordUser.objects.create(user=user, uid=300)
        queue_member(user.pk, priority=SyncPriority.REVOKE)
        self.bot.guild_member.return_value = GuildMember({900})
        self.bot.remove_guild_member_role.return_value = True

        self.assertTrue(dispatch_one(self.bot, window=50))
        self.assertTrue(dispatch_one(self.bot, window=50))
        self.bot.remove_guild_member_role.assert_called_once_with("100", 300, 900)
        self.bot.create_guild_role.assert_not_called()
        self.assertFalse(PendingRoleSync.objects.exists())

    def test_backlog_client_records_catalog_create_and_rename_limits_separately(self):
        client = BacklogClient()
        client.limits = self.bot.limits
        client._redis = Mock()
        client._redis.pttl.return_value = 0
        headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset-After": "5"}
        role = {"id": 500, "name": "draft", "managed": False}
        with (
            patch("requests.get", return_value=response(headers=headers, body=[role])),
            patch(
                "requests.post", return_value=response(headers=headers, body=role)
            ) as post,
            patch(
                "requests.patch", return_value=response(headers=headers, body=role)
            ) as rename,
        ):
            client.guild_roles("100", use_cache=False)
            client.create_guild_role("100", "draft", permissions="0")
            client.rename_guild_role("100", 500, "Fleet")
        self.assertEqual(
            post.call_args.kwargs["json"], {"name": "draft", "permissions": "0"}
        )
        self.assertEqual(rename.call_args.kwargs["json"], {"name": "Fleet"})
        for route in CreationRoute:
            self.assertGreater(client.limits.cooldown(route), time())
