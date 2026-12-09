from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch
import json

from django.contrib.auth.models import Permission, User
from django.db import connection
from django.test import Client, TestCase
from django.utils import timezone

from .background_sync import BackgroundSync, QueryDeferred, current_sync, pause_account, schedule_syncs, take_slot
from .models import (Complaint, Job, Merchant, MessageReminder, ReminderEpoch, ReminderPreference,
                     ReminderRead, SyncAccountBudget, SyncSchedule, WechatChannel)
from .services import enqueue, process_job, sync_one
from .wechat import WechatError, WechatGateway


class ReminderTests(TestCase):
    def setUp(self):
        self.start = timezone.now() - timedelta(hours=1)
        ReminderEpoch.objects.update_or_create(pk=1, defaults={'started_at': self.start})
        self.merchant = Merchant.objects.create(name='提醒门店', mch_id='1990000801', is_demo=True)
        self.user = User.objects.create_user('reminder-reader')
        self.user.user_permissions.add(Permission.objects.get(codename='view_complaint'))
        self.client.force_login(self.user)
        self.detail = {'complaint_id': 'R001', 'complainted_mchid': self.merchant.mch_id,
            'complaint_time': timezone.now().isoformat(), 'complaint_state': 'PROCESSING',
            'incoming_user_response': True, 'complaint_detail': '提醒测试正文'}

    def sync(self, rows=(), **changes):
        detail = {**self.detail, **changes}
        gateway = SimpleNamespace(complaint=lambda cid: detail,
            negotiations=lambda cid, offset: {'data': list(rows), 'total_count': len(rows)})
        return sync_one(self.merchant, detail['complaint_id'], gateway)

    def message(self, log='L001', kind='USER_RESPONSE', time=None):
        return {'log_id': log, 'operate_type': kind, 'operate_time': (time or timezone.now()).isoformat(),
                'operate_details': '测试客户新留言，不应明文落库'}

    def test_new_complaint_and_repeated_sync_are_deduplicated(self):
        complaint = self.sync()
        self.sync()
        self.assertEqual(list(complaint.reminders.values_list('kind', flat=True)), ['complaint'])
        self.assertEqual(complaint.reminders.get().summary, '提醒测试正文')
        with connection.cursor() as cursor:
            cursor.execute('SELECT summary FROM desk_messagereminder')
            self.assertNotIn('提醒测试正文', cursor.fetchone()[0])

    def test_true_incoming_flag_still_detects_each_new_customer_log(self):
        self.sync()
        first, second = self.message(), self.message('L002')
        self.sync([first])
        self.sync([second, first])
        self.sync([first, second])
        self.assertEqual(MessageReminder.objects.filter(kind='message').count(), 2)
        # 上游一次遗漏记录后又返回，事件唯一约束继续防止重复提醒。
        self.sync([])
        self.sync([first, second])
        self.assertEqual(MessageReminder.objects.filter(kind='message').count(), 2)

    def test_history_import_and_merchant_or_old_messages_do_not_alert(self):
        self.sync([self.message(time=self.start-timedelta(days=2))], complaint_time=(self.start - timedelta(days=20)).isoformat())
        self.assertFalse(MessageReminder.objects.exists())
        self.sync([self.message(kind='MERCHANT_RESPONSE'), self.message('OLD', time=self.start-timedelta(days=1))])
        self.assertFalse(MessageReminder.objects.exists())

    def test_first_import_of_old_complaint_keeps_a_new_customer_message(self):
        row = self.message()
        self.sync([row], complaint_time=(self.start-timedelta(days=20)).isoformat())
        self.assertEqual(list(MessageReminder.objects.values_list('kind',flat=True)),['message'])
        self.sync([row], complaint_time=(self.start-timedelta(days=20)).isoformat())
        self.assertEqual(MessageReminder.objects.count(),1)

    def test_bootstrap_is_silent_and_incremental_feed_is_local_only(self):
        self.sync()
        with patch('httpx.Client.send') as send:
            initial = self.client.get('/reminders/feed/').json()
            self.assertEqual(initial['count'], 1)
            self.assertEqual(initial['new_events'], [])
            self.sync([self.message()])
            updated = self.client.get('/reminders/feed/', {'since': initial['cursor']}).json()
            self.assertEqual(len(updated['new_events']), 1)
            self.assertEqual(updated['count'], 2)
            self.assertEqual(updated['merchant_counts'], {str(self.merchant.pk): 2})
            self.assertEqual(updated['new_events'][0]['url'], f'/merchants/{self.merchant.pk}/?complaint={Complaint.objects.get().pk}')
            send.assert_not_called()

    def test_read_is_per_user_and_only_marks_the_displayed_snapshot(self):
        complaint = self.sync()
        first = MessageReminder.objects.get()
        self.sync([self.message()])
        result = self.client.post('/reminders/read/', json.dumps({'complaint_id': complaint.pk, 'through': first.pk}), content_type='application/json')
        self.assertEqual(result.status_code, 200)
        self.assertEqual(self.client.get('/reminders/feed/').json()['count'], 1)
        self.client.post('/reminders/read/', json.dumps({'complaint_id': complaint.pk, 'through': first.pk}), content_type='application/json')
        self.assertEqual(ReminderRead.objects.count(), 1)
        other = User.objects.create_user('other-reminder-reader')
        other.user_permissions.add(Permission.objects.get(codename='view_complaint'))
        self.client.force_login(other)
        self.assertEqual(self.client.get('/reminders/feed/').json()['count'], 2)
        complaint.refresh_from_db()
        self.assertTrue(complaint.incoming_user_response)
        self.assertEqual(complaint.state, 'PROCESSING')

    def test_preferences_permissions_validation_and_csrf(self):
        for data in ({'volume':101}, {'volume':True}, {'sound_enabled':'true'}, {'extra':1}, []):
            self.assertEqual(self.client.post('/reminders/preferences/', json.dumps(data), content_type='application/json').status_code, 400)
        response = self.client.post('/reminders/preferences/', json.dumps({'sound_enabled':True,'volume':35}), content_type='application/json')
        self.assertEqual(response.json(), {'sound_enabled':True,'volume':35})
        self.assertEqual(ReminderPreference.objects.get(user=self.user).volume, 35)
        self.assertEqual(self.client.get('/reminders/feed/?since=wrong').status_code, 400)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.user)
        self.assertEqual(strict.post('/reminders/preferences/', '{}', content_type='application/json').status_code, 403)
        stranger = User.objects.create_user('no-reminder-permission')
        self.client.force_login(stranger)
        self.assertEqual(self.client.get('/reminders/feed/').status_code, 403)
        self.assertEqual(self.client.post('/reminders/read/', '{}', content_type='application/json').status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get('/reminders/feed/').status_code, 302)

    def test_unread_pagination_never_drops_older_events(self):
        complaint = self.sync()
        MessageReminder.objects.bulk_create([MessageReminder(complaint=complaint, event_key=f'extra-{i}',
            kind='message', summary='分页', occurred_at=timezone.now(), observed_at=complaint.synced_at) for i in range(65)])
        page1 = self.client.get('/reminders/feed/').json()
        page2 = self.client.get('/reminders/feed/', {'before':page1['next_before']}).json()
        page3 = self.client.get('/reminders/feed/', {'before':page2['next_before']}).json()
        self.assertEqual(len({item['id'] for data in (page1,page2,page3) for item in data['items']}), 66)
        self.assertIsNone(page3['next_before'])


