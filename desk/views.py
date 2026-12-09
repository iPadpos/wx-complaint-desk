import uuid
from datetime import timedelta
from urllib.parse import urlsplit

from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core.paginator import Paginator
from django.db import DatabaseError, transaction
from django.db.models import Count, Max, Q
from django.db.models.deletion import ProtectedError
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.cache import never_cache
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_GET, require_POST

from .forms import ChannelForm, ImmediateForm, MerchantEntityForm, MerchantForm, NotificationForm, RefundForm, ReplyForm, SyncForm, ViolationNotificationForm
from .credentials import CredentialStorageError, save_channel_configuration, save_merchant_configuration
from .models import Complaint, Job, Media, Merchant, MerchantEntity, MessageReminder, Operation, ViolationRecord, WechatChannel
from .services import (allowed_media, enqueue, media_ids, perform_operation, receive_channel_notification,
                       receive_notification, receive_violation_notification)
from .wechat import (WechatError, configuration_errors, decrypt_notification, decrypt_violation_notification,
                     gateway_for, verify_signature)


def recent_pending(prefix=''):
    # 待处理统计只算近30天，过旧投诉无处理需求。
    return Q(**{f'{prefix}state': 'PENDING', f'{prefix}complaint_time__gte': timezone.now() - timedelta(days=30)})


def context(merchant=None):
    # 带聚合的查询不会套用模型默认排序，需显式指定，侧栏才按排序号显示。
    merchants = Merchant.objects.select_related('entity', 'channel').annotate(pending=Count('complaints', filter=recent_pending('complaints__'))) \
        .order_by(*Merchant._meta.ordering)
    groups = {}
    # 状态只检查本地配置；同一渠道的多家商户在本次页面请求内共用校验结果。
    configuration_cache, selected_errors = {}, []
    for item in merchants:
        account_key = ('demo', None) if item.is_demo else (
            ('channel', item.channel_id) if item.access_mode == 'channel' and item.channel_id else ('merchant', item.pk))
        if account_key not in configuration_cache:
            configuration_cache[account_key] = configuration_errors(item)
        item.configuration_errors = configuration_cache[account_key]
        if merchant and item.pk == merchant.pk:
            selected_errors = item.configuration_errors
        key = str(item.entity_id) if item.entity_id else ''
        group = groups.setdefault(key, {
            'key': key, 'name': item.entity.name if item.entity_id else '未分类',
            'merchants': [], 'pending': 0, 'selected': False})
        group['merchants'].append(item)
        group['pending'] += item.pending
        group['selected'] |= bool(merchant and merchant.pk == item.pk)
    # 主体及其商户沿用原排序；未分类固定放在最后。
    unclassified = groups.pop('', None)
    merchant_groups = list(groups.values())
    if unclassified:
        merchant_groups.append(unclassified)
    return {'merchants': merchants, 'merchant': merchant, 'merchant_groups': merchant_groups,
            'merchant_configuration_errors': selected_errors,
            'merchant_sort_order': [str(item.pk) for item in merchants]}


def filter_complaints(request, qs):
    # 总览与单商户使用相同的筛选规则，查询范围由各自入口传入。
    query = request.GET.get('q', '').strip()[:128]
    if query: qs = qs.filter(Q(complaint_id__icontains=query) | Q(order_no__icontains=query))
    state = request.GET.get('state', '')
    if state in ('PENDING', 'PROCESSING', 'PROCESSED'): qs = qs.filter(state=state)
    if state == 'PENDING' and request.GET.get('recent_pending') == '1':
        # 统计卡片显示近30天待处理；普通状态下拉仍查询全时段。
        qs = qs.filter(recent_pending())
    if request.GET.get('incoming') == '1': qs = qs.filter(incoming_user_response=True)
    if request.GET.get('problem') in ('REFUND', 'SERVICE_NOT_WORK', 'OTHERS'): qs = qs.filter(problem_type=request.GET['problem'])
    # 筛选无效日期时给出提示，避免500。
    from django.utils.dateparse import parse_date
    for key, lookup in [('begin', 'complaint_time__date__gte'), ('end', 'complaint_time__date__lte')]:
        value = request.GET.get(key, '')
        if value:
            try: parsed = parse_date(value)
            except ValueError: parsed = None
            if parsed: qs = qs.filter(**{lookup: parsed})
            else: messages.error(request, '筛选日期无效')
    return qs, query


def stat_filter_context(request):
    recent_pending_filter = request.GET.get('recent_pending') == '1' and request.GET.get('state') == 'PENDING'
    selected_stat = ''
    if recent_pending_filter and request.GET.get('incoming') != '1':
        selected_stat = 'pending'
    elif request.GET.get('state') == 'PROCESSING' and request.GET.get('incoming') != '1':
        selected_stat = 'processing'
    elif request.GET.get('incoming') == '1' and not request.GET.get('state'):
        selected_stat = 'incoming'
    elif not any(request.GET.get(key) for key in ('q', 'state', 'problem', 'incoming', 'begin', 'end')):
        selected_stat = 'total'
    return {'selected_stat': selected_stat, 'recent_pending_filter': recent_pending_filter}


