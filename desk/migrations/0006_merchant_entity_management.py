import django.db.models.deletion
from django.db import migrations, models


def link_existing_entities(apps, schema_editor):
    Merchant = apps.get_model('desk', 'Merchant')
    Entity = apps.get_model('desk', 'MerchantEntity')
    database = schema_editor.connection.alias
    names = Merchant.objects.using(database).order_by().values_list('entity_name', flat=True).distinct()
    for original in list(names):
        name = original.strip()
        if name:
            entity, _ = Entity.objects.using(database).get_or_create(name=name)
            Merchant.objects.using(database).filter(entity_name=original).update(entity_id=entity.pk)


def restore_entity_names(apps, schema_editor):
    Merchant = apps.get_model('desk', 'Merchant')
    Entity = apps.get_model('desk', 'MerchantEntity')
    database = schema_editor.connection.alias
    for entity in Entity.objects.using(database).all().iterator():
        Merchant.objects.using(database).filter(entity_id=entity.pk).update(entity_name=entity.name)


class Migration(migrations.Migration):
    dependencies = [('desk', '0005_merchant_entity')]

    operations = [
        migrations.CreateModel(
            name='MerchantEntity',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('name', models.CharField('主体名称', max_length=160, unique=True)),
                ('created_at', models.DateTimeField('创建时间', auto_now_add=True)),
            ],
            options={'ordering': ['name', 'id'], 'verbose_name': '商户主体', 'verbose_name_plural': '商户主体'},
        ),
        migrations.AddField(
            model_name='merchant', name='entity',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                related_name='merchants', to='desk.merchantentity', verbose_name='所属主体'),
        ),
        migrations.RunPython(link_existing_entities, restore_entity_names),
        migrations.RemoveField(model_name='merchant', name='entity_name'),
    ]
