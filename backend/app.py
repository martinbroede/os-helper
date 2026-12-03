"""Flask application exposing the OpenSearch event-push API.

Endpoints:
    ``GET  /``            Serve the demo page hosting ``<event-editor>``.
    ``GET  /health``      Liveness / OpenSearch connectivity probe.
    ``POST /api/events``  Validate a JSON event and index it into OpenSearch.
    ``DELETE /api/events`` Delete all documents from the given index.

The frontend (static Web Component) is served from the sibling ``frontend``
directory so the whole tool runs from a single process.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import re

from config import config
from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS
from opensearch_client import clear_index, ping, push_event
from opensearchpy.exceptions import NotFoundError, OpenSearchException

logging.basicConfig(
    level=logging.DEBUG if config.debug else logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("os_helper")

FRONTEND_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "frontend")

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = config.max_content_length
CORS(app)


_OFFSET_RE = re.compile(r"^\s*([+-]?)(\d+):([0-5]\d):([0-5]\d)\s*$")


def _format_ts(value: datetime.datetime) -> str:
    """Format an aware datetime as UTC ISO-8601 with a ``Z`` suffix."""
    return value.astimezone(datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def _apply_event_ingested(document: dict, now: datetime.datetime) -> None:
    """Handle ``event.ingested`` offsets (``-HH:MM:SS``) in place.

    If the document contains ``event.ingested`` (nested ``{"event": {"ingested": ..}}``
    or the flat key ``"event.ingested"``), the given offset is subtracted from
    ``@timestamp`` and ``event.ingested`` is set to the current time.

    Args:
        document: The event; modified in place.
        now: The current UTC time used for ``event.ingested``.

    Raises:
        ValueError: If the offset or ``@timestamp`` cannot be parsed.
    """
    event = document.get("event")
    if isinstance(event, dict) and "ingested" in event:
        holder, key, raw = event, "ingested", event["ingested"]
    elif "event.ingested" in document:
        holder, key, raw = document, "event.ingested", document["event.ingested"]
    else:
        return

    match = _OFFSET_RE.match(raw) if isinstance(raw, str) else None
    if not match:
        raise ValueError(
            f"Invalid event.ingested value {raw!r}; expected format '-HH:MM:SS'."
        )
    sign, hours, minutes, seconds = match.groups()
    offset = datetime.timedelta(
        hours=int(hours), minutes=int(minutes), seconds=int(seconds)
    )
    # "-HH:MM:SS" means: subtract; an explicit "+" is treated as an addition.
    if sign == "+":
        offset = -offset

    try:
        ts = datetime.datetime.fromisoformat(
            str(document["@timestamp"]).replace("Z", "+00:00")
        )
    except ValueError as exc:
        raise ValueError(f"Invalid @timestamp: {document['@timestamp']!r}.") from exc
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=datetime.timezone.utc)

    document["@timestamp"] = _format_ts(ts - offset)
    holder[key] = _format_ts(now)


@app.get("/")
def index() -> object:
    """Serve the demo HTML page."""
    return send_from_directory(FRONTEND_DIR, "index.html")


@app.get("/<path:filename>")
def static_files(filename: str) -> object:
    """Serve static frontend assets (JS/CSS)."""
    return send_from_directory(FRONTEND_DIR, filename)


@app.get("/health")
def health() -> object:
    """Report service liveness and OpenSearch connectivity."""
    reachable = ping()
    status_code = 200 if reachable else 503
    return (
        jsonify({"status": "ok", "opensearch": "up" if reachable else "down"}),
        status_code,
    )


@app.post("/api/events")
def create_event() -> object:
    """Validate a raw JSON event and index it into OpenSearch.

    The request body must be a JSON *object* (an event document). An optional
    ``?index=<name>`` query parameter overrides the target index.

    Returns:
        A JSON response describing the result. ``201`` on success, ``400`` for
        malformed input, ``502`` when OpenSearch rejects or cannot serve the
        request.
    """
    raw = request.get_data(as_text=True)
    if not raw or not raw.strip():
        return jsonify({"status": "error", "message": "Request body is empty."}), 400

    try:
        document = json.loads(raw)
    except json.JSONDecodeError as exc:
        return (
            jsonify(
                {
                    "status": "error",
                    "message": f"Invalid JSON: {exc.msg} (line {exc.lineno}, "
                    f"column {exc.colno}).",
                }
            ),
            400,
        )

    if not isinstance(document, dict):
        return (
            jsonify(
                {
                    "status": "error",
                    "message": "Event must be a JSON object, got "
                    f"{type(document).__name__}.",
                }
            ),
            400,
        )

    if not document:
        return (
            jsonify({"status": "error", "message": "Event object is empty."}),
            400,
        )

    index = request.args.get("index") or None

    try:
        now = datetime.datetime.now(tz=datetime.timezone.utc)
        document["@timestamp"] = document.get("@timestamp") or _format_ts(now)
        try:
            _apply_event_ingested(document, now)
        except ValueError as exc:
            return jsonify({"status": "error", "message": str(exc)}), 400
        result = push_event(document, index=index)
    except OpenSearchException as exc:
        logger.exception("Failed to push event to OpenSearch")
        try:
            detail = str(exc) or exc.__class__.__name__
        except Exception:  # noqa: BLE001 - some OS exceptions raise on str()
            detail = exc.__class__.__name__
        return (
            jsonify(
                {
                    "status": "error",
                    "message": f"OpenSearch error: {detail}",
                }
            ),
            502,
        )

    return (
        jsonify(
            {
                "status": "ok",
                "id": result.get("_id"),
                "index": result.get("_index"),
                "result": result.get("result"),
            }
        ),
        201,
    )

@app.delete("/api/events")
def delete_events() -> object:
    """Delete every document from an index, keeping the index itself.

    The target index must be given explicitly via ``?index=<name>``; unlike
    ``POST``, this destructive operation never falls back to the configured
    default index.

    Returns:
        A JSON response with the number of deleted documents. ``200`` on
        success, ``400`` when no index is given, ``404`` when the index does
        not exist, ``502`` when OpenSearch rejects or cannot serve the request.
    """
    index = (request.args.get("index") or "").strip()
    if not index:
        return (
            jsonify(
                {
                    "status": "error",
                    "message": "Query parameter 'index' is required.",
                }
            ),
            400,
        )

    try:
        result = clear_index(index)
    except NotFoundError:
        logger.warning("Cannot clear unknown index '%s'", index)
        return (
            jsonify(
                {
                    "status": "error",
                    "message": f"Index '{index}' does not exist.",
                }
            ),
            404,
        )
    except OpenSearchException as exc:
        logger.exception("Failed to clear index '%s'", index)
        try:
            detail = str(exc) or exc.__class__.__name__
        except Exception:  # noqa: BLE001 - some OS exceptions raise on str()
            detail = exc.__class__.__name__
        return (
            jsonify(
                {
                    "status": "error",
                    "message": f"OpenSearch error: {detail}",
                }
            ),
            502,
        )

    failures = result.get("failures") or []
    return (
        jsonify(
            {
                "status": "ok",
                "index": index,
                "deleted": result.get("deleted", 0),
                "failures": len(failures),
            }
        ),
        200,
    )


@app.errorhandler(413)
def payload_too_large(_error: object) -> object:
    """Return a JSON error when the request body exceeds the size limit."""
    return (
        jsonify(
            {
                "status": "error",
                "message": "Payload too large.",
            }
        ),
        413,
    )


if __name__ == "__main__":
    app.run(host=config.host, port=config.port, debug=config.debug)
