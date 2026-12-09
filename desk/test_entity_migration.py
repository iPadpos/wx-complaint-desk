from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


class MerchantEntityMigrationTests(TransactionTestCase):
    previous = ('desk', '0005_merchant_entity')
    current = ('desk', '0006_merchant_entity_management')

    def tearDown(self):
        MigrationExecutor(connection).migrate([('desk', '0007_message_reminders')])
        super().tearDown()

    def test_existing_names_are_linked_and_can_be_restored_without_changing_merchants(self):
        executor = MigrationExecutor(connection)
        executor.migrate([self.previous])
        old = executor.loader.project_state([self.previous]).apps.get_model('desk', 'Merchant')
        first = old.objects.create(name='已有一店', mch_id='1990000601', entity_name='已有主体', sort_order=3)
        second = old.objects.create(name='已有二店', mch_id='1990000602', entity_name='已有主体', sort_order=5)
        other = old.objects.create(name='另一店', mch_id='1990000603', entity_name='另一主体')
        unclassified = old.objects.create(name='未分类店', mch_id='1990000604')
        executor = MigrationExecutor(connection)
        executor.migrate([self.current])
        apps = executor.loader.project_state([self.current]).apps
        Merchant = apps.get_model('desk', 'Merchant')
        Entity = apps.get_model('desk', 'MerchantEntity')
        self.assertEqual(Entity.objects.count(), 2)
        entity = Entity.objects.get(name='已有主体')
        self.assertEqual(set(Merchant.objects.filter(entity_id=entity.pk).values_list('pk', flat=True)),
                         {first.pk, second.pk})
        self.assertEqual(Merchant.objects.get(pk=other.pk).entity.name, '另一主体')
        self.assertIsNone(Merchant.objects.get(pk=unclassified.pk).entity_id)
        self.assertEqual(Merchant.objects.get(pk=first.pk).sort_order, 3)
        self.assertEqual(Merchant.objects.get(pk=second.pk).mch_id, second.mch_id)
        executor = MigrationExecutor(connection)
        executor.migrate([self.previous])
        restored = executor.loader.project_state([self.previous]).apps.get_model('desk', 'Merchant')
        self.assertEqual(restored.objects.get(pk=first.pk).entity_name, '已有主体')
        self.assertEqual(restored.objects.get(pk=unclassified.pk).entity_name, '')
