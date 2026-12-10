from django.contrib.auth.models import Group, User
from django.db import transaction
from django.db.models.signals import m2m_changed, post_save, pre_delete, pre_save

from allianceauth.authentication.models import State, UserProfile
from allianceauth.groupmanagement.models import Group as AuthGroup
from allianceauth.services.modules.discord.models import DiscordUser
from allianceauth.services.signals import m2m_changed_user_groups

from .backlog import queue_member
from .models import DiscordRole, SyncPriority
from .policy import eligible_role_ids


def refresh_changed_members(previous, mapping_ids, using):
    for user_id, before in previous.items():
        after = eligible_role_ids(user_id, using, mapping_ids=mapping_ids)
        if before != after:
            priority = SyncPriority.REVOKE if before - after else SyncPriority.CHANGE
            queue_member(user_id, priority, using=using)


def watch_members(user_ids, mappings, using):
    mapping_ids = set(mappings.values_list("pk", flat=True))
    if not mapping_ids:
        return
    linked_ids = DiscordUser.objects.using(using).filter(user_id__in=user_ids)
    previous = {
        user_id: eligible_role_ids(user_id, using, mapping_ids=mapping_ids)
        for user_id in linked_ids.values_list("user_id", flat=True).iterator()
    }
    if previous:
        transaction.on_commit(
            lambda: refresh_changed_members(previous, mapping_ids, using),
            using=using,
            robust=True,
        )


def group_membership_changed(
    sender, instance, action, reverse, pk_set, using, **kwargs
):
    if action not in {"pre_add", "pre_remove", "pre_clear"}:
        return
    if action != "pre_clear" and not pk_set:
        return

    memberships = User.groups.through.objects.using(using)
    if reverse:
        group_ids = [instance.pk]
        user_ids = pk_set
        if action == "pre_clear":
            user_ids = memberships.filter(group_id=instance.pk).values("user_id")
    else:
        user_ids = [instance.pk]
        group_ids = pk_set
        if action == "pre_clear":
            group_ids = memberships.filter(user_id=instance.pk).values("group_id")
    mappings = DiscordRole.objects.using(using).filter(groups__in=group_ids)
    watch_members(user_ids, mappings, using)


def capture_profile_state(sender, instance, using, raw, update_fields, **kwargs):
    instance._discord_previous_state = None
    if (
        raw
        or not instance.pk
        or (update_fields is not None and "state" not in update_fields)
    ):
        return

    instance._discord_previous_state = (
        UserProfile.objects.using(using)
        .filter(pk=instance.pk)
        .values_list("state_id", flat=True)
        .first()
    )


def profile_state_changed(sender, instance, using, **kwargs):
    old_state_id = instance.__dict__.pop("_discord_previous_state", None)
    if old_state_id is None or old_state_id == instance.state_id:
        return

    mapping_ids = set(
        DiscordRole.objects.using(using)
        .filter(states__in=[old_state_id, instance.state_id])
        .values_list("pk", flat=True)
    )
    if (
        not mapping_ids
        or not DiscordUser.objects.using(using).filter(pk=instance.user_id).exists()
    ):
        return
    previous = {
        instance.user_id: eligible_role_ids(
            instance.user_id, using, mapping_ids=mapping_ids, state_id=old_state_id
        )
    }
    transaction.on_commit(
        lambda: refresh_changed_members(previous, mapping_ids, using),
        using=using,
        robust=True,
    )


def group_deleted(sender, instance, using, **kwargs):
    user_ids = (
        User.groups.through.objects.using(using)
        .filter(group_id=instance.pk)
        .values("user_id")
    )
    mappings = DiscordRole.objects.using(using).filter(groups=instance)
    watch_members(user_ids, mappings, using)


def state_deleted(sender, instance, using, **kwargs):
    user_ids = UserProfile.objects.using(using).filter(state=instance).values("user_id")
    mappings = DiscordRole.objects.using(using).filter(states=instance)
    watch_members(user_ids, mappings, using)


def validate_group_services(sender, instance, action, reverse, pk_set, using, **kwargs):
    # Reverse clear supplies no pk_set. Capture it before deletion for Auth 5.7.1.
    if reverse and action == "post_clear":
        return
    if reverse and action == "pre_clear":
        pk_set = (
            User.groups.through.objects.using(using)
            .filter(group_id=instance.pk)
            .values_list("user_id", flat=True)
        )
        action = "post_remove"
    m2m_changed_user_groups(
        sender, instance, action, reverse=reverse, pk_set=pk_set, using=using, **kwargs
    )


def account_linked(sender, instance, created, using, raw, update_fields, **kwargs):
    if raw or not (created or "activated" in (update_fields or ())):
        return
    if DiscordRole.objects.using(using).exists():
        # Cover eligibility changes made while the OAuth request was in flight.
        user_id = instance.pk
        transaction.on_commit(
            lambda: queue_member(user_id, using=using), using=using, robust=True
        )


def connect():
    m2m_changed.disconnect(m2m_changed_user_groups, sender=User.groups.through)
    m2m_changed.connect(validate_group_services, sender=User.groups.through)
    m2m_changed.connect(group_membership_changed, sender=User.groups.through)
    pre_save.connect(capture_profile_state, sender=UserProfile)
    post_save.connect(profile_state_changed, sender=UserProfile)
    pre_delete.connect(group_deleted, sender=Group)
    pre_delete.connect(group_deleted, sender=AuthGroup)
    pre_delete.connect(state_deleted, sender=State)
    post_save.connect(account_linked, sender=DiscordUser)
