"""
Seed Studio and crawl job watcher routes.

``/dashboard/seeds`` classifies a seed list before anything is queued and then
starts the batch. ``/dashboard/jobs`` lists batches and ``/dashboard/jobs/<id>``
is the live watcher: progress, log tail, depth histogram, hosts and per-page
outcomes, refreshed by polling ``/status``.
"""

import json
import logging
import os
import re
import time
from datetime import datetime
import re
from typing import Any, Dict, Optional

from flask import Response, abort, current_app, flash, jsonify, redirect, render_template, request, stream_with_context, url_for
from flask_login import current_user, login_required
from werkzeug.utils import secure_filename

from application.config.constants import MAX_SEEDS_PER_BATCH
from application.crawler.url_policy import CrawlPolicy, POLICY_PRESETS
from application.repositories.crawl_job_repository import CrawlJobRepository
from application.repositories.seed_batch_repository import SeedBatchRepository
from application.web.paginate import create_pagination
from application.services.job_service import JobService
from application.services.seed_service import SeedService
from application.utils.exceptions import ValidationError
from application.web.decorators import inject_services
from application.web.search.forms import SearchForm

from . import dashboardbp
from .forms import RequeueForm, SeedStudioForm

logger = logging.getLogger(__name__)

MAX_SEED_FILE_BYTES = 4 * 1024 * 1024
MAX_SEED_TEXT_BYTES = 8 * 1024 * 1024


def _read_seed_file(settings, filename: str) -> Optional[str]:
    """Read a previously stored seed file by basename (no path traversal)."""
    base = os.path.basename(filename or "")
    if not base:
        return None
    path = os.path.join(settings.SEED_UPLOAD_DIR, base)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read(MAX_SEED_FILE_BYTES)
    except OSError as exc:
        logger.warning(f"Could not read stored seed file {base}: {exc}")
        return None


@dashboardbp.route("/seeds", methods=["GET", "POST"])
@login_required
@inject_services("seed_service", "job_service", "settings")
def seeds(seed_service: SeedService = None, job_service: JobService = None, settings=None) -> Any:
    """Seed Studio: classify, preview and commit a seed list."""
    search_form = SearchForm(request.form)
    form = SeedStudioForm()
    preview: Optional[Dict[str, Any]] = None
    policy: Optional[CrawlPolicy] = None

    if request.method == "POST":
        if form.validate_on_submit():
            text = form.urls.data or ""
            stored_name = form.stored_file.data or None
            if form.seed_file.data and getattr(form.seed_file.data, "filename", ""):
                upload = form.seed_file.data
                content = upload.read(MAX_SEED_FILE_BYTES + 1)
                if len(content) > MAX_SEED_FILE_BYTES:
                    flash("Seed file is larger than 4 MB.", "error")
                else:
                    decoded = content.decode("utf-8", errors="replace")
                    if decoded:
                        text = (text + "\n" + decoded) if text else decoded
                    try:
                        safe_name = secure_filename(upload.filename or "seeds.txt") or "seeds.txt"
                        stored_name = f"{int(time.time())}-{safe_name}"
                        with open(os.path.join(settings.SEED_UPLOAD_DIR, stored_name), "wb") as handle:
                            handle.write(content)
                    except OSError as exc:
                        logger.warning(f"Could not store uploaded seed file: {exc}")
                        stored_name = None
            elif stored_name:
                stored_text = _read_seed_file(settings, stored_name)
                if stored_text:
                    text = (text + "\n" + stored_text) if text else stored_text

            policy = form.policy()
            errors = policy.validate()
            if errors:
                flash("Invalid crawl policy: " + "; ".join(errors), "error")
                policy = None
            elif not text.strip():
                flash("Paste onion URLs or choose a seed file first.", "warning")
            elif len(text) > MAX_SEED_TEXT_BYTES:
                flash("Seed input is larger than 8 MB — split it into several batches.", "error")
            elif form.preview.data:
                try:
                    preview = seed_service.preview(text)
                except Exception as exc:
                    logger.exception(f"Seed preview failed: {exc}")
                    flash("Could not classify the seed list.", "error")
            elif form.commit.data:
                try:
                    excluded = json.loads(form.excluded.data or "[]")
                except (TypeError, ValueError):
                    excluded = []
                if not isinstance(excluded, list):
                    excluded = []
                try:
                    batch_id = seed_service.commit(
                        text,
                        label=form.label.data or "",
                        labels=form.labels.data or "",
                        policy=policy,
                        preset=form.preset.data or "coverage",
                        source="studio",
                        submitted_by=current_user.get_id() or "admin",
                        excluded_urls=[str(item) for item in excluded],
                        source_file=stored_name,
                        priority=form.priority.data or "normal",
                    )
                except ValidationError as exc:
                    flash(str(exc), "danger")
                except Exception as exc:
                    logger.exception(f"Seed commit failed: {exc}")
                    flash("An error occurred while queueing the batch.", "error")
                else:
                    flash("Seed batch queued.", "success")
                    return redirect(url_for("dashboard.job_detail", batch_id=batch_id))
        else:
            messages = [message for errors in form.errors.values() for message in errors]
            if messages:
                flash("; ".join(messages), "error")

    active_batches = [batch for batch in job_service.list_batches(limit=8) if batch["status"] in ("queued", "running", "paused")]
    return render_template(
        "dashboard/seeds.html",
        form=form,
        preview=preview,
        policy=policy,
        policy_presets=json.dumps(POLICY_PRESETS),
        active_batches=active_batches,
        max_seeds=MAX_SEEDS_PER_BATCH,
        search_form=search_form,
    )


