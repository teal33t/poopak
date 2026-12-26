"""
Forms for dashboard views.

This module defines WTForms for dashboard operations including
statistics range selection, seed studio submission and batch requeueing.
"""

from flask_wtf import FlaskForm
from flask_wtf.file import FileField, FileRequired
from wtforms import BooleanField, DateField, HiddenField, IntegerField, SelectField, StringField, SubmitField, TextAreaField, validators
from wtforms.validators import Length, NumberRange, Optional

from application.crawler.url_policy import CrawlPolicy, policy_from_preset

DEPTH_CHOICES = [("unlimited", "Unlimited — onion-only breadth-first")] + [
    (str(level), f"{level} — {'seeds only' if level == 0 else 'follow links'}") for level in range(10)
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

    max_pages_per_host = IntegerField(
        "Pages per host", validators=[Optional(), NumberRange(1, 5000)], render_kw={"placeholder": "300"}
    )
    max_pages_per_batch = IntegerField(
        "Pages per batch", validators=[Optional(), NumberRange(1, 1000000)], render_kw={"placeholder": "50000"}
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
    inherit_labels = BooleanField("Inherit batch tags on discovered documents", default=True)

    preview = SubmitField("Preview classification")
    commit = SubmitField("Start crawl")

    def policy(self) -> CrawlPolicy:
        """Build the CrawlPolicy from the preset plus any filled overrides."""
        overrides = {}
        depth = self.target_depth.data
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
            value = getattr(self, name).data
            if value is not None:
                overrides[name] = value
        if self.screenshot_policy.data:
            overrides["screenshot_policy"] = self.screenshot_policy.data
        for name in ("include_regex", "exclude_regex"):
            value = (getattr(self, name).data or "").strip()
            if value:
                overrides[name] = value
        overrides["inherit_labels"] = bool(self.inherit_labels.data)
        return policy_from_preset(self.preset.data or "coverage", **overrides)


class RequeueForm(FlaskForm):
    """Requeue an existing batch's seeds as a new batch with a fresh policy."""

    target_depth = SelectField("Depth", choices=DEPTH_CHOICES, default="unlimited")
    max_pages_per_host = IntegerField("Pages per host", default=300, validators=[NumberRange(1, 5000)])
    max_pages_per_batch = IntegerField("Pages per batch", default=50000, validators=[NumberRange(1, 1000000)])
    max_duration_hours = IntegerField("Time budget (hours)", default=72, validators=[NumberRange(1, 720)])
    submit = SubmitField("Requeue as new batch")
