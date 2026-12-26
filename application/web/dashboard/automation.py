"""
Automation routes: recurring seed schedules and watchlists.

- ``/dashboard/schedules`` — create/list recurring seed batches; detail page
  with run-now, enable/disable, edit, delete.
- ``/dashboard/watchlists`` — create/list change-detection watchlists; detail
  page with target states, recent change events, run-now, toggle, edit, delete.
"""

import json
import logging
from datetime import datetime
from typing import Any, Optional

from flask import current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from application.crawler.url_policy import POLICY_PRESETS
from application.services.scheduler_service import SchedulerService, next_schedule_run, parse_cron
from application.services.seed_service import SeedService, canonical_seed_targets, normalize_labels
from application.services.watch_service import WatchService
from application.utils.exceptions import DocumentNotFoundError, ValidationError
from application.web.decorators import inject_services
from application.web.search.forms import SearchForm

from . import dashboardbp
from .forms import ApiTokenForm, ScheduleForm, WatchlistForm

logger = logging.getLogger(__name__)

_SCHEDULE_NUMERIC_FIELDS = (
    "max_pages_per_host",
    "max_pages_per_batch",
    "max_duration_hours",
    "concurrency_total",
    "concurrency_per_host",
    "request_timeout",
    "per_host_delay_ms",
)


def _flash_form_errors(form) -> None:
    messages = [message for errors in form.errors.values() for message in errors]
    if messages:
        flash("; ".join(messages), "error")


def _prefill_schedule_form(form: ScheduleForm, schedule: dict) -> None:
    """Load a stored schedule into the edit form (GET only)."""
    policy = schedule.get("policy") or {}
    form.name.data = schedule.get("name") or ""
    form.urls.data = schedule.get("seeds_text") or ""
    form.labels.data = ", ".join(schedule.get("labels") or [])
    form.interval_minutes.data = schedule.get("interval_minutes") or 1440
    form.cron_expression.data = schedule.get("cron_expression") or ""
    form.priority.data = schedule.get("priority") or "normal"
    preset_values = {"coverage", "max_coverage", "single_page"}
    form.preset.data = schedule.get("preset") if schedule.get("preset") in preset_values else "coverage"
    depth = policy.get("target_depth")
    form.target_depth.data = "" if depth is None else str(depth)
    for name in _SCHEDULE_NUMERIC_FIELDS:
        field = getattr(form, name, None)
        if field is not None:
            field.data = policy.get(name)
    screenshot = policy.get("screenshot_policy")
    form.screenshot_policy.data = screenshot if screenshot in ("one_per_host", "all_live", "off") else ""
    js_render = policy.get("js_render")
    form.js_render.data = js_render if js_render in ("auto", "always", "off") else ""
    form.include_regex.data = policy.get("include_regex") or ""
    form.exclude_regex.data = policy.get("exclude_regex") or ""
    form.inherit_labels.data = bool(policy.get("inherit_labels", True))


def _schedule_fields_from_form(form: ScheduleForm) -> dict:
    policy = form.policy()
    errors = policy.validate()
    if errors:
        raise ValidationError("Invalid crawl policy: " + "; ".join(errors))
    targets = canonical_seed_targets(form.urls.data or "")
    if not targets:
        raise ValidationError("Add at least one valid v3 onion URL to the schedule")
    cron = (form.cron_expression.data or "").strip()
    if cron and parse_cron(cron) is None:
        raise ValidationError("Cron expression is not valid — use 5 fields: minute hour day-of-month month weekday (e.g. 0 3 * * *).")
    name = (form.name.data or "").strip()[:160] or "Seed schedule"
    return {
        "name": name,
        "name_key": name.lower(),
        "labels": normalize_labels(form.labels.data),
        "seeds_text": "\n".join(info.url for info in targets),
        "seed_count": len(targets),
        "policy": policy.to_dict(),
        "preset": form.preset.data or "coverage",
        "priority": form.priority.data if form.priority.data in ("normal", "high") else "normal",
        "interval_minutes": int(form.interval_minutes.data),
        "cron_expression": cron or None,
    }


# ---- schedules -------------------------------------------------------------


