from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import Group
from django.core.management import CommandError, call_command
from django.test import TestCase

from allianceauth.authentication.models import State
from allianceauth.groupmanagement.models import ReservedGroupName
from allianceauth.services.modules.discord.discord_client.exceptions import (
    DiscordTooManyRequestsError,
)
from allianceauth.services.modules.discord.discord_client.models import Role

from aa_discord_nextgen.models import (
    DiscordRole,
    MappingBackfill,
    PendingRoleSync,
    Reconciliation,
)


class RoleImportTests(TestCase):
    def run_import(self, roles, **options):
        stdout, stderr = StringIO(), StringIO()
        with patch(
            "aa_discord_nextgen.management.commands.import_discord_role_mappings.default_bot_client.guild_roles",
            return_value=roles,
        ) as fetch_roles:
            call_command(
                "import_discord_role_mappings", stdout=stdout, stderr=stderr, **options
            )
        fetch_roles.assert_called_once_with(100, use_cache=False)
        return stdout.getvalue(), stderr.getvalue()

    def test_import_uses_one_role_catalog_and_keeps_group_state_membership(self):
        group = Group.objects.create(name="Fleet")
        member = State.objects.get(name="Member")
        member_group, _ = Group.objects.get_or_create(name=member.name)
        guest = State.objects.get(name="Guest")

        stdout, _ = self.run_import(
            {
                Role(200, "Fleet"),
                Role(201, "Member"),
                Role(202, "Guest"),
                Role(203, "Discord only"),
            }
        )

        imported = DiscordRole.objects.get(role_id="200")
        self.assertEqual(list(imported.groups.all()), [group])
        self.assertFalse(imported.states.exists())
        imported = DiscordRole.objects.get(role_id="201")
        self.assertEqual(list(imported.groups.all()), [member_group])
        self.assertEqual(list(imported.states.all()), [member])
        imported = DiscordRole.objects.get(role_id="202")
        self.assertEqual(list(imported.states.all()), [guest])
        self.assertFalse(imported.groups.exists())
        self.assertIn("Imported 3 mappings", stdout)
        self.assertFalse(DiscordRole.objects.filter(role_id="203").exists())
        self.assertFalse(PendingRoleSync.objects.exists())
        self.assertFalse(Reconciliation.objects.exists())
        self.assertFalse(MappingBackfill.objects.exists())

    def test_dry_run_shows_sources_and_leaves_mappings_untouched(self):
        Group.objects.create(name="Fleet")
        stdout, _ = self.run_import({Role(200, "Fleet")}, dry_run=True)

        self.assertIn("Would import 'Fleet' (200) from group 'Fleet'", stdout)
        self.assertFalse(DiscordRole.objects.exists())

    def test_existing_mapping_remains_curated_when_import_runs_again(self):
        Group.objects.create(name="Fleet")
        manually_selected = Group.objects.create(name="Custom selection")
        mapping = DiscordRole.objects.create(name="Curated", role_id="200")
        mapping.groups.add(manually_selected)
        group_to_import = Group.objects.create(name="Recon")
        roles = {Role(200, "Fleet"), Role(201, "Recon")}

        self.run_import(roles)
        stdout, _ = self.run_import(roles)

        mapping.refresh_from_db()
        self.assertEqual(mapping.name, "Curated")
        self.assertEqual(list(mapping.groups.all()), [manually_selected])
        self.assertEqual(
            list(DiscordRole.objects.get(role_id="201").groups.all()), [group_to_import]
        )
        self.assertIn("Imported 0 mappings. Kept 2 matching existing mappings", stdout)

    def test_matching_excludes_protected_and_ambiguous_names(self):
        Group.objects.create(name="@everyone")
        Group.objects.create(name="Managed")
        Group.objects.create(name="Duplicate")
        Group.objects.create(name="Fleet")
        ReservedGroupName.objects.create(
            name="gUeSt", reason="Manual role", created_by="admin"
        )

        _, stderr = self.run_import(
            {
                Role(100, "@everyone"),
                Role(200, "Managed", managed=True),
                Role(201, "Duplicate"),
                Role(202, "Duplicate"),
                Role(203, "Guest"),
                Role(204, "fleet"),
            }
        )

        self.assertFalse(DiscordRole.objects.exists())
        self.assertIn("Skipped Discord-managed role '@everyone'", stderr)
        self.assertIn("Skipped Discord-managed role 'Managed'", stderr)
        self.assertIn(
            "Skipped ambiguous role name 'Duplicate' with Discord IDs 201, 202", stderr
        )
        self.assertIn("Skipped reserved role name 'Guest'", stderr)

    def test_matches_the_same_truncated_group_names_as_builtin_sync(self):
        role_name = "G" * 100
        first = Group.objects.create(name=role_name + " Alpha")
        second = Group.objects.create(name=role_name + " Bravo")

        self.run_import({Role(200, role_name)})

        mapping = DiscordRole.objects.get(role_id="200")
        self.assertCountEqual(mapping.groups.all(), [first, second])

    def test_rate_limit_reports_wait_time_without_creating_rows(self):
        with (
            patch(
                "aa_discord_nextgen.management.commands.import_discord_role_mappings.default_bot_client.guild_roles",
                side_effect=DiscordTooManyRequestsError(retry_after=65_000),
            ),
            self.assertRaisesMessage(CommandError, "Retry in 65 seconds"),
        ):
            call_command("import_discord_role_mappings")
        self.assertFalse(DiscordRole.objects.exists())

    def test_import_rolls_back_if_it_cannot_save_a_role_source(self):
        Group.objects.create(name="Fleet")
        with (
            patch.object(
                DiscordRole.groups.related_manager_cls,
                "add",
                side_effect=RuntimeError("Could not save group"),
            ),
            self.assertRaisesMessage(RuntimeError, "Could not save group"),
        ):
            self.run_import({Role(200, "Fleet")})
        self.assertFalse(DiscordRole.objects.exists())
