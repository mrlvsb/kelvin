import ipaddress

from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.models import User
from django.db.models import F, Prefetch

from django import forms

import common.models as models
import common.utils


class BaseByTeacherFilter(admin.SimpleListFilter):
    """
    Base class to filter by Teacher.

    From: https://books.agiliq.com/projects/django-admin-cookbook/en/latest/filtering_calculated_fields.html
    and https://stackoverflow.com/questions/880684/in-django-admin-how-to-filter-users-by-group
    """

    title = "teacher"
    parameter_name = "teacher"

    def lookups(self, request, model_admin):
        teachers = User.objects.filter(groups__name="teachers")
        items = ((t.pk, t.username) for t in teachers)

        return items

    def queryset(self, request, queryset):
        pass


class ByClassTeacherFilter(BaseByTeacherFilter):
    def queryset(self, request, queryset):
        # If 'All' is chosen in the admin, self.value() is None
        value = self.value()
        if value:
            return queryset.filter(teacher__pk=value)
        else:
            return queryset


class ClassAdmin(admin.ModelAdmin):
    autocomplete_fields = ["students"]
    list_filter = (ByClassTeacherFilter, "subject")
    list_display = admin.ModelAdmin.list_display + ("teacher_name",)
    search_fields = ["subject__abbr"]
    save_as = True

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "teacher":
            kwargs["queryset"] = User.objects.filter(groups__name="teachers").order_by("username")
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def teacher_name(self, obj):
        if obj.teacher:
            teacher = obj.teacher
            return f"{teacher.get_full_name()} ({teacher.username})"
        else:
            return "-"


class ByAssignedTaskTeacherFilter(BaseByTeacherFilter):
    def queryset(self, request, queryset):
        # If 'All' is chosen in the admin, self.value() is None
        value = self.value()
        if value:
            return queryset.filter(clazz__teacher__pk=value)
        else:
            return queryset


class AssignedTaskAdmin(admin.ModelAdmin):
    # to see directly the teacher
    list_display = admin.ModelAdmin.list_display + ("teacher_name", "clazz", "assigned", "deadline")

    # to filter by teacher
    list_filter = (
        "clazz__subject",
        "task__name",
        ByAssignedTaskTeacherFilter,
        "clazz",
    )

    autocomplete_fields = ["task", "clazz"]
    search_fields = ["task__name", "clazz__teacher__username", "clazz__subject_abbr"]

    filter_horizontal = ["allowed_rooms"]

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "clazz":
            kwargs["queryset"] = models.Class.objects.current_semester()
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def teacher_name(self, obj):
        teacher = obj.clazz.teacher
        return f"{teacher.get_full_name()} ({teacher.username})"


class IsTeacherFilter(admin.SimpleListFilter):
    """
    From: https://books.agiliq.com/projects/django-admin-cookbook/en/latest/filtering_calculated_fields.html
    and https://stackoverflow.com/questions/880684/in-django-admin-how-to-filter-users-by-group
    """

    title = "is teacher"
    parameter_name = "is_teacher"

    def lookups(self, request, model_admin):
        return (
            ("Yes", "Yes"),
            ("No", "No"),
        )
        # items = ()
        # for group in Group.objects.all():
        #    items += ((str(group.id), str(group.name),),)
        # return items

    def queryset(self, request, queryset):
        value = self.value()
        if value == "Yes":
            return queryset.filter(groups__name="teachers")
        elif value == "No":
            return queryset.exclude(groups__name="teachers")
        return queryset


class MyUserAdmin(UserAdmin):
    list_display = UserAdmin.list_display + ("is_teacher",)
    list_filter = UserAdmin.list_filter + (IsTeacherFilter,)

    def is_teacher(self, obj):
        return common.utils.is_teacher(obj)


class TaskAdmin(admin.ModelAdmin):
    list_filter = ("subject",)
    search_fields = ["name", "subject__abbr"]


class SubmitAdmin(admin.ModelAdmin):
    list_filter = ("assignment__task__subject", "assignment__task__name")
    autocomplete_fields = ["assignment"]


