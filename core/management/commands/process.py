import logging
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections
from django.utils import timezone

from core import jobs
from core.models import Heartbeat, Mail
from core.support import deliver

logger = logging.getLogger("updater")


class Command(BaseCommand):
    help = "Run the durable import or mail worker."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")
        parser.add_argument("--mail", action="store_true")

    def handle(self, *args, **opts):
        tick = 0
        mail = opts["mail"]
        while True:
            close_old_connections()
            try:
                if time.monotonic() >= tick:
                    if mail:
                        Heartbeat.objects.update_or_create(name="mail", defaults={"at": timezone.now()})
                        # If SMTP may have accepted a message, don't silently duplicate it.
                        Mail.objects.filter(state="sending", due__lt=timezone.now()).update(state="failed")
                        jobs.clean()
                    else:
                        jobs.pulse()
                    tick = time.monotonic() + 25
                if mail:
                    worked = deliver()
                else:
                    run = jobs.claim()
                    worked = bool(run)
                    if run:
                        jobs.execute(run)
            except Exception as exc:
                logger.error("Worker loop: %s", type(exc).__name__)
                if opts["once"]:
                    raise
                time.sleep(3)
                worked = False
            if opts["once"]:
                break
            if not worked:
                time.sleep(2 if mail else 0.75)