@dashboardbp.route("/schedules", methods=["GET", "POST"])
@login_required
@inject_services("scheduler_service")
def schedules(scheduler_service: SchedulerService = None) -> Any:
    """List schedules and create a new one."""
    search_form = SearchForm(request.form)
    form = ScheduleForm()
    if request.method == "POST":
        if form.validate_on_submit():
            try:
                fields = _schedule_fields_from_form(form)
            except ValidationError as exc:
                flash(str(exc), "danger")
            else:
                if scheduler_service.schedules.find_by_name_key(fields["name_key"]) is not None:
                    flash(f"A schedule named “{fields['name']}” already exists.", "danger")
                else:
                    now = datetime.utcnow()
                    schedule_id = scheduler_service.schedules.create(
                        {
                            **fields,
                            "enabled": True,
                            "next_run_at": next_schedule_run(fields, now),
                            "last_run_at": None,
                            "last_batch_id": None,
                            "last_trigger": None,
                            "last_status": None,
                            "created_by": current_user.get_id() or "admin",
                        }
                    )
                    flash("Schedule created.", "success")
                    return redirect(url_for("dashboard.schedule_detail", schedule_id=schedule_id))
        else:
            _flash_form_errors(form)
    rows = scheduler_service.schedules.find_recent(limit=100)
    return render_template("dashboard/schedules.html", form=form, schedules=rows, policy_presets=json.dumps(POLICY_PRESETS), search_form=search_form)


@dashboardbp.route("/schedules/<schedule_id>")
@login_required
@inject_services("scheduler_service")
def schedule_detail(schedule_id: str, scheduler_service: SchedulerService = None) -> Any:
    """Schedule detail: status, controls, edit form and recent batches."""
    schedule = scheduler_service.schedules.find_by_id(schedule_id)
    if schedule is None:
        flash("Schedule not found.", "error")
        return redirect(url_for("dashboard.schedules"))
    edit_form = ScheduleForm()
    if request.method == "GET":
        _prefill_schedule_form(edit_form, schedule)
    return render_template(
        "dashboard/schedule_detail.html",
        schedule=schedule,
        batches=scheduler_service.recent_batches_for_schedule(schedule_id, limit=10),
        edit_form=edit_form,
        policy_presets=json.dumps(POLICY_PRESETS),
        search_form=SearchForm(request.form),
    )


@dashboardbp.route("/schedules/<schedule_id>/edit", methods=["POST"])
@login_required
@inject_services("scheduler_service")
def schedule_edit(schedule_id: str, scheduler_service: SchedulerService = None) -> Any:
    """Update a schedule's definition; the next run is recalculated from now."""
    schedule = scheduler_service.schedules.find_by_id(schedule_id)
    if schedule is None:
        flash("Schedule not found.", "error")
        return redirect(url_for("dashboard.schedules"))
    form = ScheduleForm()
    if form.validate_on_submit():
        try:
            fields = _schedule_fields_from_form(form)
        except ValidationError as exc:
            flash(str(exc), "danger")
        else:
            clash = scheduler_service.schedules.find_by_name_key(fields["name_key"])
            if clash is not None and clash.get("_id") != schedule.get("_id"):
                flash(f"A schedule named “{fields['name']}” already exists.", "danger")
            else:
                now = datetime.utcnow()
                fields["next_run_at"] = next_schedule_run(fields, now)
                try:
                    scheduler_service.schedules.update(schedule_id, fields)
                except DocumentNotFoundError:
                    flash("Schedule not found.", "error")
                    return redirect(url_for("dashboard.schedules"))
                flash("Schedule updated.", "success")
                return redirect(url_for("dashboard.schedule_detail", schedule_id=schedule_id))
    else:
        _flash_form_errors(form)
    return render_template(
        "dashboard/schedule_detail.html",
        schedule=schedule,
        batches=scheduler_service.recent_batches_for_schedule(schedule_id, limit=10),
        edit_form=form,
        policy_presets=json.dumps(POLICY_PRESETS),
        search_form=SearchForm(request.form),
    )


