"""
Forms for dashboard views.

This module defines WTForms for dashboard operations including
statistics range selection, seed studio submission and batch requeueing.
"""

from flask_wtf import FlaskForm
from flask_wtf.file import FileField, FileRequired
from wtforms import BooleanField, DateField, HiddenField, IntegerField, SelectField, StringField, SubmitField, TextAreaField, validators
from wtforms.validators import DataRequired, Length, NumberRange, Optional

from application.crawler.url_policy import CrawlPolicy, policy_from_preset

DEPTH_CHOICES = [("unlimited", "Unlimited — onion-only breadth-first")] + [
    (str(level), f"{level} — {'seeds only' if level == 0 else 'follow links'}") for level in range(10)
]
PRIORITY_CHOICES = [
    ("normal", "Normal"),
    ("high", "High — preempts normal batches"),
]
PRESET_CHOICES = [
    ("coverage", "Coverage — balanced (default)"),
    ("max_coverage", "Max coverage — aggressive"),
    ("single_page", "Single page — no link following"),
]
SCREENSHOT_CHOICES = [
    ("", "Preset default (one per host)"),
    ("one_per_host", "One screenshot per host"),
    ("all_live", "Every live page"),
    ("off", "Off"),
]
JS_RENDER_CHOICES = [
    ("", "Preset default (auto)"),
    ("auto", "Auto — only JS-dependent pages"),
    ("always", "Always — render every HTML page"),
    ("off", "Off — static HTML only"),
]


class RangeStats(FlaskForm):
    """Form for selecting date range for statistics."""
    
    from_dt = DateField("From Date", format="%Y-%m-%d", render_kw={"type": "date"})
    to_dt = DateField("To Date", format="%Y-%m-%d", render_kw={"type": "date"})
    submit = SubmitField("Get")
    
    def validate(self, extra_validators=None):
        """
        Validate the form with custom logic.
        
        Ensures that from_dt is before to_dt if both are provided.
        """
        if not super().validate(extra_validators):
            return False
        
        if self.from_dt.data and self.to_dt.data:
            if self.from_dt.data > self.to_dt.data:
                self.to_dt.errors.append("End date must be after start date")
                return False
        
        return True


class MultipleOnion(FlaskForm):
    """Form for submitting multiple onion URLs for crawling."""
    
    urls = TextAreaField("URLs")
    seed_file = FileField("Seed File")
    extract_emails = BooleanField("Extract emails")
    extract_btcaddr = BooleanField("Extract BTC addresses")
    extract_pub_pgp = BooleanField("Extract Pub PGP Key")
    submit = SubmitField("Run Crawler")
    
    def validate(self, extra_validators=None):
        """
        Validate the form with custom logic.
        
        Ensures that either URLs or seed file is provided.
        """
        if not super().validate(extra_validators):
            return False
        
        # At least one of urls or seed_file must be provided
        has_urls = self.urls.data and self.urls.data.strip()
        has_file = self.seed_file.data
        
        if not has_urls and not has_file:
            self.urls.errors.append("Please provide URLs or upload a seed file")
            return False
        
        return True


def _policy_from_form(form) -> CrawlPolicy:
    """Build a CrawlPolicy from a form's preset plus any filled override fields."""
    overrides = {}
    depth_field = getattr(form, "target_depth", None)
    depth = depth_field.data if depth_field is not None else ""
    if depth == "unlimited":
        overrides["target_depth"] = None
    elif depth not in ("", None):
        overrides["target_depth"] = int(depth)
    for name in (
        "max_pages_per_host",
        "max_pages_per_batch",
        "max_duration_hours",
        "concurrency_total",
        "concurrency_per_host",
        "request_timeout",
        "per_host_delay_ms",
    ):
        field = getattr(form, name, None)
        if field is not None and field.data is not None:
            overrides[name] = field.data
    screenshot = getattr(form, "screenshot_policy", None)
    if screenshot is not None and screenshot.data:
        overrides["screenshot_policy"] = screenshot.data
    js_render = getattr(form, "js_render", None)
    if js_render is not None and js_render.data:
        overrides["js_render"] = js_render.data
    for name in ("include_regex", "exclude_regex"):
        field = getattr(form, name, None)
        value = (field.data or "").strip() if field is not None else ""
        if value:
            overrides[name] = value
    inherit = getattr(form, "inherit_labels", None)
    overrides["inherit_labels"] = bool(inherit.data) if inherit is not None else True
    preset_field = getattr(form, "preset", None)
    preset_name = (preset_field.data if preset_field is not None else "") or "coverage"
    return policy_from_preset(preset_name, **overrides)


