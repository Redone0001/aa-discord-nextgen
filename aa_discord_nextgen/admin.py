from datetime import datetime, timezone as datetime_timezone

from django import forms
from django.contrib import admin, messages
from django.db import router
from django.db.models import (
    Case,
    DateTimeField,
    DurationField,
    ExpressionWrapper,
    F,
    Value,
    When,
)
from django.db.models.functions import Greatest
from django.utils import timezone

from .backlog import dispatch_priority, request_mapping_backfill, request_reconciliation
from .models import (
    DiscordRole,
    PendingRoleSync,
    RoleSyncHistory,
    SyncPriority,
    SyncRoute,
)
from .transport import RouteLimits


class DiscordRoleForm(forms.ModelForm):
    class Meta:
        model = DiscordRole
        fields = "__all__"

    def clean_role_id(self):
        role_id = self.cleaned_data["role_id"]
        if self.instance.role_id and not role_id:
            raise forms.ValidationError(
                "Enter a role ID or add a new mapping to create a role."
            )
        return role_id


@admin.register(DiscordRole)
class DiscordRoleAdmin(admin.ModelAdmin):
    form = DiscordRoleForm
    list_display = ("name", "role_id", "role_creation_status")
    search_fields = ("name", "role_id")
    filter_horizontal = ("groups", "states")
    actions = ("sync_mapping_members", "reconcile_roles", "retry_role_creation")

    def get_readonly_fields(self, request, obj=None):
        if obj is None:
            return ()
        if obj.role_id is None and (not obj.creation_failed or obj.draft_role_id):
            return ("role_creation_status", "role_id")
        return ("role_creation_status",)

    def save_model(self, request, obj, form, change):
        if not change:
            super().save_model(request, obj, form, change)
            return
        using = router.db_for_write(DiscordRole, instance=obj)
        if obj.role_id is None:
            # Preserve a role ID saved by the worker while this form was open.
            obj.role_id = (
                DiscordRole.objects.using(using)
                .select_for_update()
                .values_list("role_id", flat=True)
                .get(pk=obj.pk)
            )
        obj.save(using=using, update_fields=["name", "role_id"])

    def save_related(self, request, form, formsets, change):
        mapping = form.instance
        all_sources = not change or "role_id" in form.changed_data
        previous = {}
        if mapping.role_id and not all_sources:
            for field in ("groups", "states"):
                if field in form.changed_data:
                    previous[field] = set(
                        getattr(mapping, field).values_list("pk", flat=True)
                    )

        super().save_related(request, form, formsets, change)
        if not mapping.role_id:
            return
        if all_sources:
            request_mapping_backfill(mapping)
            return
        added = {
            field: set(getattr(mapping, field).values_list("pk", flat=True)) - old_ids
            for field, old_ids in previous.items()
        }
        request_mapping_backfill(
            mapping,
            group_ids=added.get("groups", ()),
            state_ids=added.get("states", ()),
        )

    @admin.display(description="Role status")
    def role_creation_status(self, obj):
        if obj.role_id:
            return "Ready"
        if obj.creation_failed:
            return f"Failed. {obj.creation_error}"
        if obj.draft_role_id:
            return "Naming Discord role"
        return "Queued for creation"

    @admin.action(
        description="Sync members of selected role mappings", permissions=["change"]
    )
    def sync_mapping_members(self, request, queryset):
        ready = queryset.exclude(role_id__isnull=True).exclude(role_id="")
        count = 0
        for mapping in ready.iterator():
            request_mapping_backfill(mapping)
            count += 1
        self.message_user(
            request, f"Queued member sync for {count} role mappings.", messages.SUCCESS
        )

    @admin.action(
        description="Reconcile all mapped roles for linked users",
        permissions=["change"],
    )
    def reconcile_roles(self, request, queryset):
        request_reconciliation()
        self.message_user(
            request, "Discord role reconciliation queued.", messages.SUCCESS
        )

    @admin.action(
        description="Retry failed Discord role creation", permissions=["change"]
    )
    def retry_role_creation(self, request, queryset):
        updated = queryset.filter(role_id__isnull=True, creation_failed=True).update(
            creation_failed=False,
            creation_error="",
            creation_attempts=0,
            creation_ready_at=timezone.now(),
        )
        self.message_user(
            request, f"Queued {updated} Discord roles for creation.", messages.SUCCESS
        )


@admin.register(PendingRoleSync)
class PendingRoleSyncAdmin(admin.ModelAdmin):
    list_display = (
        "account",
        "next_priority",
        "route",
        "failed",
        "next_attempt",
        "last_error",
    )
    list_filter = ("route", "failed")
    list_select_related = ("account", "account__user")
    search_fields = ("account__user__username",)
    actions = ("prioritize",)

    def get_queryset(self, request):
        limits = RouteLimits()
        now = timezone.now()
        route_times = [
            When(
                route=route,
                then=Value(datetime.fromtimestamp(deadline, tz=datetime_timezone.utc)),
            )
            for route in SyncRoute
            if (deadline := limits.cooldown(route)) > now.timestamp()
        ]
        return (
            super()
            .get_queryset(request)
            .annotate(
                effective_priority=dispatch_priority(),
                effective_ready_at=Greatest(
                    "ready_at",
                    Case(
                        *route_times, default=Value(now), output_field=DateTimeField()
                    ),
                ),
            )
            .order_by("failed", "effective_priority", "queued_at")
        )

    @admin.display(description="Priority", ordering="effective_priority")
    def next_priority(self, obj):
        return SyncPriority(obj.effective_priority).label

    @admin.display(description="Ready at", ordering="effective_ready_at")
    def next_attempt(self, obj):
        return None if obj.failed else obj.effective_ready_at

    @admin.action(
        description="Prioritize selected reconciliation work",
        permissions=["prioritize"],
    )
    def prioritize(self, request, queryset):
        updated = queryset.filter(failed=False, priority=SyncPriority.RECONCILE).update(
            priority=SyncPriority.CHANGE
        )
        self.message_user(
            request, f"Prioritized {updated} pending role syncs.", messages.SUCCESS
        )

    def has_prioritize_permission(self, request):
        return request.user.has_perm("aa_discord_nextgen.change_pendingrolesync")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(RoleSyncHistory)
class RoleSyncHistoryAdmin(admin.ModelAdmin):
    list_display = (
        "username",
        "group_name",
        "action",
        "role_name",
        "auth_change_time",
        "discord_update_time",
        "elapsed",
        "outcome",
        "detail",
    )
    list_filter = ("action", "outcome")
    search_fields = ("username", "group_name", "role_name", "discord_uid", "role_id")
    date_hierarchy = "auth_changed_at"
    show_full_result_count = False
    actions = None

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .annotate(
                sync_elapsed=ExpressionWrapper(
                    F("discord_updated_at") - F("auth_changed_at"),
                    output_field=DurationField(),
                )
            )
        )

    @staticmethod
    def format_timestamp(value):
        if value is None:
            return None
        if timezone.is_aware(value):
            value = timezone.localtime(value)
        return value.isoformat(sep=" ", timespec="milliseconds")

    @admin.display(description="Auth group changed", ordering="auth_changed_at")
    def auth_change_time(self, obj):
        return self.format_timestamp(obj.auth_changed_at)

    @admin.display(description="Discord updated", ordering="discord_updated_at")
    def discord_update_time(self, obj):
        return self.format_timestamp(obj.discord_updated_at)

    @admin.display(description="Time to Discord update", ordering="sync_elapsed")
    def elapsed(self, obj):
        if obj.sync_elapsed is None:
            return None
        return f"{obj.sync_elapsed.total_seconds():.2f} s"

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
