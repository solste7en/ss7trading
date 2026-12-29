"""Read-only Schwab OAuth token health routes."""

import logging

from flask import Blueprint, jsonify

from core.token_health import get_token_health

log = logging.getLogger(__name__)
bp = Blueprint("auth", __name__)


@bp.route("/api/auth/token-status")
def api_token_status():
    """
    Return local refresh-token age and expiry status.

    Read-only: inspects token.json and never calls Schwab or places orders.
    Always 200 with a structured body so the dashboard can render a banner
    for missing, expired, or unhealthy tokens.
    """
    try:
        return jsonify(get_token_health())
    except Exception as e:
        log.exception("API error")
        return jsonify({"error": str(e)}), 500