class SeedStudioForm(FlaskForm):
    """
    Seed Studio: paste or upload a seed list, preview the classification,
    then start the crawl with a coverage preset and optional overrides.

    Numeric override fields default to None, which means "use the preset
    value"; leaving them empty keeps the preset numbers in charge.
    """

    urls = TextAreaField("Onion URLs")
    seed_file = FileField("Seed file")
    stored_file = HiddenField()
    excluded = HiddenField()

    label = StringField("Batch label", validators=[Optional(), Length(max=160)], render_kw={"placeholder": "e.g. November directory sweep"})
    labels = StringField("Tags", validators=[Optional(), Length(max=600)], render_kw={"placeholder": "news, directory, persian"})

    preset = SelectField("Coverage preset", choices=PRESET_CHOICES, default="coverage")
    target_depth = SelectField("Depth override", choices=[("", "Preset default (unlimited)")] + DEPTH_CHOICES, default="")
    priority = SelectField("Queue priority", choices=PRIORITY_CHOICES, default="normal")

    max_pages_per_host = IntegerField(
        "Pages per host", validators=[Optional(), NumberRange(1, 5000)], render_kw={"placeholder": "300"}
    )
    max_pages_per_batch = IntegerField(
        "Pages per batch", validators=[Optional(), NumberRange(0, 1000000)], render_kw={"placeholder": "0 = unlimited"}
    )
    max_duration_hours = IntegerField(
        "Time budget (hours)", validators=[Optional(), NumberRange(1, 720)], render_kw={"placeholder": "72"}
    )
    concurrency_total = IntegerField(
        "Concurrent fetches", validators=[Optional(), NumberRange(1, 64)], render_kw={"placeholder": "12"}
    )
    concurrency_per_host = IntegerField(
        "Concurrent fetches per host", validators=[Optional(), NumberRange(1, 32)], render_kw={"placeholder": "2"}
    )
    request_timeout = IntegerField(
        "Request timeout (seconds)", validators=[Optional(), NumberRange(5, 120)], render_kw={"placeholder": "30"}
    )
    per_host_delay_ms = IntegerField(
        "Delay per host (milliseconds)", validators=[Optional(), NumberRange(0, 60000)], render_kw={"placeholder": "1000"}
    )
    include_regex = StringField("Include URL regex", validators=[Optional(), Length(max=300)], render_kw={"placeholder": "e.g. ^http://[a-z2-7]+\\.onion/(news|forum)/"})
    exclude_regex = StringField("Exclude URL regex", validators=[Optional(), Length(max=300)], render_kw={"placeholder": "e.g. /logout$"})
    screenshot_policy = SelectField("Screenshots", choices=SCREENSHOT_CHOICES, default="")
    js_render = SelectField("JavaScript rendering", choices=JS_RENDER_CHOICES, default="")
    inherit_labels = BooleanField("Inherit batch tags on discovered documents", default=True)

    preview = SubmitField("Preview classification")
    commit = SubmitField("Start crawl")

    def policy(self) -> CrawlPolicy:
        """Build the CrawlPolicy from the preset plus any filled overrides."""
        return _policy_from_form(self)


class ScheduleForm(SeedStudioForm):
    """Create or edit a recurring seed schedule (reuses Seed Studio's seed and policy fields)."""

    name = StringField("Schedule name", validators=[DataRequired(), Length(max=160)], render_kw={"placeholder": "e.g. Daily directory sweep"})
    interval_minutes = IntegerField("Repeat every (minutes)", default=1440, validators=[DataRequired(), NumberRange(1, 100000)])
    cron_expression = StringField(
        "Cron expression (optional)",
        validators=[Optional(), Length(max=120)],
        render_kw={"placeholder": "minute hour day month weekday — e.g. 0 3 * * * overrides the interval"},
    )
    submit_save = SubmitField("Save schedule")


class WatchlistForm(FlaskForm):
    """Create or edit a watchlist."""

    name = StringField("Watchlist name", validators=[DataRequired(), Length(max=160)], render_kw={"placeholder": "e.g. News onions"})
    labels = StringField("Tags", validators=[Optional(), Length(max=600)], render_kw={"placeholder": "news, monitoring"})
    interval_minutes = IntegerField("Check every (minutes)", default=1440, validators=[DataRequired(), NumberRange(1, 100000)])
    targets = TextAreaField("Onion URLs to watch", render_kw={"placeholder": "http://<56-character-v3-address>.onion/page"})
    enabled = BooleanField("Enabled", default=True)
    submit_save = SubmitField("Save watchlist")


class RequeueForm(FlaskForm):
    """Requeue an existing batch's seeds as a new batch with a fresh policy."""

    target_depth = SelectField("Depth", choices=DEPTH_CHOICES, default="unlimited")
    max_pages_per_host = IntegerField("Pages per host", default=300, validators=[NumberRange(1, 5000)])
    max_pages_per_batch = IntegerField("Pages per batch", default=0, validators=[NumberRange(0, 1000000)], render_kw={"placeholder": "0 = unlimited"})
    max_duration_hours = IntegerField("Time budget (hours)", default=72, validators=[NumberRange(1, 720)])
    submit = SubmitField("Requeue as new batch")

class ApiTokenForm(FlaskForm):
    """Create an API token with scopes and optional expiry."""

    name = StringField("Token name", validators=[DataRequired(), Length(max=120)], render_kw={"placeholder": "e.g. MCP bridge"})
    scope_read = BooleanField("read — stats, search, batches", default=True)
    scope_submit = BooleanField("submit — create seed batches", default=False)
    scope_admin = BooleanField("admin — pause, resume, cancel, retry batches", default=False)
    expires_days = IntegerField("Expires after (days)", validators=[Optional(), NumberRange(1, 3650)], render_kw={"placeholder": "empty = never"})
    submit_save = SubmitField("Create token")
