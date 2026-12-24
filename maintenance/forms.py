import re
from datetime import date

from django import forms
from django.db.models import Q
from django.forms import BaseFormSet, BaseInlineFormSet, formset_factory, inlineformset_factory
from django.db.utils import OperationalError, ProgrammingError

from .models import (
    ALLOWED_MAINTENANCE_TYPE_CODES,
    Machine,
    MachinePart,
    MachineSpec,
    MaintenanceLog,
    MaintenanceLogPartUsage,
    MaintenancePlan,
    MaintenanceType,
    Part,
    PartAnalyticalMapping,
    Person,
    PrintSignatories,
)


MAINTENANCE_LOG_TYPE_CODES = (*ALLOWED_MAINTENANCE_TYPE_CODES, "Ремонт")


def get_part_choice_label(part):
    label = f"{part.name} (#{part.pk}, {part.unit})"
    if part.description:
        label = f"{label} — {part.description}"
    return label


class PartModelChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        return get_part_choice_label(obj)


def ensure_repair_maintenance_type():
    try:
        MaintenanceType.objects.get_or_create(
            code="Ремонт",
            defaults={
                "name": "Ремонт",
                "description": "Позапланові або ремонтні роботи без прив'язки до плану ТО.",
            },
        )
    except (OperationalError, ProgrammingError):
        # У read-only середовищі не блокуємо рендер форми.
        pass


class MonthYearField(forms.CharField):
    """Місяць і рік у форматі ММ.РРРР; у базі зберігається перше число місяця."""

    error_message = "Вкажіть місяць і рік у форматі ММ.РРРР, наприклад 08.2022."

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("required", False)
        kwargs.setdefault("help_text", "Формат ММ.РРРР, наприклад 08.2022")
        super().__init__(*args, **kwargs)
        self.widget.attrs.update({"placeholder": "ММ.РРРР", "maxlength": "7"})

    def prepare_value(self, value):
        if isinstance(value, date):
            return value.strftime("%m.%Y")
        return value

    def to_python(self, value):
        value = super().to_python(value)
        if not value:
            return None
        match = re.fullmatch(r"(\d{1,2})\.(\d{4})", value)
        if not match:
            raise forms.ValidationError(self.error_message)
        month, year = int(match.group(1)), int(match.group(2))
        if not 1 <= month <= 12 or not 1950 <= year <= 2100:
            raise forms.ValidationError(self.error_message)
        return date(year, month, 1)


class BootstrapMixin:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            widget = field.widget
            if isinstance(widget, forms.CheckboxInput):
                widget.attrs["class"] = "form-check-input"
            else:
                widget.attrs["class"] = "form-control"


class PartsUsageReportForm(BootstrapMixin, forms.Form):
    date_from = forms.DateField(
        label="Дата від",
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    date_to = forms.DateField(
        label="Дата до",
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )

    def clean(self):
        cleaned_data = super().clean()
        date_from = cleaned_data.get("date_from")
        date_to = cleaned_data.get("date_to")
        if date_from and date_to and date_from > date_to:
            raise forms.ValidationError("«Дата від» не може бути пізнішою за «Дата до».")
        return cleaned_data


class MachineForm(BootstrapMixin, forms.ModelForm):
    last_capital_repair = MonthYearField(label="Останній капітальний ремонт")
    last_medium_repair = MonthYearField(label="Останній середній ремонт")
    last_current_repair = MonthYearField(label="Останній поточний ремонт")

    class Meta:
        model = Machine
        fields = [
            "name",
            "technological_number",
            "inventory_number",
            "brand",
            "location",
            "length",
            "height",
            "last_capital_repair",
            "last_medium_repair",
            "last_current_repair",
            "description",
            "is_active",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4}),
        }

    def clean(self):
        cleaned_data = super().clean()
        name = (cleaned_data.get("name") or "").strip()
        technological_number = (cleaned_data.get("technological_number") or "").strip()
        if name and cleaned_data.get("is_active"):
            # Порівняння в Python: SQLite не враховує регістр кирилиці в iexact.
            duplicates = Machine.objects.filter(is_active=True)
            if self.instance.pk:
                duplicates = duplicates.exclude(pk=self.instance.pk)
            key = (name.casefold(), technological_number.casefold())
            if any(
                (machine_name.strip().casefold(), (machine_tech or "").strip().casefold()) == key
                for machine_name, machine_tech in duplicates.values_list("name", "technological_number")
            ):
                raise forms.ValidationError(
                    f"Активна машина «{name}»"
                    + (f" з технологічним номером «{technological_number}»" if technological_number else " без технологічного номера")
                    + " уже є у списку обладнання. Повторно її не створено."
                )
        return cleaned_data


