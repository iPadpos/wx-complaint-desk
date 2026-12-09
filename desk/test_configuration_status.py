import tempfile
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.contrib.auth.models import Permission, User
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from .models import Merchant, WechatChannel
from .views import context
from .wechat import configuration_errors


class ConfigurationStatusTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_superuser('configuration-review', '', None)

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.private = self.root / 'private.pem'
        self.private.write_bytes(key.private_bytes(serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        self.private.chmod(0o600)
        self.public = self.root / 'public.pem'
        self.public.write_bytes(key.public_key().public_bytes(serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo))
        self.credentials = dict(serial_no='TEST-SERIAL', api_v3_key='x' * 32,
            private_key_path=str(self.private), public_key_id='TEST-KEY-ID', public_key_path=str(self.public))
        self.client.force_login(self.user)

    def merchant(self, mch_id='1990000901', **kwargs):
        return Merchant.objects.create(name='状态测试商户', mch_id=mch_id, **{**self.credentials, **kwargs})

    def test_missing_files_mark_both_sidebar_modes_and_explain_in_management_and_workspace(self):
        merchant = self.merchant(private_key_path=str(self.root / 'missing-key.pem'),
                                 public_key_path=str(self.root / 'missing-public.pem'))
        with patch('desk.views.gateway_for') as gateway:
            response = self.client.get('/merchants/')
            gateway.assert_not_called()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '配置异常')
        self.assertContains(response, '自动同步未就绪')
        self.assertContains(response, '查看原因')
        self.assertContains(response, '私钥文件不存在，请重新上传')
        self.assertContains(response, '微信验签文件不存在，请重新上传')
        self.assertContains(response, 'class="merchant-configuration-mark"', count=2)
        self.assertNotContains(response, str(self.root))
        self.assertNotContains(response, self.credentials['api_v3_key'])
        workspace = self.client.get(f'/merchants/{merchant.pk}/')
        self.assertContains(workspace, 'id="merchant-configuration-errors"')
        self.assertContains(workspace, '私钥文件不存在，请重新上传')
        self.assertContains(workspace, f'href="/merchants/{merchant.pk}/edit/"')

    def test_configuration_fix_clears_status_on_next_request_without_synchronizing(self):
        merchant = self.merchant(private_key_path=str(self.root / 'restored.pem'))
        self.assertContains(self.client.get('/merchants/'), '配置异常')
        (self.root / 'restored.pem').write_bytes(self.private.read_bytes())
        (self.root / 'restored.pem').chmod(0o600)
        with patch('desk.views.gateway_for') as gateway:
            response = self.client.get('/merchants/')
            gateway.assert_not_called()
        self.assertNotContains(response, '配置异常')
        self.assertContains(response, '已启用')
        self.assertEqual(configuration_errors(merchant), [])

    def test_channels_use_actual_calling_account_and_point_to_its_configuration(self):
        channel = WechatChannel.objects.create(name='共用渠道', mch_id='1990000999',
            **{**self.credentials, 'private_key_path': str(self.root / 'missing.pem')})
        a = self.merchant(access_mode='channel', channel=channel)
        self.merchant('1990000902', access_mode='channel', channel=channel)
        self.merchant('1990000903')
        with patch('desk.views.configuration_errors', wraps=configuration_errors) as check:
            response = self.client.get('/merchants/')
        self.assertEqual(check.call_count, 2)  # 同一渠道一次，直连账号一次。
        rows = list(response.context['rows'])
        self.assertTrue(rows[0].configuration_errors)
        self.assertEqual(rows[1].configuration_errors, rows[0].configuration_errors)
        self.assertEqual(rows[2].configuration_errors, [])
        self.assertContains(response, '配置来源：渠道账号「共用渠道」')
        self.assertContains(response, f'href="/channels/{channel.pk}/edit/"')
        self.assertContains(self.client.get(f'/merchants/{a.pk}/'), '完善渠道配置')

    def test_configuration_status_keeps_disabled_state_visible(self):
        self.merchant(enabled=False, private_key_path=str(self.root / 'missing.pem'))
        response = self.client.get('/merchants/')
        self.assertContains(response, '配置异常')
        self.assertContains(response, '已停用')
        self.assertNotContains(response, '已启用 · 自动同步未就绪')

    def test_reader_can_see_reason_but_has_no_configuration_edit_link(self):
        merchant = self.merchant(private_key_path=str(self.root / 'missing.pem'))
        reader = User.objects.create_user('configuration-reader', password=None)
        reader.user_permissions.add(*Permission.objects.filter(content_type__app_label='desk',
                                    codename__in=['view_merchant', 'view_complaint']))
        self.client.force_login(reader)
        response = self.client.get('/merchants/')
        self.assertContains(response, '私钥文件不存在，请重新上传')
        self.assertNotContains(response, f'href="/merchants/{merchant.pk}/edit/"')
        reader.user_permissions.clear()
        self.assertEqual(self.client.get('/merchants/').status_code, 403)

    def test_file_failure_reasons_are_specific_without_exposing_paths(self):
        merchant = self.merchant()
        for exception, expected in [(PermissionError('/private/sensitive.pem'), '没有读取权限'),
                                    (IsADirectoryError('/private/sensitive.pem'), '路径指向文件夹'),
                                    (ValueError('sensitive key bytes'), '私钥路径、权限或格式不正确')]:
            with self.subTest(exception=type(exception).__name__), \
                    patch('desk.wechat.load_private', side_effect=exception):
                errors = configuration_errors(merchant)
                self.assertEqual(len(errors), 1)
                self.assertIn(expected, errors[0])
                self.assertNotIn('sensitive', errors[0])
        merchant.secondary_key_id = 'SECONDARY-KEY'
        merchant.secondary_key_path = str(self.root / 'missing-secondary.pem')
        self.assertEqual(configuration_errors(merchant), ['备用验签文件不存在，请重新上传'])

    def test_shared_channel_status_has_no_per_merchant_queries(self):
        channel = WechatChannel.objects.create(name='正常渠道', mch_id='1990000999', **self.credentials)
        for index in range(3):
            self.merchant(f'199000090{index}', access_mode='channel', channel=channel)
        with CaptureQueriesContext(connection) as queries, \
                patch('desk.views.configuration_errors', wraps=configuration_errors) as check:
            ctx = context()
            self.assertTrue(all(not m.configuration_errors for m in ctx['merchants']))
        self.assertEqual(len(queries), 1)
        check.assert_called_once()
