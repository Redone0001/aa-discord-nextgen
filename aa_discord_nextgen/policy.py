from django.contrib.auth.models import User
from django.db.models import Exists, OuterRef

from allianceauth.authentication.models import UserProfile
from allianceauth.services.modules.discord.models import DiscordUser

from .models import DiscordRole


def has_conflicting_link(user_id, discord_id, using):
    if DiscordUser._meta.get_field("uid").unique:
        return False
    return (
        DiscordUser.objects.using(using)
        .filter(uid=discord_id)
        .exclude(user_id=user_id)
        .exists()
    )


def mapped_roles(using):
    return (
        DiscordRole.objects.using(using)
        .exclude(role_id__isnull=True)
        .exclude(role_id="")
    )


def role_entitlements(user_id, using, *, state_id=None):
    user_groups = (
        User.groups.through.objects.using(using)
        .filter(user_id=user_id)
        .values("group_id")
    )
    if state_id is None:
        user_states = (
            UserProfile.objects.using(using).filter(user_id=user_id).values("state_id")
        )
    else:
        user_states = [state_id]
    return mapped_roles(using).annotate(
        eligible=(
            Exists(
                DiscordRole.groups.through.objects.filter(
                    discordrole_id=OuterRef("pk"), group_id__in=user_groups
                )
            )
            | Exists(
                DiscordRole.states.through.objects.filter(
                    discordrole_id=OuterRef("pk"), state_id__in=user_states
                )
            )
        )
    )


def eligible_role_ids(user_id, using, *, mapping_ids, state_id=None):
    return set(
        role_entitlements(user_id, using, state_id=state_id)
        .filter(pk__in=mapping_ids, eligible=True)
        .values_list("pk", flat=True)
    )


def member_policy(user_id, using):
    managed, desired = set(), set()
    for role_id, eligible in role_entitlements(user_id, using).values_list(
        "role_id", "eligible"
    ):
        role_id = int(role_id)
        managed.add(role_id)
        if eligible:
            desired.add(role_id)
    return managed, desired
