from datetime import timedelta
from html.parser import HTMLParser
from unittest.mock import patch

from django.contrib.auth.models import Permission, User
from django.test import TestCase
from django.utils import timezone

from .forms import MerchantForm
from .models import Complaint, Merchant, MerchantEntity, WechatChannel
from .views import context


class SidebarGroups(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.groups = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'details' and 'merchant-group' in attrs.get('class', '').split():
            self.groups.append(attrs)


class MerchantEntityTests(TestCase):
    def setUp(self):
        self.entity_a = MerchantEntity.objects.create(name='甲公司')
        self.entity_b = MerchantEntity.objects.create(name='乙公司')
        self.a = Merchant.objects.create(name='甲一店', mch_id='1990000401', entity=self.entity_a, sort_order=1,
                                         is_demo=True)
        self.b = Merchant.objects.create(name='乙一店', mch_id='1990000402', entity=self.entity_b, sort_order=2,
                                         is_demo=True)
        self.c = Merchant.objects.create(name='甲二店', mch_id='1990000403', entity=self.entity_a, sort_order=3,
                                         is_demo=True)
        self.unclassified = Merchant.objects.create(name='原有商户', mch_id='1990000404', sort_order=0, is_demo=True)
        self.admin = User.objects.create_superuser('entity-admin', '', 'LocalEntityTest!9834')
        self.client.force_login(self.admin)

    def edit_data(self, merchant):
        data = {name: getattr(merchant, name) for name in MerchantForm.Meta.fields
                if name not in ('channel', 'entity', 'api_v3_key_input')}
        data['channel'] = merchant.channel_id or ''
        data['entity'] = merchant.entity_id or ''
        data['sort_order'] = merchant.sort_order if merchant.sort_order is not None else ''
        data['api_v3_key_input'] = ''
        return data

    def test_sidebar_groups_existing_merchants_and_recent_pending_without_changing_order(self):
        Complaint.objects.create(merchant=self.a, complaint_id='ENTITY-A', state='PENDING')
        Complaint.objects.create(merchant=self.c, complaint_id='ENTITY-C', state='PENDING')
        Complaint.objects.create(merchant=self.c, complaint_id='ENTITY-OLD', state='PENDING',
                                 complaint_time=timezone.now() - timedelta(days=40))
        response = self.client.get(f'/merchants/{self.c.pk}/')
        groups = response.context['merchant_groups']
        self.assertEqual([group['name'] for group in groups], ['甲公司', '乙公司', '未分类'])
        self.assertEqual([m.pk for m in groups[0]['merchants']], [self.a.pk, self.c.pk])
        self.assertEqual(groups[0]['pending'], 2)
        self.assertTrue(groups[0]['selected'])
        self.assertEqual(response.context['stats']['pending'], 1)
        self.assertEqual([m.pk for m in response.context['merchants']],
                         [self.unclassified.pk, self.a.pk, self.b.pk, self.c.pk])
        parsed = SidebarGroups(response.content.decode())
        self.assertEqual(len(parsed.groups), 3)
        self.assertTrue(all('open' in group for group in parsed.groups))
        self.assertContains(response, 'data-merchant-groups-toggle')
        self.assertContains(response, 'aria-expanded="true"')
        self.assertContains(response, 'data-sidebar-view="entity" aria-pressed="true"')
        self.assertContains(response, 'data-sidebar-view="merchant" aria-pressed="false"')
        self.assertContains(response, 'data-merchant-flat')
        self.assertContains(response, f'href="/merchants/{self.c.pk}/"')

    def test_grouping_reuses_single_sidebar_query(self):
        with self.assertNumQueries(1):
            ctx = context(self.a)
            self.assertEqual(len(ctx['merchants']), 4)
            self.assertEqual(len(ctx['merchant_groups']), 3)

    def test_create_and_edit_entity_reuses_existing_names_and_preserves_credentials(self):
        page = self.client.get('/merchants/new/')
        self.assertContains(page, 'name="entity"')
        self.assertContains(page, f'<option value="{self.entity_a.pk}">甲公司</option>', html=True)
        with patch('desk.views.gateway_for') as gateway:
            response = self.client.post('/merchants/new/', {
                'name': '新商户', 'mch_id': '1990000405', 'entity': self.entity_b.pk, 'access_mode': 'direct'})
            self.assertRedirects(response, '/merchants/', fetch_redirect_response=False)
            gateway.assert_not_called()
        merchant = Merchant.objects.get(mch_id='1990000405')
        self.assertEqual(merchant.entity_id, self.entity_b.pk)
        merchant.serial_no = 'LOCAL-TEST-SERIAL'
        merchant.private_key_path = '/local-test/private.pem'
        merchant.api_v3_key = 'x' * 32
        merchant.save()
        complaint = Complaint.objects.create(merchant=merchant, complaint_id='ENTITY-EXISTING')
        data = self.edit_data(merchant)
        data['entity'] = self.entity_a.pk
        response = self.client.post(f'/merchants/{merchant.pk}/edit/', data)
        self.assertRedirects(response, '/merchants/', fetch_redirect_response=False)
        merchant.refresh_from_db()
        complaint.refresh_from_db()
        self.assertEqual(merchant.entity_id, self.entity_a.pk)
        self.assertEqual(merchant.serial_no, 'LOCAL-TEST-SERIAL')
        self.assertEqual(merchant.private_key_path, '/local-test/private.pem')
        self.assertEqual(merchant.api_v3_key, 'x' * 32)
        self.assertEqual(complaint.merchant_id, merchant.pk)

    def test_channel_merchant_can_change_entity_without_changing_calling_identity(self):
        channel = WechatChannel.objects.create(name='测试渠道', mch_id='1990000499', api_v3_key='z' * 32)
        merchant = Merchant.objects.create(name='渠道商户', mch_id='1990000406',
                                           entity=self.entity_a, access_mode='channel', channel=channel)
        Complaint.objects.create(merchant=merchant, complaint_id='ENTITY-CHANNEL')
        data = self.edit_data(merchant)
        data['entity'] = self.entity_b.pk
        with patch('desk.views.gateway_for') as gateway:
            response = self.client.post(f'/merchants/{merchant.pk}/edit/', data)
            self.assertRedirects(response, '/merchants/', fetch_redirect_response=False)
            gateway.assert_not_called()
        merchant.refresh_from_db()
        channel.refresh_from_db()
        self.assertEqual(merchant.entity_id, self.entity_b.pk)
        self.assertEqual((merchant.access_mode, merchant.channel_id), ('channel', channel.pk))
        self.assertEqual(channel.api_v3_key, 'z' * 32)

    def test_legacy_post_keeps_entity_and_explicit_blank_removes_classification(self):
        data = self.edit_data(self.a)
        data.pop('entity')
        response = self.client.post(f'/merchants/{self.a.pk}/edit/', data)
        self.assertEqual(response.status_code, 302)
        self.a.refresh_from_db()
        self.assertEqual(self.a.entity_id, self.entity_a.pk)
        data['entity'] = ''
        response = self.client.post(f'/merchants/{self.a.pk}/edit/', data)
        self.assertEqual(response.status_code, 302)
        self.a.refresh_from_db()
        self.assertIsNone(self.a.entity_id)

    def test_search_by_entity_filters_table_without_hiding_sidebar_groups(self):
        response = self.client.get('/merchants/', {'q': '甲公司'})
        self.assertEqual(list(response.context['rows'].values_list('pk', flat=True)), [self.a.pk, self.c.pk])
        self.assertEqual(len(response.context['merchant_groups']), 3)
        self.assertFalse(response.context['sortable'])
        self.assertContains(response, '<th>所属主体</th>', html=True)

    def test_read_only_user_can_use_groups_but_cannot_change_entities_or_order(self):
        reader = User.objects.create_user('entity-reader', password='LocalEntityTest!9834')
        reader.user_permissions.add(Permission.objects.get(codename='view_merchant'),
                                    Permission.objects.get(codename='view_complaint'))
        self.client.force_login(reader)
        page = self.client.get('/merchants/')
        self.assertContains(page, 'data-merchant-groups-toggle')
        self.assertNotContains(page, 'data-sortable')
        self.assertEqual(self.client.post(f'/merchants/{self.a.pk}/edit/',
                                         self.edit_data(self.a)).status_code, 403)

    def test_entity_names_are_escaped_and_no_merchant_has_no_empty_group(self):
        self.entity_a.name = '<script>not-executable</script>'
        self.entity_a.save()
        page = self.client.get('/merchants/new/')
        self.assertContains(page, '&lt;script&gt;not-executable&lt;/script&gt;')
        self.assertNotContains(page, '<script>not-executable</script>')
        Merchant.objects.all().delete()
        page = self.client.get('/')
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.context['merchant_groups'], [])
        self.assertNotContains(page, 'data-merchant-groups-toggle')

    def test_create_standalone_entity_validate_name_and_show_unassigned_entities(self):
        with patch('desk.views.gateway_for') as gateway:
            response = self.client.post('/entities/new/', {'name': '  独立主体  '})
            self.assertRedirects(response, '/entities/', fetch_redirect_response=False)
            gateway.assert_not_called()
        entity = MerchantEntity.objects.get(name='独立主体')
        self.assertFalse(entity.merchants.exists())
        page = self.client.get('/entities/', {'q': '独立'})
        self.assertContains(page, '独立主体')
        self.assertContains(page, '0 个商户')
        self.assertEqual(page.context['rows'].get().pk, entity.pk)
        for name in ('独立主体', '   ', 'a' * 161):
            response = self.client.post('/entities/new/', {'name': name})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.context['form'].errors)
        self.assertEqual(MerchantEntity.objects.count(), 3)

    def test_entity_rename_updates_all_displays_and_keeps_stable_associations(self):
        Complaint.objects.create(merchant=self.a, complaint_id='KEEP-ENTITY-OWNER')
        before = list(Merchant.objects.values_list('pk', 'mch_id', 'entity_id', 'sort_order'))
        response = self.client.post(f'/entities/{self.entity_a.pk}/edit/', {'name': '甲公司新名称'})
        self.assertRedirects(response, '/entities/', fetch_redirect_response=False)
        self.assertEqual(before, list(Merchant.objects.values_list('pk', 'mch_id', 'entity_id', 'sort_order')))
        self.assertEqual(Complaint.objects.get().merchant_id, self.a.pk)
        page = self.client.get(f'/merchants/{self.a.pk}/')
        group = next(group for group in page.context['merchant_groups'] if group['key'] == str(self.entity_a.pk))
        self.assertEqual(group['name'], '甲公司新名称')
        self.assertContains(self.client.get('/merchants/'), '甲公司新名称')
        self.assertContains(self.client.get(f'/merchants/{self.a.pk}/edit/'), '甲公司新名称')
        response = self.client.post(f'/entities/{self.entity_a.pk}/edit/', {'name': self.entity_b.name})
        self.assertContains(response, '该主体名称已存在')

    def test_entity_delete_requires_confirmation_and_never_deletes_or_unlinks_merchants(self):
        empty = MerchantEntity.objects.create(name='可删除主体')
        self.assertEqual(self.client.get(f'/entities/{empty.pk}/delete/').status_code, 200)
        self.assertTrue(MerchantEntity.objects.filter(pk=empty.pk).exists())
        response = self.client.post(f'/entities/{empty.pk}/delete/')
        self.assertRedirects(response, '/entities/', fetch_redirect_response=False)
        self.assertFalse(MerchantEntity.objects.filter(pk=empty.pk).exists())
        page = self.client.get(f'/entities/{self.entity_a.pk}/delete/')
        self.assertContains(page, '该主体仍关联')
        self.assertNotContains(page, '确认删除主体')
        response = self.client.post(f'/entities/{self.entity_a.pk}/delete/')
        self.assertRedirects(response, f'/entities/{self.entity_a.pk}/delete/', fetch_redirect_response=False)
        self.assertTrue(MerchantEntity.objects.filter(pk=self.entity_a.pk).exists())
        self.assertEqual(self.entity_a.merchants.count(), 2)
        for merchant in (self.a, self.c):
            data = self.edit_data(merchant)
            data['entity'] = self.entity_b.pk
            self.assertEqual(self.client.post(f'/merchants/{merchant.pk}/edit/', data).status_code, 302)
        response = self.client.post(f'/entities/{self.entity_a.pk}/delete/')
        self.assertRedirects(response, '/entities/', fetch_redirect_response=False)
        self.assertEqual(Merchant.objects.count(), 4)
        self.assertEqual(self.entity_b.merchants.count(), 3)

    def test_related_merchant_link_uses_exact_entity_and_disables_partial_sorting(self):
        sibling = MerchantEntity.objects.create(name='甲公司分部')
        Merchant.objects.create(name='其他主体店', mch_id='1990000407', entity=sibling)
        page = self.client.get('/merchants/', {'entity': self.entity_a.pk})
        self.assertEqual(list(page.context['rows'].values_list('pk', flat=True)), [self.a.pk, self.c.pk])
        self.assertFalse(page.context['sortable'])
        self.assertContains(page, f'name="entity" value="{self.entity_a.pk}"')
        self.assertEqual(self.client.get('/merchants/', {'entity': 'invalid'}).status_code, 404)
        self.assertEqual(self.client.get('/merchants/', {'entity': 9999999}).status_code, 404)

    def test_merchant_form_rejects_deleted_or_unknown_entity(self):
        data = self.edit_data(self.a)
        for invalid in ('不存在的名称', 99999999):
            data['entity'] = invalid
            response = self.client.post(f'/merchants/{self.a.pk}/edit/', data)
            self.assertEqual(response.status_code, 200)
            self.assertIn('entity', response.context['form'].errors)
        self.a.refresh_from_db()
        self.assertEqual(self.a.entity_id, self.entity_a.pk)
        self.assertEqual(MerchantEntity.objects.count(), 2)

    def test_entity_permissions_are_independent_and_entity_only_viewer_has_navigation(self):
        reader = User.objects.create_user('entity-only', password='LocalEntityTest!9834')
        reader.user_permissions.add(Permission.objects.get(codename='view_merchantentity'))
        self.client.force_login(reader)
        page = self.client.get('/entities/')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'href="/entities/" class="active"')
        self.assertNotContains(page, '＋ 新增主体')
        self.assertNotContains(page, f'href="/entities/{self.entity_a.pk}/edit/"')
        for path in ('/entities/new/', f'/entities/{self.entity_a.pk}/edit/',
                     f'/entities/{self.entity_a.pk}/delete/'):
            self.assertEqual(self.client.get(path).status_code, 403)
            self.assertEqual(self.client.post(path, {'name': '不应保存'}).status_code, 403)
        reader.user_permissions.clear()
        self.assertEqual(self.client.get('/entities/').status_code, 403)

    def test_entity_writes_enforce_csrf(self):
        client = self.client_class(enforce_csrf_checks=True)
        client.force_login(self.admin)
        for path in ('/entities/new/', f'/entities/{self.entity_a.pk}/edit/',
                     f'/entities/{self.entity_a.pk}/delete/'):
            self.assertEqual(client.post(path, {'name': '未经CSRF验证'}).status_code, 403)
