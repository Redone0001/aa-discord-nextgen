from math import isfinite
from time import sleep

from django.core.management.base import BaseCommand, CommandError

from ...dispatcher import dispatch_one
from ...transport import BacklogClient


class Command(BaseCommand):
    help = "Process the Discord role backlog on a dedicated worker."

    def add_arguments(self, parser):
        parser.add_argument("--window", type=int, default=50)
        parser.add_argument("--interval", type=float, default=0.1)
        parser.add_argument("--poll", type=float, default=1.0)
        parser.add_argument("--once", action="store_true")

    def handle(self, *args, window, interval, poll, once, **options):
        if window < 1 or any(
            not isfinite(value) or value <= 0 for value in (interval, poll)
        ):
            raise CommandError("Window, interval, and poll must be positive.")
        client = BacklogClient()
        try:
            while True:
                worked = dispatch_one(client, window)
                if once:
                    return
                sleep(interval if worked else poll)
        except KeyboardInterrupt:
            return