class BackgroundSyncTests(TestCase):
    def setUp(self):
        self.merchant = Merchant.objects.create(name='限速门店', mch_id='1990000901')
        self.now = timezone.now() + timedelta(seconds=1)

    def test_spacing_periodic_quota_and_total_rolling_window(self):
        take_slot('merchant:1', True, self.now)
        with self.assertRaises(QueryDeferred): take_slot('merchant:1', False, self.now+timedelta(seconds=9))
        for seconds in (15,30,45): take_slot('merchant:1', True, self.now+timedelta(seconds=seconds))
        with self.assertRaises(QueryDeferred): take_slot('merchant:1', True, self.now+timedelta(seconds=55))
        take_slot('merchant:1', False, self.now+timedelta(seconds=55))
        stamps = [{'at':(self.now-timedelta(seconds=x)).timestamp(),'periodic':False} for x in (55,44,33,22,11,1)]
        SyncAccountBudget.objects.create(key='merchant:2', next_at=self.now, blocked_until=self.now, requests=stamps)
        with self.assertRaises(QueryDeferred) as caught: take_slot('merchant:2', False, self.now)
        self.assertEqual(caught.exception.until, self.now+timedelta(seconds=5))

    def gateway(self, merchant=None):
        merchant = merchant or self.merchant
        gateway = object.__new__(WechatGateway)
        gateway.merchant = merchant
        gateway.account = merchant.channel if merchant.access_mode == 'channel' else merchant
        gateway.request_id = ''
        return gateway

    def test_shared_channel_budget_cached_results_and_foreground_isolation(self):
        channel = WechatChannel.objects.create(name='共用渠道', mch_id='1990000910')
        a = Merchant.objects.create(name='渠道A', mch_id='1990000911', access_mode='channel',channel=channel)
        b = Merchant.objects.create(name='渠道B', mch_id='1990000912', access_mode='channel',channel=channel)
        job = enqueue(a,'detail',{'complaint_id':'X'})
        first, second = self.gateway(a), self.gateway(b)
        direct = self.gateway(Merchant.objects.create(name='同号直连配置', mch_id=channel.mch_id))
        direct._request = Mock(return_value={})
        first._request = Mock(return_value={'value':['ciphertext']})
        second._request = Mock(return_value={})
        with BackgroundSync(job):
            result = first.request('GET','/v3/merchant-service/complaints-v2/X')
            result['value'].append('mutated')
            self.assertEqual(first.request('GET','/v3/merchant-service/complaints-v2/X'), {'value':['ciphertext']})
            with self.assertRaises(QueryDeferred): second.request('GET','/v3/merchant-service/complaints-v2/Y')
            with self.assertRaises(QueryDeferred): direct.request('GET','/v3/merchant-service/complaints-v2/Z')
            first.request('POST','/v3/merchant-service/complaints-v2/X/response', {})
        second.request('GET','/v3/merchant-service/complaints-v2/Y')
        self.assertEqual(first._request.call_count, 2)
        self.assertEqual(second._request.call_count, 1)
        self.assertIsNone(current_sync.get())
        with connection.cursor() as cursor:
            cursor.execute('SELECT checkpoint FROM desk_job WHERE id=%s',[job.pk])
            self.assertNotIn('ciphertext',cursor.fetchone()[0])

    def test_rate_failure_pauses_account_for_one_two_five_minutes(self):
        with patch('desk.background_sync.timezone.now',return_value=self.now):
            for seconds in (60,120,300):
                pause_account('merchant:1')
                self.assertEqual(SyncAccountBudget.objects.get(pk='merchant:1').blocked_until,self.now+timedelta(seconds=seconds))

    def test_http_429_enters_account_backoff(self):
        gateway = self.gateway()
        gateway._request = Mock(side_effect=WechatError('限流',http_status=429))
        with BackgroundSync(enqueue(self.merchant,'detail',{'complaint_id':'X'})):
            with self.assertRaises(WechatError): gateway.request('GET','/v3/merchant-service/complaints-v2/X')
        self.assertGreater(SyncAccountBudget.objects.get().blocked_until,timezone.now()+timedelta(seconds=50))

    def test_worker_checkpoints_resume_without_repeating_completed_requests(self):
        gateway = self.gateway()
        calls = []
        def remote(method,path,payload=None,params=None,*args):
            calls.append((path,self.clock))
            if path.endswith('/negotiation-historys'): return {'data':[],'total_count':0}
            if path.endswith('/complaints-v2'): return {'data':[{'complaint_id':'ONE'},{'complaint_id':'TWO'}],'total_count':2}
            cid=path.rsplit('/',1)[-1]
            return {'complaint_id':cid,'complainted_mchid':self.merchant.mch_id,'complaint_time':self.now.isoformat(),'complaint_state':'PENDING'}
        gateway._request = remote
        self.clock=self.now
        job=enqueue(self.merchant,'sync',{'begin':'2026-12-01','end':'2026-12-09','periodic':True})
        with patch('desk.services.gateway_for',return_value=gateway), patch('desk.background_sync.timezone.now',side_effect=lambda:self.clock):
            for _ in range(15):
                self.assertTrue(process_job())
                job.refresh_from_db()
                if job.state=='done': break
                self.assertEqual(job.attempts,0)
                self.clock=job.available_at+timedelta(milliseconds=1)
        self.assertEqual(job.state,'done')
        self.assertEqual(job.checkpoint,{})
        self.assertEqual(job.attempts,1)
        self.assertEqual(len(calls),5)
        self.assertEqual(Complaint.objects.count(),2)
        for before,after in zip(calls,calls[1:]): self.assertGreaterEqual((after[1]-before[1]).total_seconds(),10)

    def test_newer_local_snapshot_is_not_overwritten_by_a_resumed_old_job(self):
        complaint=Complaint.objects.create(merchant=self.merchant,complaint_id='STALE',state='PROCESSED')
        job=enqueue(self.merchant,'detail',{'complaint_id':'STALE'})
        progress=BackgroundSync(job)
        progress.data['responses']['old']={'complaint':'STALE','fetched_at':complaint.synced_at.timestamp()-1,'body':{}}
        gateway=SimpleNamespace(complaint=lambda cid:{'complaint_id':cid,'complainted_mchid':self.merchant.mch_id,
            'complaint_time':self.now.isoformat(),'complaint_state':'PENDING'},negotiations=lambda cid,offset:{'data':[]})
        with progress, self.assertRaises(QueryDeferred): sync_one(self.merchant,'STALE',gateway)
        complaint.refresh_from_db()
        self.assertEqual(complaint.state,'PROCESSED')

    def test_scheduler_staggers_preserves_dedupe_and_covers_old_open_cases(self):
        old=Complaint.objects.create(merchant=self.merchant,complaint_id='OLD',state='PROCESSING',complaint_time=self.now-timedelta(days=20))
        Complaint.objects.create(merchant=self.merchant,complaint_id='CLOSED',state='PROCESSED',complaint_time=self.now-timedelta(days=20))
        SyncSchedule.objects.create(merchant=self.merchant,next_list_at=self.now-timedelta(seconds=1),next_old_at=self.now-timedelta(seconds=1))
        with patch('desk.wechat.configuration_errors',return_value=[]), patch('desk.background_sync.timezone.now',return_value=self.now):
            schedule_syncs(); schedule_syncs()
        self.assertEqual(Job.objects.count(),2)
        self.assertEqual(Job.objects.filter(kind='detail').get().payload['complaint_id'],old.complaint_id)
        schedule=SyncSchedule.objects.get()
        self.assertTrue(840 <= (schedule.next_list_at-self.now).total_seconds() <= 960)
        self.assertTrue(1740 <= (schedule.next_old_at-self.now).total_seconds() <= 1860)

    def test_callback_detail_runs_before_an_older_bulk_sync(self):
        bulk = enqueue(self.merchant, 'sync', {'begin':'2026-12-01','end':'2026-12-09'})
        detail = enqueue(self.merchant, 'detail', {'complaint_id':'URGENT'})
        gateway = SimpleNamespace(complaint=lambda cid:{'complaint_id':cid,'complainted_mchid':self.merchant.mch_id,
            'complaint_time':self.now.isoformat(),'complaint_state':'PROCESSING'},
            negotiations=lambda cid,offset:{'data':[],'total_count':0})
        with patch('desk.services.gateway_for',return_value=gateway): process_job()
        bulk.refresh_from_db(); detail.refresh_from_db()
        self.assertEqual(detail.state,'done')
        self.assertEqual(bulk.state,'queued')