@login_required
@permission_required('desk.view_complaint', raise_exception=True)
@never_cache
@require_GET
def complaint_overview(request):
    base = Complaint.objects.all()
    stats = {'total': 0, 'pending': 0, 'processing': 0, 'incoming': 0}
    merchant_stats = {}
    # 同时保留各商户的统计快照，弹窗更新时只替换该商户的贡献值。
    grouped = base.order_by().values('merchant_id').annotate(
        total=Count('pk'), pending=Count('pk', filter=recent_pending()),
        processing=Count('pk', filter=Q(state='PROCESSING')),
        incoming=Count('pk', filter=Q(incoming_user_response=True)))
    for row in grouped:
        values = {key: row[key] for key in stats}
        merchant_stats[str(row['merchant_id'])] = values
        for key in stats:
            stats[key] += values[key]
    qs, query = filter_complaints(request, base.select_related('merchant__entity'))
    page = Paginator(qs, 15).get_page(request.GET.get('page'))
    cid = request.GET.get('complaint')
    initial_complaint = get_object_or_404(base, pk=cid) if cid and cid.isdecimal() else None
    params = request.GET.copy()
    for key in ['page', 'complaint']:
        params.pop(key, None)
    return render(request, 'desk/complaint_overview.html', {**context(), 'overview': True, 'menu': 'overview',
        'stats': stats, 'overview_merchant_stats': merchant_stats, 'page': page, 'query': query,
        'states': Complaint.STATES, 'initial_complaint': initial_complaint, 'filter_query': params.urlencode(),
        **stat_filter_context(request)})


@login_required
@permission_required('desk.view_complaint', raise_exception=True)
def workspace(request, merchant_id=None):
    merchant = get_object_or_404(Merchant, pk=merchant_id) if merchant_id else Merchant.objects.first()
    ctx = context(merchant)
    if not merchant: return render(request, 'desk/workspace.html', ctx)
    base = Complaint.objects.filter(merchant=merchant)
    stats = {'total': base.count(), 'pending': base.filter(recent_pending()).count(),
             'processing': base.filter(state='PROCESSING').count(), 'incoming': base.filter(incoming_user_response=True).count()}
    qs, query = filter_complaints(request, base)
    page = Paginator(qs, 15).get_page(request.GET.get('page'))
    cid = request.GET.get('complaint')
    initial_complaint = get_object_or_404(base, pk=cid) if cid and cid.isdecimal() else None
    today = timezone.localdate()
    ctx.update(stats=stats, page=page, initial_complaint=initial_complaint, errors=ctx['merchant_configuration_errors'],
               sync_form=SyncForm(initial={'begin': today - timedelta(days=2), 'end': today}),
               query=query, states=Complaint.STATES, operation_id=uuid.uuid4(),
               jobs=Job.objects.filter(merchant=merchant).order_by('-id')[:5], **stat_filter_context(request))
    if merchant.access_mode == 'channel':
        recent = merchant_violations(merchant).filter(created_at__gte=timezone.now() - timedelta(days=90))
        ctx.update(violation_count=recent.count(), latest_violation=recent.first())
    params = request.GET.copy()
    for key in ['page', 'complaint']: params.pop(key, None)
    ctx['filter_query'] = params.urlencode()
    return render(request, 'desk/workspace.html', ctx)


@login_required
@permission_required('desk.view_complaint', raise_exception=True)
@require_GET
@xframe_options_sameorigin
def complaint_detail(request, merchant_id, complaint_pk):
    complaint = get_object_or_404(Complaint.objects.select_related('merchant'),
                                 pk=complaint_pk, merchant_id=merchant_id)
    history = []
    for item in complaint.history:
        row = dict(item)
        row['media_ids'] = sorted(media_ids(item))
        history.append(row)
    stats = Complaint.objects.filter(merchant_id=merchant_id).aggregate(
        total=Count('pk'), pending=Count('pk', filter=recent_pending()),
        processing=Count('pk', filter=Q(state='PROCESSING')),
        incoming=Count('pk', filter=Q(incoming_user_response=True)))
    return render(request, 'desk/complaint_detail.html', {
        **context(complaint.merchant), 'selected': complaint, 'detail': complaint.detail,
        'history': history, 'images': sorted(media_ids(complaint.detail)),
        'reply_form': ReplyForm(complaint=complaint), 'stats': stats, 'chat_page': True,
        'reminder_seen_through': MessageReminder.objects.filter(complaint=complaint,
            observed_at__lte=complaint.synced_at).aggregate(value=Max('pk'))['value'] or 0,
        'operations': Operation.objects.filter(complaint=complaint)[:5],
    })


