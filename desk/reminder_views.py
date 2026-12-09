import json

from django.contrib.auth.decorators import login_required, permission_required
from django.db.models import Count, Max
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from .models import Complaint, MessageReminder, ReminderPreference, ReminderRead, Job
from .reminders import reminder_data, unread_for


def number(value):
    if isinstance(value, bool) or not str(value).isascii() or not str(value).isdecimal():
        raise ValueError
    value = int(value)
    if value > 9223372036854775807:
        raise ValueError
    return value


@login_required
@permission_required('desk.view_complaint', raise_exception=True)
@never_cache
@require_GET
def feed(request):
    try:
        since = number(request.GET['since']) if 'since' in request.GET else None
        before = number(request.GET['before']) if 'before' in request.GET else None
    except ValueError:
        return JsonResponse({'error': '提醒游标无效'}, status=400)
    unread = unread_for(request.user)
    latest = MessageReminder.objects.aggregate(value=Max('pk'))['value'] or 0
    related = unread.select_related('complaint__merchant__entity').only(
        'id', 'complaint_id', 'kind', 'summary', 'occurred_at',
        'complaint__merchant__name', 'complaint__merchant__entity__name')
    items = list((related.filter(pk__lt=before) if before is not None else related).order_by('-pk')[:31])
    changes = list(related.filter(pk__gt=since).order_by('pk')[:50]) if since is not None else []
    preference = ReminderPreference.objects.filter(user=request.user).first()
    synced = Complaint.objects.aggregate(value=Max('synced_at'))['value']
    return JsonResponse({'user_id': request.user.pk, 'count': unread.count(), 'items': [reminder_data(event) for event in items[:30]],
        'next_before': items[29].pk if len(items) > 30 else None,
        'merchant_counts': {str(row['complaint__merchant_id']): row['total'] for row in
            unread.order_by().values('complaint__merchant_id').annotate(total=Count('pk'))},
        'new_events': [reminder_data(event) for event in changes],
        'cursor': changes[-1].pk if len(changes) == 50 else latest,
        'preferences': {'sound_enabled': preference.sound_enabled if preference else False,
                        'volume': preference.volume if preference else 50},
        'sync': {'last_synced_at': synced.isoformat() if synced else None,
                 'queued': Job.objects.filter(state__in=['queued', 'running']).count()}})


@login_required
@permission_required('desk.view_complaint', raise_exception=True)
@require_POST
def read(request):
    try:
        data = json.loads(request.body)
        complaint_id, through = number(data['complaint_id']), number(data['through'])
    except (ValueError, TypeError, KeyError):
        return JsonResponse({'error': '已读参数无效'}, status=400)
    get_object_or_404(Complaint.objects.only('pk'), pk=complaint_id)
    ids = unread_for(request.user).filter(complaint_id=complaint_id, pk__lte=through).values_list('pk', flat=True)
    ReminderRead.objects.bulk_create([ReminderRead(user=request.user, reminder_id=pk) for pk in ids], ignore_conflicts=True)
    return JsonResponse({'ok': True})


@login_required
@permission_required('desk.view_complaint', raise_exception=True)
@require_POST
def preferences(request):
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict) or not data or set(data) - {'sound_enabled', 'volume'}:
            raise ValueError
        if 'sound_enabled' in data and not isinstance(data['sound_enabled'], bool):
            raise ValueError
        if 'volume' in data and (type(data['volume']) is not int or not 0 <= data['volume'] <= 100):
            raise ValueError
    except (ValueError, TypeError):
        return JsonResponse({'error': '声音设置无效'}, status=400)
    preference, _ = ReminderPreference.objects.get_or_create(user=request.user)
    for key, value in data.items():
        setattr(preference, key, value)
    preference.save(update_fields=list(data))
    return JsonResponse({'sound_enabled': preference.sound_enabled, 'volume': preference.volume})