@dashboardbp.route("/schedules/<schedule_id>/run", methods=["POST"])
@login_required
@inject_services("scheduler_service")
def schedule_run(schedule_id: str, scheduler_service: SchedulerService = None) -> Any:
    """Run a schedule now."""
    schedule = scheduler_service.schedules.find_by_id(schedule_id)
    if schedule is None:
        flash("Schedule not found.", "error")
        return redirect(url_for("dashboard.schedules"))
    try:
        ok, message = scheduler_service.run_schedule(schedule, trigger="manual")
    except ValidationError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("dashboard.schedule_detail", schedule_id=schedule_id))
    except Exception as exc:
        logger.exception(f"Schedule run failed: {exc}")
        flash("Schedule run failed.", "error")
        return redirect(url_for("dashboard.schedule_detail", schedule_id=schedule_id))
    if ok:
        flash("Schedule run queued.", "success")
        return redirect(url_for("dashboard.job_detail", batch_id=message))
    flash(message, "warning")
    return redirect(url_for("dashboard.schedule_detail", schedule_id=schedule_id))


@dashboardbp.route("/schedules/<schedule_id>/toggle", methods=["POST"])
@login_required
@inject_services("scheduler_service")
def schedule_toggle(schedule_id: str, scheduler_service: SchedulerService = None) -> Any:
    """Enable or disable a schedule."""
    schedule = scheduler_service.schedules.find_by_id(schedule_id)
    if schedule is None:
        flash("Schedule not found.", "error")
        return redirect(url_for("dashboard.schedules"))
    enabled = not bool(schedule.get("enabled"))
    fields: dict = {"enabled": enabled}
    if enabled:
        fields["next_run_at"] = next_schedule_run(schedule, datetime.utcnow())
    scheduler_service.schedules.update(schedule_id, fields)
    flash("Schedule enabled." if enabled else "Schedule disabled.", "success")
    return redirect(url_for("dashboard.schedule_detail", schedule_id=schedule_id))


@dashboardbp.route("/schedules/<schedule_id>/delete", methods=["POST"])
@login_required
@inject_services("scheduler_service")
def schedule_delete(schedule_id: str, scheduler_service: SchedulerService = None) -> Any:
    """Delete a schedule (its past batches stay in history)."""
    try:
        scheduler_service.schedules.delete(schedule_id)
    except DocumentNotFoundError:
        flash("Schedule not found.", "error")
    else:
        flash("Schedule deleted; its batches remain in Crawl jobs.", "success")
    return redirect(url_for("dashboard.schedules"))


# ---- watchlists ------------------------------------------------------------


@dashboardbp.route("/watchlists", methods=["GET", "POST"])
@login_required
@inject_services("watch_service")
def watchlists(watch_service: WatchService = None) -> Any:
    """List watchlists and create a new one."""
    search_form = SearchForm(request.form)
    form = WatchlistForm()
    if request.method == "POST":
        if form.validate_on_submit():
            try:
                watchlist_id = watch_service.create(
                    form.name.data,
                    form.labels.data or "",
                    form.targets.data or "",
                    form.interval_minutes.data,
                    enabled=form.enabled.data,
                    created_by=current_user.get_id() or "admin",
                )
            except ValidationError as exc:
                flash(str(exc), "danger")
            else:
                flash("Watchlist created.", "success")
                return redirect(url_for("dashboard.watchlist_detail", watchlist_id=watchlist_id))
        else:
            _flash_form_errors(form)
    return render_template(
        "dashboard/watchlists.html",
        form=form,
        watchlists=watch_service.list_watchlists(),
        recent_events=watch_service.recent_events(limit=15),
        search_form=search_form,
    )


@dashboardbp.route("/watchlists/<watchlist_id>")
@login_required
@inject_services("watch_service")
def watchlist_detail(watchlist_id: str, watch_service: WatchService = None) -> Any:
    """Watchlist detail: targets/states, change events and controls."""
    detail = watch_service.get(watchlist_id)
    if detail is None:
        flash("Watchlist not found.", "error")
        return redirect(url_for("dashboard.watchlists"))
    edit_form = WatchlistForm()
    if request.method == "GET":
        watchlist = detail["watchlist"]
        edit_form.name.data = watchlist.get("name") or ""
        edit_form.labels.data = ", ".join(watchlist.get("labels") or [])
        edit_form.interval_minutes.data = watchlist.get("interval_minutes") or 1440
        edit_form.targets.data = "\n".join(watchlist.get("targets") or [])
        edit_form.enabled.data = bool(watchlist.get("enabled", True))
    return render_template(
        "dashboard/watchlist_detail.html",
        watchlist_id=watchlist_id,
        edit_form=edit_form,
        search_form=SearchForm(request.form),
        **detail,
    )