@login_required
@permission_required('desk.view_merchant', raise_exception=True)
def merchant_list(request):
    ctx = context()
    rows = Merchant.objects.select_related('channel', 'entity')
    query = request.GET.get('q', '').strip()
    if query: rows = rows.filter(Q(name__icontains=query) | Q(entity__name__icontains=query) |
                                 Q(mch_id__icontains=query) | Q(provider_merchant_id__icontains=query))
    selected_entity = None
    entity_id = request.GET.get('entity', '')
    if entity_id:
        if not entity_id.isdecimal():
            raise Http404
        selected_entity = get_object_or_404(MerchantEntity, pk=entity_id)
        rows = rows.filter(entity=selected_entity)
    configuration_by_id = {item.pk: item.configuration_errors for item in ctx['merchants']}
    for row in rows:
        row.configuration_errors = (configuration_by_id[row.pk] if row.pk in configuration_by_id
                                    else configuration_errors(row))
    ctx.update(rows=rows, query=query, menu='merchants', selected_entity=selected_entity,
               sortable=not query and not entity_id and request.user.has_perm('desk.change_merchant'))
    return render(request, 'desk/merchants.html', ctx)


@login_required
@permission_required('desk.view_merchantentity', raise_exception=True)
@require_GET
def entity_list(request):
    query = request.GET.get('q', '').strip()[:160]
    rows = MerchantEntity.objects.annotate(merchant_count=Count('merchants'))
    if query:
        rows = rows.filter(name__icontains=query)
    return render(request, 'desk/entities.html', {**context(), 'rows': rows, 'query': query,
                                                'menu': 'merchants', 'entity_tab': True})


@login_required
def entity_edit(request, entity_id=None):
    perm = 'desk.change_merchantentity' if entity_id else 'desk.add_merchantentity'
    if not request.user.has_perm(perm):
        return HttpResponse('无主体管理权限', status=403)
    entity = get_object_or_404(MerchantEntity, pk=entity_id) if entity_id else None
    form = MerchantEntityForm(request.POST if request.method == 'POST' else None, instance=entity)
    if request.method == 'POST' and form.is_valid():
        form.save()
        messages.success(request, '主体已保存')
        return redirect('entity_list')
    return render(request, 'desk/entity_form.html', {**context(), 'form': form, 'entity': entity,
        'menu': 'merchants', 'entity_tab': True, 'title': '编辑主体' if entity else '新增主体'})


@login_required
@permission_required('desk.delete_merchantentity', raise_exception=True)
def entity_delete(request, entity_id):
    entity = get_object_or_404(MerchantEntity, pk=entity_id)
    if request.method == 'POST':
        try:
            entity.delete()
        except ProtectedError:
            messages.error(request, '该主体仍关联商户，请先转移商户归属后再删除')
            return redirect('entity_delete', entity_id=entity_id)
        messages.success(request, '主体已删除')
        return redirect('entity_list')
    merchant_count = entity.merchants.count()
    return render(request, 'desk/entity_delete.html', {**context(), 'entity': entity,
        'merchant_count': merchant_count, 'menu': 'merchants', 'entity_tab': True})


@login_required
@require_POST
@permission_required('desk.change_merchant', raise_exception=True)
def merchant_reorder(request):
    # 拖动排序提交完整顺序，按位置重写排序号；列表期间有增删时拒绝，避免覆盖成残缺顺序。
    try:
        ids = [int(x) for x in request.POST.getlist('ids')]
    except ValueError:
        return JsonResponse({'error': '排序数据无效'}, status=400)
    with transaction.atomic():
        merchants = {m.id: m for m in Merchant.objects.select_for_update()}
        if len(ids) != len(set(ids)) or set(ids) != set(merchants):
            return JsonResponse({'error': '商户列表已变化，请刷新页面后重新排序'}, status=409)
        for position, merchant_id in enumerate(ids, 1):
            merchants[merchant_id].sort_order = position
        Merchant.objects.bulk_update(merchants.values(), ['sort_order'])
    return JsonResponse({'ok': True})


@login_required
@permission_required('desk.view_wechatchannel', raise_exception=True)
def channel_list(request):
    query = request.GET.get('q', '').strip()[:128]
    rows = WechatChannel.objects.annotate(merchant_count=Count('merchants'))
    if query: rows = rows.filter(Q(name__icontains=query) | Q(mch_id__icontains=query) | Q(provider__icontains=query))
    return render(request, 'desk/channels.html', {**context(), 'rows': rows, 'query': query,
                                               'menu': 'merchants', 'channel_tab': True})


@login_required
def channel_edit(request, channel_id=None):
    perm = 'desk.change_wechatchannel' if channel_id else 'desk.add_wechatchannel'
    if not request.user.has_perm(perm): return HttpResponse('无渠道账号管理权限', status=403)
    channel = get_object_or_404(WechatChannel, pk=channel_id) if channel_id else None
    form = ChannelForm(request.POST or None, request.FILES or None, instance=channel)
    if request.method == 'POST' and form.is_valid():
        try:
            saved = save_channel_configuration(form)
        except CredentialStorageError as error:
            form.add_error(None, str(error))
        else:
            key_status = 'APIv3 密钥已保存' if saved.api_v3_key else 'APIv3 密钥尚未配置'
            messages.success(request, f'渠道账号已保存；{key_status}')
            return redirect('channel_list')
    return render(request, 'desk/channel_form.html', {**context(), 'form': form, 'channel': channel,
        'menu': 'merchants', 'title': '编辑渠道账号' if channel else '新增渠道账号'})


