"""仅 worker 查询使用的限速及可恢复检查点；前台微信写操作不进入此上下文。"""
from contextvars import ContextVar
from copy import deepcopy
from datetime import timedelta
import hashlib
import json
import random
from urllib.parse import unquote

from django.db import transaction
from django.utils import timezone

from .models import Complaint, Job, Merchant, SyncAccountBudget, SyncSchedule

current_sync = ContextVar('background_complaint_sync', default=None)


class QueryDeferred(Exception):
    def __init__(self, until):
        self.until = until


def take_slot(key, periodic, now=None):
    now = now or timezone.now()
    with transaction.atomic():
        budget, _ = SyncAccountBudget.objects.select_for_update().get_or_create(key=key,
            defaults={'next_at': now, 'blocked_until': now})
        recent = [entry for entry in budget.requests if entry['at'] > now.timestamp() - 60]
        until = max(budget.next_at, budget.blocked_until)
        if len(recent) >= 6:
            until = max(until, timezone.datetime.fromtimestamp(recent[-6]['at'], tz=now.tzinfo) + timedelta(seconds=60))
        background = [entry for entry in recent if entry['periodic']]
        if periodic and len(background) >= 4:
            until = max(until, timezone.datetime.fromtimestamp(background[-4]['at'], tz=now.tzinfo) + timedelta(seconds=60))
        if until > now:
            raise QueryDeferred(until)
        recent.append({'at': now.timestamp(), 'periodic': periodic})
        budget.requests = recent
        budget.next_at = now + timedelta(seconds=10)
        budget.save(update_fields=['requests', 'next_at'])


def pause_account(key):
    with transaction.atomic():
        budget, _ = SyncAccountBudget.objects.select_for_update().get_or_create(key=key)
        budget.limit_failures = min(3, budget.limit_failures + 1)
        budget.blocked_until = timezone.now() + timedelta(seconds=(60, 120, 300)[budget.limit_failures - 1])
        budget.save(update_fields=['limit_failures', 'blocked_until'])


class BackgroundSync:
    def __init__(self, job):
        self.job = job
        self.data = job.checkpoint or {}
        self.data.setdefault('responses', {})
        self.data.setdefault('completed', [])
        job.checkpoint = self.data

    def __enter__(self):
        self.token = current_sync.set(self)
        return self

    def __exit__(self, *args):
        current_sync.reset(self.token)

    def save(self):
        Job.objects.filter(pk=self.job.pk).update(checkpoint=self.data)

    def completed(self, cid):
        return cid in self.data['completed']

    def complete(self, cid):
        if cid not in self.data['completed']:
            self.data['completed'].append(cid)
        # 已完成投诉的详情及协商响应可释放；列表页和渠道归属查询保留到本轮结束。
        for key, value in list(self.data['responses'].items()):
            if value.get('complaint') == cid:
                del self.data['responses'][key]
        self.save()

    def snapshot_is_stale(self, complaint):
        stamps = [entry['fetched_at'] for entry in self.data['responses'].values()
                  if entry.get('complaint') == complaint.complaint_id and 'fetched_at' in entry]
        if stamps and complaint.synced_at.timestamp() > min(stamps):
            for key, entry in list(self.data['responses'].items()):
                if entry.get('complaint') == complaint.complaint_id:
                    del self.data['responses'][key]
            return True
        return False

    def request(self, gateway, path, params, call):
        account = gateway.account
        # 同一微信调用号即使分别配置成直连商户与渠道账号，也必须合并预算。
        account_key = 'wx:' + account.mch_id
        identity = json.dumps([account_key, gateway.merchant.pk, path, params], sort_keys=True)
        key = hashlib.sha256(identity.encode()).hexdigest()
        if key in self.data['responses']:
            return deepcopy(self.data['responses'][key]['body'])
        take_slot(account_key, bool(self.job.payload.get('periodic')))
        try:
            result = call()
        except Exception as error:
            if getattr(error, 'code', '') in ('FREQUENCY_LIMITED', '270924289') or getattr(error, 'http_status', None) == 429:
                pause_account(account_key)
            raise
        suffix = path.removeprefix('/v3/merchant-service/complaints-v2/').split('/')
        cid = unquote(suffix[0]) if path.startswith('/v3/merchant-service/complaints-v2/') else None
        self.data['responses'][key] = {'body': deepcopy(result), 'complaint': cid,
                                      'fetched_at': timezone.now().timestamp()}
        self.save()
        return result


def schedule_syncs():
    # 每个商户持久保存下一次调度时间，多个 worker 扫描也不会叠加相同周期任务。
    from .services import enqueue
    from .wechat import configuration_errors
    now, today = timezone.now(), timezone.localdate()
    for merchant in Merchant.objects.filter(enabled=True).select_related('channel'):
        if configuration_errors(merchant):
            continue
        with transaction.atomic():
            schedule, _ = SyncSchedule.objects.select_for_update().get_or_create(merchant=merchant, defaults={
                'next_list_at': now + timedelta(seconds=(merchant.pk * 17) % 60),
                'next_old_at': now + timedelta(seconds=60 + (merchant.pk * 23) % 60)})
            if schedule.next_list_at <= now:
                enqueue(merchant, 'sync', {'begin': (today - timedelta(days=2)).isoformat(),
                    'end': today.isoformat(), 'periodic': True}, 'scheduled')
                schedule.next_list_at = now + timedelta(seconds=900 + random.randint(-60, 60))
            if schedule.next_old_at <= now:
                for complaint in Complaint.objects.filter(merchant=merchant, state__in=['PENDING', 'PROCESSING'],
                        complaint_time__date__lt=today - timedelta(days=2)).only('pk', 'complaint_id'):
                    enqueue(merchant, 'detail', {'complaint_id': complaint.complaint_id, 'periodic': True}, f'old:{complaint.pk}')
                schedule.next_old_at = now + timedelta(seconds=1800 + random.randint(-60, 60))
            schedule.save(update_fields=['next_list_at', 'next_old_at'])
