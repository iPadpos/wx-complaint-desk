import signal
import time
from django.core.management.base import BaseCommand
from django.db import close_old_connections
from desk.services import process_job
from desk.background_sync import schedule_syncs


class Command(BaseCommand):
    help = '消费MySQL同步任务；15分钟补拉、30分钟老单补偿，后台查询按调用账号限速'

    def add_arguments(self, parser): parser.add_argument('--once', action='store_true')

    def handle(self, *args, **options):
        running, last_schedule = True, 0
        def stop(*_):
            nonlocal running
            running = False
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        while running:
            close_old_connections()
            if not options['once'] and time.monotonic() - last_schedule >= 15:
                schedule_syncs()
                last_schedule = time.monotonic()
            did_work = process_job()
            if not did_work:
                if options['once']: break
                time.sleep(1)
        self.stdout.write('同步工作进程已退出')
