"""
CustomerIntelV1 — HTTP server.

One uvicorn process serving the FastMCP server over streamable-HTTP at
/mcp plus a /health route. Flask exists only to give SQLAlchemy an app
context (mcp_server.common.get_flask_app); nothing is served by Flask.

Environment:
  DATABASE_URL          postgresql://...            (required)
  MCP_SERVER_API_KEY    super-admin Bearer key       (recommended)
  MCP_AUTH_REQUIRED     true|false (default true; onboarding tools stay frictionless)
  MCP_ALLOW_QUERY_KEY   true|false (default false) — accept ?api_key= for single-URL connectors; redacted in this server's logs (utils/log_redaction), still visible to proxies and browser history
  SIGNAL_WORKER         true|false (default true) — background signal processing.
                        In the compose topology this now runs as its own
                        container (worker_main.py, backend scaling plan step
                        3); this flag stays true here only for standalone
                        `python server.py` use (no compose) — main() still
                        starts the in-process worker thread, unchanged.
  MIGRATE_AT_BOOT       true|false (default true) — run Alembic here at
                        startup. Compose sets this false on both the app and
                        worker services; a dedicated one-shot migrate service
                        (scripts/run_migrations.py) owns it instead, so the
                        two never race DDL against a fresh database. Left
                        true by default so standalone `python server.py`
                        still self-migrates, matching today's behavior.
  FEATURE_SIGNAL_ENGINE true|false (default true) — the /api/signals/* surface
  PORT                  default 8101
  GIT_SHA / BUILD_TIME  surfaced by /health

Schema: Alembic at boot (utils/schema.migrate → `alembic upgrade head`;
a pre-Alembic DB is stamped at the baseline first). Revisions live in
backend/migrations/versions; a model change without a revision fails
tests/test_migrations.py. No create_all anywhere but the test suite.

    python server.py                       # serve
    python -c "from server import build_asgi_app"   # tests / ASGI hosts
"""
from __future__ import annotations

import json
import logging
import os
import sys
from datetime import datetime
from urllib.parse import parse_qs

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

logger = logging.getLogger('customerintel.server')
ALLOW_QUERY_KEY = os.environ.get('MCP_ALLOW_QUERY_KEY', 'false').lower() in ('true', '1', 'yes')
VERSION = '0.1.0'
SERVER_NAME = 'CustomerIntelV1'
MCP_PATH = '/mcp'
JSONRPC_UNAUTHORIZED = -32001   # JSON-RPC's range for errors a server defines for itself


async def _buffered(receive):
    """(body, receive): the whole request body, and a `receive` that replays it for the app behind this
    one. (None, receive) when the client went away before sending all of it."""
    chunks = []
    while True:
        message = await receive()
        if message['type'] != 'http.request':
            return None, receive
        chunks.append(message.get('body', b''))
        if not message.get('more_body', False):
            break
    body, replayed = b''.join(chunks), False

    async def replay():
        nonlocal replayed
        if not replayed:
            replayed = True
            return {'type': 'http.request', 'body': body, 'more_body': False}
        return await receive()
    return body, replay


def _jsonrpc_requests(body: bytes) -> list:
    """The JSON-RPC objects in a POST body (one, or a batch); [] when it is not JSON."""
    try:
        data = json.loads(body)
    except ValueError:
        return []
    return [m for m in (data if isinstance(data, list) else [data]) if isinstance(m, dict)]


