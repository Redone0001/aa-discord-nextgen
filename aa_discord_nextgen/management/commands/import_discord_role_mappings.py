from collections import defaultdict

from django.contrib.auth.models import Group
from django.core.management.base import BaseCommand, CommandError
from django.db import router, transaction
from requests.exceptions import RequestException

from allianceauth.authentication.models import State
from allianceauth.groupmanagement.models import ReservedGroupName
from allianceauth.services.modules.discord.app_settings import DISCORD_GUILD_ID
from allianceauth.services.modules.discord.core import default_bot_client
from allianceauth.services.modules.discord.discord_client.exceptions import (
    DiscordApiBackoff,
)
from allianceauth.services.modules.discord.discord_client.models import Role

from ...models import DiscordRole


def sources_by_role_name(sources):
    by_name = defaultdict(list)
    for pk, name in sources.order_by("name", "pk").values_list("pk", "name"):
        by_name[Role.sanitize_name(name)].append((pk, name))
    return by_name


def create_mappings(candidates, using):
    imported = []
    with transaction.atomic(using=using):
        for role, groups, states in candidates:
            mapping, created = DiscordRole.objects.using(using).get_or_create(
                role_id=str(role.id), defaults={"name": role.name}
            )
            if created:
                mapping.groups.add(*(pk for pk, _ in groups))
                mapping.states.add(*(pk for pk, _ in states))
                imported.append((role, groups, states))
    return imported


class Command(BaseCommand):
    help = "Import existing Discord roles that match Alliance Auth groups or states."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Preview the mappings without saving them.",
        )

    def handle(self, *args, dry_run, **options):
        try:
            guild_id = int(DISCORD_GUILD_ID)
            if guild_id <= 0:
                raise ValueError
        except (TypeError, ValueError):
            raise CommandError(
                "Set DISCORD_GUILD_ID to your Discord server ID."
            ) from None

        try:
            roles = default_bot_client.guild_roles(guild_id, use_cache=False)
        except DiscordApiBackoff as error:
            raise CommandError(
                f"Discord is rate limiting requests. Retry in {error.retry_after_seconds} seconds."
            ) from error
        except (RequestException, RuntimeError) as error:
            raise CommandError(
                f"Could not read the Discord server roles: {error}"
            ) from error

        using = router.db_for_write(DiscordRole)
        group_sources = sources_by_role_name(Group.objects.using(using))
        state_sources = sources_by_role_name(State.objects.using(using))
        reserved_names = {
            Role.sanitize_name(name).lower()
            for name in ReservedGroupName.objects.using(using).values_list(
                "name", flat=True
            )
        }
        roles_by_name = defaultdict(list)
        for role in roles:
            roles_by_name[role.name].append(role)

        existing_ids = set(
            DiscordRole.objects.using(using).values_list("role_id", flat=True)
        )
        candidates = []
        unmatched = skipped = existing = 0
        for name in sorted(group_sources.keys() | state_sources.keys()):
            matches = roles_by_name.get(name)
            if not matches:
                unmatched += 1
                continue
            if name.lower() in reserved_names:
                self.stderr.write(f"Skipped reserved role name {name!r}.")
                skipped += 1
                continue
            if len(matches) > 1:
                ids = ", ".join(
                    str(role.id) for role in sorted(matches, key=lambda role: role.id)
                )
                self.stderr.write(
                    f"Skipped ambiguous role name {name!r} with Discord IDs {ids}."
                )
                skipped += 1
                continue

            role = matches[0]
            if role.managed or role.id == guild_id:
                self.stderr.write(f"Skipped Discord-managed role {name!r} ({role.id}).")
                skipped += 1
                continue
            if str(role.id) in existing_ids:
                existing += 1
                continue
            candidates.append(
                (role, group_sources.get(name, []), state_sources.get(name, []))
            )

        imported = candidates if dry_run else create_mappings(candidates, using)
        existing += len(candidates) - len(imported)
        for role, groups, states in imported:
            sources = [f"group {name!r}" for _, name in groups]
            sources += [f"state {name!r}" for _, name in states]
            verb = "Would import" if dry_run else "Imported"
            self.stdout.write(
                f"{verb} {role.name!r} ({role.id}) from {', '.join(sources)}."
            )

        verb = "Would import" if dry_run else "Imported"
        self.stdout.write(
            f"{verb} {len(imported)} mappings. Kept {existing} matching existing mappings. "
            f"Skipped {skipped} reserved, managed, or ambiguous names. "
            f"{unmatched} Auth role names had no Discord match."
        )
