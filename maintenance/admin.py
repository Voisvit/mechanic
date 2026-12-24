from django.contrib import admin

from .models import (
    Machine,
    MachinePart,
    MachineSpec,
    MaintenanceLog,
    MaintenanceLogExecutor,
    MaintenanceLogPartUsage,
    MaintenancePlan,
    MaintenanceType,
    Part,
    PartAnalyticalMapping,
    Person,
    PrintSignatories,
)


@admin.register(Machine)
class MachineAdmin(admin.ModelAdmin):
    list_display = ("name", "technological_number", "inventory_number", "brand", "location", "is_active")
    list_filter = ("is_active", "brand", "location")
    search_fields = ("name", "technological_number", "inventory_number", "brand", "location")


@admin.register(Person)
class PersonAdmin(admin.ModelAdmin):
    list_display = ("full_name", "position", "exclude_from_stats", "is_active")
    list_filter = ("is_active", "exclude_from_stats")
    search_fields = ("full_name", "position")


@admin.register(Part)
class PartAdmin(admin.ModelAdmin):
    list_display = ("name", "unit")
    search_fields = ("name", "unit")


@admin.register(PartAnalyticalMapping)
class PartAnalyticalMappingAdmin(admin.ModelAdmin):
    list_display = ("source_part", "target_part", "quantity_factor")
    list_filter = ("target_part",)
    autocomplete_fields = ("source_part", "target_part")
    search_fields = ("source_part__name", "target_part__name")


@admin.register(MachinePart)
class MachinePartAdmin(admin.ModelAdmin):
    list_display = ("machine", "part", "quantity")
    list_filter = ("machine", "part")
    autocomplete_fields = ("machine", "part")


@admin.register(MaintenanceType)
class MaintenanceTypeAdmin(admin.ModelAdmin):
    list_display = ("code", "name")
    search_fields = ("code", "name")


@admin.register(MaintenancePlan)
class MaintenancePlanAdmin(admin.ModelAdmin):
    list_display = ("machine", "maintenance_type", "planned_date", "status")
    list_filter = ("status", "maintenance_type", "planned_date")
    autocomplete_fields = ("machine", "maintenance_type")
    search_fields = (
        "machine__name",
        "machine__technological_number",
        "machine__inventory_number",
        "maintenance_type__code",
        "maintenance_type__name",
    )
    date_hierarchy = "planned_date"


class MaintenanceLogExecutorInline(admin.TabularInline):
    model = MaintenanceLogExecutor
    extra = 0
    autocomplete_fields = ("person",)


@admin.register(MaintenanceLog)
class MaintenanceLogAdmin(admin.ModelAdmin):
    inlines = (MaintenanceLogExecutorInline,)
    list_display = ("machine", "maintenance_type", "performed_date", "responsible_person")
    list_filter = ("maintenance_type", "performed_date")
    autocomplete_fields = (
        "machine",
        "maintenance_type",
        "responsible_person",
        "related_plan",
    )
    search_fields = (
        "machine__name",
        "machine__technological_number",
        "machine__inventory_number",
        "maintenance_type__code",
        "maintenance_type__name",
        "work_description",
        "responsible_person__full_name",
        "executors__full_name",
    )
    date_hierarchy = "performed_date"


@admin.register(MaintenanceLogPartUsage)
class MaintenanceLogPartUsageAdmin(admin.ModelAdmin):
    list_display = ("maintenance_log", "part", "quantity")
    list_filter = ("part",)
    autocomplete_fields = ("maintenance_log", "part")
    search_fields = (
        "maintenance_log__machine__name",
        "maintenance_log__machine__inventory_number",
        "part__name",
    )


@admin.register(MachineSpec)
class MachineSpecAdmin(admin.ModelAdmin):
    list_display = ("machine",)
    autocomplete_fields = ("machine",)


@admin.register(PrintSignatories)
class PrintSignatoriesAdmin(admin.ModelAdmin):
    list_display = ("__str__", "approver_name", "developer_name", "agreed_name")