@dashboardbp.route("/jobs")
@login_required
@inject_services("job_service")
def jobs(job_service: JobService = None) -> Any:
    """List crawl batches, newest first."""
    job_service.reconcile_if_due()
    search_form = SearchForm(request.form)
    batches = job_service.list_batches(limit=50)
    active = [batch for batch in batches if batch["status"] in ("queued", "running", "paused")]
    return render_template("dashboard/jobs.html", batches=batches, active_count=len(active), search_form=search_form)


@dashboardbp.route("/jobs/export")
@login_required
@inject_services("export_service")
def export_batches(export_service=None) -> Response:
    """CSV of every crawl batch with its policy summary and stats."""
    return Response(
        stream_with_context(export_service.batches_csv()),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=poopak_batches.csv"},
    )


@dashboardbp.route("/dead-letter")
@login_required
def dead_letter() -> Any:
    """Inbox of failed jobs and jobs skipped when a host was declared down."""
    search_form = SearchForm(request.form)
    database = current_app.db_connection.get_database()
    jobs_repo = CrawlJobRepository(database)
    batches_repo = SeedBatchRepository(database)
    batch_filter = (request.args.get("batch") or "").strip() or None
    if batch_filter and not re.fullmatch(r"[0-9a-f]{24}", batch_filter):
        batch_filter = None
    try:
        page = max(1, int(request.args.get("page") or 1))
    except (TypeError, ValueError):
        page = 1
    per_page = 25
    total = jobs_repo.count_dead_letters(batch_filter)
    pagination = create_pagination(page, per_page, total)
    rows = jobs_repo.dead_letters(batch_filter, limit=per_page, skip=(page - 1) * per_page)
    batch_ids = list({row.get("batch_id") for row in rows if row.get("batch_id")})
    batch_labels = {}
    if batch_ids:
        for batch in database["seed_batches"].find({"_id": {"$in": batch_ids}}, {"label": 1}):
            batch_labels[batch["_id"]] = batch.get("label") or str(batch["_id"])
    prepared = []
    for row in rows:
        row = dict(row)
        row["batch_label"] = batch_labels.get(row.get("batch_id")) or (str(row.get("batch_id")) if row.get("batch_id") else "—")
        row["batch_id_str"] = str(row.get("batch_id")) if row.get("batch_id") else None
        prepared.append(row)
    batches_summary = []
    for summary in jobs_repo.dead_letter_batches(limit=25):
        batch = batches_repo.find_by_id(summary.get("_id")) if summary.get("_id") else None
        summary = dict(summary)
        summary["batch_label"] = (batch or {}).get("label") or (str(summary.get("_id")) if summary.get("_id") else "—")
        summary["batch_id_str"] = str(summary.get("_id")) if summary.get("_id") else None
        batches_summary.append(summary)
    return render_template(
        "dashboard/dead_letter.html",
        rows=prepared,
        total=total,
        pagination=pagination,
        batch_filter=batch_filter,
        batches=batches_summary,
        search_form=search_form,
    )