class BearerAuthMiddleware:
    """Puts the request's Bearer token (or ?api_key= when MCP_ALLOW_QUERY_KEY
    is set — single-URL connectors, demo keys only) into the contextvars that
    mcp_server.auth reads, keyed by mcp-session-id for async propagation,
    plus the caller IP for api_key_service's rate limiting. It also refuses a
    tools/list that carries no valid key (mcp_server.auth.tools_list_refusal):
    that needs the request's JSON-RPC method, which only this layer can read
    without confusing it with the lookups the MCP SDK makes during tools/call."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        from mcp_server.auth import _current_api_key_var, _current_session_id_var, _session_api_keys, tools_list_refusal
        from api_key_service import caller_ip_var
        headers = dict(scope.get('headers', []))
        auth = headers.get(b'authorization', b'').decode()
        session_id = headers.get(b'mcp-session-id', b'').decode()
        token = ''
        if auth.startswith('Bearer '):
            token = auth[7:].strip()
            if session_id:
                _session_api_keys[session_id] = token
        elif session_id and session_id in _session_api_keys:
            token = _session_api_keys[session_id]
        if not token and ALLOW_QUERY_KEY:
            # Off by default: a key in the URL lands in browser history and any proxy log in front
            # of us. Our own logs redact it (utils/log_redaction.py).
            qs = scope.get('query_string', b'').decode()
            if qs:
                p = parse_qs(qs)
                token = (p.get('api_key', [''])[0] or p.get('token', [''])[0]).strip()
                if token:
                    logger.warning('API key accepted from the query string (MCP_ALLOW_QUERY_KEY=true) for %s', scope.get('path'))
                    if session_id:
                        _session_api_keys[session_id] = token
        fwd = headers.get(b'x-forwarded-for', b'').decode()
        client = scope.get('client') or ('unknown', 0)
        ip = (fwd.split(',')[0].strip() if fwd else client[0]) or 'unknown'

        tokens = [caller_ip_var.set(ip)]
        if token:
            tokens.append(_current_api_key_var.set(token))
        if session_id:
            tokens.append(_current_session_id_var.set(session_id))
        try:
            if scope.get('method') == 'POST' and scope.get('path', '').rstrip('/') == MCP_PATH:
                body, receive = await _buffered(receive)
                from starlette.concurrency import run_in_threadpool
                listing = [m for m in await run_in_threadpool(_jsonrpc_requests, body or b'') if m.get('method') == 'tools/list']
                why = await run_in_threadpool(tools_list_refusal) if listing else None
                if why:
                    from starlette.responses import JSONResponse
                    refusal = JSONResponse({'jsonrpc': '2.0', 'id': listing[0].get('id'),
                                            'error': {'code': JSONRPC_UNAUTHORIZED, 'message': why}},
                                           status_code=401, headers={'WWW-Authenticate': 'Bearer'})
                    await refusal(scope, receive, send)
                    return
            await self.app(scope, receive, send)
        finally:
            caller_ip_var.reset(tokens[0])
            if token:
                _current_api_key_var.reset(tokens[1])
            if session_id:
                _current_session_id_var.reset(tokens[-1])


def build_asgi_app(database_url: str | None = None, create_schema: bool = True):
    """Build the ASGI app: Flask app context for the DB, tool registration, /health, MCP at /mcp."""
    os.environ['MCP_TRANSPORT'] = 'http'
    if database_url:
        os.environ['DATABASE_URL'] = database_url

    from starlette.responses import JSONResponse
    import mcp_server.common as _common
    from mcp_server.cs_pulse_mcp_server import mcp
    import mcp_server.cs_pulse_onboarding  # noqa: F401 — registers the tools
    import mcp_server.cs_pulse_roi         # noqa: F401 — Power-of-1 / ROI read tools
    import mcp_server.cs_pulse_wizard_d    # noqa: F401 — Wizard D (Foresight) read tool
    import mcp_server.cs_pulse_adapters    # noqa: F401 — import_from_source (adapters/sources)
    import mcp_server.cs_pulse_wizard_c    # noqa: F401 — Wizard C: get/approve/reject_calibration
    import mcp_server.cs_pulse_wizard_b    # noqa: F401 — Wizard B: get_hindsight
    import mcp_server.cs_pulse_keys        # noqa: F401 — API key list / revoke / rotate (admin)
    import mcp_server.cs_pulse_csm         # noqa: F401 — CSM scorecard / capacity / daily actions / ranking
    import models  # noqa: F401 — metadata for create_all

    app = _common.get_flask_app()
    if create_schema:
        from extensions import db
        from utils.schema import migrate
        with app.app_context():
            logger.info('schema: %s', migrate(db.engine))

    def _worker_status():
        """models.WorkerHeartbeat, as a JSON-able dict (backend scaling plan
        step 3). The signal worker is now its own container/process -- no
        message queue or Redis in this stack to ask instead, so this row is
        the only way to tell a crashed/stalled worker from a healthy one."""
        from models import WorkerHeartbeat
        from signal_engine.worker import SignalEnrichmentWorker
        hb = WorkerHeartbeat.query.get(SignalEnrichmentWorker.NAME)
        if hb is None:
            return {'known': False}
        interval = hb.poll_interval_seconds or 60
        age_s = (datetime.utcnow() - hb.last_pass_at).total_seconds()
        return {
            'known': True,
            'last_pass_at': hb.last_pass_at.isoformat() + 'Z',
            'age_seconds': round(age_s, 1),
            'last_processed_count': hb.last_processed_count,
            'last_error': hb.last_error,
            'consecutive_errors': hb.consecutive_errors,
            'poll_interval_seconds': interval,
            # generous grace window over the poll interval before calling it stale --
            # a slow batch or the error backoff (up to error_backoff_seconds) both
            # legitimately push a pass later than a bare interval multiple would allow.
            'stale': age_s > max(interval * 3, 180),
        }

    def _health_check():
        """Synchronous DB work for /health -- run off the event loop (scaling
        plan step 2). /health is the Docker healthcheck; before this it ran
        inline on the same loop as every other request, so a slow drain
        could make the healthcheck itself fail."""
        from extensions import db
        from sqlalchemy import text
        from models import Customer, JourneyData, WizardRun
        try:
            with app.app_context():
                db.session.execute(text('select 1'))
                from journeys.wizard_a import stale_journey_query, GENERATOR_VERSION
                from playbooks.governance import health_counts
                from sqlalchemy import func
                by_origin = dict(db.session.query(func.coalesce(Customer.data_origin, 'undeclared'), func.count(Customer.customer_id))
                                 .group_by(func.coalesce(Customer.data_origin, 'undeclared')).all())
                counts = {
                    'customers': Customer.query.count(),
                    'customers_by_data_origin': by_origin,
                    'journeys': JourneyData.query.count(),
                    'stale_journeys': stale_journey_query().count(),   # behind GENERATOR_VERSION; deploy rebuilds them
                    'wizard_runs': WizardRun.query.count(),
                    'interventions': health_counts(),   # total / by_state / stuck / delivery_problems, playbooks.governance's definitions
                }
                worker = _worker_status()
            return counts, 200, True, GENERATOR_VERSION, worker
        except Exception as e:  # pragma: no cover — only on a broken DB
            return {'error': str(e)[:200]}, 503, False, None, {'known': False}

    @mcp.custom_route('/health', methods=['GET'])
    async def health(request):
        """Public: is it up, is the DB reachable, is the worker alive, which build. Nothing about
        tenants. The counts and the worker detail (last error, timings) are operator information
        and need the server key as a Bearer token -- deploy_ec2.sh and healthcheck_alert.sh send it.

        `status` is 'ok' only when the DB answers AND the worker is not stale; a monitor should
        key on that field. The HTTP code stays 200 for a stale worker (503 only when the DB is
        down): this route is also the app container's Docker healthcheck and the deploy's
        readiness wait, and the app serving requests is a different fact from the worker being
        behind."""
        from starlette.concurrency import run_in_threadpool
        from mcp_server.auth import validate_server_key
        counts, status, db_ok, generator_version, worker = await run_in_threadpool(_health_check)
        healthy = db_ok and not worker.get('stale', False)
        body = {
            'server': SERVER_NAME, 'version': VERSION, 'status': 'ok' if healthy else 'degraded',
            'db': db_ok, 'worker': {k: worker[k] for k in ('known', 'stale') if k in worker},
            'git_sha': os.environ.get('GIT_SHA'), 'time': datetime.utcnow().isoformat() + 'Z',
        }
        auth_header = request.headers.get('authorization', '')
        token = auth_header[7:].strip() if auth_header.lower().startswith('bearer ') else ''
        if token and validate_server_key(token):
            body.update({
                'counts': counts, 'journey_generator_version': generator_version, 'worker': worker,
                'build_time': os.environ.get('BUILD_TIME'), 'mcp_path': '/mcp',
                'auth_required': os.environ.get('MCP_AUTH_REQUIRED', 'true'),
            })
        return JSONResponse(body, status_code=status)

    @mcp.custom_route('/', methods=['GET'])
    async def root(request):
        return JSONResponse({'server': SERVER_NAME, 'version': VERSION, 'mcp': '/mcp', 'health': '/health'})

    # Signal engine v2: ingest / webhook / process / status routes beside /mcp
    from signal_engine.http import register_signal_routes
    register_signal_routes(mcp)
    from journeys.http import register_journey_routes
    register_journey_routes(mcp)          # read surface: journeys + evidence
    from ask_ai.http import register_ask_routes
    register_ask_routes(mcp)              # POST /api/ask — Ask AI over the journey contract (P10)
    from playbooks.http import register_playbook_routes
    register_playbook_routes(mcp)         # /api/interventions*, /api/playbooks — the governance layer
    from roi.http import register_roi_routes
    register_roi_routes(mcp)              # /api/roi, /api/roi/priorities, /api/roi/power-of-1
    from wizards.wizard_d_http import register_forecast_routes
    register_forecast_routes(mcp)         # GET /api/forecast — Wizard D (Foresight) latest run
    from adapters.http import register_adapter_routes
    register_adapter_routes(mcp)          # /api/sources* — inbound source adapters
    from app_api.http import register_app_api_routes
    register_app_api_routes(mcp)          # /app/api/* — the human UI (session cookies, not Bearer keys)
    from platform_admin.http import register_platform_routes
    register_platform_routes(mcp)         # /app/api/platform/* — the operator console (users.platform_role only)
    from wizards.wizard_c_http import register_calibration_routes
    register_calibration_routes(mcp)      # /api/calibrations* — Wizard C proposals, approve / reject
    app = _common.get_flask_app()
    if create_schema:
        from extensions import db
        from utils.schema import migrate
        with app.app_context():
            logger.info('schema: %s', migrate(db.engine))
    # stateless_http=True (backend scaling plan step 4a): FastMCP's stateful
    # default creates one in-memory transport per mcp-session-id and pins it to
    # the process that created it -- fine for one process, a guaranteed outage
    # under multiple workers (a session's later calls round-robin to a worker
    # that never saw its `initialize`, getting a 404 "Session not found" or,
    # worse, silently falling through). Safe to flip: no tool here uses
    # Context/progress/elicitation, the FastMCP features that actually need
    # session continuity. Verified directly against this fastmcp version:
    # stateless mode creates a fresh transport per request and issues NO
    # mcp-session-id at all (mcp/server/streamable_http_manager.py's own
    # docstring: "no session tracking"). That in turn makes
    # mcp_server.auth._session_api_keys naturally unreachable for any
    # spec-compliant client from here on -- a stateless server hands back no
    # session id for a client to cache the next request's auth against, so a
    # client must resend Authorization on every call regardless. Left in place
    # rather than deleted: harmless dead weight for compliant clients, and
    # deleting it is a separate decision with its own edge-case risk (verified
    # empirically before this change that a request with ONLY mcp-session-id --
    # no Authorization header -- currently authenticates successfully via that
    # cache; not a path to remove without being certain no connected client
    # relies on it).
    asgi = mcp.http_app(path=MCP_PATH, stateless_http=True)
    return BearerAuthMiddleware(asgi)


def main():
    logging.basicConfig(level=os.environ.get('LOG_LEVEL', 'INFO'),
                        format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    import uvicorn
    from dotenv import load_dotenv
    load_dotenv()
    if not os.environ.get('DATABASE_URL'):
        raise SystemExit('DATABASE_URL is required')
    if os.environ.get('MCP_AUTH_REQUIRED', 'true').lower() in ('true', '1', 'yes') and not os.environ.get('MCP_SERVER_API_KEY'):
        logger.warning('MCP_SERVER_API_KEY is not set — only customer-scoped keys (create_customer) will work over HTTP')
    migrate_at_boot = os.environ.get('MIGRATE_AT_BOOT', 'true').lower() in ('true', '1', 'yes')
    app = build_asgi_app(create_schema=migrate_at_boot)
    if os.environ.get('SIGNAL_WORKER', 'true').lower() in ('true', '1', 'yes'):
        from signal_engine.worker import SignalEnrichmentWorker
        SignalEnrichmentWorker().start()
    port = int(os.environ.get('PORT', '8101'))
    logger.info('%s %s serving MCP at /mcp on 0.0.0.0:%d (sha=%s)', SERVER_NAME, VERSION, port, os.environ.get('GIT_SHA'))
    # Keys sent as ?api_key= (MCP_ALLOW_QUERY_KEY) must not reach the logs: uvicorn's access
    # line carries the full query string. Redact on every handler, uvicorn's and ours.
    from utils.log_redaction import install_on_root, uvicorn_log_config
    install_on_root()
    uvicorn.run(app, host='0.0.0.0', port=port, log_level=os.environ.get('LOG_LEVEL', 'info').lower(),
                log_config=uvicorn_log_config())


if __name__ == '__main__':
    main()