class MachineRepairDatesForm(BootstrapMixin, forms.ModelForm):
    last_capital_repair = MonthYearField(label="Кап. ремонт", help_text="")
    last_medium_repair = MonthYearField(label="Середній ремонт", help_text="")
    last_current_repair = MonthYearField(label="Поточний ремонт", help_text="")

    class Meta:
        model = Machine
        fields = ["last_capital_repair", "last_medium_repair", "last_current_repair"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs["class"] += " form-control-sm repair-date-input"


MachineRepairDatesFormSet = forms.modelformset_factory(Machine, form=MachineRepairDatesForm, extra=0)


class MachineSpecForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = MachineSpec
        fields = [
            "shift_maintenance_description",
            "to1_description",
            "to2_description",
            "to3_description",
        ]
        widgets = {
            "shift_maintenance_description": forms.Textarea(attrs={"rows": 3}),
            "to1_description": forms.Textarea(attrs={"rows": 3}),
            "to2_description": forms.Textarea(attrs={"rows": 3}),
            "to3_description": forms.Textarea(attrs={"rows": 3}),
        }


class MachinePartForm(BootstrapMixin, forms.ModelForm):
    part = PartModelChoiceField(
        label="Запчастина",
        queryset=Part.objects.none(),
        empty_label="Оберіть запчастину",
    )

    class Meta:
        model = MachinePart
        fields = ["part", "quantity"]

    def __init__(self, *args, machine=None, **kwargs):
        self.machine = machine
        super().__init__(*args, **kwargs)
        self.fields["part"].queryset = Part.objects.order_by("name", "unit", "pk")

        if self.machine is not None:
            self.fields["part"].queryset = self.fields["part"].queryset.exclude(
                machine_parts__machine=self.machine
            )
        self.fields["part"].queryset = self.fields["part"].queryset.distinct()

    def clean(self):
        cleaned_data = super().clean()
        part = cleaned_data.get("part")

        if self.machine and part and self.machine.machine_parts.filter(part=part).exists():
            self.add_error("part", "Ця запчастина вже додана до машини.")

        return cleaned_data


class PartForm(BootstrapMixin, forms.ModelForm):
    has_analytical_mapping = forms.BooleanField(
        label="Аналог / комплект",
        required=False,
    )

    class Meta:
        model = Part
        fields = ["name", "unit", "description"]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 4}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk and not self.is_bound:
            self.fields["has_analytical_mapping"].initial = self.instance.analytical_mappings.exists()

    def clean(self):
        cleaned_data = super().clean()
        name = (cleaned_data.get("name") or "").strip()
        unit = (cleaned_data.get("unit") or "").strip()
        description = (cleaned_data.get("description") or "").strip()
        cleaned_data["name"] = name
        cleaned_data["unit"] = unit
        cleaned_data["description"] = description

        if not name or not unit:
            return cleaned_data

        duplicate_parts = Part.objects.all()
        if self.instance.pk:
            duplicate_parts = duplicate_parts.exclude(pk=self.instance.pk)

        for part in duplicate_parts:
            if (
                part.name.strip().casefold() == name.casefold()
                and part.unit.strip().casefold() == unit.casefold()
                and (part.description or "").strip().casefold() == description.casefold()
            ):
                raise forms.ValidationError("Така запчастина вже існує.")

        return cleaned_data


class PersonForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = Person
        fields = ["full_name", "position", "exclude_from_stats", "is_active"]
        widgets = {
            "position": forms.TextInput(attrs={"list": "person-position-options", "autocomplete": "off"}),
        }


class MonthlyScheduleTransferForm(BootstrapMixin, forms.Form):
    source_month = forms.TypedChoiceField(label="На основі місяця", coerce=int)
    source_year = forms.IntegerField(label="Рік джерела", min_value=2000, max_value=2100)
    target_month = forms.TypedChoiceField(label="Сформувати на місяць", coerce=int)
    target_year = forms.IntegerField(label="Рік цільового місяця", min_value=2000, max_value=2100)

    def __init__(self, *args, month_choices=None, **kwargs):
        super().__init__(*args, **kwargs)
        choices = month_choices or []
        self.fields["source_month"].choices = choices
        self.fields["target_month"].choices = choices

    def clean(self):
        cleaned_data = super().clean()
        source_year = cleaned_data.get("source_year")
        source_month = cleaned_data.get("source_month")
        target_year = cleaned_data.get("target_year")
        target_month = cleaned_data.get("target_month")

        if None in {source_year, source_month, target_year, target_month}:
            return cleaned_data

        if (source_year, source_month) >= (target_year, target_month):
            raise forms.ValidationError(
                "Місяць, на основі якого формуються події, повинен передувати цільовому місяцю."
            )

        return cleaned_data