@dashboardbp.route("/jobs/<batch_id>")
@login_required
@inject_services("job_service", "share_service")
def job_detail(batch_id: str, job_service: JobService = None, share_service=None) -> Any:
    """Live watcher for one crawl batch."""
    job_service.reconcile_if_due()
    snapshot = job_service.snapshot(batch_id)
    if snapshot is None:
        flash("Crawl batch not found.", "error")
        return redirect(url_for("dashboard.jobs"))
    policy = snapshot["policy"]
    requeue_form = RequeueForm()
    requeue_form.target_depth.data = "unlimited" if policy.get("target_depth") is None else str(policy.get("target_depth"))
    requeue_form.max_pages_per_host.data = policy.get("max_pages_per_host")
    requeue_form.max_pages_per_batch.data = policy.get("max_pages_per_batch")
    requeue_form.max_duration_hours.data = policy.get("max_duration_hours")
    return render_template(
        "dashboard/job_detail.html",
        snap=snapshot,
        batch_id=batch_id,
        requeue_form=requeue_form,
        shares=share_service.list_for_batch(batch_id) if share_service else [],
        now_utc=datetime.utcnow(),
        search_form=SearchForm(request.form),
    )


@dashboardbp.route("/jobs/<batch_id>/status")
@login_required
@inject_services("job_service")
def job_status(batch_id: str, job_service: JobService = None) -> Response:
    """JSON snapshot polled by the watcher."""
    job_service.reconcile_if_due()
    snapshot = job_service.snapshot(batch_id)
    if snapshot is None:
        return jsonify({"error": "not_found"}), 404
    response = jsonify(snapshot)
    response.headers["Cache-Control"] = "no-store"
    return response


@dashboardbp.route("/jobs/<batch_id>/export")
@login_required
@inject_services("export_service", "job_service")
def export_jobs(batch_id: str, export_service=None, job_service: JobService = None) -> Response:
    """Per-batch job export as CSV (default) or JSON (?format=json)."""
    if job_service.batches.find_by_id(batch_id) is None:
        abort(404)
    fmt = (request.args.get("format") or "csv").lower()
    safe_id = re.sub(r"[^0-9a-f]", "", batch_id) or "batch"
    if fmt == "json":
        return Response(
            stream_with_context(export_service.jobs_json(batch_id)),
            mimetype="application/json",
            headers={"Content-Disposition": f"attachment; filename=poopak_jobs_{safe_id}.json"},
        )
    return Response(
        stream_with_context(export_service.jobs_csv(batch_id)),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=poopak_jobs_{safe_id}.csv"},
    )


@dashboardbp.route("/jobs/<batch_id>/report")
@login_required
@inject_services("export_service")
def job_report(batch_id: str, export_service=None) -> Any:
    """Printable batch report page."""
    report = export_service.batch_report(batch_id)
    if report is None:
        abort(404)
    return render_template("dashboard/batch_report.html", report=report, batch_id=batch_id, search_form=SearchForm(request.form))


@dashboardbp.route("/jobs/<batch_id>/report.json")
@login_required
@inject_services("export_service")
def job_report_json(batch_id: str, export_service=None) -> Response:
    """Batch report as JSON."""
    report = export_service.batch_report(batch_id)
    if report is None:
        return jsonify({"error": "not_found"}), 404
    return jsonify(report)