@login_required
@permission_required('desk.delete_wechatchannel', raise_exception=True)
def channel_delete(request, channel_id):
    channel = get_object_or_404(WechatChannel, pk=channel_id)
    if request.method == 'POST':
        try:
            channel.delete()
            messages.success(request, '渠道账号已删除')
        except ProtectedError:
            messages.error(request, '该渠道已有商户、通知、任务或操作记录，无法删除。可编辑渠道并停用。')
        return redirect('channel_list')
    return render(request, 'desk/confirm.html', {**context(), 'title': '删除渠道账号',
        'description': f'删除“{channel.name}（{channel.mch_id}）”？', 'cancel_url': reverse('channel_list')})


@login_required
def merchant_edit(request, merchant_id=None):
    perm = 'desk.change_merchant' if merchant_id else 'desk.add_merchant'
    if not request.user.has_perm(perm): return HttpResponse('无商户管理权限', status=403)
    merchant = get_object_or_404(Merchant.objects.select_related('entity'), pk=merchant_id) if merchant_id else None
    form = MerchantForm(request.POST or None, request.FILES or None, instance=merchant)
    if request.method == 'POST' and form.is_valid():
        try:
            save_merchant_configuration(form)
        except CredentialStorageError as error:
            form.add_error(None, str(error))
        else:
            messages.success(request, '商户资料已保存')
            return redirect('merchant_list')
    ctx = context(merchant)
    ctx.update(form=form, menu='merchants', title='编辑商户' if merchant else '新增商户')
    return render(request, 'desk/merchant_form.html', ctx)


@login_required
@permission_required('desk.delete_merchant', raise_exception=True)
def merchant_delete(request, merchant_id):
    merchant = get_object_or_404(Merchant, pk=merchant_id)
    if request.method == 'POST':
        try:
            merchant.delete()
            messages.success(request, '商户已删除')
        except ProtectedError:
            messages.error(request, '该商户已有投诉、任务或操作记录，无法删除。可编辑商户并关闭同步。')
        return redirect('merchant_list')
    return render(request, 'desk/confirm.html', {**context(merchant), 'title': '删除商户',
                  'description': f'删除“{merchant.name}（{merchant.mch_id}）”？'})


def back(complaint, request):
    url = reverse('complaint_detail', args=[complaint.merchant_id, complaint.pk])
    return redirect(url + ('?dialog=1' if request.GET.get('dialog') else ''))


@login_required
@permission_required('desk.sync_complaint', raise_exception=True)
@require_POST
@xframe_options_sameorigin
def sync(request, merchant_id, complaint_pk=None):
    merchant = get_object_or_404(Merchant, pk=merchant_id)
    if complaint_pk:
        complaint = get_object_or_404(Complaint, pk=complaint_pk, merchant=merchant)
        enqueue(merchant, 'detail', {'complaint_id': complaint.complaint_id}, f'detail:{complaint.pk}')
    else:
        form = SyncForm(request.POST)
        if not form.is_valid():
            messages.error(request, '；'.join(str(x) for rows in form.errors.values() for x in rows))
            return redirect('workspace', merchant_id=merchant.pk)
        data = {key: value.isoformat() for key, value in form.cleaned_data.items()}
        enqueue(merchant, 'sync', data, f'sync:{data["begin"]}:{data["end"]}')
    if complaint_pk:
        messages.success(request, '同步任务已提交')
        return back(complaint, request)
    messages.success(request, '同步任务已提交')
    return redirect('workspace', merchant_id=merchant.pk)


@login_required
@require_POST
@xframe_options_sameorigin
def reply(request, merchant_id, complaint_pk):
    if not request.user.has_perm('desk.reply_complaint'): return HttpResponse('无回复权限', status=403)
    complaint = get_object_or_404(Complaint, pk=complaint_pk, merchant_id=merchant_id)
    form = ReplyForm(request.POST, complaint=complaint)
    if form.is_valid():
        try:
            op, msg = perform_operation(complaint.merchant, complaint, request.user,
                form.cleaned_data['operation_id'], 'reply', form.payload())
            (messages.success if op.state == 'success' else messages.error)(request, msg)
            return back(complaint, request)
        except WechatError as error: form.add_error(None, str(error))
    return render(request, 'desk/action_form.html', {**context(complaint.merchant), 'form': form,
                  'complaint': complaint, 'title': '回复用户', 'is_reply': True})


@login_required
@permission_required('desk.complete_complaint', raise_exception=True)
@xframe_options_sameorigin
def complete(request, merchant_id, complaint_pk):
    complaint = get_object_or_404(Complaint, pk=complaint_pk, merchant_id=merchant_id)
    if request.method == 'POST':
        try:
            op, msg = perform_operation(complaint.merchant, complaint, request.user, request.POST.get('operation_id'),
                                      'complete', {'complainted_mchid': complaint.merchant.mch_id})
            (messages.success if op.state == 'success' else messages.error)(request, msg)
        except WechatError as error: messages.error(request, str(error))
        return back(complaint, request)
    return render(request, 'desk/confirm.html', {**context(complaint.merchant), 'title': '反馈处理完成',
        'complaint': complaint, 'operation_id': uuid.uuid4(),
        'description': '确认用户问题已解决？'})


