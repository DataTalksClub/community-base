from django.core.management.base import BaseCommand

from community_base.coursework.deadlines import close_due_deadlines


class Command(BaseCommand):
    help = "Close dated coursework when its deadline plus grace period has elapsed."

    def handle(self, *args, **options):
        for stage, count in close_due_deadlines().items():
            self.stdout.write(f"{stage}: {count}")
