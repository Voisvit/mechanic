import django.db.models.deletion
from django.db import migrations, models


def copy_executor_to_links(apps, schema_editor):
    MaintenanceLog = apps.get_model("maintenance", "MaintenanceLog")
    MaintenanceLogExecutor = apps.get_model("maintenance", "MaintenanceLogExecutor")
    MaintenanceLogExecutor.objects.bulk_create(
        [
            MaintenanceLogExecutor(maintenance_log_id=log_id, person_id=executor_id)
            for log_id, executor_id in MaintenanceLog.objects.values_list("pk", "executor_id")
            if executor_id
        ],
        batch_size=500,
    )


def restore_first_executor(apps, schema_editor):
    MaintenanceLog = apps.get_model("maintenance", "MaintenanceLog")
    MaintenanceLogExecutor = apps.get_model("maintenance", "MaintenanceLogExecutor")
    first_executor = {}
    for log_id, person_id in MaintenanceLogExecutor.objects.order_by("pk").values_list("maintenance_log_id", "person_id"):
        first_executor.setdefault(log_id, person_id)
    for log_id, person_id in first_executor.items():
        MaintenanceLog.objects.filter(pk=log_id).update(executor_id=person_id)


class Migration(migrations.Migration):
    """Один виконавець (FK) → кілька виконавців (через MaintenanceLogExecutor) без втрати даних."""

    dependencies = [
        ("maintenance", "0009_machine_last_repair_dates"),
    ]

    operations = [
        migrations.CreateModel(
            name="MaintenanceLogExecutor",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("maintenance_log", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="executor_links", to="maintenance.maintenancelog", verbose_name="Запис журналу")),
                ("person", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="executor_links", to="maintenance.person", verbose_name="Виконавець")),
            ],
            options={
                "verbose_name": "Виконавець робіт",
                "verbose_name_plural": "Виконавці робіт",
                "unique_together": {("maintenance_log", "person")},
            },
        ),
        # Старе поле тимчасово стає необов'язковим і без зворотного зв'язку,
        # щоб не конфліктувати з новим полем і щоб міграцію можна було відкотити.
        migrations.AlterField(
            model_name="maintenancelog",
            name="executor",
            field=models.ForeignKey(null=True, on_delete=django.db.models.deletion.PROTECT, related_name="+", to="maintenance.person", verbose_name="Виконавець"),
        ),
        migrations.AddField(
            model_name="maintenancelog",
            name="executors",
            field=models.ManyToManyField(related_name="executed_maintenance_logs", through="maintenance.MaintenanceLogExecutor", to="maintenance.person", verbose_name="Виконавці"),
        ),
        migrations.RunPython(copy_executor_to_links, restore_first_executor),
        migrations.RemoveField(
            model_name="maintenancelog",
            name="executor",
        ),
    ]