@login_required
@xframe_options_sameorigin
def refund(request, merchant_id, complaint_pk):
    if not request.user.has_perm('desk.refund_complaint'): return HttpResponse('无退款审批权限', status=403)
    complaint = get_object_or_404(Complaint, pk=complaint_pk, merchant_id=merchant_id)
    form = RefundForm(request.POST or None, complaint=complaint)
    if request.method == 'POST' and form.is_valid():
        try:
            op, msg = perform_operation(complaint.merchant, complaint, request.user,
                                       form.cleaned_data['operation_id'], 'refund', form.payload())
            (messages.success if op.state == 'success' else messages.error)(request, msg)
            return back(complaint, request)
        except WechatError as error: form.add_error(None, str(error))
    return render(request, 'desk/action_form.html', {**context(complaint.merchant), 'form': form,
        'complaint': complaint, 'title': '退款审批反馈', 'upload_enabled': True,
        'description': '审批不执行资金退款。'})


@login_required
@permission_required('desk.reply_complaint', raise_exception=True)
@xframe_options_sameorigin
def immediate(request, merchant_id, complaint_pk):
    complaint = get_object_or_404(Complaint, pk=complaint_pk, merchant_id=merchant_id)
    form = ImmediateForm(request.POST or None, complaint=complaint)
    if request.method == 'POST' and form.is_valid():
        try:
            op, msg = perform_operation(complaint.merchant, complaint, request.user,
                form.cleaned_data['operation_id'], 'immediate', form.payload())
            (messages.success if op.state == 'success' else messages.error)(request, msg)
            return back(complaint, request)
        except WechatError as error: form.add_error(None, str(error))
    return render(request, 'desk/action_form.html', {**context(complaint.merchant), 'form': form,
        'complaint': complaint, 'title': '即时服务回复', 'immediate': True, 'upload_enabled': True})


@login_required
@permission_required('desk.configure_notification', raise_exception=True)
def notifications(request, merchant_id):
    merchant = get_object_or_404(Merchant, pk=merchant_id)
    if merchant.access_mode == 'channel':
        return redirect('channel_notifications', channel_id=merchant.channel_id)
    form = NotificationForm(request.POST or None, merchant=merchant, initial={'url': merchant.notify_url})
    remote = None
    snapshot_key = f'merchant_notification:{merchant.pk}'

    def query_remote(gw):
        try: result = gw.notification_config()
        except WechatError as error:
            if error.code != 'RESOURCE_NOT_EXISTS': raise
            result = {}
        if result.get('mchid', merchant.mch_id) != merchant.mch_id:
            raise WechatError('微信返回的通知配置账号不匹配')
        return result

    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        try:
            gw = gateway_for(merchant)
            if data['action'] == 'GET':
                remote = query_remote(gw)
                request.session[snapshot_key] = {'url': remote.get('url', '')}
            else:
                snapshot = request.session.get(snapshot_key)
                if snapshot is None: raise WechatError('请先查询微信当前通知配置，再确认是否需要修改')
                remote = query_remote(gw)
                if remote.get('url', '') != snapshot['url']:
                    request.session.pop(snapshot_key, None)
                    raise WechatError('微信通知配置已变化，请重新查询并核对现有地址用途')
                op, msg = perform_operation(merchant, None, request.user, data['operation_id'],
                    'notify:' + data['action'], {'url': data['url']} if data['action'] != 'DELETE' else {})
                (messages.success if op.state == 'success' else messages.error)(request, msg)
                request.session.pop(snapshot_key, None)
                if op.state == 'success':
                    # 接受结果后回查；未存在返回提示而不影响写入审计。
                    try: remote = query_remote(gw)
                    except WechatError: messages.info(request, '微信已接受操作，配置回查暂未成功，请再次查询')
                form = NotificationForm(merchant=merchant, initial={'url': data['url']})
        except WechatError as error: form.add_error(None, str(error))
    return render(request, 'desk/notifications.html', {**context(merchant), 'form': form, 'remote': remote})


@login_required
@permission_required('desk.view_wechatchannel', raise_exception=True)
@permission_required('desk.configure_notification', raise_exception=True)
def channel_notifications(request, channel_id):
    channel = get_object_or_404(WechatChannel, pk=channel_id)
    form = NotificationForm(request.POST or None, merchant=channel, initial={'url': channel.notify_url})
    remote = None
    snapshot_key = f'channel_notification:{channel.pk}'

    def query_remote(gw):
        try: result = gw.notification_config()
        except WechatError as error:
            if error.code != 'RESOURCE_NOT_EXISTS': raise
            result = {}
        if result.get('mchid', channel.mch_id) != channel.mch_id:
            raise WechatError('微信返回的通知配置账号不匹配')
        return result

    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        try:
            gw = gateway_for(channel)
            if data['action'] == 'GET':
                remote = query_remote(gw)
                request.session[snapshot_key] = {'url': remote.get('url', '')}
            else:
                snapshot = request.session.get(snapshot_key)
                if snapshot is None: raise WechatError('请先查询微信当前通知配置，再确认是否需要修改')
                remote = query_remote(gw)
                if remote.get('url', '') != snapshot['url']:
                    request.session.pop(snapshot_key, None)
                    raise WechatError('微信通知配置已变化，请重新查询并核对现有地址用途')
                op, msg = perform_operation(channel, None, request.user, data['operation_id'],
                    'notify:' + data['action'], {'url': data['url']} if data['action'] != 'DELETE' else {})
                (messages.success if op.state == 'success' else messages.error)(request, msg)
                request.session.pop(snapshot_key, None)
                if op.state == 'success':
                    try: remote = query_remote(gw)
                    except WechatError: messages.info(request, '微信已接受操作，配置回查暂未成功，请再次查询')
                form = NotificationForm(merchant=channel, initial={'url': data['url']})
        except WechatError as error: form.add_error(None, str(error))
    return render(request, 'desk/channel_notifications.html', {**context(), 'menu': 'merchants',
        'channel': channel, 'form': form, 'remote': remote, 'jobs': channel.jobs.order_by('-id')[:10]})