class RoomIpRangeAdminForm(forms.ModelForm):
    use_cidr = forms.BooleanField(required=False, label="Enter CIDR instead of range")

    ip_range_start = forms.GenericIPAddressField(required=False)
    ip_range_end = forms.GenericIPAddressField(required=False)
    cidr = forms.CharField(required=False, label="CIDR address (10.0.0.1/24)")

    class Meta:
        model = models.RoomIpRange
        fields = ("ip_range_start", "ip_range_end", "cidr")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        if self.instance and self.instance.pk:
            start_ip = ipaddress.ip_address(self.instance.ip_range_start)
            end_ip = ipaddress.ip_address(self.instance.ip_range_end)

            cidr = list(ipaddress.summarize_address_range(start_ip, end_ip))

            if len(cidr) == 1:
                self.fields["cidr"].initial = str(cidr[0])

    def clean(self):
        cleaned_data = super().clean()

        if cleaned_data.get("use_cidr"):
            cidr_value = cleaned_data.get("cidr")
            if not cidr_value:
                raise forms.ValidationError("Cannot read CIDR field value")

            try:
                network = ipaddress.ip_network(cidr_value, strict=False)

                cleaned_data["ip_range_start"] = network.network_address
                cleaned_data["ip_range_end"] = network.broadcast_address
            except ValueError:
                raise forms.ValidationError("Invalid CIDR address")

        else:
            if not cleaned_data.get("ip_range_start") or not cleaned_data.get("ip_range_end"):
                raise forms.ValidationError("You didn't enter IP range")

            start = ipaddress.ip_address(cleaned_data.get("ip_range_start"))
            end = ipaddress.ip_address(cleaned_data.get("ip_range_end"))

            if start > end:
                raise forms.ValidationError("IP range is not valid")

        return cleaned_data


class RoomIpRangeAdmin(admin.TabularInline):
    model = models.RoomIpRange
    form = RoomIpRangeAdminForm
    extra = 0


class RoomForm(forms.ModelForm):
    class Meta:
        model = models.Room
        fields = "__all__"
        labels = {
            "inbus_room_id": "INBUS room_id",
        }


@admin.register(models.Room)
class RoomAdmin(admin.ModelAdmin):
    form = RoomForm
    inlines = [RoomIpRangeAdmin]
    list_display = admin.ModelAdmin.list_display + ("ip_range_summary",)

    def get_queryset(self, request):
        return (
            super()
            .get_queryset(request)
            .prefetch_related(
                Prefetch("ip_ranges", queryset=models.RoomIpRange.objects.order_by("pk"))
            )
        )

    @admin.display(description="IP ranges")
    def ip_range_summary(self, room: models.Room) -> str:
        ip_ranges = room.ip_ranges.all()
        if not ip_ranges:
            return "No IP ranges set"

        preview_limit = 2
        summary = ", ".join(str(ip_range) for ip_range in ip_ranges[:preview_limit])
        remaining_count = len(ip_ranges) - preview_limit
        if remaining_count > 0:
            summary += f" (+{remaining_count} more)"
        return summary


@admin.display(description="Email")
def email(email: models.Email) -> str:
    text = f"{email.subject} (to {email.receiver.username})"
    if email.sent_at is not None:
        text += f" [SENT at {email.sent_at}]"
    return text


@admin.register(models.Email)
class EmailAdmin(admin.ModelAdmin):
    list_display = [email]
    ordering = (F("sent_at").desc(nulls_first=True), "-created_at")


admin.site.register(models.Task, TaskAdmin)
admin.site.register(models.Class, ClassAdmin)
admin.site.register(models.Submit, SubmitAdmin)
admin.site.register(models.AssignedTask, AssignedTaskAdmin)
admin.site.register(models.Semester)
admin.site.register(models.Subject)
admin.site.register(models.UserEventModel)
admin.site.register(models.LlmReviewPrompt)

admin.site.unregister(User)
admin.site.register(User, MyUserAdmin)

admin.site.site_header = "Kelvin administration"
admin.site.site_title = "Kelvin administration"