@dashboardbp.route("/watchlists/<watchlist_id>/edit", methods=["POST"])
@login_required
@inject_services("watch_service")
def watchlist_edit(watchlist_id: str, watch_service: WatchService = None) -> Any:
    """Update a watchlist's name, labels, targets and interval."""
    form = WatchlistForm()
    if form.validate_on_submit():
        try:
            watch_service.update(watchlist_id, form.name.data, form.labels.data or "", form.targets.data or "", form.interval_minutes.data)
            detail = watch_service.get(watchlist_id)
            if detail is not None:
                watch_service.set_enabled(watchlist_id, bool(form.enabled.data))
            flash("Watchlist updated.", "success")
        except ValidationError as exc:
            flash(str(exc), "danger")
    else:
        _flash_form_errors(form)
    return redirect(url_for("dashboard.watchlist_detail", watchlist_id=watchlist_id))


@dashboardbp.route("/watchlists/<watchlist_id>/run", methods=["POST"])
@login_required
@inject_services("watch_service")
def watchlist_run(watchlist_id: str, watch_service: WatchService = None) -> Any:
    """Run a watchlist check now."""
    ok, message = watch_service.run_now(watchlist_id)
    if ok:
        flash("Watchlist check queued.", "success")
        return redirect(url_for("dashboard.job_detail", batch_id=message))
    flash(message, "warning" if message == "Another run of this watchlist is still active" else "error")
    return redirect(url_for("dashboard.watchlist_detail", watchlist_id=watchlist_id))


@dashboardbp.route("/watchlists/<watchlist_id>/toggle", methods=["POST"])
@login_required
@inject_services("watch_service")
def watchlist_toggle(watchlist_id: str, watch_service: WatchService = None) -> Any:
    """Enable or disable a watchlist."""
    detail = watch_service.get(watchlist_id)
    if detail is None:
        flash("Watchlist not found.", "error")
        return redirect(url_for("dashboard.watchlists"))
    enabled = not bool(detail["watchlist"].get("enabled"))
    watch_service.set_enabled(watchlist_id, enabled)
    flash("Watchlist enabled." if enabled else "Watchlist disabled.", "success")
    return redirect(url_for("dashboard.watchlist_detail", watchlist_id=watchlist_id))


@dashboardbp.route("/watchlists/<watchlist_id>/delete", methods=["POST"])
@login_required
@inject_services("watch_service")
def watchlist_delete(watchlist_id: str, watch_service: WatchService = None) -> Any:
    """Delete a watchlist and its stored state/events."""
    if watch_service.delete(watchlist_id):
        flash("Watchlist deleted.", "success")
    else:
        flash("Watchlist not found.", "error")
    return redirect(url_for("dashboard.watchlists"))


# ---- API tokens -------------------------------------------------------------


@dashboardbp.route("/api-tokens", methods=["GET", "POST"])
@login_required
@inject_services("api_token_service")
def api_tokens(api_token_service=None) -> Any:
    """List API tokens and create a new one (raw value shown once)."""
    search_form = SearchForm(request.form)
    form = ApiTokenForm()
    new_token = None
    if request.method == "POST":
        if form.validate_on_submit():
            scopes = [
                name
                for name, enabled in (
                    ("read", form.scope_read.data),
                    ("submit", form.scope_submit.data),
                    ("admin", form.scope_admin.data),
                )
                if enabled
            ]
            if not scopes:
                flash("Select at least one scope.", "danger")
            else:
                new_token = api_token_service.create(
                    form.name.data,
                    scopes,
                    created_by=current_user.get_id() or "admin",
                    expires_days=form.expires_days.data,
                )
        else:
            _flash_form_errors(form)
    return render_template(
        "dashboard/api_tokens.html",
        form=form,
        tokens=api_token_service.list_tokens(),
        new_token=new_token,
        public_base_url=(getattr(current_app.settings, "PUBLIC_BASE_URL", "") or "").rstrip("/"),
        now_utc=datetime.utcnow(),
        search_form=search_form,
    )


@dashboardbp.route("/api-tokens/<token_id>/revoke", methods=["POST"])
@login_required
@inject_services("api_token_service")
def api_token_revoke(token_id: str, api_token_service=None) -> Any:
    """Revoke an API token."""
    ok = api_token_service.revoke(token_id)
    flash("API token revoked." if ok else "Token not found or already revoked.", "success" if ok else "warning")
    return redirect(url_for("dashboard.api_tokens"))