@login_required
@permission_required('desk.view_wechatchannel', raise_exception=True)
@permission_required('desk.sync_complaint', raise_exception=True)
@require_POST
def retry_channel_job(request, channel_id, job_id):
    job = get_object_or_404(Job, pk=job_id, channel_id=channel_id, state='failed')
    Job.objects.get_or_create(dedupe_key=f'channel:{channel_id}:retry:{job.pk}',
        defaults={'channel': job.channel, 'kind': job.kind, 'payload': job.payload})
    messages.success(request, '渠道通知重试任务已提交')
    return redirect('channel_notifications', channel_id=channel_id)


def merchant_violations(merchant):
    return ViolationRecord.objects.filter(channel_id=merchant.channel_id, sub_mchid=merchant.mch_id)


@login_required
@permission_required('desk.view_wechatchannel', raise_exception=True)
@permission_required('desk.configure_notification', raise_exception=True)
def channel_violations(request, channel_id):
    channel = get_object_or_404(WechatChannel, pk=channel_id)
    # 默认地址沿用渠道投诉通知地址的域名，不信任请求 Host 头。
    host = urlsplit(channel.notify_url).netloc
    form = ViolationNotificationForm(request.POST or None, merchant=channel,
                                     initial={'url': f'https://{host}{channel.violation_callback_path}' if host else ''})
    remote = None
    snapshot_key = f'channel_violation:{channel.pk}'

    def query_remote(gw):
        # 未配置时微信返回 404 NOT_FOUND。
        try: return gw.violation_notification_config()
        except WechatError as error:
            if error.code not in ('NOT_FOUND', 'RESOURCE_NOT_EXISTS'): raise
            return {}

    if request.method == 'POST' and form.is_valid():
        data = form.cleaned_data
        try:
            gw = gateway_for(channel)
            if data['action'] == 'GET':
                remote = query_remote(gw)
                request.session[snapshot_key] = {'url': remote.get('notify_url', '')}
            else:
                snapshot = request.session.get(snapshot_key)
                if snapshot is None: raise WechatError('请先查询微信当前通知配置，再确认是否需要修改')
                remote = query_remote(gw)
                if remote.get('notify_url', '') != snapshot['url']:
                    request.session.pop(snapshot_key, None)
                    raise WechatError('微信通知配置已变化，请重新查询并核对现有地址用途')
                op, msg = perform_operation(channel, None, request.user, data['operation_id'],
                    'violation:' + data['action'], {'url': data['url']} if data['action'] != 'DELETE' else {})
                (messages.success if op.state == 'success' else messages.error)(request, msg)
                request.session.pop(snapshot_key, None)
                if op.state == 'success':
                    try: remote = query_remote(gw)
                    except WechatError: messages.info(request, '微信已接受操作，配置回查暂未成功，请再次查询')
                form = ViolationNotificationForm(merchant=channel, initial={'url': data['url']})
        except WechatError as error: form.add_error(None, str(error))
    records = list(channel.violations.all()[:30])
    names = dict(Merchant.objects.filter(channel=channel, access_mode='channel').values_list('mch_id', 'name'))
    for record in records: record.merchant_name = names.get(record.sub_mchid, '')
    return render(request, 'desk/channel_violations.html', {**context(), 'menu': 'merchants',
        'channel': channel, 'form': form, 'remote': remote, 'records': records})


LIMITED_FUNCTIONS = {'NO_TRANSACTION_AND_RECHARGE': '关闭收单和充值', 'NO_PAYMENT': '关闭付款', 'NO_WITHDRAWAL': '关闭提现',
    'NO_REFUND': '关闭退款', 'NO_TRANSACTION': '关闭收单', 'NO_PROFIT_SHARING': '关闭分账分出',
    'NO_PAYMENT_POINT_COMPLETE_ORDER': '关闭支付分服务结单'}
LIMITATION_REASONS = {'LICENSE_ABNORMAL': '经营证照异常', 'NO_TRADE': '无交易', 'SETTLE_ACCOUNT_ABNORMAL': '结算信息异常',
    'RISK_ABNORMAL': '风险异常', 'OTHER': '其他', 'INSPECT_ABNORMAL': '巡检异常',
    'INVALID_REPRESENTATIVE_INFORMATION': '法定代表人/负责人资料异常', 'INVALID_BUSINESS_STATUS': '经营状态异常',
    'INVALID_BUSINESS_LICENSE': '经营证照资料异常', 'INVALID_BENEFICIARY_INFORMATION': '受益所有人资料异常'}
