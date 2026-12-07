import os
from celery import Celery
from celery.signals import setup_logging

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'PartsTrackerApp.settings')

app = Celery('PartsTracker')
# All Celery configuration — the beat schedule and the time zone included — is in
# settings.py, as CELERY_-prefixed names. A schedule or time zone set here as well
# competes with it (this file once had a second schedule that never ran).
app.config_from_object('django.conf:settings', namespace='CELERY')
app.autodiscover_tasks()


@setup_logging.connect
def _use_django_logging(**kwargs):
    """Leave logging to settings.LOGGING (applied by django.setup()). Celery's own setup
    adds a root handler on stderr, and the platform labels every stderr line an error."""