@dashboardbp.route("/jobs/<batch_id>/export/<fmt>")
@login_required
@inject_services("export_service")
def export_structured(batch_id: str, fmt: str, export_service=None) -> Response:
    """STIX 2.1 or MISP export of the onion services in a batch."""
    if fmt == "stix":
        payload = export_service.batch_stix(batch_id)
        filename = f"poopak_batch_{batch_id}.stix.json"
    elif fmt == "misp":
        payload = export_service.batch_misp(batch_id)
        filename = f"poopak_batch_{batch_id}.misp.json"
    else:
        abort(404)
    if payload is None:
        abort(404)
    return Response(
        json.dumps(payload, ensure_ascii=False, indent=2),
        mimetype="application/json",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@dashboardbp.route("/jobs/<batch_id>/share", methods=["POST"])
@login_required
@inject_services("share_service")
def job_share_create(batch_id: str, share_service=None) -> Any:
    """Create an expiring read-only share link for a batch report."""
    try:
        ttl_hours = int(request.form.get("ttl_hours") or 168)
    except (TypeError, ValueError):
        ttl_hours = 168
    created = share_service.create(batch_id, ttl_hours=ttl_hours, created_by=current_user.get_id() or "admin")
    if created is None:
        flash("Batch not found.", "error")
        return redirect(url_for("dashboard.jobs"))
    settings = current_app.settings
    base = (getattr(settings, "PUBLIC_BASE_URL", "") or "").rstrip("/") or request.url_root.rstrip("/")
    link = f"{base}/share/{created['raw_token']}"
    expires = created["expires_at"].strftime("%Y-%m-%d %H:%M UTC")
    flash(f"Share link created (shown once, expires {expires}): {link}", "success")
    return redirect(url_for("dashboard.job_detail", batch_id=batch_id))


@dashboardbp.route("/shares/<share_id>/revoke", methods=["POST"])
@login_required
@inject_services("share_service")
def share_revoke(share_id: str, share_service=None) -> Any:
    """Revoke a share link."""
    ok = share_service.revoke(share_id)
    flash("Share link revoked." if ok else "Share link not found or already revoked.", "success" if ok else "warning")
    batch_id = request.form.get("batch_id") or ""
    if re.fullmatch(r"[0-9a-f]{24}", batch_id):
        return redirect(url_for("dashboard.job_detail", batch_id=batch_id))
    return redirect(url_for("dashboard.jobs"))


@dashboardbp.route("/jobs/<batch_id>/<action>", methods=["POST"])
@login_required
@inject_services("job_service")
def job_action(batch_id: str, action: str, job_service: JobService = None) -> Any:
    """Control a batch: pause, resume, cancel, retry or requeue."""
    if action == "pause":
        ok, message = job_service.pause(batch_id)
    elif action == "resume":
        ok, message = job_service.resume(batch_id)
    elif action == "cancel":
        ok, message = job_service.cancel(batch_id)
    elif action == "retry":
        ok, message = job_service.retry(batch_id)
    elif action == "continue_skipped":
        ok, message = job_service.continue_budget_skipped(
            batch_id,
            overrides={"max_pages_per_host": 5000, "max_duration_hours": 720},
        )
    elif action == "requeue":
        form = RequeueForm()
        if not form.validate_on_submit():
            flash("Invalid requeue form.", "error")
            return redirect(url_for("dashboard.job_detail", batch_id=batch_id))
        depth = form.target_depth.data
        overrides = {
            "target_depth": None if depth == "unlimited" else int(depth),
            "max_pages_per_host": form.max_pages_per_host.data,
            "max_pages_per_batch": form.max_pages_per_batch.data,
            "max_duration_hours": form.max_duration_hours.data,
        }
        ok, message = job_service.requeue(batch_id, overrides, submitted_by=current_user.get_id() or "admin")
        if ok:
            flash("Requeued as a new batch; history of this batch is preserved.", "success")
            return redirect(url_for("dashboard.job_detail", batch_id=message))
    else:
        abort(404)
    flash(message, "success" if ok else "danger")
    return redirect(url_for("dashboard.job_detail", batch_id=batch_id))