RECOVER_WAYS = {'IRRECOVERABLE': '不可恢复', 'MODIFY_SUBJECT_INFORMATION': '修改主体资料',
    'MODIFY_SETTLE_ACCOUNT_INFORMATION': '修改结算银行账户', 'VERIFY_INACTIVE_MERCHANT_IDENTITY': '核实商户身份',
    'SUBMIT_OFFLINE_BUSINESS_SCENARIO_INFORMATION': '提交线下经营场景信息', 'SUBMIT_INFORMATION_FOR_APPEAL': '提交相关信息申诉',
    'RESOLVE_TRANSACTION_DISPUTES': '解决交易纠纷', 'MODIFY_ADMINISTRATOR_INFORMATION': '修改超级管理员',
    'CALL_CUSTOMER_SERVICE_AT_95017': '拨打微信支付客服电话95017', 'UPDATE_BUSINESS_SCENARIO_INFORMATION': '补充经营场景信息',
    'SUBMIT_CDD_INFORMATION': '填写尽调信息', 'WAITING_FOR_PLATFORM_REVIEW': '等待平台审核',
    'SUBMIT_UBO_INFORMATION': '补充受益所有人信息', 'SIGN_ANTI_FRAUD_PLEDGE_AND_VERIFY_FACE': '签署反诈承诺书并刷脸核实身份',
    'CONTACT_APPROPRIATE_AUTHORITY_FOR_CONSULTATION': '联系有权机关咨询', 'MODIFY_ABBREVIATION_INFORMATION': '修改商户简称',
    'CONFIRM_BUSINESS_TYPE': '确认经营类型', 'SUBMIT_ONLINE_BUSINESS_SCENARIO_INFORMATION': '提交线上经营场景信息',
    'CONTACT_SERVICE_PROVIDER': '联系服务商处理', 'UPDATE_DEVICE_BUSINESS_ADDRESS': '补充设备经营地址信息'}


def _functions(codes, other=''):
    names = [LIMITED_FUNCTIONS.get(code, code) for code in codes or [] if isinstance(code, str)]
    if isinstance(other, str) and other: names.append(other)
    return names


@login_required
@permission_required('desk.view_complaint', raise_exception=True)
@require_GET
def merchant_risk(request, merchant_id):
    merchant = get_object_or_404(Merchant, pk=merchant_id, access_mode='channel')
    # 每次打开页面实时查询微信管控情况，不落库。
    limitation, error, queried_at = None, '', timezone.now()
    try:
        data = gateway_for(merchant).limitations()
        if data.get('mchid', merchant.mch_id) != merchant.mch_id: raise WechatError('微信返回的商户号不匹配')
        reasons = []
        for row in data.get('recovery_specifications') or []:
            if not isinstance(row, dict): continue
            reasons.append({**row, 'reason_type': LIMITATION_REASONS.get(row.get('limitation_reason_type'), row.get('limitation_reason_type', '')),
                'functions': _functions(row.get('relate_limitations'), row.get('other_relate_limitations')),
                'recover': RECOVER_WAYS.get(row.get('recover_way'), row.get('recover_way', '')),
                'help_url': row['recover_help_url'] if str(row.get('recover_help_url', '')).startswith('https://') else '',
                'delayed': row.get('limitation_action_type') == 'LIMIT_ACTION_TYPE_DELAY_CONTROL'})
        limitation = {'functions': _functions(data.get('limited_functions'), data.get('other_limited_functions')),
                      'reasons': reasons}
    except WechatError as exc:
        error = str(exc)
        if exc.code == 'INVALID_REQUEST': error += '（渠道号须为普通服务商且与该商户存在受理关系）'
    return render(request, 'desk/merchant_risk.html', {**context(merchant), 'limitation': limitation,
        'error': error, 'queried_at': queried_at, 'records': merchant_violations(merchant)[:50]})


@login_required
@require_POST
def upload(request, merchant_id, complaint_pk):
    if not (request.user.has_perm('desk.reply_complaint') or request.user.has_perm('desk.refund_complaint')):
        return JsonResponse({'error': '无图片上传权限'}, status=403)
    complaint = get_object_or_404(Complaint, pk=complaint_pk, merchant_id=merchant_id)
    file = request.FILES.get('file')
    if not file or file.size > 2 * 1024 * 1024: return JsonResponse({'error': '请选择不超过2MB的图片'}, status=400)
    try:
        mid = gateway_for(complaint.merchant).upload(file.name, file.read())
        Media.objects.create(merchant=complaint.merchant, complaint=complaint, media_id=mid)
        return JsonResponse({'media_id': mid})
    except WechatError as error: return JsonResponse({'error': str(error)}, status=400)


