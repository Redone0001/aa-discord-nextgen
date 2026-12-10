import json
from time import time
from unittest.mock import Mock, call, patch

from django.contrib.auth.models import Group, Permission, User
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from requests import Response
from requests.exceptions import HTTPError, Timeout

from allianceauth.services.modules.discord.discord_client import DiscordClient
from allianceauth.services.modules.discord.discord_client.exceptions import (
    DiscordTooManyRequestsError,
)
from allianceauth.services.modules.discord.discord_client.models import GuildMember
from allianceauth.services.modules.discord.models import DiscordUser
from allianceauth.services.modules.discord.tasks import (
    update_all_groups,
    update_groups_bulk,
)

from aa_discord_nextgen.backlog import queue_member
from aa_discord_nextgen.dispatcher import dispatch_one
from aa_discord_nextgen.models import (
    DiscordRole,
    PendingRoleSync,
    Reconciliation,
    SyncPriority,
    SyncRoute,
)
from aa_discord_nextgen.transport import BacklogClient, RouteLimits


def response(status=200, headers=None, body=None):
    result = Response()
    result.status_code = status
    result.headers.update(headers or {})
    result._content = json.dumps(body or {}).encode()
    return result


class BacklogTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.group = Group.objects.create(name="Fleet")
        role = DiscordRole.objects.create(name="Fleet", role_id="200")
        role.groups.add(cls.group)
        cls.permission = Permission.objects.get(
            content_type__app_label="discord", codename="access_discord"
        )

    def setUp(self):
        cache.clear()
        self.client_bot = Mock(spec=DiscordClient)
        self.client_bot.limits = RouteLimits(token="test-token")
        self.client_bot.guild_member.return_value = GuildMember({999})
        self.client_bot.add_guild_member_role.return_value = True
        self.client_bot.remove_guild_member_role.return_value = True

    def member(self, uid, *, entitled=False):
        user = User.objects.create_user(username=f"user-{uid}")
        user.user_permissions.add(self.permission)
        if entitled:
            user.groups.add(self.group)
        return DiscordUser.objects.create(user=user, uid=uid)

    def test_many_changes_coalesce_without_broker_publication(self):
        account = self.member(300)
        with patch("celery.app.task.Task.apply_async") as publish:
            for _ in range(20):
                queue_member(account.pk)
            queue_member(account.pk, SyncPriority.REVOKE)
            queue_member(account.pk, SyncPriority.CHANGE)
        publish.assert_not_called()
        self.assertEqual(PendingRoleSync.objects.count(), 1)
        self.assertEqual(PendingRoleSync.objects.get().priority, SyncPriority.REVOKE)

    def test_legacy_conflicting_links_do_not_manage_discord_roles(self):
        if DiscordUser._meta.get_field("uid").unique:
            self.skipTest("This release enforces unique Discord accounts.")
        first = self.member(300)
        other_user = User.objects.create_user(username="other-pilot")
        DiscordUser.objects.create(user_id=other_user.pk, uid=300)
        queue_member(first.pk)
        with self.assertLogs("aa_discord_nextgen.dispatcher", level="ERROR"):
            self.assertTrue(dispatch_one(self.client_bot, window=50))
        self.client_bot.guild_member.assert_not_called()
        self.assertTrue(PendingRoleSync.objects.get().failed)

    def test_bulk_stages_stay_within_window(self):
        for uid in range(300, 306):
            self.member(uid)
        with patch("celery.app.task.Task.apply_async") as publish:
            update_all_groups.run()
            self.assertEqual(PendingRoleSync.objects.count(), 0)
            for _ in range(6):
                self.assertTrue(dispatch_one(self.client_bot, window=2))
                self.assertLess(PendingRoleSync.objects.count(), 2)
        publish.assert_not_called()
        self.assertFalse(Reconciliation.objects.get(pk=1).pending)
        self.assertFalse(PendingRoleSync.objects.exists())

    def test_selected_bulk_only_creates_records_for_selected_members(self):
        selected = self.member(300)
        self.member(301)
        with patch("celery.app.task.Task.apply_async") as publish:
            update_groups_bulk.run([selected.pk])
        publish.assert_not_called()
        self.assertEqual(PendingRoleSync.objects.get().pk, selected.pk)

    def test_revocation_is_first_on_the_read_route(self):
        manual = self.member(300)
        changed = self.member(301)
        urgent = self.member(302)
        queue_member(manual.pk, SyncPriority.RECONCILE)
        queue_member(changed.pk, SyncPriority.CHANGE)
        queue_member(urgent.pk, SyncPriority.REVOKE)
        for _ in range(3):
            self.assertTrue(dispatch_one(self.client_bot, window=50))
        self.assertEqual(
            self.client_bot.guild_member.call_args_list,
            [call("100", 302), call("100", 301), call("100", 300)],
        )

    def test_blocked_route_does_not_stop_an_independent_route(self):
        grant = self.member(300, entitled=True)
        revoke = self.member(301)
        queue_member(grant.pk, SyncPriority.RECONCILE)
        queue_member(revoke.pk, SyncPriority.REVOKE)
        PendingRoleSync.objects.filter(pk=grant.pk).update(route=SyncRoute.ADD)
        PendingRoleSync.objects.filter(pk=revoke.pk).update(
            route=SyncRoute.REMOVE, observed_roles=[200]
        )
        self.client_bot.limits.observe(
            SyncRoute.REMOVE, response(429, {"Retry-After": "65"})
        )
        self.assertTrue(dispatch_one(self.client_bot, window=50))
        self.assertFalse(dispatch_one(self.client_bot, window=50))
        self.client_bot.add_guild_member_role.assert_called_once_with("100", 300, 200)
        self.client_bot.remove_guild_member_role.assert_not_called()
        self.assertEqual(PendingRoleSync.objects.get().pk, revoke.pk)

    def test_better_priority_wins_on_the_same_write_route(self):
        manual = self.member(300, entitled=True)
        changed = self.member(301, entitled=True)
        queue_member(manual.pk, SyncPriority.RECONCILE)
        queue_member(changed.pk, SyncPriority.CHANGE)
        PendingRoleSync.objects.update(route=SyncRoute.ADD)
        self.assertTrue(dispatch_one(self.client_bot, window=50))
        self.client_bot.add_guild_member_role.assert_called_once_with("100", 301, 200)

    def test_rate_limit_retains_the_step_without_queueing_a_retry(self):
        account = self.member(300, entitled=True)
        queue_member(account.pk)
        self.assertTrue(dispatch_one(self.client_bot, window=50))

        def hit_rate_limit(*args):
            limited = response(429, {"Retry-After": "65"})
            self.client_bot.limits.observe(SyncRoute.ADD, limited)
            limited.raise_for_status()

        self.client_bot.add_guild_member_role.side_effect = hit_rate_limit
        with patch("celery.app.task.Task.apply_async") as publish:
            self.assertTrue(dispatch_one(self.client_bot, window=50))
            self.assertFalse(dispatch_one(self.client_bot, window=50))
        publish.assert_not_called()
        job = PendingRoleSync.objects.get()
        self.assertEqual(job.route, SyncRoute.ADD)
        self.assertEqual(job.attempts, 0)
        self.client_bot.add_guild_member_role.side_effect = None
        cache.clear()
        self.assertTrue(dispatch_one(self.client_bot, window=50))
        self.client_bot.guild_member.assert_called_once_with("100", 300)
        self.assertFalse(PendingRoleSync.objects.exists())

    def test_management_worker_processes_pending_roles(self):
        account = self.member(300)
        queue_member(account.pk)
        with patch(
            "aa_discord_nextgen.management.commands.run_discord_role_sync.BacklogClient",
            return_value=self.client_bot,
        ):
            call_command("run_discord_role_sync", once=True)
        self.client_bot.guild_member.assert_called_once_with("100", 300)
        self.assertFalse(PendingRoleSync.objects.exists())

    def test_admin_lists_effective_priority_for_role_removals(self):
        account = self.member(300)
        queue_member(account.pk, SyncPriority.RECONCILE)
        PendingRoleSync.objects.update(route=SyncRoute.REMOVE, observed_roles=[200])
        self.client.force_login(User.objects.create_superuser(username="admin"))
        result = self.client.get(
            reverse("admin:aa_discord_nextgen_pendingrolesync_changelist")
        )
        self.assertContains(result, "Access removal")
        self.assertContains(result, "Remove role")

    def test_admin_can_promote_a_waiting_reconciliation(self):
        account = self.member(300)
        queue_member(account.pk, SyncPriority.RECONCILE)
        self.client.force_login(User.objects.create_superuser(username="admin"))
        result = self.client.post(
            reverse("admin:aa_discord_nextgen_pendingrolesync_changelist"),
            {"action": "prioritize", "_selected_action": [account.pk]},
        )
        self.assertEqual(result.status_code, 302)
        self.assertEqual(
            PendingRoleSync.objects.get(pk=account.pk).priority, SyncPriority.CHANGE
        )

    def test_revocation_event_supersedes_a_waiting_grant(self):
        account = self.member(300, entitled=True)
        queue_member(account.pk)
        self.assertTrue(dispatch_one(self.client_bot, window=50))
        with self.captureOnCommitCallbacks(execute=True):
            account.user.groups.remove(self.group)
        self.assertTrue(dispatch_one(self.client_bot, window=50))
        self.client_bot.add_guild_member_role.assert_not_called()
        self.assertFalse(PendingRoleSync.objects.exists())

    def test_permission_error_is_visible_without_retries(self):
        account = self.member(300, entitled=True)
        queue_member(account.pk)
        self.assertTrue(dispatch_one(self.client_bot, window=50))
        self.client_bot.add_guild_member_role.side_effect = HTTPError(
            "Missing Permissions", response=response(403)
        )
        with self.assertLogs("aa_discord_nextgen.dispatcher", level="ERROR"):
            self.assertTrue(dispatch_one(self.client_bot, window=50))
        self.assertFalse(dispatch_one(self.client_bot, window=50))
        job = PendingRoleSync.objects.get()
        self.assertTrue(job.failed)
        self.assertEqual(job.attempts, 0)
        self.assertIn("Missing Permissions", job.last_error)
        self.client_bot.add_guild_member_role.assert_called_once()

    def test_transient_failure_waits_and_stops_at_retry_limit(self):
        account = self.member(300)
        queue_member(account.pk)
        self.client_bot.guild_member.side_effect = Timeout()
        with patch("aa_discord_nextgen.dispatcher.DISCORD_TASKS_MAX_RETRIES", 1):
            self.assertTrue(dispatch_one(self.client_bot, window=50))
            self.assertFalse(dispatch_one(self.client_bot, window=50))
            self.assertEqual(PendingRoleSync.objects.get().attempts, 1)
            PendingRoleSync.objects.update(ready_at=timezone.now())
            with self.assertLogs("aa_discord_nextgen.dispatcher", level="ERROR"):
                self.assertTrue(dispatch_one(self.client_bot, window=50))
        self.assertTrue(PendingRoleSync.objects.get().failed)
        self.assertEqual(self.client_bot.guild_member.call_count, 2)


