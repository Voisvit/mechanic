import calendar
from decimal import Decimal
from datetime import date, timedelta
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth import logout
from django.db import transaction
from django.db.models import Max, Prefetch, Q, Sum
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from .forms import (
    MachineForm,
    MachinePartForm,
    MachineRepairDatesFormSet,
    MaintenancePlanSeriesForm,
    PrintSignatoriesForm,
    MachineSpecForm,
    MaintenanceLogForm,
    MaintenanceLogPartUsageFormSet,
    MonthlyScheduleTransferForm,
    MaintenancePlanBulkFormSet,
    MaintenancePlanForm,
    PartAnalyticalMappingFormSet,
    PartForm,
    PartsUsageReportForm,
    PersonForm,
)
from .models import (
    ALLOWED_MAINTENANCE_TYPE_CODES,
    Machine,
    MachinePart,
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


SYSTEM_NAME = "Журнал технічного обслуговування обладнання"


def build_context(page_title, **kwargs):
    return {
        "page_title": page_title,
        "system_name": SYSTEM_NAME,
        **kwargs,
    }


def build_signatories_context(request):
    """Підписанти для бланків графіків: збережені значення + підказки ПІБ зі списку осіб."""
    signatories = PrintSignatories.load()
    return {
        "signatories_form": PrintSignatoriesForm(instance=signatories),
        "signatories": signatories,
        "signatory_name_options": list(
            Person.objects.filter(is_active=True, exclude_from_stats=False).order_by("full_name").values_list("full_name", flat=True)
        ),
        "signatories_next": request.get_full_path(),
    }


@require_POST
def print_signatories_save(request):
    form = PrintSignatoriesForm(request.POST, instance=PrintSignatories.load())
    if form.is_valid():
        form.save()
        messages.success(request, "Підписантів збережено як типових для місячного і річного графіків.")
    else:
        messages.error(request, "Підписантів не збережено: перевірте поля.")
    return redirect(get_safe_next_url(request, reverse("yearly_schedule_print")))


def build_print_context(document_title, **kwargs):
    return {
        "document_title": document_title,
        "generated_at": timezone.localdate(),
        "system_name": SYSTEM_NAME,
        **kwargs,
    }


def permission_denied(request, exception=None):
    return render(request, "403.html", build_context("Немає доступу"), status=403)


def logout_view(request):
    logout(request)
    return redirect("login")


def get_safe_next_url(request, fallback_url):
    next_url = request.GET.get("next") or request.POST.get("next")
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return next_url
    return fallback_url


def get_safe_url_param(request, param_name, fallback_url):
    param_value = request.GET.get(param_name) or request.POST.get(param_name)
    if param_value and url_has_allowed_host_and_scheme(param_value, allowed_hosts={request.get_host()}):
        return param_value
    return fallback_url


def get_month_choices():
    return get_month_choices_uk()


def get_year_choices(base_year):
    return [base_year - 1, base_year, base_year + 1]


def get_month_choices_uk():
    return [
        (1, "Січень"),
        (2, "Лютий"),
        (3, "Березень"),
        (4, "Квітень"),
        (5, "Травень"),
        (6, "Червень"),
        (7, "Липень"),
        (8, "Серпень"),
        (9, "Вересень"),
        (10, "Жовтень"),
        (11, "Листопад"),
        (12, "Грудень"),
    ]


def get_transfer_year_choices(base_year):
    return list(range(base_year - 1, base_year + 6))


def get_month_label_uk(month_number):
    for value, label in get_month_choices_uk():
        if value == month_number:
            return label
    return str(month_number)


def get_next_month_period(year, month):
    if month == 12:
        return year + 1, 1
    return year, month + 1


YEARLY_REPAIR_PRIORITY = ("КР", "СР", "ПР")


def get_yearly_cell_code(month_plans):
    """Одне позначення для клітинки річного графіка: ремонт за пріоритетом КР > СР > ПР, інакше «ТО»."""
    codes = {plan.maintenance_type.code for plan in month_plans}
    for code in YEARLY_REPAIR_PRIORITY:
        if code in codes:
            return code
    if any(code.startswith("ТО") for code in codes):
        return "ТО"
    return ", ".join(sorted(codes))


# Вид ремонту → поле машини з датою, внесеною вручну.
LAST_REPAIR_FIELDS = (
    ("КР", "last_capital_repair"),
    ("СР", "last_medium_repair"),
    ("ПР", "last_current_repair"),
)


def get_logged_repair_dates(machine_ids):
    """Дата останнього КР / СР / ПР за журналом: {(machine_id, code): date}."""
    rows = (
        MaintenanceLog.objects.filter(
            machine_id__in=machine_ids,
            maintenance_type__code__in=[code for code, _ in LAST_REPAIR_FIELDS],
        )
        .values("machine_id", "maintenance_type__code")
        .annotate(last_date=Max("performed_date"))
    )
    return {(row["machine_id"], row["maintenance_type__code"]): row["last_date"] for row in rows}


def get_last_repair_dates(machine, logged_dates):
    """Для КР, СР, ПР — пізніша з дат: внесеної вручну або останньої за журналом."""
    last_dates = []
    for code, field_name in LAST_REPAIR_FIELDS:
        candidates = [
            value
            for value in (getattr(machine, field_name), logged_dates.get((machine.id, code)))
            if value
        ]
        last_dates.append(max(candidates) if candidates else None)
    return last_dates


def get_effective_plan_status(plan, today):
    if plan.status == MaintenancePlan.Status.DONE:
        return MaintenancePlan.Status.DONE
    if plan.status == MaintenancePlan.Status.CANCELLED:
        return MaintenancePlan.Status.CANCELLED
    if plan.planned_date < today:
        return MaintenancePlan.Status.OVERDUE
    return plan.status


def sync_maintenance_log_plan(maintenance_log, previous_plan_id=None):
    if previous_plan_id and previous_plan_id != maintenance_log.related_plan_id:
        previous_plan = MaintenancePlan.objects.select_for_update().get(pk=previous_plan_id)
        if previous_plan.status == MaintenancePlan.Status.DONE and not previous_plan.maintenance_logs.exists():
            previous_plan.status = MaintenancePlan.Status.PLANNED
            previous_plan.save(update_fields=["status"])

    if maintenance_log.related_plan_id:
        MaintenancePlan.objects.filter(pk=maintenance_log.related_plan_id).exclude(
            status__in=[MaintenancePlan.Status.DONE, MaintenancePlan.Status.CANCELLED]
        ).update(status=MaintenancePlan.Status.DONE)


def get_schedule_url(route_name, year, month, selected_machine="", route_kwargs=None):
    schedule_url = reverse(route_name, kwargs=route_kwargs or {})
    schedule_query = {"year": year, "month": month}
    if selected_machine:
        schedule_query["machine"] = selected_machine
    return f"{schedule_url}?{urlencode(schedule_query)}"


def get_schedule_return_context(request, year, month):
    query = request.GET.copy()
    selected_day = query.pop("day", [""])[-1]
    query["year"] = year
    query["month"] = month
    if not selected_day.isdigit() or not 1 <= int(selected_day) <= calendar.monthrange(year, month)[1]:
        selected_day = ""
    return f"{request.path}?{query.urlencode()}", selected_day


def get_schedule_machine_return_url(schedule_url, machine_id, day=""):
    day_query = f"&day={day}" if day else ""
    return f"{schedule_url}{day_query}#machine-{machine_id}"


def build_transfer_url(
    source_year,
    source_month,
    target_year,
    target_month,
    selected_machine="",
    back_url="",
    next_url="",
):
    query = {
        "source_year": source_year,
        "source_month": source_month,
        "target_year": target_year,
        "target_month": target_month,
    }
    if selected_machine:
        query["machine"] = selected_machine
    if back_url:
        query["back"] = back_url
    if next_url:
        query["next"] = next_url
    return reverse("monthly_schedule_transfer") + "?" + urlencode(query)


def generate_monthly_plans(source_plans, target_year, target_month):
    source_plan_list = list(source_plans)
    target_last_day = calendar.monthrange(target_year, target_month)[1]
    target_dates = {
        date(target_year, target_month, min(plan.planned_date.day, target_last_day))
        for plan in source_plan_list
    }
    existing_keys = {
        (plan.machine_id, plan.maintenance_type_id, plan.planned_date)
        for plan in MaintenancePlan.objects.filter(
            machine__is_active=True,
            planned_date__in=target_dates,
        ).exclude(status=MaintenancePlan.Status.CANCELLED)
    }

    copied_rows = []
    skipped_count = 0
    for plan in source_plan_list:
        target_date = date(target_year, target_month, min(plan.planned_date.day, target_last_day))
        plan_key = (plan.machine_id, plan.maintenance_type_id, target_date)
        if plan_key in existing_keys:
            skipped_count += 1
            continue
        copied_rows.append(
            MaintenancePlan(
                machine=plan.machine,
                maintenance_type=plan.maintenance_type,
                planned_date=target_date,
                status=MaintenancePlan.Status.PLANNED,
                note=plan.note,
            )
        )
        existing_keys.add(plan_key)

    with transaction.atomic():
        if copied_rows:
            MaintenancePlan.objects.bulk_create(copied_rows)

    return copied_rows, skipped_count


def build_monthly_schedule_context(
    year,
    month,
    today,
    selected_machine="",
    include_inactive_with_activity=False,
    route_name="home",
    route_kwargs=None,
    allow_cell_create=True,
    group_by_planned_day=False,
    exclude_overdue=False,
    schedule_return_url="",
    selected_day="",
    filter_date=None,
):
    days_in_month = calendar.monthrange(year, month)[1]
    start_date = date(year, month, 1)
    end_date = date(year, month, days_in_month)

    machine_activity_ids = set()
    if include_inactive_with_activity:
        machine_activity_ids.update(
            MaintenancePlan.objects.filter(planned_date__range=(start_date, end_date)).values_list("machine_id", flat=True)
        )
        machine_activity_ids.update(
            MaintenanceLog.objects.filter(performed_date__range=(start_date, end_date)).values_list("machine_id", flat=True)
        )

    machines_queryset = Machine.objects.filter(is_active=True)
    if include_inactive_with_activity and machine_activity_ids:
        machines_queryset = Machine.objects.filter(Q(is_active=True) | Q(id__in=machine_activity_ids))
    if filter_date:
        planned_machine_ids = MaintenancePlan.objects.filter(planned_date=filter_date).exclude(
            status=MaintenancePlan.Status.CANCELLED
        ).values_list("machine_id", flat=True)
        machines_queryset = machines_queryset.filter(pk__in=planned_machine_ids)

    machines_queryset = machines_queryset.order_by("name", "inventory_number")
    if selected_machine:
        if include_inactive_with_activity:
            machines_queryset = Machine.objects.filter(pk=selected_machine)
        else:
            machines_queryset = machines_queryset.filter(pk=selected_machine)
    machines = list(machines_queryset)

    plans_queryset = MaintenancePlan.objects.filter(planned_date__range=(start_date, end_date))
    if not include_inactive_with_activity:
        plans_queryset = plans_queryset.filter(machine__is_active=True)
    if exclude_overdue:
        plans_queryset = plans_queryset.filter(
            Q(planned_date__gte=today) | Q(status=MaintenancePlan.Status.DONE)
        ).exclude(status=MaintenancePlan.Status.OVERDUE)

    plans = (
        plans_queryset
        .exclude(status=MaintenancePlan.Status.CANCELLED)
        .select_related("machine", "maintenance_type")
        .order_by("planned_date", "maintenance_type__code")
    )
    if selected_machine:
        plans = plans.filter(machine_id=selected_machine)

    plans_by_machine_day = {}
    for plan in plans:
        plans_by_machine_day.setdefault((plan.machine_id, plan.planned_date.day), []).append(plan)

    if group_by_planned_day:
        first_plan_day_by_machine = {}
        for machine in machines:
            machine_days = [
                day
                for current_machine_id, day in plans_by_machine_day.keys()
                if current_machine_id == machine.id
            ]
            first_plan_day_by_machine[machine.id] = min(machine_days) if machine_days else days_in_month + 1

        machines.sort(
            key=lambda machine: (
                first_plan_day_by_machine[machine.id],
                machine.name.lower(),
                machine.inventory_number,
            )
        )

    schedule_next_url = get_schedule_url(route_name, year, month, selected_machine, route_kwargs)

    schedule_rows = []
    for index, machine in enumerate(machines, start=1):
        machine_detail_url = reverse("machine_detail", kwargs={"pk": machine.pk})
        if schedule_return_url:
            machine_detail_url += "?" + urlencode(
                {"next": get_schedule_machine_return_url(schedule_return_url, machine.pk, selected_day)}
            )
        cells = []
        monthly_codes = []
        done_count = 0
        overdue_count = 0

        for day in range(1, days_in_month + 1):
            day_plans = plans_by_machine_day.get((machine.id, day), [])
            codes = ", ".join(plan.maintenance_type.code for plan in day_plans)
            status_class = ""
            effective_statuses = [get_effective_plan_status(plan, today) for plan in day_plans]
            planned_date = date(year, month, day)
            create_url = ""
            if allow_cell_create:
                create_url = (
                    reverse("maintenance_plan_create")
                    + "?"
                    + urlencode(
                        {
                            "machine": machine.pk,
                            "planned_date": planned_date.isoformat(),
                            "next": schedule_next_url,
                        }
                    )
                )

            if any(status == MaintenancePlan.Status.OVERDUE for status in effective_statuses):
                status_class = "schedule-cell-overdue"
                overdue_count += sum(
                    1 for status in effective_statuses if status == MaintenancePlan.Status.OVERDUE
                )
            elif any(status == MaintenancePlan.Status.DONE for status in effective_statuses):
                status_class = "schedule-cell-done"
                done_count += sum(
                    1 for status in effective_statuses if status == MaintenancePlan.Status.DONE
                )

            monthly_codes.extend(plan.maintenance_type.code for plan in day_plans)
            cells.append(
                {
                    "day": day,
                    "codes": codes,
                    "status_class": status_class,
                    "title": "; ".join(
                        f"{plan.maintenance_type.code}: {dict(MaintenancePlan.Status.choices)[get_effective_plan_status(plan, today)]}"
                        for plan in day_plans
                    ),
                    "create_url": create_url,
                    "entries": [
                        {
                            "code": plan.maintenance_type.code,
                            "status": dict(MaintenancePlan.Status.choices)[get_effective_plan_status(plan, today)],
                            "can_mark_done": get_effective_plan_status(plan, today) != MaintenancePlan.Status.DONE,
                            "can_cancel": get_effective_plan_status(plan, today) not in [
                                MaintenancePlan.Status.DONE,
                                MaintenancePlan.Status.CANCELLED,
                            ],
                            "done_url": reverse("maintenance_log_create", kwargs={"pk": machine.pk})
                            + "?"
                            + urlencode(
                                {
                                    "maintenance_type": plan.maintenance_type_id,
                                    "related_plan": plan.pk,
                                }
                            )
                            + (
                                "&" + urlencode(
                                    {"next": get_schedule_machine_return_url(schedule_return_url, machine.pk, day)}
                                )
                                if schedule_return_url else ""
                            ),
                            "cancel_url": reverse("maintenance_plan_cancel", kwargs={"pk": plan.pk})
                            + "?"
                            + urlencode({"next": schedule_next_url}),
                        }
                        for plan in day_plans
                    ],
                }
            )

        unique_codes = []
        for code in monthly_codes:
            if code not in unique_codes:
                unique_codes.append(code)

        notes = []
        if done_count:
            notes.append(f"Виконано: {done_count}")
        if overdue_count:
            notes.append(f"Прострочено: {overdue_count}")

        schedule_rows.append(
            {
                "index": index,
                "machine": machine,
                "machine_detail_url": machine_detail_url,
                "repair_types": ", ".join(unique_codes) or "-",
                "cells": cells,
                "notes": " | ".join(notes) or "-",
            }
        )

    return {
        "selected_month": month,
        "selected_year": year,
        "selected_machine": selected_machine,
        "selected_date": filter_date,
        "month_choices": get_month_choices(),
        "year_choices": get_year_choices(today.year),
        "machines_for_filter": Machine.objects.filter(is_active=True).order_by("name", "inventory_number"),
        "days": range(1, days_in_month + 1),
        "days_in_month": days_in_month,
        "month_name": get_month_label_uk(month),
        "schedule_rows": schedule_rows,
        "is_current_month": year == today.year and month == today.month,
    }


def parse_id_list(raw_values):
    """Повертає множину int-ID або кидає Http404, якщо є нечислове значення."""
    try:
        return {int(value) for value in raw_values}
    except (TypeError, ValueError):
        raise Http404("Некоректний ідентифікатор.")


def get_analytics_period(request):
    date_from_raw = request.GET.get("date_from", "").strip()
    date_to_raw = request.GET.get("date_to", "").strip()
    period = {
        "date_from": None,
        "date_to": None,
        "date_from_raw": date_from_raw,
        "date_to_raw": date_to_raw,
        "error": "",
        "label": "За весь час",
    }
    if not date_from_raw and not date_to_raw:
        return period

    try:
        date_from = date.fromisoformat(date_from_raw) if date_from_raw else None
        date_to = date.fromisoformat(date_to_raw) if date_to_raw else None
    except ValueError:
        period["error"] = "Некоректний формат дати. Період не застосовано, показано дані за весь час."
        return period

    if date_from and date_to and date_from > date_to:
        period["error"] = "«Дата від» не може бути пізнішою за «Дата до». Період не застосовано, показано дані за весь час."
        return period

    period["date_from"] = date_from
    period["date_to"] = date_to
    if date_from and date_to:
        period["label"] = f"{date_from:%d.%m.%Y} — {date_to:%d.%m.%Y}"
    elif date_from:
        period["label"] = f"з {date_from:%d.%m.%Y}"
    else:
        period["label"] = f"по {date_to:%d.%m.%Y}"
    return period


def build_parts_list_context(search_query="", selected_machine="", part_ids=None):
    machine_part_queryset = (
        MachinePart.objects.select_related("machine")
        .filter(machine__is_active=True)
        .order_by("machine__name", "machine__inventory_number")
    )

    if selected_machine:
        machine_part_queryset = machine_part_queryset.filter(machine_id=selected_machine)

    parts_queryset = Part.objects.prefetch_related(
        Prefetch("machine_parts", queryset=machine_part_queryset, to_attr="filtered_machine_parts")
    ).order_by("name", "unit", "pk")

    if search_query:
        parts_queryset = parts_queryset.filter(name__icontains=search_query)

    if selected_machine:
        parts_queryset = parts_queryset.filter(machine_parts__machine_id=selected_machine).distinct()

    if part_ids is not None:
        parts_queryset = parts_queryset.filter(pk__in=part_ids)

    part_rows = []
    for index, part in enumerate(parts_queryset, start=1):
        total_quantity = 0
        unique_machines = []
        seen_machine_ids = set()
        for machine_part in part.filtered_machine_parts:
            total_quantity += machine_part.quantity
            if machine_part.machine_id not in seen_machine_ids:
                unique_machines.append(machine_part.machine)
                seen_machine_ids.add(machine_part.machine_id)

        part_rows.append(
            {
                "index": index,
                "part": part,
                "total_quantity": total_quantity,
                "machines": unique_machines,
            }
        )

    return {
        "part_rows": part_rows,
        "search_query": search_query,
        "selected_machine": selected_machine,
        "machines": Machine.objects.filter(is_active=True).order_by("name", "inventory_number"),
    }


def get_part_delete_blockers(part):
    blockers = []
    machine_part_count = part.machine_parts.count()
    usage_count = part.maintenance_log_usages.count()
    source_mapping_count = part.analytical_mappings.count()
    target_mapping_count = part.analytical_mapping_targets.count()

    if machine_part_count:
        blockers.append(f"прив’язана до обладнання: {machine_part_count}")
    if usage_count:
        blockers.append(f"використовувалась в історії робіт: {usage_count}")
    if source_mapping_count:
        blockers.append(f"має аналітичні відповідності: {source_mapping_count}")
    if target_mapping_count:
        blockers.append(f"входить в аналітичні відповідності інших запчастин: {target_mapping_count}")

    return blockers


def home(request):
    today = timezone.localdate()
    selected_year = request.GET.get("year", str(today.year))
    selected_month = request.GET.get("month", str(today.month))
    selected_machine = request.GET.get("machine", "").strip()

    try:
        year = int(selected_year)
        month = int(selected_month)
        if month < 1 or month > 12:
            raise ValueError
    except ValueError:
        year = today.year
        month = today.month

    selected_date = None
    date_param = request.GET.get("date", "").strip()
    if date_param:
        try:
            selected_date = date.fromisoformat(date_param)
        except ValueError:
            pass
    if selected_date:
        year = selected_date.year
        month = selected_date.month

    month_label = get_month_label_uk(month)
    default_target_year, default_target_month = get_next_month_period(year, month)
    document_heading = (
        "Графік проведення планово-попереджувального ремонту та технічного "
        f"обслуговування обладнання підготовчої дільниці №2 на {month_label} {year} року"
    )
    schedule_return_url, selected_day = get_schedule_return_context(request, year, month)
    if selected_date and not selected_day:
        selected_day = str(selected_date.day)

    return render(
        request,
        "schedule.html",
        build_context(
            document_heading,
            **build_monthly_schedule_context(
                year,
                month,
                today,
                selected_machine=selected_machine,
                route_name="home",
                group_by_planned_day=True,
                schedule_return_url=schedule_return_url,
                selected_day=selected_day,
                filter_date=selected_date,
            ),
            home_mode=True,
            clear_date_url=get_schedule_url("home", year, month),
            schedule_heading=document_heading,
            transfer_url=build_transfer_url(
                year,
                month,
                default_target_year,
                default_target_month,
                selected_machine=selected_machine,
                back_url=get_schedule_url("home", year, month, selected_machine),
                next_url=get_schedule_url("home", default_target_year, default_target_month, selected_machine),
            ),
        ),
    )


def equipment(request):
    search_query = request.GET.get("q", "").strip()
    machines = Machine.objects.filter(is_active=True)

    if search_query:
        machines = machines.filter(
            Q(name__icontains=search_query)
            | Q(technological_number__icontains=search_query)
            | Q(inventory_number__icontains=search_query)
        )

    machines = machines.order_by("name", "inventory_number")

    return render(
        request,
        "equipment.html",
        build_context(
            "Обладнання",
            machines=machines,
            search_query=search_query,
            inactive_count=Machine.objects.filter(is_active=False).count(),
        ),
    )


def inactive_equipment(request):
    search_query = request.GET.get("q", "").strip()
    machines = Machine.objects.filter(is_active=False)

    if search_query:
        machines = machines.filter(
            Q(name__icontains=search_query)
            | Q(technological_number__icontains=search_query)
            | Q(inventory_number__icontains=search_query)
        )

    machines = machines.order_by("name", "inventory_number")

    return render(
        request,
        "inactive_equipment.html",
        build_context(
            "Неактивні машини",
            machines=machines,
            search_query=search_query,
        ),
    )


def machine_create(request):
    if request.method == "POST":
        form = MachineForm(request.POST)
        if form.is_valid():
            machine = form.save()
            schedule_hint = "Щоб внести її в майбутні графіки ТО, натисніть «Додати в графіки ТО» в картці машини."
            if request.POST.get("save_and_add"):
                messages.success(request, f"Машину «{machine.name}» збережено. {schedule_hint} Можна додати наступну.")
                return redirect("machine_create")
            messages.success(request, f"Машину «{machine.name}» збережено. {schedule_hint}")
            return redirect("machine_detail", pk=machine.pk)
    else:
        form = MachineForm(initial={"is_active": True})

    return render(
        request,
        "machine_form.html",
        build_context(
            "Додати машину",
            form=form,
            form_title="Додати машину",
            back_url=reverse("equipment"),
            cancel_url=reverse("equipment"),
            show_add_another=True,
        ),
    )


def machine_update(request, pk):
    machine = get_object_or_404(Machine, pk=pk)

    if request.method == "POST":
        form = MachineForm(request.POST, instance=machine)
        if form.is_valid():
            machine = form.save()
            return redirect("machine_detail", pk=machine.pk)
    else:
        form = MachineForm(instance=machine)

    detail_url = reverse("machine_detail", kwargs={"pk": machine.pk})
    return render(
        request,
        "machine_form.html",
        build_context(
            "Редагувати машину",
            machine=machine,
            form=form,
            form_title="Редагувати машину",
            back_url=detail_url,
            cancel_url=detail_url,
            show_add_another=False,
        ),
    )


def machine_deactivate(request, pk):
    machine = get_object_or_404(Machine, pk=pk)
    detail_url = reverse("machine_detail", kwargs={"pk": machine.pk})

    if request.method == "POST":
        machine.is_active = False
        machine.save(update_fields=["is_active"])
        messages.success(request, "Машину деактивовано")
        return redirect("equipment")

    return render(
        request,
        "machine_deactivate_confirm.html",
        build_context(
            "Деактивувати машину",
            machine=machine,
            back_url=detail_url,
            cancel_url=detail_url,
        ),
    )


def machine_restore(request, pk):
    machine = get_object_or_404(Machine, pk=pk, is_active=False)

    if request.method == "POST":
        machine.is_active = True
        machine.save(update_fields=["is_active"])
        messages.success(request, "Машину відновлено")
        return redirect("inactive_equipment")

    return render(
        request,
        "machine_restore_confirm.html",
        build_context(
            "Відновити машину",
            machine=machine,
            back_url=reverse("inactive_equipment"),
            cancel_url=reverse("inactive_equipment"),
        ),
    )


def machine_delete(request, pk):
    if request.method == "POST":
        with transaction.atomic():
            machine = get_object_or_404(Machine.objects.select_for_update(), pk=pk, is_active=False)
            has_related_records = any(
                relation.related_model._base_manager.filter(**{relation.field.name: machine}).exists()
                for relation in Machine._meta.related_objects
            )
            if has_related_records:
                messages.error(
                    request,
                    "Обладнання неможливо видалити, оскільки воно має пов’язані записи. "
                    "Для збереження історії залиште його неактивним.",
                )
            else:
                machine.delete()
                messages.success(request, "Обладнання остаточно видалено.")
        return redirect("inactive_equipment")

    machine = get_object_or_404(Machine, pk=pk, is_active=False)
    return render(
        request,
        "machine_delete_confirm.html",
        build_context(
            "Видалити машину",
            machine=machine,
            cancel_url=reverse("inactive_equipment"),
        ),
    )


def machine_detail(request, pk):
    machine = get_object_or_404(
        Machine.objects.prefetch_related(
            "maintenance_logs__maintenance_type",
            "maintenance_logs__responsible_person",
            "maintenance_logs__executors",
            Prefetch(
                "maintenance_logs__used_parts",
                queryset=MaintenanceLogPartUsage.objects.select_related("part").order_by("part__name"),
            ),
        ),
        pk=pk,
    )
    maintenance_logs = machine.maintenance_logs.select_related(
        "maintenance_type",
        "responsible_person",
    ).prefetch_related(
        "executors",
        Prefetch(
            "used_parts",
            queryset=MaintenanceLogPartUsage.objects.select_related("part").order_by("part__name"),
        )
    )
    return_url = get_safe_next_url(request, "")

    return render(
        request,
        "machine_detail.html",
        build_context(
            "Справа машини",
            machine=machine,
            maintenance_logs=maintenance_logs,
            back_url=reverse("equipment"),
            return_url=return_url,
            next_query="?" + urlencode({"next": return_url}) if return_url else "",
        ),
    )


def machine_detail_print(request, pk):
    machine = get_object_or_404(
        Machine.objects.prefetch_related(
            "maintenance_logs__maintenance_type",
            "maintenance_logs__responsible_person",
            "maintenance_logs__executors",
            Prefetch(
                "maintenance_logs__used_parts",
                queryset=MaintenanceLogPartUsage.objects.select_related("part").order_by("part__name"),
            ),
        ),
        pk=pk,
    )
    maintenance_logs = machine.maintenance_logs.select_related(
        "maintenance_type",
        "responsible_person",
    ).prefetch_related(
        "executors",
        Prefetch(
            "used_parts",
            queryset=MaintenanceLogPartUsage.objects.select_related("part").order_by("part__name"),
        )
    ).order_by("performed_date", "created_at", "pk")

    log_ids_raw = request.GET.get("log_ids", "").strip()
    if log_ids_raw:
        log_ids = parse_id_list(log_ids_raw.split(","))
        maintenance_logs = maintenance_logs.filter(pk__in=log_ids)
        # Усі передані ID мають існувати й належати цій машині, інакше 404.
        if maintenance_logs.count() != len(log_ids):
            raise Http404("Запис про виконані роботи не знайдено для цієї машини.")

    return render(
        request,
        "print_machine_detail.html",
        build_print_context(
            f"Справа машини: {machine.name}",
            machine=machine,
            maintenance_logs=maintenance_logs,
        ),
    )


def maintenance_log_create(request, pk):
    machine = get_object_or_404(Machine, pk=pk, is_active=True)
    return_url = get_safe_next_url(request, "")
    detail_url = reverse("machine_detail", kwargs={"pk": machine.pk})
    back_url = detail_url + "?" + urlencode({"next": return_url}) if return_url else detail_url
    selected_plan_id = (
        request.GET.get("related_plan")
        or request.GET.get("plan_id")
        or request.POST.get("selected_plan_id")
    )
    selected_plan = None
    if selected_plan_id:
        selected_plan = get_object_or_404(
            MaintenancePlan.objects.exclude(status=MaintenancePlan.Status.CANCELLED),
            pk=selected_plan_id,
            machine=machine,
        )

    if request.method == "POST":
        form = MaintenanceLogForm(request.POST, machine=machine, selected_plan=selected_plan)
        usage_formset = MaintenanceLogPartUsageFormSet(request.POST, prefix="used_parts")
        if form.is_valid() and usage_formset.is_valid():
            with transaction.atomic():
                maintenance_log = form.save(commit=False)
                maintenance_log.machine = machine
                maintenance_log.save()
                form.save_executors(maintenance_log)
                usage_formset.instance = maintenance_log
                usage_formset.save()
                sync_maintenance_log_plan(maintenance_log)
            return redirect(back_url)
    else:
        initial = {"performed_date": timezone.localdate()}
        maintenance_type_id = request.GET.get("maintenance_type")

        if selected_plan:
            initial["performed_date"] = selected_plan.planned_date
            initial["related_plan"] = selected_plan
            initial["maintenance_type"] = selected_plan.maintenance_type
        elif maintenance_type_id:
            initial["maintenance_type"] = maintenance_type_id

        form = MaintenanceLogForm(initial=initial, machine=machine, selected_plan=selected_plan)
        usage_formset = MaintenanceLogPartUsageFormSet(prefix="used_parts")

    if request.method == "POST" and "usage_formset" not in locals():
        usage_formset = MaintenanceLogPartUsageFormSet(request.POST, prefix="used_parts")

    return render(
        request,
        "maintenance_log_form.html",
        build_context(
            "Додати запис про виконані роботи",
            machine=machine,
            form=form,
            usage_formset=usage_formset,
            form_title="Додати запис про виконані роботи",
            back_url=back_url,
            cancel_url=back_url,
            return_url=return_url,
            selected_plan=selected_plan,
        ),
    )


def maintenance_log_update(request, pk, log_pk):
    machine = get_object_or_404(Machine, pk=pk, is_active=True)
    maintenance_log = get_object_or_404(MaintenanceLog, pk=log_pk, machine=machine)
    return_url = get_safe_next_url(request, "")
    detail_url = reverse("machine_detail", kwargs={"pk": machine.pk})
    back_url = detail_url + "?" + urlencode({"next": return_url}) if return_url else detail_url

    if request.method == "POST":
        previous_plan_id = maintenance_log.related_plan_id
        form = MaintenanceLogForm(request.POST, instance=maintenance_log, machine=machine)
        usage_formset = MaintenanceLogPartUsageFormSet(
            request.POST,
            instance=maintenance_log,
            prefix="used_parts",
        )
        if form.is_valid() and usage_formset.is_valid():
            with transaction.atomic():
                maintenance_log = form.save()
                form.save_executors(maintenance_log)
                usage_formset.save()
                sync_maintenance_log_plan(maintenance_log, previous_plan_id)
            return redirect(back_url)
    else:
        form = MaintenanceLogForm(instance=maintenance_log, machine=machine)
        usage_formset = MaintenanceLogPartUsageFormSet(instance=maintenance_log, prefix="used_parts")

    if request.method == "POST" and "usage_formset" not in locals():
        usage_formset = MaintenanceLogPartUsageFormSet(
            request.POST,
            instance=maintenance_log,
            prefix="used_parts",
        )

    return render(
        request,
        "maintenance_log_form.html",
        build_context(
            "Редагувати запис про виконані роботи",
            machine=machine,
            maintenance_log=maintenance_log,
            form=form,
            usage_formset=usage_formset,
            form_title="Редагувати запис про виконані роботи",
            back_url=back_url,
            cancel_url=back_url,
            return_url=return_url,
        ),
    )


def maintenance_log_delete(request, pk, log_pk):
    machine = get_object_or_404(Machine, pk=pk, is_active=True)
    maintenance_log = get_object_or_404(MaintenanceLog, pk=log_pk, machine=machine)
    detail_url = reverse("machine_detail", kwargs={"pk": machine.pk})

    if request.method == "POST":
        maintenance_log.delete()
        return redirect("machine_detail", pk=machine.pk)

    return render(
        request,
        "maintenance_log_delete_confirm.html",
        build_context(
            "Видалити запис про виконані роботи",
            machine=machine,
            maintenance_log=maintenance_log,
            back_url=detail_url,
            cancel_url=detail_url,
        ),
    )


def machine_specification(request, pk):
    machine = get_object_or_404(
        Machine.objects.select_related("specification").prefetch_related("machine_parts__part"),
        pk=pk,
    )
    specification = getattr(machine, "specification", None)
    machine_parts = machine.machine_parts.all()

    return render(
        request,
        "machine_specification.html",
        build_context(
            "ТТХ машини",
            machine=machine,
            specification=specification,
            machine_parts=machine_parts,
            back_url=reverse("machine_detail", kwargs={"pk": machine.pk}),
        ),
    )


def parts_usage_report(request):
    today = timezone.localdate()
    # Лише перше відкриття отримує поточний місяць; неповний GET є помилкою.
    if "date_from" in request.GET or "date_to" in request.GET:
        period_data = request.GET
    else:
        period_data = {
            "date_from": today.replace(day=1).isoformat(),
            "date_to": today.replace(day=calendar.monthrange(today.year, today.month)[1]).isoformat(),
        }
    form = PartsUsageReportForm(period_data)
    report_rows = []
    period_label = ""
    if form.is_valid():
        date_from = form.cleaned_data["date_from"]
        date_to = form.cleaned_data["date_to"]
        period_label = f"{date_from:%d.%m.%Y} — {date_to:%d.%m.%Y}"
        usages = (
            MaintenanceLogPartUsage.objects.filter(
                maintenance_log__performed_date__range=(date_from, date_to)
            )
            .values(
                "part_id", "part__name", "part__unit", "part__description",
                "maintenance_log__machine_id", "maintenance_log__machine__name",
                "maintenance_log__machine__technological_number",
                "maintenance_log__machine__inventory_number",
            )
            .annotate(total_quantity=Sum("quantity"))
            .order_by(
                "part__name", "part__unit", "part__description",
                "maintenance_log__machine__name",
                "maintenance_log__machine__technological_number",
                "maintenance_log__machine__inventory_number",
            )
        )
        rows_by_part = {}
        for usage in usages:
            part_id = usage["part_id"]
            if part_id not in rows_by_part:
                row = {
                    "name": usage["part__name"],
                    "unit": usage["part__unit"],
                    "description": usage["part__description"],
                    "total_quantity": Decimal("0"),
                    "machines": [],
                }
                rows_by_part[part_id] = row
                report_rows.append(row)
            row = rows_by_part[part_id]
            row["total_quantity"] += usage["total_quantity"]
            row["machines"].append({
                "name": usage["maintenance_log__machine__name"],
                "technological_number": usage["maintenance_log__machine__technological_number"],
                "inventory_number": usage["maintenance_log__machine__inventory_number"],
                "quantity": usage["total_quantity"],
            })
    return render(
        request,
        "parts_usage_report.html",
        build_context(
            "Використано запчастин і матеріалів",
            form=form,
            report_rows=report_rows,
            period_label=period_label,
        ),
    )


def machine_analytics(request, pk):
    machine = get_object_or_404(Machine, pk=pk)
    period = get_analytics_period(request)

    machine_parts = list(
        MachinePart.objects.filter(machine=machine)
        .select_related("part")
        .order_by("part__name")
    )

    analytics_rows = []
    installed_part_ids = set()
    usage_totals = {}
    for machine_part in machine_parts:
        installed_part_ids.add(machine_part.part_id)
        usage_totals[machine_part.part_id] = Decimal("0")
        analytics_rows.append(
            {
                "part": machine_part.part,
                "installed_quantity": machine_part.quantity,
                "used_quantity": Decimal("0"),
            }
        )

    usage_queryset = MaintenanceLogPartUsage.objects.filter(maintenance_log__machine=machine)
    if period["date_from"]:
        usage_queryset = usage_queryset.filter(maintenance_log__performed_date__gte=period["date_from"])
    if period["date_to"]:
        usage_queryset = usage_queryset.filter(maintenance_log__performed_date__lte=period["date_to"])

    usage_entries = (
        usage_queryset
        .select_related("part")
        .prefetch_related(
            Prefetch(
                "part__analytical_mappings",
                queryset=PartAnalyticalMapping.objects.select_related("target_part").order_by("target_part__name"),
            )
        )
    )

    ignored_analytics_items = []
    for usage in usage_entries:
        mappings = list(usage.part.analytical_mappings.all())
        if mappings:
            matched_target = False
            for mapping in mappings:
                if mapping.target_part_id in installed_part_ids:
                    usage_totals[mapping.target_part_id] += usage.quantity * mapping.quantity_factor
                    matched_target = True
                else:
                    ignored_analytics_items.append(
                        f"{usage.part.name} -> {mapping.target_part.name}"
                    )
            if not matched_target and not any(item.startswith(f"{usage.part.name} ->") for item in ignored_analytics_items):
                ignored_analytics_items.append(usage.part.name)
            continue

        if usage.part_id in installed_part_ids:
            usage_totals[usage.part_id] += usage.quantity
        else:
            ignored_analytics_items.append(usage.part.name)

    for row in analytics_rows:
        row["used_quantity"] = usage_totals.get(row["part"].pk, Decimal("0"))

    analytics_rows.sort(key=lambda row: row["part"].name.lower())

    return render(
        request,
        "machine_analytics.html",
        build_context(
            "Аналітика",
            machine=machine,
            analytics_rows=analytics_rows,
            ignored_analytics_items=sorted(set(ignored_analytics_items)),
            period=period,
            back_url=reverse("machine_detail", kwargs={"pk": machine.pk}),
        ),
    )


def machine_specification_edit(request, pk):
    machine = get_object_or_404(Machine, pk=pk)
    specification = getattr(machine, "specification", None)

    if request.method == "POST":
        form = MachineSpecForm(request.POST, instance=specification)
        if form.is_valid():
            specification = form.save(commit=False)
            specification.machine = machine
            specification.save()
            return redirect("machine_specification", pk=machine.pk)
    else:
        form = MachineSpecForm(instance=specification)

    specification_url = reverse("machine_specification", kwargs={"pk": machine.pk})
    return render(
        request,
        "machine_spec_form.html",
        build_context(
            "ТТХ машини",
            machine=machine,
            form=form,
            form_title="Додати або редагувати ТТХ машини",
            back_url=specification_url,
            cancel_url=specification_url,
        ),
    )


def machine_part_create(request, pk):
    machine = get_object_or_404(Machine, pk=pk)
    available_parts = Part.objects.exclude(machine_parts__machine=machine).order_by("name")
    create_part_url = reverse("part_create") + f"?next={reverse('machine_part_create', kwargs={'pk': machine.pk})}"

    if request.method == "POST":
        form = MachinePartForm(request.POST, machine=machine)
        if form.is_valid():
            machine_part = form.save(commit=False)
            machine_part.machine = machine
            machine_part.save()
            return redirect("machine_specification", pk=machine.pk)
    else:
        form = MachinePartForm(machine=machine)

    specification_url = reverse("machine_specification", kwargs={"pk": machine.pk})
    return render(
        request,
        "machine_part_form.html",
        build_context(
            "Прив'язати запчастину до машини",
            machine=machine,
            form=form,
            form_title="Прив'язати запчастину до машини",
            back_url=specification_url,
            cancel_url=specification_url,
            available_parts=available_parts,
            create_part_url=create_part_url,
        ),
    )


def machine_part_delete(request, pk, part_pk):
    machine = get_object_or_404(Machine, pk=pk)
    machine_part = get_object_or_404(machine.machine_parts.select_related("part"), pk=part_pk)
    specification_url = reverse("machine_specification", kwargs={"pk": machine.pk})

    if request.method == "POST":
        machine_part.delete()
        return redirect("machine_specification", pk=machine.pk)

    return render(
        request,
        "machine_part_delete_confirm.html",
        build_context(
            "Видалити запчастину з машини",
            machine=machine,
            machine_part=machine_part,
            back_url=specification_url,
            cancel_url=specification_url,
        ),
    )


def schedule(request):
    redirect_url = reverse("home")
    query_string = request.GET.urlencode()
    if query_string:
        redirect_url = f"{redirect_url}?{query_string}"
    return redirect(redirect_url)


def monthly_schedule_print(request):
    today = timezone.localdate()
    selected_year = request.GET.get("year", str(today.year))
    selected_month = request.GET.get("month", str(today.month))
    selected_machine = request.GET.get("machine", "").strip()

    try:
        year = int(selected_year)
        month = int(selected_month)
        if month < 1 or month > 12:
            raise ValueError
    except ValueError:
        year = today.year
        month = today.month

    context = build_monthly_schedule_context(
        year, month, today, selected_machine, group_by_planned_day=True, exclude_overdue=True
    )
    return render(
        request,
        "print_monthly_schedule.html",
        build_print_context(
            f"Місячний графік ТО за {context['month_name']} {year}",
            **context,
            **build_signatories_context(request),
        ),
    )


def archive_index(request):
    today = timezone.localdate()
    current_year = today.year
    plan_years = set(MaintenancePlan.objects.values_list("planned_date__year", flat=True))
    log_years = set(MaintenanceLog.objects.values_list("performed_date__year", flat=True))
    years = sorted((plan_years | log_years | {current_year}) - {None}, reverse=True)

    return render(
        request,
        "archive_index.html",
        build_context(
            "Архів",
            archive_years=years,
            current_year=current_year,
        ),
    )


def archive_year(request, year):
    today = timezone.localdate()
    month_cards = []
    for month_number, month_label in get_month_choices_uk():
        month_start = date(year, month_number, 1)
        status_label = "Архів"
        if month_start.year > today.year or (month_start.year == today.year and month_start.month > today.month):
            status_label = "Заплановано"
        elif month_start.year == today.year and month_start.month == today.month:
            status_label = "Поточний"

        plan_count = MaintenancePlan.objects.filter(planned_date__year=year, planned_date__month=month_number).count()
        log_count = MaintenanceLog.objects.filter(performed_date__year=year, performed_date__month=month_number).count()
        month_cards.append(
            {
                "number": month_number,
                "label": month_label,
                "status_label": status_label,
                "plan_count": plan_count,
                "log_count": log_count,
                "url": reverse("archive_month", kwargs={"year": year, "month": month_number}),
            }
        )

    return render(
        request,
        "archive_year.html",
        build_context(
            "Архів",
            archive_year=year,
            month_cards=month_cards,
        ),
    )


def archive_month(request, year, month):
    today = timezone.localdate()
    if month < 1 or month > 12:
        month = today.month
    default_target_year, default_target_month = get_next_month_period(year, month)
    schedule_return_url, selected_day = get_schedule_return_context(request, year, month)

    return render(
        request,
        "schedule.html",
        build_context(
            f"Архів за {get_month_label_uk(month)} {year}",
            **build_monthly_schedule_context(
                year,
                month,
                today,
                include_inactive_with_activity=True,
                route_name="archive_month",
                route_kwargs={"year": year, "month": month},
                allow_cell_create=False,
                schedule_return_url=schedule_return_url,
                selected_day=selected_day,
            ),
            archive_mode=True,
            archive_year=year,
            transfer_url=build_transfer_url(
                year,
                month,
                default_target_year,
                default_target_month,
                back_url=get_schedule_url("archive_month", year, month, route_kwargs={"year": year, "month": month}),
                next_url=get_schedule_url("home", default_target_year, default_target_month),
            ),
        ),
    )


def monthly_schedule_transfer(request):
    today = timezone.localdate()
    fallback_url = get_schedule_url("home", today.year, today.month)
    source_back_url = get_safe_url_param(request, "back", fallback_url)
    selected_machine = (request.GET.get("machine") or request.POST.get("machine") or "").strip()
    source_year_raw = request.GET.get("source_year") or request.POST.get("source_year")
    source_month_raw = request.GET.get("source_month") or request.POST.get("source_month")
    target_year_raw = request.GET.get("target_year") or request.POST.get("target_year")
    target_month_raw = request.GET.get("target_month") or request.POST.get("target_month")

    try:
        initial_source_year = int(source_year_raw or today.year)
        initial_source_month = int(source_month_raw or today.month)
        if initial_source_month < 1 or initial_source_month > 12:
            raise ValueError
    except ValueError:
        initial_source_year = today.year
        initial_source_month = today.month

    try:
        default_target_year, default_target_month = get_next_month_period(initial_source_year, initial_source_month)
        initial_target_year = int(target_year_raw or default_target_year)
        initial_target_month = int(target_month_raw or default_target_month)
        if initial_target_month < 1 or initial_target_month > 12:
            raise ValueError
    except ValueError:
        initial_target_year, initial_target_month = get_next_month_period(initial_source_year, initial_source_month)

    initial_data = {
        "source_year": initial_source_year,
        "source_month": initial_source_month,
        "target_year": initial_target_year,
        "target_month": initial_target_month,
    }
    transfer_form = MonthlyScheduleTransferForm(
        request.POST or None,
        initial=initial_data,
        month_choices=get_month_choices(),
    )

    if request.method == "POST" and transfer_form.is_valid():
        source_year = transfer_form.cleaned_data["source_year"]
        source_month = transfer_form.cleaned_data["source_month"]
        target_year = transfer_form.cleaned_data["target_year"]
        target_month = transfer_form.cleaned_data["target_month"]
        target_url = get_schedule_url("home", target_year, target_month, selected_machine)

        source_plans = MaintenancePlan.objects.filter(
            planned_date__year=source_year,
            planned_date__month=source_month,
            machine__is_active=True,
        ).exclude(status=MaintenancePlan.Status.CANCELLED)

        if selected_machine:
            source_plans = source_plans.filter(machine_id=selected_machine)

        source_plans = source_plans.select_related("machine", "maintenance_type").order_by(
            "machine__name",
            "planned_date",
            "maintenance_type__code",
        )

        copied_rows, skipped_count = generate_monthly_plans(source_plans, target_year, target_month)

        if copied_rows:
            messages.success(
                request,
                f"Формування завершено: створено {len(copied_rows)} запис(ів), пропущено {skipped_count}.",
            )
        else:
            messages.info(
                request,
                "Нових записів для формування не знайдено. Для обраного цільового місяця вони вже існують або джерело порожнє."
            )
        return redirect(target_url)

    source_year = (
        transfer_form.cleaned_data["source_year"]
        if transfer_form.is_bound and transfer_form.is_valid()
        else initial_source_year
    )
    source_month = (
        transfer_form.cleaned_data["source_month"]
        if transfer_form.is_bound and transfer_form.is_valid()
        else initial_source_month
    )
    target_year = (
        transfer_form.cleaned_data["target_year"]
        if transfer_form.is_bound and transfer_form.is_valid()
        else initial_target_year
    )
    target_month = (
        transfer_form.cleaned_data["target_month"]
        if transfer_form.is_bound and transfer_form.is_valid()
        else initial_target_month
    )
    target_url = get_safe_next_url(request, get_schedule_url("home", target_year, target_month, selected_machine))

    source_plans = MaintenancePlan.objects.filter(
        planned_date__year=source_year,
        planned_date__month=source_month,
        machine__is_active=True,
    ).exclude(status=MaintenancePlan.Status.CANCELLED)
    if selected_machine:
        source_plans = source_plans.filter(machine_id=selected_machine)

    source_plan_count = source_plans.count()
    target_plans = MaintenancePlan.objects.filter(
        planned_date__year=target_year,
        planned_date__month=target_month,
        machine__is_active=True,
    ).exclude(status=MaintenancePlan.Status.CANCELLED)
    if selected_machine:
        target_plans = target_plans.filter(machine_id=selected_machine)
    target_plan_count = target_plans.count()

    return render(
        request,
        "monthly_schedule_transfer_confirm.html",
        build_context(
            "Сформувати місяць",
            form=transfer_form,
            source_year=source_year,
            source_month=source_month,
            source_month_name=get_month_label_uk(source_month),
            target_year=target_year,
            target_month=target_month,
            target_month_name=get_month_label_uk(target_month),
            selected_machine=selected_machine,
            source_plan_count=source_plan_count,
            target_plan_count=target_plan_count,
            target_has_existing=target_plan_count > 0,
            transfer_year_choices=get_transfer_year_choices(today.year),
            back_url=source_back_url,
            cancel_url=source_back_url,
            next_url=target_url,
        ),
    )


UNPLANNED_EVENT_TYPE_CODE = "Ремонт"
UNPLANNED_MAX_MONTHS = 24


def get_unplanned_period(request, today):
    """Період позапланових подій з GET: дати від/до або місяць і рік; за замовчуванням поточний місяць."""
    month_start = today.replace(day=1)
    period = {
        "date_from": month_start,
        "date_to": date(today.year, today.month, calendar.monthrange(today.year, today.month)[1]),
        "error": "",
    }
    date_from_raw = request.GET.get("date_from", "").strip()
    date_to_raw = request.GET.get("date_to", "").strip()
    month_raw = request.GET.get("month", "").strip()
    year_raw = request.GET.get("year", "").strip()

    try:
        if date_from_raw or date_to_raw:
            date_from = date.fromisoformat(date_from_raw)
            date_to = date.fromisoformat(date_to_raw)
        elif month_raw and year_raw:
            year, month = int(year_raw), int(month_raw)
            date_from = date(year, month, 1)
            date_to = date(year, month, calendar.monthrange(year, month)[1])
        else:
            return period
    except ValueError:
        period["error"] = "Некоректна дата. Показано поточний місяць."
        return period

    months_count = (date_to.year - date_from.year) * 12 + date_to.month - date_from.month + 1
    if date_from > date_to:
        period["error"] = "«Дата від» не може бути пізнішою за «Дата до». Показано поточний місяць."
    elif months_count > UNPLANNED_MAX_MONTHS:
        period["error"] = f"Період не може перевищувати {UNPLANNED_MAX_MONTHS} місяці. Показано поточний місяць."
    else:
        period["date_from"] = date_from
        period["date_to"] = date_to
    return period


def get_unplanned_level_class(count):
    if not count:
        return ""
    return f"unplanned-level-{min(count, 3)}"


def build_unplanned_events_context(request):
    today = timezone.localdate()
    period = get_unplanned_period(request, today)
    date_from, date_to = period["date_from"], period["date_to"]
    show_all = request.GET.get("all") == "1"
    daily_mode = (date_from.year, date_from.month) == (date_to.year, date_to.month)

    if daily_mode:
        columns = [
            {"key": day, "label": str(day), "sublabel": ""}
            for day in range(date_from.day, date_to.day + 1)
        ]
    else:
        columns = []
        year, month = date_from.year, date_from.month
        while (year, month) <= (date_to.year, date_to.month):
            columns.append({"key": (year, month), "label": get_month_label_uk(month), "sublabel": str(year)})
            year, month = get_next_month_period(year, month)

    counts = {}
    for machine_id, performed_date in MaintenanceLog.objects.filter(
        maintenance_type__code=UNPLANNED_EVENT_TYPE_CODE,
        performed_date__range=(date_from, date_to),
    ).values_list("machine_id", "performed_date"):
        key = performed_date.day if daily_mode else (performed_date.year, performed_date.month)
        counts[(machine_id, key)] = counts.get((machine_id, key), 0) + 1

    machine_ids_with_events = {machine_id for machine_id, _ in counts}
    machines = Machine.objects.filter(pk__in=machine_ids_with_events)
    if show_all:
        machines = Machine.objects.filter(Q(is_active=True) | Q(pk__in=machine_ids_with_events))
    machines = machines.order_by("name", "inventory_number")

    return_url = request.get_full_path()
    rows = []
    column_totals = [0] * len(columns)
    for index, machine in enumerate(machines, start=1):
        detail_url = reverse("machine_detail", kwargs={"pk": machine.pk}) + "?" + urlencode({"next": return_url})
        cells = []
        for position, column in enumerate(columns):
            count = counts.get((machine.pk, column["key"]), 0)
            column_totals[position] += count
            cells.append({"count": count, "level_class": get_unplanned_level_class(count)})
        rows.append(
            {
                "index": index,
                "machine": machine,
                "detail_url": detail_url,
                "cells": cells,
                "total": sum(cell["count"] for cell in cells),
            }
        )

    return {
        "period": period,
        "period_label": f"{date_from:%d.%m.%Y} — {date_to:%d.%m.%Y}",
        "daily_mode": daily_mode,
        "show_all": show_all,
        "columns": columns,
        "rows": rows,
        "column_totals": column_totals,
        "events_total": sum(column_totals),
        "month_choices": get_month_choices_uk(),
        "year_choices": get_year_choices(today.year),
        "selected_month": date_from.month,
        "selected_year": date_from.year,
        "query_string": request.GET.urlencode(),
    }


def unplanned_events(request):
    return render(
        request,
        "unplanned_events.html",
        build_context("Позапланові події", **build_unplanned_events_context(request)),
    )


def unplanned_events_print(request):
    context = build_unplanned_events_context(request)
    return render(
        request,
        "print_unplanned_events.html",
        build_print_context(f"Позапланові події за {context['period_label']}", **context),
    )


def yearly_schedule(request):
    today = timezone.localdate()
    selected_year = request.GET.get("year", str(today.year))

    try:
        year = int(selected_year)
    except ValueError:
        year = today.year

    machines = list(Machine.objects.filter(is_active=True).order_by("name", "inventory_number"))
    logged_dates = get_logged_repair_dates([machine.pk for machine in machines])
    plans = (
        MaintenancePlan.objects.filter(
            machine__is_active=True,
            planned_date__year=year,
        )
        .exclude(status=MaintenancePlan.Status.CANCELLED)
        .select_related("machine", "maintenance_type")
        .order_by("planned_date", "maintenance_type__code")
    )

    plans_by_machine_month = {}
    for plan in plans:
        plans_by_machine_month.setdefault((plan.machine_id, plan.planned_date.month), []).append(plan)

    yearly_rows = []
    month_choices_uk = get_month_choices_uk()
    for index, machine in enumerate(machines, start=1):
        months = []
        for month_number, month_label in month_choices_uk:
            month_plans = plans_by_machine_month.get((machine.id, month_number), [])
            codes = get_yearly_cell_code(month_plans)
            effective_statuses = [get_effective_plan_status(plan, today) for plan in month_plans]
            status_class = ""
            if any(status == MaintenancePlan.Status.OVERDUE for status in effective_statuses):
                status_class = "schedule-cell-overdue"
            elif any(status == MaintenancePlan.Status.DONE for status in effective_statuses):
                status_class = "schedule-cell-done"

            title = "; ".join(
                f"{plan.maintenance_type.code}: {dict(MaintenancePlan.Status.choices)[get_effective_plan_status(plan, today)]}"
                for plan in month_plans
            )
            months.append(
                {
                    "number": month_number,
                    "label": month_label,
                    "codes": codes,
                    "status_class": status_class,
                    "title": title,
                    "url": reverse("schedule") + f"?year={year}&month={month_number}&machine={machine.pk}",
                }
            )

        yearly_rows.append(
            {
                "index": index,
                "machine": machine,
                "last_repairs": get_last_repair_dates(machine, logged_dates),
                "months": months,
            }
        )

    return render(
        request,
        "yearly_schedule.html",
        build_context(
            "Річний графік ППР",
            selected_year=year,
            year_choices=get_year_choices(today.year),
            month_choices_uk=month_choices_uk,
            yearly_rows=yearly_rows,
        ),
    )


def machine_repair_dates_edit(request):
    today = timezone.localdate()
    try:
        year = int(request.GET.get("year") or request.POST.get("year") or today.year)
    except ValueError:
        year = today.year
    yearly_url = reverse("yearly_schedule") + f"?year={year}"

    queryset = Machine.objects.filter(is_active=True).order_by("name", "inventory_number")
    if request.method == "POST":
        formset = MachineRepairDatesFormSet(request.POST, queryset=queryset, prefix="repairs")
        if formset.is_valid():
            with transaction.atomic():
                saved = formset.save()
            messages.success(request, f"Дати ремонтів збережено (змінено машин: {len(saved)}).")
            return redirect(yearly_url)
    else:
        formset = MachineRepairDatesFormSet(queryset=queryset, prefix="repairs")

    logged_dates = get_logged_repair_dates([form.instance.pk for form in formset])
    rows = [
        {
            "index": index,
            "form": form,
            "cells": [
                (form[field_name], logged_dates.get((form.instance.pk, code)))
                for code, field_name in LAST_REPAIR_FIELDS
            ],
        }
        for index, form in enumerate(formset, start=1)
    ]

    return render(
        request,
        "machine_repair_dates_form.html",
        build_context(
            "Дати останніх ремонтів",
            formset=formset,
            rows=rows,
            selected_year=year,
            back_url=yearly_url,
        ),
    )


def yearly_schedule_print(request):
    today = timezone.localdate()
    selected_year = request.GET.get("year", str(today.year))

    try:
        year = int(selected_year)
    except ValueError:
        year = today.year

    machines = list(Machine.objects.filter(is_active=True).order_by("name", "inventory_number"))
    logged_dates = get_logged_repair_dates([machine.pk for machine in machines])
    plans = (
        MaintenancePlan.objects.filter(machine__is_active=True, planned_date__year=year)
        .exclude(status=MaintenancePlan.Status.CANCELLED)
        .select_related("machine", "maintenance_type")
        .order_by("planned_date", "maintenance_type__code")
    )

    plans_by_machine_month = {}
    for plan in plans:
        plans_by_machine_month.setdefault((plan.machine_id, plan.planned_date.month), []).append(plan)

    yearly_rows = []
    month_choices_uk = get_month_choices_uk()
    for index, machine in enumerate(machines, start=1):
        months = []
        for month_number, month_label in month_choices_uk:
            month_plans = plans_by_machine_month.get((machine.id, month_number), [])
            codes = get_yearly_cell_code(month_plans)
            effective_statuses = [get_effective_plan_status(plan, today) for plan in month_plans]
            status_class = ""
            if any(status == MaintenancePlan.Status.OVERDUE for status in effective_statuses):
                status_class = "schedule-cell-overdue"
            elif any(status == MaintenancePlan.Status.DONE for status in effective_statuses):
                status_class = "schedule-cell-done"

            months.append(
                {
                    "number": month_number,
                    "label": month_label,
                    "codes": codes,
                    "status_class": status_class,
                }
            )

        yearly_rows.append(
            {
                "index": index,
                "machine": machine,
                "last_repairs": get_last_repair_dates(machine, logged_dates),
                "months": months,
            }
        )

    return render(
        request,
        "print_yearly_schedule.html",
        build_print_context(
            f"Річний графік ППР за {year} рік",
            **build_signatories_context(request),
            selected_year=year,
            month_choices_uk=month_choices_uk,
            yearly_rows=yearly_rows,
        ),
    )


def maintenance_plan_list(request):
    today = timezone.localdate()
    selected_year = request.GET.get("year", str(today.year))
    selected_month = request.GET.get("month", str(today.month))
    selected_machine = request.GET.get("machine", "").strip()
    selected_type = request.GET.get("maintenance_type", "").strip()

    plans = MaintenancePlan.objects.select_related("machine", "maintenance_type").order_by(
        "planned_date",
        "machine__name",
        "maintenance_type__code",
    )

    try:
        year = int(selected_year)
        plans = plans.filter(planned_date__year=year)
    except ValueError:
        year = today.year
        plans = plans.filter(planned_date__year=year)

    try:
        month = int(selected_month)
        if 1 <= month <= 12:
            plans = plans.filter(planned_date__month=month)
        else:
            month = today.month
            plans = plans.filter(planned_date__month=month)
    except ValueError:
        month = today.month
        plans = plans.filter(planned_date__month=month)

    if selected_machine:
        plans = plans.filter(machine_id=selected_machine)

    if selected_type:
        plans = plans.filter(maintenance_type_id=selected_type)

    machines = Machine.objects.filter(is_active=True).order_by("name", "inventory_number")
    maintenance_types = MaintenanceType.objects.filter(code__in=ALLOWED_MAINTENANCE_TYPE_CODES).order_by("code", "name")

    plan_rows = [
        {
            "plan": plan,
            "effective_status": dict(MaintenancePlan.Status.choices)[get_effective_plan_status(plan, today)],
        }
        for plan in plans
    ]

    return render(
        request,
        "maintenance_plan_list.html",
        build_context(
            "Планові роботи",
            plan_rows=plan_rows,
            selected_year=year,
            selected_month=month,
            selected_machine=selected_machine,
            selected_type=selected_type,
            month_choices=get_month_choices(),
            year_choices=get_year_choices(today.year),
            machines=machines,
            maintenance_types=maintenance_types,
        ),
    )


def maintenance_plan_bulk_create(request):
    today = timezone.localdate()
    fallback_url = reverse("maintenance_plan_list")
    next_url = get_safe_next_url(request, fallback_url)

    if request.method == "POST":
        formset = MaintenancePlanBulkFormSet(request.POST, prefix="plans")
        if formset.is_valid():
            cleaned_rows = [
                form.cleaned_data
                for form in formset
                if form.cleaned_data and not form.cleaned_data.get("DELETE")
            ]
            existing_keys = {
                (plan.planned_date, plan.machine_id, plan.maintenance_type_id)
                for plan in MaintenancePlan.objects.filter(
                    planned_date__in={row["planned_date"] for row in cleaned_rows},
                    machine_id__in={row["machine"].pk for row in cleaned_rows},
                    maintenance_type_id__in={row["maintenance_type"].pk for row in cleaned_rows},
                ).exclude(status=MaintenancePlan.Status.CANCELLED)
            }

            plans_to_create = []
            skipped_count = 0
            for row in cleaned_rows:
                row_key = (row["planned_date"], row["machine"].pk, row["maintenance_type"].pk)
                if row_key in existing_keys:
                    skipped_count += 1
                    continue
                plans_to_create.append(
                    MaintenancePlan(
                        planned_date=row["planned_date"],
                        machine=row["machine"],
                        maintenance_type=row["maintenance_type"],
                        status=MaintenancePlan.Status.PLANNED,
                    )
                )
                existing_keys.add(row_key)

            if plans_to_create:
                MaintenancePlan.objects.bulk_create(plans_to_create)
                messages.success(
                    request,
                    f"Графік збережено: створено {len(plans_to_create)} запис(ів), пропущено {skipped_count}.",
                )
            else:
                messages.info(request, "Нових позицій графіка не створено. Усі такі записи вже існують.")
            return redirect(next_url)
    else:
        formset = MaintenancePlanBulkFormSet(prefix="plans")

    return render(
        request,
        "maintenance_plan_bulk_form.html",
        build_context(
            "Сформувати графік ППР",
            formset=formset,
            form_title="Сформувати графік ППР по датах",
            back_url=next_url,
            cancel_url=next_url,
            next_url=next_url,
            today=today,
        ),
    )


REPAIR_SEASON_START = (8, 15)
REPAIR_SEASON_END = (9, 15)


def is_repair_season(day):
    return REPAIR_SEASON_START <= (day.month, day.day) <= REPAIR_SEASON_END


def build_plan_series(machine, days, type_sequence, start, end, skip_repair_season, today):
    """Плани для машини на період: числа місяця × місяці, види ТО по черзі циклом.

    Дати, що минули, не враховуються. Ремонтний період і дати, де вже є план, не зсувають
    цикл однаково: ремонтний період цикл не займає, наявний план займає своє місце в циклі.
    """
    candidate_dates = []
    year, month = start
    while (year, month) <= end:
        last_day = calendar.monthrange(year, month)[1]
        candidate_dates.extend(sorted({date(year, month, min(day, last_day)) for day in days}))
        year, month = get_next_month_period(year, month)
    candidate_dates = [planned_date for planned_date in candidate_dates if planned_date >= today]

    existing_codes = {}
    if candidate_dates:
        for planned_date, code in (
            MaintenancePlan.objects.filter(machine=machine, planned_date__in=candidate_dates)
            .exclude(status=MaintenancePlan.Status.CANCELLED)
            .order_by("maintenance_type__code")
            .values_list("planned_date", "maintenance_type__code")
        ):
            existing_codes.setdefault(planned_date, []).append(code)

    rows = []
    position = 0
    for planned_date in candidate_dates:
        if skip_repair_season and is_repair_season(planned_date):
            rows.append({"date": planned_date, "maintenance_type": None, "status": "season", "existing": ""})
            continue
        maintenance_type = type_sequence[position % len(type_sequence)]
        position += 1
        existing = ", ".join(existing_codes.get(planned_date, []))
        rows.append(
            {
                "date": planned_date,
                "maintenance_type": maintenance_type,
                "status": "exists" if existing else "create",
                "existing": existing,
            }
        )
    return rows


def get_plan_series_signature(cleaned_data):
    return "|".join(
        [
            str(cleaned_data["machine"].pk),
            ",".join(str(day) for day in cleaned_data["days"]),
            ",".join(str(maintenance_type.pk) for maintenance_type in cleaned_data["type_sequence"]),
            f"{cleaned_data['start_year']}-{cleaned_data['start_month']}",
            f"{cleaned_data['end_year']}-{cleaned_data['end_month']}",
            "1" if cleaned_data["skip_repair_season"] else "0",
        ]
    )


def maintenance_plan_series_create(request):
    today = timezone.localdate()
    next_url = get_safe_next_url(request, reverse("maintenance_plan_list"))
    rows = None
    signature = ""

    if request.method == "POST":
        form = MaintenancePlanSeriesForm(request.POST, today=today)
        if form.is_valid():
            cleaned = form.cleaned_data
            machine = cleaned["machine"]
            rows = build_plan_series(
                machine,
                cleaned["days"],
                cleaned["type_sequence"],
                (cleaned["start_year"], cleaned["start_month"]),
                (cleaned["end_year"], cleaned["end_month"]),
                cleaned["skip_repair_season"],
                today,
            )
            signature = get_plan_series_signature(cleaned)
            selected_dates = set(request.POST.getlist("selected"))
            for row in rows:
                row["key"] = row["date"].isoformat()
                row["checked"] = row["status"] == "create" and (
                    request.POST.get("action") != "save" or row["key"] in selected_dates
                )

            if request.POST.get("action") == "save":
                if request.POST.get("signature") != signature:
                    messages.warning(request, "Параметри змінено після перегляду. Перевірте список ще раз і збережіть.")
                    for row in rows:
                        row["checked"] = row["status"] == "create"
                else:
                    plans_to_create = [
                        MaintenancePlan(
                            machine=machine,
                            maintenance_type=row["maintenance_type"],
                            planned_date=row["date"],
                            status=MaintenancePlan.Status.PLANNED,
                        )
                        for row in rows
                        if row["checked"]
                    ]
                    if not plans_to_create:
                        messages.info(request, "Не вибрано жодної дати. Нічого не збережено.")
                    else:
                        with transaction.atomic():
                            MaintenancePlan.objects.bulk_create(plans_to_create)
                        first_date = plans_to_create[0].planned_date
                        last_date = plans_to_create[-1].planned_date
                        messages.success(
                            request,
                            f"«{machine.name}»: до графіків ТО додано планів — {len(plans_to_create)} "
                            f"({first_date:%d.%m.%Y} — {last_date:%d.%m.%Y}).",
                        )
                        return redirect(next_url)
    else:
        initial = {
            "start_month": today.month,
            "start_year": today.year,
            "end_month": 12,
            "end_year": today.year,
            "skip_repair_season": True,
        }
        machine_id = request.GET.get("machine", "")
        if machine_id.isdigit() and Machine.objects.filter(pk=machine_id, is_active=True).exists():
            initial["machine"] = int(machine_id)
        form = MaintenancePlanSeriesForm(initial=initial, today=today)

    summary = None
    if rows is not None:
        summary = {
            "create": sum(1 for row in rows if row["status"] == "create"),
            "exists": sum(1 for row in rows if row["status"] == "exists"),
            "season": sum(1 for row in rows if row["status"] == "season"),
        }

    return render(
        request,
        "maintenance_plan_series_form.html",
        build_context(
            "Додати обладнання до графіків ТО",
            form=form,
            rows=rows,
            summary=summary,
            signature=signature,
            next_url=next_url,
            back_url=next_url,
            type_codes=ALLOWED_MAINTENANCE_TYPE_CODES,
        ),
    )


def maintenance_plan_create(request):
    fallback_url = reverse("maintenance_plan_list")
    next_url = get_safe_next_url(request, fallback_url)

    if request.method == "POST":
        form = MaintenancePlanForm(request.POST)
        if form.is_valid():
            form.save()
            return redirect(next_url)
    else:
        initial = {"status": MaintenancePlan.Status.PLANNED}
        machine_id = request.GET.get("machine", "").strip()
        planned_date = request.GET.get("planned_date", "").strip()
        if machine_id:
            initial["machine"] = machine_id
        if planned_date:
            initial["planned_date"] = planned_date
        form = MaintenancePlanForm(initial=initial)

    existing_plans = []
    machine_for_day = form["machine"].value()
    planned_date_for_day = form["planned_date"].value()
    if machine_for_day and planned_date_for_day:
        existing_plans = list(
            MaintenancePlan.objects.filter(machine_id=machine_for_day, planned_date=planned_date_for_day)
            .exclude(status=MaintenancePlan.Status.CANCELLED)
            .select_related("maintenance_type")
            .order_by("maintenance_type__code")
        )

    return render(
        request,
        "maintenance_plan_form.html",
        build_context(
            "Створити планову роботу",
            form=form,
            form_title="Створити планову роботу",
            back_url=next_url,
            cancel_url=next_url,
            next_url=next_url,
            existing_plans=existing_plans,
        ),
    )


def maintenance_plan_update(request, pk):
    maintenance_plan = get_object_or_404(MaintenancePlan, pk=pk)

    if request.method == "POST":
        form = MaintenancePlanForm(request.POST, instance=maintenance_plan)
        if form.is_valid():
            form.save()
            return redirect("maintenance_plan_list")
    else:
        form = MaintenancePlanForm(instance=maintenance_plan)

    return render(
        request,
        "maintenance_plan_form.html",
        build_context(
            "Редагувати планову роботу",
            maintenance_plan=maintenance_plan,
            form=form,
            form_title="Редагувати планову роботу",
            back_url=reverse("maintenance_plan_list"),
            cancel_url=reverse("maintenance_plan_list"),
        ),
    )


def maintenance_plan_cancel(request, pk):
    maintenance_plan = get_object_or_404(MaintenancePlan, pk=pk)
    next_url = get_safe_next_url(request, reverse("maintenance_plan_list"))

    if request.method == "POST":
        maintenance_plan.status = MaintenancePlan.Status.CANCELLED
        maintenance_plan.save(update_fields=["status"])
        return redirect(next_url)

    return render(
        request,
        "maintenance_plan_cancel_confirm.html",
        build_context(
            "Скасувати планову роботу",
            maintenance_plan=maintenance_plan,
            back_url=next_url,
            cancel_url=next_url,
            next_url=next_url,
        ),
    )


def parts(request):
    search_query = request.GET.get("q", "").strip()
    selected_machine = request.GET.get("machine", "").strip()

    return render(
        request,
        "parts.html",
        build_context(
            "Запчастини",
            **build_parts_list_context(search_query, selected_machine),
        ),
    )


def part_create(request):
    next_url = request.GET.get("next") or request.POST.get("next") or reverse("parts")

    if request.method == "POST":
        form = PartForm(request.POST)
        mapping_formset = PartAnalyticalMappingFormSet(request.POST, prefix="analytical_mappings")
        if form.is_valid():
            has_analytical_mapping = form.cleaned_data.get("has_analytical_mapping")
            if not has_analytical_mapping or mapping_formset.is_valid():
                with transaction.atomic():
                    part = form.save()
                    if has_analytical_mapping:
                        mapping_formset.instance = part
                        mapping_formset.save()
                return redirect(next_url)
    else:
        form = PartForm()
        mapping_formset = PartAnalyticalMappingFormSet(prefix="analytical_mappings")

    if request.method == "POST" and "mapping_formset" not in locals():
        mapping_formset = PartAnalyticalMappingFormSet(request.POST, prefix="analytical_mappings")

    return render(
        request,
        "part_form.html",
        build_context(
            "Створити запчастину",
            form=form,
            mapping_formset=mapping_formset,
            form_title="Створити запчастину",
            back_url=next_url,
            cancel_url=next_url,
            next_url=next_url,
        ),
    )


def part_update(request, pk):
    part = get_object_or_404(Part, pk=pk)
    next_url = get_safe_next_url(request, reverse("parts"))

    if request.method == "POST":
        form = PartForm(request.POST, instance=part)
        mapping_formset = PartAnalyticalMappingFormSet(
            request.POST,
            instance=part,
            prefix="analytical_mappings",
        )
        if form.is_valid():
            has_analytical_mapping = form.cleaned_data.get("has_analytical_mapping")
            if not has_analytical_mapping or mapping_formset.is_valid():
                with transaction.atomic():
                    part = form.save()
                    if has_analytical_mapping:
                        mapping_formset.save()
                    else:
                        part.analytical_mappings.all().delete()
                return redirect(next_url)
    else:
        form = PartForm(instance=part)
        mapping_formset = PartAnalyticalMappingFormSet(
            instance=part,
            prefix="analytical_mappings",
        )

    if request.method == "POST" and "mapping_formset" not in locals():
        mapping_formset = PartAnalyticalMappingFormSet(
            request.POST,
            instance=part,
            prefix="analytical_mappings",
        )

    return render(
        request,
        "part_form.html",
        build_context(
            "Редагувати запчастину",
            part=part,
            form=form,
            mapping_formset=mapping_formset,
            form_title="Редагувати запчастину",
            back_url=next_url,
            cancel_url=next_url,
            next_url=next_url,
        ),
    )


def part_delete(request, pk):
    part = get_object_or_404(Part, pk=pk)
    next_url = get_safe_next_url(request, reverse("parts"))
    blockers = get_part_delete_blockers(part)

    if request.method == "POST":
        if blockers:
            messages.error(
                request,
                "Запчастину неможливо видалити, оскільки вона використовується в обладнанні, "
                "історії робіт або аналітичних відповідностях."
            )
            return redirect(next_url)

        part.delete()
        messages.success(request, f"Запчастину «{part.name}» видалено.")
        return redirect(next_url)

    return render(
        request,
        "part_delete_confirm.html",
        build_context(
            "Видалити запчастину",
            part=part,
            blockers=blockers,
            back_url=next_url,
            cancel_url=next_url,
            next_url=next_url,
        ),
    )


def parts_print(request):
    search_query = request.GET.get("q", "").strip()
    selected_machine = request.GET.get("machine", "").strip()
    return render(
        request,
        "print_parts.html",
        build_print_context(
            "Загальний перелік запчастин",
            **build_parts_list_context(search_query, selected_machine),
        ),
    )


def build_parts_workbook(part_rows, subtitle):
    # Імпорт тут, щоб відсутній openpyxl не ламав увесь застосунок, а лише експорт.
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font

    headers = [
        "№",
        "Назва запчастини / агрегату",
        "Опис",
        "Конструктивна кількість",
        "Одиниця виміру",
        "Де використовується",
    ]
    header_row = 3

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Запчастини"
    sheet.cell(row=1, column=1, value="Загальний перелік запчастин").font = Font(bold=True, size=14)
    sheet.cell(row=2, column=1, value=subtitle)
    for column, header in enumerate(headers, start=1):
        cell = sheet.cell(row=header_row, column=column, value=header)
        cell.font = Font(bold=True)
        cell.alignment = Alignment(vertical="center", wrap_text=True)

    for row in part_rows:
        sheet.append(
            [
                row["index"],
                row["part"].name,
                row["part"].description,
                row["total_quantity"],
                row["part"].unit,
                ", ".join(machine.name for machine in row["machines"]),
            ]
        )

    last_row = sheet.max_row
    sheet.auto_filter.ref = f"A{header_row}:F{max(last_row, header_row)}"
    sheet.freeze_panes = f"A{header_row + 1}"

    max_widths = [6, 50, 50, 16, 14, 60]
    for column, max_width in enumerate(max_widths, start=1):
        letter = sheet.cell(row=header_row, column=column).column_letter
        values = [sheet.cell(row=row_number, column=column).value for row_number in range(header_row, last_row + 1)]
        longest = max((len(str(value)) for value in values if value is not None), default=0)
        sheet.column_dimensions[letter].width = min(max(longest + 2, 8), max_width)
        for row_number in range(header_row + 1, last_row + 1):
            sheet.cell(row=row_number, column=column).alignment = Alignment(vertical="top", wrap_text=True)

    return workbook


@require_POST
def parts_export_xlsx(request):
    search_query = request.POST.get("q", "").strip()
    selected_machine = request.POST.get("machine", "").strip()
    part_ids = None
    raw_part_ids = request.POST.getlist("part_ids")
    if raw_part_ids:
        part_ids = parse_id_list(raw_part_ids)

    context = build_parts_list_context(search_query, selected_machine, part_ids)
    # Вибрані позиції мають існувати й входити в поточний відфільтрований список.
    if part_ids is not None and len(context["part_rows"]) != len(part_ids):
        raise Http404("Запчастину не знайдено в поточному переліку.")

    now = timezone.localtime()
    subtitle_parts = [f"Сформовано: {now:%d.%m.%Y %H:%M}"]
    if search_query:
        subtitle_parts.append(f"Пошук: «{search_query}»")
    if selected_machine:
        machine = next((m for m in context["machines"] if str(m.pk) == selected_machine), None)
        if machine:
            subtitle_parts.append(f"Обладнання: {machine.name}")
    if part_ids is not None:
        subtitle_parts.append(f"Вибрано позицій: {len(part_ids)}")

    workbook = build_parts_workbook(context["part_rows"], "; ".join(subtitle_parts))
    response = HttpResponse(
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    response["Content-Disposition"] = f'attachment; filename="spare_parts_{now:%Y-%m-%d_%H%M}.xlsx"'
    workbook.save(response)
    return response


SEASON_START = (9, 15)  # Сезон: з 15 вересня по 14 вересня наступного року.
STATS_REPAIR_CODES = ("Ремонт", "КР", "СР", "ПР")


def get_season_start_year(day):
    return day.year if (day.month, day.day) >= SEASON_START else day.year - 1


def get_season_range(start_year):
    return date(start_year, *SEASON_START), date(start_year + 1, *SEASON_START) - timedelta(days=1)


def get_person_stats_period(request, today):
    """Період статистики з GET: дати від/до, календарний рік або сезон; за замовчуванням поточний сезон."""
    current_season = get_season_start_year(today)
    date_from_raw = request.GET.get("date_from", "").strip()
    date_to_raw = request.GET.get("date_to", "").strip()
    year_raw = request.GET.get("year", "").strip()
    season_raw = request.GET.get("season", "").strip()
    error = ""
    try:
        if date_from_raw or date_to_raw:
            date_from, date_to = date.fromisoformat(date_from_raw), date.fromisoformat(date_to_raw)
            if date_from > date_to:
                raise ValueError("«Дата від» не може бути пізнішою за «Дата до».")
            return {"mode": "custom", "date_from": date_from, "date_to": date_to, "season": None, "year": None, "error": ""}
        if year_raw:
            year = int(year_raw)
            return {"mode": "year", "date_from": date(year, 1, 1), "date_to": date(year, 12, 31), "season": None, "year": year, "error": ""}
        if season_raw:
            current_season = int(season_raw)
            get_season_range(current_season)
    except ValueError as exc:
        error = str(exc) if "Дата" in str(exc) else "Некоректний період."
        error += " Показано поточний сезон."
        current_season = get_season_start_year(today)
    date_from, date_to = get_season_range(current_season)
    return {"mode": "season", "date_from": date_from, "date_to": date_to, "season": current_season, "year": None, "error": error}


def build_person_stats_context(request):
    today = timezone.localdate()
    period = get_person_stats_period(request, today)
    date_from, date_to = period["date_from"], period["date_to"]

    stats = {}
    for person_id, machine_id, code in MaintenanceLogExecutor.objects.filter(
        maintenance_log__performed_date__range=(date_from, date_to)
    ).values_list("person_id", "maintenance_log__machine_id", "maintenance_log__maintenance_type__code"):
        person_stats = stats.setdefault(person_id, {"machines": set(), "repairs": 0, "maintenance": 0, "total": 0})
        person_stats["machines"].add(machine_id)
        person_stats["total"] += 1
        if code in STATS_REPAIR_CODES:
            person_stats["repairs"] += 1
        else:
            person_stats["maintenance"] += 1

    persons = Person.objects.filter(Q(is_active=True) | Q(pk__in=stats.keys())).order_by("full_name")
    rows = []
    excluded = []
    for person in persons:
        if person.exclude_from_stats:
            excluded.append(person)
            continue
        person_stats = stats.get(person.pk, {"machines": set(), "repairs": 0, "maintenance": 0, "total": 0})
        rows.append(
            {
                "person": person,
                "machines": len(person_stats["machines"]),
                "repairs": person_stats["repairs"],
                "maintenance": person_stats["maintenance"],
                "total": person_stats["total"],
            }
        )

    first_log_date = MaintenanceLog.objects.order_by("performed_date").values_list("performed_date", flat=True).first() or today
    first_season = min(get_season_start_year(first_log_date), get_season_start_year(today))
    season_choices = []
    for start_year in range(get_season_start_year(today) + 1, first_season - 1, -1):
        season_from, season_to = get_season_range(start_year)
        season_choices.append((start_year, f"{start_year}/{start_year + 1} ({season_from:%d.%m.%Y} — {season_to:%d.%m.%Y})"))
    year_choices = list(range(today.year + 1, min(first_log_date.year, today.year) - 1, -1))

    if period["mode"] == "season":
        period_title = f"сезон {period['season']}/{period['season'] + 1}"
    elif period["mode"] == "year":
        period_title = f"{period['year']} рік"
    else:
        period_title = "період"

    return {
        "period": period,
        "period_title": period_title,
        "period_label": f"{date_from:%d.%m.%Y} — {date_to:%d.%m.%Y}",
        "rows": rows,
        "excluded_persons": excluded,
        "season_choices": season_choices,
        "year_choices": year_choices,
        "query_string": request.GET.urlencode(),
        "inactive_count": Person.objects.filter(is_active=False).count(),
    }


def references(request):
    return render(
        request,
        "references.html",
        build_context("Відповідальні особи", **build_person_stats_context(request)),
    )


def references_print(request):
    context = build_person_stats_context(request)
    return render(
        request,
        "print_references.html",
        build_print_context(
            f"Роботи виконавців ТО та ремонтів — {context['period_title']} ({context['period_label']})",
            **context,
        ),
    )


def get_position_options():
    return sorted(
        {position for position in Person.objects.exclude(position="").values_list("position", flat=True)},
        key=str.casefold,
    )


def inactive_persons(request):
    persons = Person.objects.filter(is_active=False).order_by("full_name")

    return render(
        request,
        "inactive_persons.html",
        build_context(
            "Неактивні особи",
            persons=persons,
        ),
    )


def person_create(request):
    if request.method == "POST":
        form = PersonForm(request.POST)
        if form.is_valid():
            person = form.save()
            return redirect("references")
    else:
        form = PersonForm(initial={"is_active": True})

    return render(
        request,
        "person_form.html",
        build_context(
            "Додати особу",
            form=form,
            position_options=get_position_options(),
            form_title="Додати особу",
            back_url=reverse("references"),
            cancel_url=reverse("references"),
        ),
    )


def person_update(request, pk):
    person = get_object_or_404(Person, pk=pk)

    if request.method == "POST":
        form = PersonForm(request.POST, instance=person)
        if form.is_valid():
            form.save()
            return redirect("references")
    else:
        form = PersonForm(instance=person)

    return render(
        request,
        "person_form.html",
        build_context(
            "Редагувати особу",
            person=person,
            form=form,
            position_options=get_position_options(),
            form_title="Редагувати особу",
            back_url=reverse("references"),
            cancel_url=reverse("references"),
        ),
    )


def person_deactivate(request, pk):
    person = get_object_or_404(Person, pk=pk)

    if request.method == "POST":
        person.is_active = False
        person.save(update_fields=["is_active"])
        messages.success(request, "Особу деактивовано")
        return redirect("references")

    return render(
        request,
        "person_deactivate_confirm.html",
        build_context(
            "Деактивувати особу",
            person=person,
            back_url=reverse("references"),
            cancel_url=reverse("references"),
        ),
    )


def person_restore(request, pk):
    person = get_object_or_404(Person, pk=pk, is_active=False)

    if request.method == "POST":
        person.is_active = True
        person.save(update_fields=["is_active"])
        messages.success(request, "Особу відновлено")
        return redirect("inactive_persons")

    return render(
        request,
        "person_restore_confirm.html",
        build_context(
            "Відновити особу",
            person=person,
            back_url=reverse("inactive_persons"),
            cancel_url=reverse("inactive_persons"),
        ),
    )
