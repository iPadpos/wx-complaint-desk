"""本地提醒事件：与微信待回复标记分开，协商流水去重，摘要继续加密存储。"""
import hashlib
import json

from django.db.models import Exists, OuterRef
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import MessageReminder, ReminderEpoch, ReminderRead

CUSTOMER_ACTIONS = {'USER_RESPONSE', 'USER_CONTINUE_COMPLAINT', 'USER_CLICK_RESPONSE'}


def message_key(row):
    if row.get('log_id'):
        value = 'log:' + str(row['log_id'])
    else:
        value = json.dumps({key: row.get(key) for key in (
            'operate_type', 'operate_time', 'operator', 'operate_details', 'normal_message',
            'complaint_media_list', 'image_list')}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(value.encode()).hexdigest()


def record_changes(complaint, previous_history, created):
    epoch, _ = ReminderEpoch.objects.get_or_create(pk=1)
    if created and complaint.complaint_time >= epoch.started_at:
        MessageReminder.objects.get_or_create(complaint=complaint, event_key='new-complaint', defaults={
            'kind': 'complaint', 'summary': str(complaint.detail.get('complaint_detail') or '客户提交了新的投诉')[:220],
            'occurred_at': complaint.complaint_time, 'observed_at': complaint.synced_at})
        return
    # 上线前历史保持静默，首次接入的老单仍识别上线后发生的客户新留言。
    known = set() if created else {message_key(row) for row in previous_history if isinstance(row, dict)}
    for row in complaint.history:
        if not isinstance(row, dict) or row.get('operate_type') not in CUSTOMER_ACTIONS:
            continue
        key = message_key(row)
        if key in known:
            continue
        try:
            stamp = parse_datetime(row.get('operate_time') or '')
        except (TypeError, ValueError):
            stamp = None
        if stamp is None:
            continue
        if timezone.is_naive(stamp):
            stamp = timezone.make_aware(stamp)
        if stamp < epoch.started_at:
            continue
        summary = row.get('operate_details') or ('客户继续投诉' if row['operate_type'] == 'USER_CONTINUE_COMPLAINT' else '客户发送了新的留言或图片')
        MessageReminder.objects.get_or_create(complaint=complaint, event_key=key, defaults={
            'kind': 'message', 'summary': str(summary)[:220], 'occurred_at': stamp,
            'observed_at': complaint.synced_at})


def unread_for(user):
    return MessageReminder.objects.annotate(
        was_read=Exists(ReminderRead.objects.filter(user=user, reminder_id=OuterRef('pk')))).filter(was_read=False)


def reminder_data(event):
    complaint = event.complaint
    merchant = complaint.merchant
    return {'id': event.pk, 'complaint_id': complaint.pk, 'merchant_id': merchant.pk,
            'merchant': merchant.name, 'entity': merchant.entity.name if merchant.entity_id else '未分类',
            'kind': event.get_kind_display(), 'summary': event.summary,
            'time': timezone.localtime(event.occurred_at).strftime('%m-%d %H:%M'),
            'url': reverse('workspace', args=[merchant.pk]) + f'?complaint={complaint.pk}',
            'detail_url': reverse('complaint_detail', args=[merchant.pk, complaint.pk]) + '?dialog=1'}
