from celery import shared_task

from .backlog import DISCORD_QUEUE, queue_member


@shared_task(queue=DISCORD_QUEUE, ignore_result=True)
def sync_member_roles(user_id):
    """Accept role tasks published by earlier releases."""
    queue_member(user_id)
