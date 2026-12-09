from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import Permission, User
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from .models import Complaint, Merchant, MerchantEntity


class ComplaintOverviewTests(TestCase):
    def setUp(self):
        self.entity = MerchantEntity.objects.create(name='总览测试主体')
        self.a = Merchant.objects.create(name='甲门店', mch_id='1990000701', entity=self.entity, is_demo=True)
        self.b = Merchant.objects.create(name='乙门店', mch_id='1990000702', enabled=False, is_demo=True)
        self.empty = Merchant.objects.create(name='暂无投诉门店', mch_id='1990000703', is_demo=True)
        self.admin = User.objects.create_superuser('overview-admin', '', 'LocalOverview!9834')
        self.client.force_login(self.admin)
        self.now = timezone.now()
        self.a_pending = self.complaint(self.a, 'SHARED-ID', 'PENDING', 1, 'REFUND', True, 'ORDER-A')
        self.a_old = self.complaint(self.a, 'OLD-A', 'PENDING', 40)
        self.a_processing = self.complaint(self.a, 'PROCESS-A', 'PROCESSING', 2)
        self.b_pending = self.complaint(self.b, 'SHARED-ID', 'PENDING', 1, 'SERVICE_NOT_WORK')
        self.b_done = self.complaint(self.b, 'DONE-B', 'PROCESSED', 3, incoming=True)
        self.b_processing = self.complaint(self.b, 'PROCESS-B', 'PROCESSING', 4, 'REFUND', True, 'ORDER-B')

    def complaint(self, merchant, cid, state, days, problem='OTHERS', incoming=False, order=''):
        return Complaint.objects.create(merchant=merchant, complaint_id=cid, state=state, problem_type=problem,
            incoming_user_response=incoming, order_no=order, complaint_time=self.now - timedelta(days=days),
            detail={'complaint_id': cid, 'problem_description': cid, 'complaint_detail': '总览测试投诉内容',
                    'payer_phone': '138****0011'})

    def test_overview_aggregates_all_merchants_and_preserves_recent_pending_definition(self):
        with patch('desk.views.gateway_for') as gateway, patch('desk.views.configuration_errors', return_value=[]) as config:
            response = self.client.get('/overview/')
            gateway.assert_not_called()
            # 新增侧栏配置状态只检查本地配置；相同演示账号在页面内复用结果。
            config.assert_called_once()
        self.assertEqual(response.status_code, 200)
        self.assertIn('no-store', response.headers['Cache-Control'])
        self.assertIn('no-cache', response.headers['Cache-Control'])
        self.assertEqual(response.context['stats'], {'total': 6, 'pending': 2, 'processing': 2, 'incoming': 3})
        self.assertEqual(response.context['page'].paginator.count, 6)
        self.assertIsNone(response.context['merchant'])
        self.assertEqual(response.context['menu'], 'overview')
        self.assertContains(response, 'data-sidebar-open="false"')
        self.assertContains(response, 'data-sidebar-toggle aria-controls="merchant-sidebar" aria-expanded="false"')
        self.assertEqual(response.context['overview_merchant_stats'][str(self.a.pk)],
                         {'total': 3, 'pending': 1, 'processing': 1, 'incoming': 1})
        self.assertEqual(response.context['overview_merchant_stats'][str(self.b.pk)],
                         {'total': 3, 'pending': 1, 'processing': 1, 'incoming': 2})
        self.assertContains(response, 'overview-merchant-stats')
        self.assertContains(response, self.a.name)
        self.assertContains(response, self.b.name)
        self.assertContains(response, self.entity.name)
        self.assertContains(response, '未分类')
        self.assertContains(response, '<th>所属主体 / 商户</th>', html=True)

    def test_overview_filters_match_single_merchant_rules_and_stats_remain_global(self):
        cases = [({'q': 'SHARED-ID'}, {self.a_pending.pk, self.b_pending.pk}),
                 ({'q': 'ORDER-B'}, {self.b_processing.pk}),
                 ({'state': 'PENDING'}, {self.a_pending.pk, self.a_old.pk, self.b_pending.pk}),
                 ({'incoming': '1'}, {self.a_pending.pk, self.b_done.pk, self.b_processing.pk}),
                 ({'problem': 'REFUND'}, {self.a_pending.pk, self.b_processing.pk}),
                 ({'state': 'PROCESSING', 'problem': 'REFUND', 'incoming': '1'}, {self.b_processing.pk}),
                 ({'state': 'INVALID'}, set(Complaint.objects.values_list('pk', flat=True))),
                 ({'q': '不存在的单号'}, set())]
        for params, expected in cases:
            with self.subTest(params=params):
                response = self.client.get('/overview/', params)
                self.assertEqual({row.pk for row in response.context['page']}, expected)
                self.assertEqual(response.context['stats']['total'], 6)
        begin = timezone.localdate(self.now - timedelta(days=1)).isoformat()
        response = self.client.get('/overview/', {'begin': begin, 'end': timezone.localdate(self.now).isoformat()})
        self.assertEqual({row.pk for row in response.context['page']}, {self.a_pending.pk, self.b_pending.pk})
        response = self.client.get('/overview/', {'begin': '2026-99-99'})
        self.assertContains(response, '筛选日期无效')
        self.assertEqual(response.context['page'].paginator.count, 6)

    def test_overview_pagination_keeps_filters(self):
        for index in range(18):
            self.complaint(self.a if index % 2 else self.b, f'PAGE-{index}', 'PROCESSING', index + 5)
        response = self.client.get('/overview/', {'q': 'PAGE-', 'state': 'PROCESSING', 'page': '2', 'complaint': 'invalid'})
        self.assertEqual(response.context['page'].paginator.count, 18)
        self.assertEqual(response.context['page'].number, 2)
        self.assertEqual(len(response.context['page']), 3)
        self.assertIn('q=PAGE-', response.context['filter_query'])
        self.assertIn('state=PROCESSING', response.context['filter_query'])
        self.assertNotIn('page=', response.context['filter_query'])
        self.assertNotIn('complaint=', response.context['filter_query'])
        self.assertContains(response, '重置')
        self.assertContains(response, 'href="/overview/"')

    def test_detail_links_always_use_the_actual_merchant_even_for_duplicate_wechat_ids(self):
        response = self.client.get('/overview/')
        for complaint in (self.a_pending, self.b_pending):
            self.assertContains(response, f'data-detail-url="/merchants/{complaint.merchant_id}/complaints/{complaint.pk}/?dialog=1"')
        response = self.client.get('/overview/', {'complaint': self.b_pending.pk, 'q': 'NO-MATCH'})
        self.assertEqual(response.context['initial_complaint'].pk, self.b_pending.pk)
        self.assertContains(response, f'data-initial-url="/merchants/{self.b.pk}/complaints/{self.b_pending.pk}/?dialog=1"')
        self.assertEqual(self.client.get(f'/merchants/{self.a.pk}/complaints/{self.b_pending.pk}/').status_code, 404)
        self.assertEqual(self.client.get('/overview/', {'complaint': 99999999}).status_code, 404)
        for value in ('abc', '-1', '²'):
            self.assertIsNone(self.client.get('/overview/', {'complaint': value}).context['initial_complaint'])

    def test_original_single_merchant_statistics_filters_and_dialog_scope_remain_unchanged(self):
        for url in ('/', f'/merchants/{self.a.pk}/'):
            response = self.client.get(url)
            self.assertEqual(response.context['stats'], {'total': 3, 'pending': 1, 'processing': 1, 'incoming': 1})
            self.assertEqual({row.merchant_id for row in response.context['page']}, {self.a.pk})
            self.assertContains(response, 'data-sidebar-open="true"')
            self.assertContains(response, 'data-sidebar-toggle aria-controls="merchant-sidebar" aria-expanded="true"')
            self.assertNotContains(response, 'overview-merchant-stats')
            self.assertNotContains(response, '<th>所属主体 / 商户</th>')
            self.assertContains(response, f'href="/merchants/{self.a.pk}/"')
        filtered = self.client.get(f'/merchants/{self.a.pk}/', {'q': 'SHARED-ID'})
        self.assertEqual([row.pk for row in filtered.context['page']], [self.a_pending.pk])
        self.assertEqual(self.client.get(f'/merchants/{self.a.pk}/', {'complaint': self.b_pending.pk}).status_code, 404)
        detail = self.client.get(f'/merchants/{self.b.pk}/complaints/{self.b_pending.pk}/?dialog=1')
        self.assertEqual(detail.context['stats'], {'total': 3, 'pending': 1, 'processing': 1, 'incoming': 2})
        self.assertContains(detail, f'data-merchant-id="{self.b.pk}"')

    def test_owner_display_has_no_per_complaint_queries(self):
        with CaptureQueriesContext(connection) as small:
            response = self.client.get('/overview/')
            self.assertEqual(response.status_code, 200)
        for index in range(18):
            self.complaint(self.a if index % 2 else self.b, f'QUERY-{index}', 'PROCESSED', index + 5)
        with CaptureQueriesContext(connection) as full:
            response = self.client.get('/overview/')
            self.assertEqual(len(response.context['page']), 15)
        self.assertEqual(len(full), len(small))

    def test_overview_requires_existing_complaint_view_permission(self):
        self.client.logout()
        self.assertEqual(self.client.get('/overview/').status_code, 302)
        reader = User.objects.create_user('overview-reader', password='LocalOverview!9834')
        self.client.force_login(reader)
        self.assertEqual(self.client.get('/overview/').status_code, 403)
        reader.user_permissions.add(Permission.objects.get(codename='view_complaint'))
        response = self.client.get('/overview/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.post('/overview/').status_code, 405)
        self.assertEqual(self.client.post(f'/merchants/{self.b.pk}/complaints/{self.b_pending.pk}/reply/', {}).status_code, 403)

    def test_empty_overview_still_shows_stats_and_filters(self):
        Complaint.objects.all().delete()
        Merchant.objects.all().delete()
        response = self.client.get('/overview/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['stats'], {'total': 0, 'pending': 0, 'processing': 0, 'incoming': 0})
        self.assertContains(response, '没有符合条件的投诉')
        self.assertContains(response, '全部 0 个商户')

    def test_stat_cards_filter_matching_global_category_and_keep_normal_pending_scope(self):
        cases = [({}, 'total', set(Complaint.objects.values_list('pk', flat=True))),
                 ({'state': 'PENDING', 'recent_pending': '1'}, 'pending', {self.a_pending.pk, self.b_pending.pk}),
                 ({'state': 'PROCESSING'}, 'processing', {self.a_processing.pk, self.b_processing.pk}),
                 ({'incoming': '1'}, 'incoming', {self.a_pending.pk, self.b_done.pk, self.b_processing.pk})]
        for params, selected, expected in cases:
            with self.subTest(selected=selected):
                response = self.client.get('/overview/', params)
                self.assertEqual(response.context['selected_stat'], selected)
                self.assertEqual({row.pk for row in response.context['page']}, expected)
                self.assertContains(response, f'data-stat-filter="{selected}" aria-current="true"')
        recent = self.client.get('/overview/', {'state': 'PENDING', 'recent_pending': '1'})
        self.assertContains(recent, 'name="recent_pending" value="1"')
        normal = self.client.get('/overview/', {'state': 'PENDING'})
        self.assertEqual(normal.context['page'].paginator.count, 3)
        self.assertFalse(normal.context['recent_pending_filter'])
        changed = self.client.get('/overview/', {'state': 'PROCESSING', 'recent_pending': '1'})
        self.assertFalse(changed.context['recent_pending_filter'])
        self.assertNotContains(changed, 'name="recent_pending"')
        self.assertEqual(changed.context['page'].paginator.count, 2)

    def test_stat_card_recent_scope_persists_through_search(self):
        response = self.client.get('/overview/', {'state': 'PENDING', 'recent_pending': '1', 'q': 'SHARED-ID'})
        self.assertEqual(response.context['page'].paginator.count, 2)
        self.assertIn('recent_pending=1', response.context['filter_query'])
        single = self.client.get(f'/merchants/{self.a.pk}/', {'state': 'PENDING', 'recent_pending': '1'})
        self.assertEqual(single.context['page'].paginator.count, 1)
        self.assertEqual(single.context['selected_stat'], 'pending')
        self.assertContains(single, 'name="recent_pending" value="1"')
        self.assertIn('recent_pending=1', single.context['filter_query'])

    def test_single_merchant_stat_cards_filter_only_its_complaints_and_preserve_normal_pending_scope(self):
        url = f'/merchants/{self.a.pk}/'
        cases = [({}, 'total', {self.a_pending.pk, self.a_old.pk, self.a_processing.pk}),
                 ({'state': 'PENDING', 'recent_pending': '1'}, 'pending', {self.a_pending.pk}),
                 ({'state': 'PROCESSING'}, 'processing', {self.a_processing.pk}),
                 ({'incoming': '1'}, 'incoming', {self.a_pending.pk})]
        for entry in ('/', url):
            for params, selected, expected in cases:
                with self.subTest(entry=entry, selected=selected):
                    response = self.client.get(entry, params)
                    self.assertEqual({row.pk for row in response.context['page']}, expected)
                    self.assertEqual(response.context['selected_stat'], selected)
                    self.assertEqual(response.context['stats'], {'total': 3, 'pending': 1, 'processing': 1, 'incoming': 1})
                    self.assertContains(response, f'data-stat-filter="{selected}" aria-current="true"')
                    self.assertContains(response, f'href="{url}?state=PROCESSING"')
                    self.assertNotContains(response, 'href="/overview/?')
        normal = self.client.get(url, {'state': 'PENDING'})
        self.assertEqual({row.pk for row in normal.context['page']}, {self.a_pending.pk, self.a_old.pk})
        self.assertFalse(normal.context['recent_pending_filter'])
        self.assertNotContains(normal, 'name="recent_pending"')
        changed = self.client.get(url, {'state': 'PROCESSING', 'recent_pending': '1'})
        self.assertEqual({row.pk for row in changed.context['page']}, {self.a_processing.pk})
        self.assertFalse(changed.context['recent_pending_filter'])
        self.assertNotContains(changed, 'name="recent_pending"')
        other = self.client.get(f'/merchants/{self.b.pk}/', {'state': 'PROCESSING'})
        self.assertEqual({row.pk for row in other.context['page']}, {self.b_processing.pk})
