"""Periodic booking synchronization in the existing paid web service.

No extra paid Render service is required. Each worker may wake the loop;
a Postgres advisory lock lets only one run a batch at a time.
"""
def post_worker_init(worker):
    from app.ae1_sync import start_worker_sync
    start_worker_sync(worker.wsgi)
    from app.utils.seo_monitor import start_worker_monitor
    start_worker_monitor(worker.wsgi)

# CRM-001: allow two independent SMTP notifications after enquiry commit.
timeout = 90