@login_required
@permission_required('desk.view_complaint', raise_exception=True)
@require_GET
def image(request, merchant_id, complaint_pk):
    complaint = get_object_or_404(Complaint, pk=complaint_pk, merchant_id=merchant_id)
    mid = request.GET.get('id', '')
    if mid not in allowed_media(complaint): raise Http404()
    try:
        raw, mime = gateway_for(complaint.merchant).download(mid)
        response = HttpResponse(raw, content_type=mime)
        response['Cache-Control'] = 'private, no-store'
        return response
    except WechatError: return HttpResponse('图片读取失败', status=502)


@csrf_exempt
@require_POST
def callback(request, mch_id):
    merchant = get_object_or_404(Merchant, mch_id=mch_id, is_demo=False, access_mode='direct')
    if len(request.body) > 1024 * 1024: return JsonResponse({'code': 'FAIL', 'message': '包体超过限制'}, status=413)
    try:
        verify_signature(merchant, request.headers, request.body)
        event_id, data = decrypt_notification(merchant, request.body)
        receive_notification(merchant, event_id, data)
    except WechatError: return JsonResponse({'code': 'FAIL', 'message': '验签或解密失败'}, status=400)
    except DatabaseError: return JsonResponse({'code': 'FAIL', 'message': '通知暂未可靠保存'}, status=503)
    return HttpResponse(status=204)


@csrf_exempt
@require_POST
def channel_callback(request, mch_id):
    channel = get_object_or_404(WechatChannel, mch_id=mch_id)
    if len(request.body) > 1024 * 1024: return JsonResponse({'code': 'FAIL', 'message': '包体超过限制'}, status=413)
    try:
        verify_signature(channel, request.headers, request.body)
        event_id, data = decrypt_notification(channel, request.body, check_merchant=False)
        receive_channel_notification(channel, event_id, data)
    except WechatError: return JsonResponse({'code': 'FAIL', 'message': '验签或解密失败'}, status=400)
    except DatabaseError: return JsonResponse({'code': 'FAIL', 'message': '通知暂未可靠保存'}, status=503)
    return HttpResponse(status=204)


@csrf_exempt
@require_POST
def channel_violation_callback(request, mch_id):
    channel = get_object_or_404(WechatChannel, mch_id=mch_id)
    if len(request.body) > 1024 * 1024: return JsonResponse({'code': 'FAIL', 'message': '包体超过限制'}, status=413)
    try:
        verify_signature(channel, request.headers, request.body)
        event_id, event_type, data = decrypt_violation_notification(channel, request.body)
        receive_violation_notification(channel, event_id, event_type, data)
    except WechatError: return JsonResponse({'code': 'FAIL', 'message': '验签或解密失败'}, status=400)
    except DatabaseError: return JsonResponse({'code': 'FAIL', 'message': '通知暂未可靠保存'}, status=503)
    return HttpResponse(status=204)


@login_required
@permission_required('desk.view_operation', raise_exception=True)
def operations(request):
    rows = Operation.objects.select_related('merchant', 'channel', 'complaint', 'user')
    if request.GET.get('state') in ('success', 'failed', 'unknown', 'pending'): rows = rows.filter(state=request.GET['state'])
    return render(request, 'desk/operations.html', {**context(), 'menu': 'operations',
                  'page': Paginator(rows, 30).get_page(request.GET.get('page'))})


@login_required
@permission_required('desk.change_operation', raise_exception=True)
def resolve_operation(request, operation_id):
    operation = get_object_or_404(Operation, pk=operation_id)
    if request.method == 'POST':
        if operation.state not in ('pending', 'unknown') or request.POST.get('outcome') not in ('success', 'failed'):
            return HttpResponse('操作状态不允许确认', status=400)
        if ((operation.state == 'pending' or (not operation.complaint_id and operation.kind.startswith(('notify:', 'violation:')))) and
            operation.created_at > timezone.now() - timedelta(minutes=5)):
            messages.error(request, '操作可能仍在执行，请等待至少5分钟后核对')
        elif operation.complaint and operation.complaint.synced_at < operation.created_at:
            messages.error(request, '请先同步该投诉的最新详情和协商记录，再确认远端结果')
        elif not request.POST.get('confirmed'):
            messages.error(request, '须确认已核对微信侧实际结果')
        else:
            operation.state = request.POST['outcome']
            operation.result = f'由 {request.user.get_username()} 核对远端并确认' + ('已执行' if operation.state == 'success' else '未执行')
            operation.save(update_fields=['state', 'result'])
            messages.success(request, '已记录人工核对结果')
        return redirect('operations')
    return render(request, 'desk/resolve.html', {**context(operation.merchant), 'operation': operation})


@require_GET
def health(request):
    # 对外仅检查数据库可用，不泄露商户信息。
    from django.db import connection
    try:
        with connection.cursor() as cur: cur.execute('SELECT 1')
    except DatabaseError: return JsonResponse({'status': 'unavailable'}, status=503)
    return JsonResponse({'status': 'ok'})


@login_required
@permission_required('desk.sync_complaint', raise_exception=True)
@require_POST
def retry_job(request, merchant_id, job_id):
    job = get_object_or_404(Job, pk=job_id, merchant_id=merchant_id, state='failed')
    enqueue(job.merchant, job.kind, job.payload, f'retry:{job.pk}')
    messages.success(request, '已提交重试任务')
    return redirect('workspace', merchant_id=merchant_id)