class ExecutorsField(forms.ModelMultipleChoiceField):
    """Кілька однакових <select name="executors">: порожні рядки ігноруються."""

    def clean(self, value):
        return super().clean([item for item in (value or []) if str(item).strip()])


class MaintenanceLogForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = MaintenanceLog
        fields = [
            "performed_date",
            "maintenance_type",
            "work_description",
            "responsible_person",
            "related_plan",
        ]
        widgets = {
            "performed_date": forms.DateInput(
                format="%Y-%m-%d",
                attrs={
                    "type": "date",
                },
            ),
            "work_description": forms.Textarea(attrs={"rows": 4}),
        }

    performed_date = forms.DateField(
        label="Дата виконання",
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(
            format="%Y-%m-%d",
            attrs={
                "type": "date",
            },
        ),
    )

    executors = ExecutorsField(
        label="Виконавці",
        queryset=Person.objects.none(),
        error_messages={"required": "Вкажіть хоча б одного виконавця."},
    )

    def __init__(self, *args, machine=None, selected_plan=None, **kwargs):
        self.machine = machine
        super().__init__(*args, **kwargs)
        self.fields["responsible_person"].queryset = Person.objects.filter(is_active=True).order_by("full_name")
        # Виконавці вже збереженого запису лишаються у виборі, навіть якщо особу деактивовано.
        current_executor_ids = []
        if self.instance.pk:
            current_executor_ids = list(self.instance.executors.values_list("pk", flat=True))
            self.initial.setdefault("executors", current_executor_ids)
        self.fields["executors"].queryset = Person.objects.filter(
            Q(is_active=True) | Q(pk__in=current_executor_ids)
        ).order_by("full_name")
        self.order_fields(
            ["performed_date", "maintenance_type", "work_description", "responsible_person", "executors", "related_plan"]
        )
        ensure_repair_maintenance_type()
        self.fields["maintenance_type"].queryset = MaintenanceType.objects.filter(
            code__in=MAINTENANCE_LOG_TYPE_CODES
        ).order_by("code", "name")
        self.fields["related_plan"].required = False
        self.fields["related_plan"].empty_label = "Позапланові роботи"

        active_plan_queryset = MaintenancePlan.objects.none()
        if self.machine is not None:
            available_plans = ~Q(status__in=[MaintenancePlan.Status.DONE, MaintenancePlan.Status.CANCELLED])
            if self.instance.related_plan_id:
                available_plans |= Q(pk=self.instance.related_plan_id)
            if selected_plan:
                available_plans |= Q(pk=selected_plan.pk)
            active_plan_queryset = (
                MaintenancePlan.objects.filter(machine=self.machine)
                .filter(available_plans)
                .select_related("maintenance_type")
                .order_by("planned_date", "maintenance_type__code")
            )
        self.fields["related_plan"].queryset = active_plan_queryset

    def executor_rows(self):
        """Значення для рядків «Виконавець» у шаблоні: вибрані особи або один порожній рядок."""
        values = self["executors"].value() or []
        if not isinstance(values, (list, tuple)):
            values = [values]
        values = [str(value) for value in values if str(value)]
        return values or [""]

    def executor_choices(self):
        return [(str(person.pk), person.full_name) for person in self.fields["executors"].queryset]

    def save_executors(self, maintenance_log):
        maintenance_log.executors.set(self.cleaned_data["executors"])

    def clean(self):
        cleaned_data = super().clean()
        related_plan = cleaned_data.get("related_plan")
        maintenance_type = cleaned_data.get("maintenance_type")

        if related_plan and self.machine and related_plan.machine_id != self.machine.id:
            self.add_error("related_plan", "Можна обрати лише планову роботу для цієї машини.")

        if related_plan and maintenance_type and related_plan.maintenance_type_id != maintenance_type.id:
            self.add_error("maintenance_type", "Вид ТО має збігатися з обраною плановою роботою.")

        return cleaned_data


