from django.db import migrations, models


POSITION_LABELS = {
    "chief_engineer": "Головний інженер",
    "preparation_section_head": "Начальник підготовчої дільниці",
    "mechanic": "Механік",
    "locksmith": "Слюсар",
    "other": "",
}


def positions_to_text(apps, schema_editor):
    Person = apps.get_model("maintenance", "Person")
    for code, label in POSITION_LABELS.items():
        Person.objects.filter(position=code).update(position=label)


def text_to_positions(apps, schema_editor):
    Person = apps.get_model("maintenance", "Person")
    for code, label in POSITION_LABELS.items():
        if label:
            Person.objects.filter(position=label).update(position=code)
    Person.objects.exclude(position__in=[*POSITION_LABELS, ""]).update(position="other")


class Migration(migrations.Migration):
    """Посада — довільний текст (наявні значення зі списку переносяться як текст); позначка для статистики."""

    dependencies = [
        ("maintenance", "0010_maintenancelog_executors"),
    ]

    operations = [
        migrations.AlterField(
            model_name="person",
            name="position",
            field=models.CharField(blank=True, max_length=255, verbose_name="Посада"),
        ),
        migrations.RunPython(positions_to_text, text_to_positions),
        migrations.AddField(
            model_name="person",
            name="exclude_from_stats",
            field=models.BooleanField(default=False, help_text="Для підрядників, служб і груп — записів, які не є конкретними працівниками.", verbose_name="Не враховувати в статистиці"),
        ),
    ]
