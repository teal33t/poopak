"""
Public read-only batch report shares.

/share/<token> serves a printable report for the shared batch and
/share/<token>?format=json the same report as JSON. Tokens expire and can be
revoked from the batch watcher; no login is required for a valid link.
"""

import logging

from flask import abort, current_app, jsonify, render_template, request

from application.services.share_service import public_report

from . import sharebp

logger = logging.getLogger(__name__)


@sharebp.route("/share/<token>")
def view_share(token: str):
    """Resolve a share token and render the read-only batch report."""
    record = current_app.share_service.resolve(token)
    if record is None:
        abort(404)
    report = public_report(current_app.export_service.batch_report(record["batch_id"]))
    if report is None:
        abort(404)
    if request.args.get("format") == "json":
        return jsonify(
            {
                "share": {
                    "batch": record.get("batch_label") or "",
                    "expires_at": record["expires_at"].isoformat(timespec="seconds") + "Z",
                },
                "report": report,
            }
        )
    return render_template(
        "share_report.html",
        report=report,
        share={"expires_at": record["expires_at"], "views": record.get("views", 0)},
    )