class MaintenanceLogPartUsageForm(BootstrapMixin, forms.ModelForm):
    part = PartModelChoiceField(
        label="Запчастина або матеріал",
        queryset=Part.objects.none(),
        empty_label="Оберіть запчастину або матеріал",
        required=False,
    )

    class Meta:
        model = MaintenanceLogPartUsage
        fields = ["part", "quantity"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["part"].queryset = Part.objects.order_by("name", "unit", "pk").distinct()
        self.fields["quantity"].widget.attrs["step"] = "0.001"
        self.fields["quantity"].widget.attrs["min"] = "0.001"

    def clean_quantity(self):
        quantity = self.cleaned_data.get("quantity")
        if quantity is not None and quantity <= 0:
            raise forms.ValidationError("Кількість повинна бути більшою за 0.")
        return quantity


class BaseMaintenanceLogPartUsageFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return

        seen_part_ids = set()
        for form in self.forms:
            if not hasattr(form, "cleaned_data"):
                continue
            if form.cleaned_data.get("DELETE"):
                continue

            part = form.cleaned_data.get("part")
            quantity = form.cleaned_data.get("quantity")

            if not part and quantity in (None, ""):
                continue

            if not part or quantity in (None, ""):
                raise forms.ValidationError("Для кожного рядка потрібно обрати позицію та вказати кількість.")

            if part.pk in seen_part_ids:
                raise forms.ValidationError("Одна й та сама запчастина або матеріал не може повторюватися в одному записі.")
            seen_part_ids.add(part.pk)


MaintenanceLogPartUsageFormSet = inlineformset_factory(
    MaintenanceLog,
    MaintenanceLogPartUsage,
    form=MaintenanceLogPartUsageForm,
    formset=BaseMaintenanceLogPartUsageFormSet,
    extra=3,
    can_delete=True,
)


class PartAnalyticalMappingForm(BootstrapMixin, forms.ModelForm):
    target_part = PartModelChoiceField(
        label="Запчастина",
        queryset=Part.objects.none(),
        empty_label="Оберіть запчастину",
        required=False,
    )

    class Meta:
        model = PartAnalyticalMapping
        fields = ["target_part", "quantity_factor"]

    def __init__(self, *args, source_part=None, **kwargs):
        self.source_part = source_part
        super().__init__(*args, **kwargs)
        queryset = Part.objects.order_by("name", "unit", "pk")
        if self.source_part and self.source_part.pk:
            queryset = queryset.exclude(pk=self.source_part.pk)
        self.fields["target_part"].queryset = queryset.distinct()
        self.fields["quantity_factor"].widget.attrs["step"] = "0.001"
        self.fields["quantity_factor"].widget.attrs["min"] = "0.001"

    def clean_quantity_factor(self):
        quantity_factor = self.cleaned_data.get("quantity_factor")
        if quantity_factor is not None and quantity_factor <= 0:
            raise forms.ValidationError("Кількість повинна бути більшою за 0.")
        return quantity_factor


class BasePartAnalyticalMappingFormSet(BaseInlineFormSet):
    def get_form_kwargs(self, index):
        kwargs = super().get_form_kwargs(index)
        kwargs["source_part"] = self.instance
        return kwargs

    def clean(self):
        super().clean()
        if any(self.errors):
            return

        seen_target_ids = set()
        active_mapping_count = 0
        for form in self.forms:
            if not hasattr(form, "cleaned_data"):
                continue
            if form.cleaned_data.get("DELETE"):
                continue

            target_part = form.cleaned_data.get("target_part")
            quantity_factor = form.cleaned_data.get("quantity_factor")

            if not target_part and quantity_factor in (None, ""):
                continue

            if not target_part or quantity_factor in (None, ""):
                raise forms.ValidationError("Для кожної відповідності потрібно обрати запчастину та вказати кількість.")

            active_mapping_count += 1

            if self.instance.pk and target_part.pk == self.instance.pk:
                raise forms.ValidationError("Запчастина не може бути аналітичною відповідністю сама до себе.")

            if target_part.pk in seen_target_ids:
                raise forms.ValidationError("Одна й та сама запчастина не може повторюватися в аналітичній відповідності.")
            seen_target_ids.add(target_part.pk)

            if (
                self.instance.pk
                and PartAnalyticalMapping.objects.filter(
                    source_part=target_part,
                    target_part=self.instance,
                )
                .exclude(pk=form.instance.pk)
                .exists()
            ):
                raise forms.ValidationError(
                    f"Некоректна циклічна відповідність: «{target_part.name}» уже зараховується до цієї запчастини."
                )

        if active_mapping_count == 0:
            raise forms.ValidationError("Для аналога або комплекту потрібно додати хоча б одну аналітичну відповідність.")


PartAnalyticalMappingFormSet = inlineformset_factory(
    Part,
    PartAnalyticalMapping,
    fk_name="source_part",
    form=PartAnalyticalMappingForm,
    formset=BasePartAnalyticalMappingFormSet,
    extra=1,
    can_delete=True,
)


class MaintenancePlanBulkRowForm(BootstrapMixin, forms.Form):
    planned_date = forms.DateField(
        label="Дата",
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
    )
    machine = forms.ModelChoiceField(
        label="Обладнання",
        queryset=Machine.objects.none(),
        empty_label="Оберіть обладнання",
    )
    maintenance_type = forms.ModelChoiceField(
        label="Вид робіт / тип ТО",
        queryset=MaintenanceType.objects.none(),
        empty_label="Оберіть вид робіт",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["machine"].queryset = Machine.objects.filter(is_active=True).order_by("name", "inventory_number")
        self.fields["maintenance_type"].queryset = MaintenanceType.objects.filter(
            code__in=ALLOWED_MAINTENANCE_TYPE_CODES
        ).order_by("code", "name")


class BaseMaintenancePlanBulkFormSet(BaseFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return

        seen_keys = set()
        active_rows = 0
        for form in self.forms:
            if not hasattr(form, "cleaned_data"):
                continue
            if form.cleaned_data.get("DELETE"):
                continue

            planned_date = form.cleaned_data.get("planned_date")
            machine = form.cleaned_data.get("machine")
            maintenance_type = form.cleaned_data.get("maintenance_type")

            if not planned_date and not machine and not maintenance_type:
                continue

            if not planned_date or not machine or not maintenance_type:
                raise forms.ValidationError("Для кожної позиції потрібно заповнити дату, обладнання та вид робіт.")

            active_rows += 1
            row_key = (planned_date, machine.pk, maintenance_type.pk)
            if row_key in seen_keys:
                raise forms.ValidationError("У формі є дубльована позиція з однаковою датою, обладнанням і видом робіт.")
            seen_keys.add(row_key)

        if active_rows == 0:
            raise forms.ValidationError("Додайте хоча б одну позицію графіка.")


MaintenancePlanBulkFormSet = formset_factory(
    MaintenancePlanBulkRowForm,
    formset=BaseMaintenancePlanBulkFormSet,
    extra=5,
    can_delete=True,
)


class MaintenancePlanForm(BootstrapMixin, forms.ModelForm):
    class Meta:
        model = MaintenancePlan
        fields = [
            "machine",
            "maintenance_type",
            "planned_date",
            "status",
            "note",
        ]
        widgets = {
            "planned_date": forms.DateInput(attrs={"type": "date"}),
            "note": forms.Textarea(attrs={"rows": 4}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["machine"].queryset = Machine.objects.filter(is_active=True).order_by("name", "inventory_number")
        self.fields["maintenance_type"].queryset = MaintenanceType.objects.filter(
            code__in=ALLOWED_MAINTENANCE_TYPE_CODES
        ).order_by("code", "name")


PLAN_SERIES_MAX_MONTHS = 24
PLAN_SERIES_MAX_STEPS = 24
PLAN_SERIES_MONTH_CHOICES = [
    (1, "Січень"), (2, "Лютий"), (3, "Березень"), (4, "Квітень"), (5, "Травень"), (6, "Червень"),
    (7, "Липень"), (8, "Серпень"), (9, "Вересень"), (10, "Жовтень"), (11, "Листопад"), (12, "Грудень"),
]
# Латинські літери, схожі на кириличні, які механік може набрати в коді виду ТО.
LATIN_TO_CYRILLIC = str.maketrans({"T": "Т", "O": "О", "K": "К", "P": "Р", "C": "С", "t": "Т", "o": "О", "k": "К", "p": "Р", "c": "С"})


def normalize_maintenance_type_code(raw_code):
    code = re.sub(r"[\s_]+", "", raw_code).translate(LATIN_TO_CYRILLIC).upper()
    return re.sub(r"^ТО-?(\d)$", r"ТО-\1", code)


class MaintenancePlanSeriesForm(BootstrapMixin, forms.Form):
    machine = forms.ModelChoiceField(
        label="Обладнання",
        queryset=Machine.objects.none(),
        empty_label="Оберіть обладнання",
    )
    days = forms.CharField(
        label="Числа місяця",
        max_length=100,
        help_text="Через кому, наприклад: 14, 30. Якщо числа немає в місяці (30 лютого) — останній день місяця.",
        widget=forms.TextInput(attrs={"placeholder": "14, 30"}),
    )
    type_sequence = forms.CharField(
        label="Послідовність видів ТО",
        max_length=300,
        help_text="По черзі через кому, наприклад: ТО-1, ТО-1, ТО-2, ТО-1, ТО-1, ТО-3. Після останнього цикл починається знову.",
        widget=forms.TextInput(attrs={"placeholder": "ТО-1, ТО-1, ТО-2"}),
    )
    start_month = forms.TypedChoiceField(label="З місяця", choices=PLAN_SERIES_MONTH_CHOICES, coerce=int)
    start_year = forms.TypedChoiceField(label="Рік", choices=(), coerce=int)
    end_month = forms.TypedChoiceField(label="По місяць", choices=PLAN_SERIES_MONTH_CHOICES, coerce=int)
    end_year = forms.TypedChoiceField(label="Рік", choices=(), coerce=int)
    skip_repair_season = forms.BooleanField(
        label="Не планувати ТО в ремонтний період (з 15 серпня по 15 вересня включно)",
        required=False,
    )

    def __init__(self, *args, today=None, **kwargs):
        super().__init__(*args, **kwargs)
        today = today or date.today()
        year_choices = [(year, str(year)) for year in range(today.year - 1, today.year + 3)]
        self.fields["start_year"].choices = year_choices
        self.fields["end_year"].choices = year_choices
        self.fields["machine"].queryset = Machine.objects.filter(is_active=True).order_by("name", "inventory_number")
        for name in ("start_month", "start_year", "end_month", "end_year"):
            self.fields[name].widget.attrs["class"] = "form-select"
        self.fields["machine"].widget.attrs["class"] = "form-select"

    def clean_days(self):
        raw_values = [value for value in re.split(r"[,;\s]+", self.cleaned_data["days"]) if value]
        days = set()
        for value in raw_values:
            if not value.isdigit() or not 1 <= int(value) <= 31:
                raise forms.ValidationError(f"«{value}» — не число місяця. Вкажіть числа від 1 до 31 через кому.")
            days.add(int(value))
        if not days:
            raise forms.ValidationError("Вкажіть хоча б одне число місяця.")
        return sorted(days)

    def clean_type_sequence(self):
        raw_codes = [value.strip() for value in re.split(r"[,;]+", self.cleaned_data["type_sequence"]) if value.strip()]
        if not raw_codes:
            raise forms.ValidationError("Вкажіть хоча б один вид ТО.")
        if len(raw_codes) > PLAN_SERIES_MAX_STEPS:
            raise forms.ValidationError(f"Послідовність не може містити більше {PLAN_SERIES_MAX_STEPS} кроків.")
        types_by_code = {
            maintenance_type.code: maintenance_type
            for maintenance_type in MaintenanceType.objects.filter(code__in=ALLOWED_MAINTENANCE_TYPE_CODES)
        }
        sequence = []
        for raw_code in raw_codes:
            maintenance_type = types_by_code.get(normalize_maintenance_type_code(raw_code))
            if maintenance_type is None:
                raise forms.ValidationError(
                    f"Невідомий вид робіт «{raw_code}». Допустимі: {', '.join(ALLOWED_MAINTENANCE_TYPE_CODES)}."
                )
            sequence.append(maintenance_type)
        return sequence

    def clean(self):
        cleaned_data = super().clean()
        keys = ("start_year", "start_month", "end_year", "end_month")
        if all(cleaned_data.get(key) for key in keys):
            start = (cleaned_data["start_year"], cleaned_data["start_month"])
            end = (cleaned_data["end_year"], cleaned_data["end_month"])
            months_count = (end[0] - start[0]) * 12 + end[1] - start[1] + 1
            if end < start:
                raise forms.ValidationError("Місяць «по» не може бути раніше за місяць «з».")
            if months_count > PLAN_SERIES_MAX_MONTHS:
                raise forms.ValidationError(f"Період не може перевищувати {PLAN_SERIES_MAX_MONTHS} місяці.")
        return cleaned_data


class PrintSignatoriesForm(forms.ModelForm):
    class Meta:
        model = PrintSignatories
        fields = [
            "approver_position",
            "approver_company",
            "approver_name",
            "developer_position",
            "developer_name",
            "agreed_position",
            "agreed_name",
            "agreed2_position",
            "agreed2_name",
        ]
