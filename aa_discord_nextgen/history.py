from collections import defaultdict
from itertools import product

from django.contrib.auth.models import User
from django.db.models import Q
from django.utils import timezone

from .models import DiscordRole, MembershipAction, RoleSyncHistory, SyncOutcome
from .policy import mapped_roles


def group_history_events(user_ids, group_ids, action, using):
    sources = defaultdict(list)
    group_mappings = (
        DiscordRole.groups.through.objects.using(using)
        .filter(
            group_id__in=group_ids, discordrole_id__in=mapped_roles(using).values("pk")
        )
        .values_list(
            "group_id",
            "group__name",
            "discordrole_id",
            "discordrole__role_id",
            "discordrole__name",
        )
    )
    for group_id, group_name, mapping_id, role_id, role_name in group_mappings:
        sources[group_id].append((group_name, mapping_id, role_id, role_name))
    if not sources:
        return {}

    users = {
        user_id: (username, uid)
        for user_id, username, uid in User.objects.using(using)
        .filter(pk__in=user_ids)
        .values_list("pk", "username", "discord__uid")
    }
    if action == MembershipAction.ADD:
        changes = product(users, sources)
    else:
        changes = (
            User.groups.through.objects.using(using)
            .filter(user_id__in=users, group_id__in=sources)
            .values_list("user_id", "group_id")
        )

    events = defaultdict(list)
    for user_id, group_id in changes:
        username, uid = users[user_id]
        for group_name, mapping_id, role_id, role_name in sources[group_id]:
            events[user_id].append(
                (
                    mapping_id,
                    RoleSyncHistory(
                        auth_user_id=user_id,
                        username=username,
                        discord_uid=str(uid) if uid is not None else "",
                        group_name=group_name,
                        action=action,
                        role_id=role_id,
                        role_name=role_name,
                    ),
                )
            )
    return events


def save_group_history(entries, before, after, changed_at, queued_uid, using):
    events = []
    for mapping_id, event in entries:
        event.auth_changed_at = changed_at
        if not event.discord_uid and queued_uid is not None:
            event.discord_uid = str(queued_uid)
        was_eligible = mapping_id in before
        is_eligible = mapping_id in after
        if not event.discord_uid:
            event.outcome = SyncOutcome.UNLINKED
        elif was_eligible == is_eligible:
            event.outcome = SyncOutcome.NO_CHANGE
        elif is_eligible != (event.action == MembershipAction.ADD):
            event.outcome = SyncOutcome.SUPERSEDED
        elif event.discord_uid != str(queued_uid):
            event.outcome = SyncOutcome.SUPERSEDED
            event.detail = "The linked Discord account changed."
        if event.outcome != SyncOutcome.PENDING:
            event.completed_at = timezone.now()
        events.append(event)
    RoleSyncHistory.objects.using(using).bulk_create(events)


def pending_history(user_id, using, *, discord_uid=None):
    history = RoleSyncHistory.objects.using(using).filter(
        auth_user_id=user_id, outcome=SyncOutcome.PENDING
    )
    if discord_uid is not None:
        history = history.filter(discord_uid=str(discord_uid))
    return history


def complete_history(history, outcome, *, detail=""):
    now = timezone.now()
    values = {"outcome": outcome, "completed_at": now, "detail": detail}
    if outcome == SyncOutcome.UPDATED:
        values["discord_updated_at"] = now
    history.update(**values)


def supersede_changed_history(history, managed, desired):
    managed_ids = [str(role) for role in managed]
    desired_ids = [str(role) for role in desired]
    obsolete = (
        ~Q(role_id__in=managed_ids)
        | Q(action=MembershipAction.ADD) & ~Q(role_id__in=desired_ids)
        | Q(action=MembershipAction.REMOVE, role_id__in=desired_ids)
    )
    complete_history(
        history.filter(obsolete),
        SyncOutcome.SUPERSEDED,
        detail="Role eligibility changed before sync.",
    )


def complete_matching_history(history, current):
    current_ids = [str(role) for role in current]
    matches = Q(action=MembershipAction.ADD, role_id__in=current_ids) | Q(
        action=MembershipAction.REMOVE
    ) & ~Q(role_id__in=current_ids)
    complete_history(history.filter(matches), SyncOutcome.ALREADY_CURRENT)