class RateLimitTests(TestCase):
    def setUp(self):
        cache.clear()
        self.limits = RouteLimits(token="route-tests")

    def test_route_headers_close_only_the_shared_bucket(self):
        bucket = {"X-RateLimit-Bucket": "shared"}
        self.limits.observe(SyncRoute.ADD, response(headers=bucket))
        self.limits.observe(
            SyncRoute.REMOVE,
            response(
                headers={
                    **bucket,
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset-After": "10.5",
                }
            ),
        )
        self.assertGreater(self.limits.cooldown(SyncRoute.ADD) - time(), 10)
        self.assertGreater(self.limits.cooldown(SyncRoute.REMOVE) - time(), 10)
        self.assertEqual(self.limits.cooldown(SyncRoute.MEMBER), 0)

    def test_real_transport_keeps_retry_after_seconds_and_scope(self):
        client = BacklogClient()
        client.limits = self.limits
        with (
            patch.object(client, "_handle_ongoing_api_backoff"),
            patch(
                "requests.put",
                return_value=response(
                    429, {"Retry-After": "65"}, {"retry_after": 64.57}
                ),
            ),
            self.assertRaises(HTTPError),
        ):
            client.add_guild_member_role("100", 300, 200)
        self.assertGreater(self.limits.cooldown(SyncRoute.ADD) - time(), 64)
        self.assertEqual(self.limits.cooldown(SyncRoute.REMOVE), 0)

    def test_global_429_closes_all_routes(self):
        self.limits.observe(
            SyncRoute.ADD, response(429, body={"global": True, "retry_after": 9.5})
        )
        for route in SyncRoute:
            self.assertGreater(self.limits.cooldown(route) - time(), 9)

    def test_native_client_backoff_now_respects_seconds(self):
        client = DiscordClient("test-token", redis=Mock())
        with (
            patch.object(client, "_redis_set_if_longer") as cooldown,
            self.assertRaises(DiscordTooManyRequestsError) as error,
        ):
            client._handle_new_api_backoff(
                response(429, {"Retry-After": "65"}, {"retry_after": 64.57}), "test"
            )
        self.assertEqual(cooldown.call_args.args[-1], 65_000)
        self.assertEqual(error.exception.retry_after_seconds, 65)
