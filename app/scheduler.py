"""Mise's first scheduler — an in-process daemon thread for recurring retainers.

It wakes on an interval and runs the due recurring plans, generating DRAFT
invoices only — it never sends or charges (the manual-send doctrine is intact:
Kevin still clicks Send, Stripe still collects). It is deliberately the simplest
thing that works: no cron, no run_at column, no second process. The sweep is
idempotent (the period claim in recurring.generate_for_plan dedupes per month),
so the loop can fire as often as it likes and a plan still gets exactly one draft
per period.

The thread WAITS one interval before its first sweep — there is no sweep-on-boot.
That keeps test lifespan cycles from generating anything, and in production it
just means a due monthly draft is caught up within one interval of a restart,
which is plenty for a monthly event.
"""

import logging
import threading

from . import (
    anniversary_nudges,
    booking_reminders,
    config,
    contract_reminders,
    deadman,
    digest,
    gallery_reminders,
    invoice_dunning,
    jobs,
    ops_monitor,
    project_workflows,
    review_requests,
    scheduling,
    zip_cache,
)
from .admin import recurring, uploads

log = logging.getLogger("mise.scheduler")

_stop = threading.Event()
_thread: threading.Thread | None = None


def _loop() -> None:
    while not _stop.wait(config.RECURRING_TICK_SECONDS):
        try:
            recurring.run_due_plans()
        except Exception:
            log.exception("recurring sweep failed")
        try:
            booking_reminders.sweep()
        except Exception:
            log.exception("booking reminder sweep failed")
        try:
            project_workflows.sweep()
        except Exception:
            log.exception("project workflow sweep failed")
        try:
            gallery_reminders.sweep()
        except Exception:
            log.exception("gallery reminder sweep failed")
        try:
            review_requests.sweep()
        except Exception:
            log.exception("review ask sweep failed")
        try:
            invoice_dunning.sweep()
        except Exception:
            log.exception("invoice dunning sweep failed")
        try:
            contract_reminders.sweep()
        except Exception:
            log.exception("contract reminder sweep failed")
        try:
            anniversary_nudges.sweep()
        except Exception:
            log.exception("anniversary nudge sweep failed")
        try:
            ops_monitor.sweep()
        except Exception:
            log.exception("ops monitor sweep failed")
        try:
            jobs.prune_done()
        except Exception:
            log.exception("job retention sweep failed")
        try:
            zip_cache.sweep()
        except Exception:
            log.exception("zip cache sweep failed")
        try:
            uploads.sweep()
        except Exception:
            log.exception("staged upload sweep failed")
        try:
            scheduling.expire_pending_payments()
        except Exception:
            log.exception("booking payment-hold sweep failed")
        try:
            digest.sweep()
        except Exception:
            log.exception("weekly digest sweep failed")
        # Last, and outside every sweep's own try: reaching here means the loop
        # itself completed a pass. Individual sweeps failing is what Telegram is
        # for; this answers the different question of whether anything is
        # running at all, which nothing on this host can answer about itself.
        try:
            deadman.ping()
        except Exception:
            log.exception("dead-man ping failed")


def start() -> None:
    global _thread
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="mise-recurring", daemon=True)
    _thread.start()
    log.info("recurring scheduler up (every %ss, drafts only)", config.RECURRING_TICK_SECONDS)


def stop() -> None:
    global _thread
    _stop.set()
    if _thread:
        _thread.join(timeout=2)
        _thread = None
