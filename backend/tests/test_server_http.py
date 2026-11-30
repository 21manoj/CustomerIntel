"""
CustomerIntelV1 HTTP server: /health, and a real MCP streamable-HTTP
handshake through the Bearer middleware (initialize → tools/list →
tools/call), plus the customer-key service and the tenant-isolation
checks that only exist over HTTP.
"""
import json
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

TEST_DB = os.environ.get('DATABASE_URL', 'postgresql://manojgupta@localhost:5432/customerintel_test')
SERVER_KEY = 'test-server-key-' + uuid.uuid4().hex


def _assert_isolated_test_db(uri):
    if os.environ.get('ALLOW_DESTRUCTIVE_TEST_DB') == '1':
        return
    if 'test' not in uri.rsplit('/', 1)[-1].lower():
        raise RuntimeError('refusing non-test database')


@pytest.fixture(scope='module')
def client():
    _assert_isolated_test_db(TEST_DB)
    os.environ['MCP_SERVER_API_KEY'] = SERVER_KEY
    os.environ['MCP_AUTH_REQUIRED'] = 'true'
    import mcp_server.auth as auth
    auth.MCP_SERVER_API_KEY = SERVER_KEY      # module constant is read at import
    from server import build_asgi_app
    app = build_asgi_app(TEST_DB)
    from starlette.testclient import TestClient
    with TestClient(app) as c:
        yield c
    import mcp_server.common as _common
    from extensions import db
    with _common.get_flask_app().app_context():
        db.session.remove()
        db.drop_all()
    os.environ['MCP_TRANSPORT'] = 'stdio'


def _rpc(client, method, params=None, *, id_=1, session=None, key=SERVER_KEY):
    headers = {'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream'}
    if key:
        headers['Authorization'] = f'Bearer {key}'
    if session:
        headers['mcp-session-id'] = session
    body = {'jsonrpc': '2.0', 'method': method, 'params': params or {}}
    if id_ is not None:
        body['id'] = id_
    r = client.post('/mcp', headers=headers, content=json.dumps(body))
    payload = None
    if r.text.strip():
        for line in r.text.splitlines():
            if line.startswith('data:'):
                payload = json.loads(line[5:].strip())
        if payload is None and r.headers.get('content-type', '').startswith('application/json'):
            payload = r.json()
    return r, payload


def _handshake(client, key=SERVER_KEY):
    """Send `initialize` and confirm the response is well-formed. Under
    stateless_http=True (backend scaling plan step 4a) this is no longer a
    prerequisite for anything -- every /mcp request creates its own fresh,
    self-contained transport (verified directly against this fastmcp
    version), so tools/call and tools/list work with no prior initialize at
    all and no session id ever changes hands. Kept as its own step only
    because real clients still send it as the first message of an MCP
    exchange, and its response shape is worth asserting on -- NOT because
    later calls need anything it returns."""
    r, init = _rpc(client, 'initialize', {'protocolVersion': '2025-03-26', 'capabilities': {},
                                          'clientInfo': {'name': 'test', 'version': '1'}}, key=key)
    assert r.status_code == 200, r.text
    assert init['result']['serverInfo']
    assert r.headers.get('mcp-session-id') is None, (
        'stateless_http=True must never hand back a session id -- a client that receives one and '
        'later relies on it to route back to this process would break under multiple workers'
    )


class TestHealth:
    def test_health_and_root(self, client):
        r = client.get('/health', headers={'Authorization': f'Bearer {SERVER_KEY}'})
        assert r.status_code == 200
        body = r.json()
        assert body['server'] == 'CustomerIntelV1' and body['db'] is True and body['status'] in ('ok', 'degraded')
        assert set(body['counts']) == {'customers', 'customers_by_data_origin', 'journeys', 'stale_journeys', 'wizard_runs', 'interventions'}
        iv = body['counts']['interventions']
        assert set(iv) == {'total', 'by_state', 'stuck', 'delivery_problems'}
        assert all(isinstance(iv[k], int) for k in ('total', 'stuck', 'delivery_problems'))
        assert set(iv['by_state']) == {'proposed', 'approved', 'sent', 'closed'} and all(isinstance(n, int) for n in iv['by_state'].values())
        assert iv['total'] == sum(iv['by_state'].values())
        assert client.get('/').json()['mcp'] == '/mcp'

    def test_public_health_discloses_nothing_about_tenants(self, client):
        """/health is reachable by anyone. Without the server key it answers up/down and the build,
        never tenant counts, intervention counts or the worker's last error."""
        for headers in ({}, {'Authorization': 'Bearer not-the-server-key'}):
            r = client.get('/health', headers=headers)
            assert r.status_code == 200
            body = r.json()
            assert set(body) == {'server', 'version', 'status', 'db', 'worker', 'git_sha', 'time'}, body
            assert set(body['worker']) <= {'known', 'stale'}


class TestMcpOverHttp:
    def test_handshake_and_tool_list(self, client):
        _handshake(client)
        # No session id from the handshake to carry forward (there isn't one) --
        # tools/list is its own self-contained stateless request.
        r, res = _rpc(client, 'tools/list', id_=2)
        assert r.status_code == 200, r.text
        names = {t['name'] for t in res['result']['tools']}
        assert {'create_customer', 'upload_csv', 'process_data', 'trigger_wizard'} <= names

    def test_tenant_creation_needs_the_server_key(self, client):
        """Anonymous create_customer used to be 'frictionless' and returned a working tenant key:
        on a public /mcp anyone could mint tenants. It now needs the server key. Also still the
        main proof that no prior initialize/session is needed: straight to tools/call."""
        def create(key, id_):
            return _rpc(client, 'tools/call', {'name': 'create_customer', 'arguments': {
                'name': 'Signup Co', 'domain': f'signup-{uuid.uuid4().hex[:6]}.test', 'vertical': 'saas_premium',
                'admin_email': f'f_{uuid.uuid4().hex[:6]}@t.test', 'admin_name': 'F', 'data_origin': 'synthetic_test'}}, id_=id_, key=key)

        r, res = create(None, 3)                                          # no key: refused, nothing issued
        text = res['result']['content'][0]['text']
        assert res['result'].get('isError') and 'requires the server key' in text and 'api_key' not in text

        r, res = create(SERVER_KEY, 31)                                   # the operator: allowed
        assert r.status_code == 200 and not res['result'].get('isError'), res
        created = json.loads(res['result']['content'][0]['text'])
        assert created['customer_id'] and created['api_key'].startswith('csp_write_')

        r, res = create(created['api_key'], 32)                           # a tenant key must not mint other tenants
        assert res['result'].get('isError') and 'requires the server key' in res['result']['content'][0]['text']
        r, res = _rpc(client, 'tools/call', {'name': 'clone_customer', 'arguments': {
            'source_customer_id': created['customer_id'], 'name': 'Clone Co', 'domain': f'clone-{uuid.uuid4().hex[:6]}.test'}},
            id_=33, key=created['api_key'])
        assert res['result'].get('isError') and 'requires the server key' in res['result']['content'][0]['text']

    def test_open_signup_flag_restores_anonymous_creation(self, client, monkeypatch):
        monkeypatch.setenv('MCP_OPEN_SIGNUP', 'true')
        r, res = _rpc(client, 'tools/call', {'name': 'create_customer', 'arguments': {
            'name': 'Open Co', 'domain': f'open-{uuid.uuid4().hex[:6]}.test', 'vertical': 'saas_premium',
            'admin_email': f'o_{uuid.uuid4().hex[:6]}@t.test', 'admin_name': 'O', 'data_origin': 'synthetic_test'}}, id_=34, key=None)
        assert not res['result'].get('isError'), res
        assert '"api_key"' in res['result']['content'][0]['text']

    def test_listing_tools_needs_a_key(self, client):
        """tools/list used to answer anyone with every tool name and description (found on production
        2026-11-30). Over HTTP it now needs a key, like a keyed tool call; the `initialize` handshake
        stays open, so a client can still connect and read the server's instructions."""
        _handshake(client, key=None)
        for key in (None, 'csp_write_not-a-real-key-at-all-0000000000000000'):
            r, res = _rpc(client, 'tools/list', id_=40, key=key)
            assert r.status_code == 401 and r.headers.get('www-authenticate') == 'Bearer', (r.status_code, r.text)
            assert res is not None and res['id'] == 40 and 'error' in res and 'result' not in res, res
            assert 'create_customer' not in r.text and 'upload_csv' not in r.text, 'a refused listing must not leak tool names'
        r, res = _rpc(client, 'tools/call', {'name': 'create_customer', 'arguments': {
            'name': 'Lister Co', 'domain': f'lister-{uuid.uuid4().hex[:6]}.test', 'vertical': 'saas_premium',
            'admin_email': f'l_{uuid.uuid4().hex[:6]}@t.test', 'admin_name': 'L', 'data_origin': 'synthetic_test'}}, id_=41)
        tenant_key = json.loads(res['result']['content'][0]['text'])['api_key']
        for key in (SERVER_KEY, tenant_key):                               # the server key and any tenant's own key may list
            r, res = _rpc(client, 'tools/list', id_=42, key=key)
            assert r.status_code == 200 and 'error' not in res, res
            assert {'create_customer', 'upload_csv', 'list_journeys'} <= {t['name'] for t in res['result']['tools']}

    def test_the_playbooks_route_does_not_serve_a_server_path(self, client):
        """GET /api/playbooks returned the server's file path for the definitions in `source` (found on
        production 2026-11-30). It names them by vertical id and version only."""
        r, res = _rpc(client, 'tools/call', {'name': 'create_customer', 'arguments': {
            'name': 'Paths Co', 'domain': f'paths-{uuid.uuid4().hex[:6]}.test', 'vertical': 'saas_premium',
            'admin_email': f'p_{uuid.uuid4().hex[:6]}@t.test', 'admin_name': 'P', 'data_origin': 'synthetic_test'}}, id_=46)
        cid = json.loads(res['result']['content'][0]['text'])['customer_id']
        r = client.get('/api/playbooks', params={'customer_id': cid}, headers={'Authorization': f'Bearer {SERVER_KEY}'})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body['source'] == {'vertical': 'saas_premium', 'version': body['version']} and body['version']
        assert os.path.dirname(os.path.dirname(os.path.abspath(__file__))) not in r.text, 'a server path leaked'

    def test_a_keyless_tool_call_still_gets_the_tools_own_answer(self, client):
        """The MCP SDK lists the tools while it handles a tools/call (to validate the arguments). The listing
        gate must not mistake that for a tools/list request: a keyless call is refused by the tool's own
        check, with the tool's own message, exactly as before."""
        r, res = _rpc(client, 'tools/call', {'name': 'list_journeys', 'arguments': {'customer_id': 1}}, id_=43, key=None)
        text = res['result']['content'][0]['text']
        assert r.status_code == 200 and res['result'].get('isError'), res
        assert 'API key' in text and 'tools/list' not in text and 'Listing tools' not in text, text

    def test_open_signup_keeps_the_listing_open(self, client, monkeypatch):
        """MCP_OPEN_SIGNUP=true is the prospect flow: a prospect has to find create_customer before it has a key."""
        monkeypatch.setenv('MCP_OPEN_SIGNUP', 'true')
        r, res = _rpc(client, 'tools/list', id_=44, key=None)
        assert 'error' not in res, res
        assert 'create_customer' in {t['name'] for t in res['result']['tools']}

    def test_tenant_creation_descriptions_say_who_may_call(self, client):
        """create_customer's description said 'No authentication required' while require_tenant_creation_auth
        refuses it without the server key (unless MCP_OPEN_SIGNUP=true). clone_customer's said the same."""
        r, res = _rpc(client, 'tools/list', id_=45)
        tools = {t['name']: t.get('description') or '' for t in res['result']['tools']}
        for name in ('create_customer', 'clone_customer'):
            text = ' '.join(tools[name].split())
            assert 'No authentication required' not in text and 'no key required over HTTP' not in text, name
            assert 'server key' in text and 'MCP_OPEN_SIGNUP' in text, (name, text)

    def test_customer_key_is_tenant_scoped(self, client):
        r, res = _rpc(client, 'tools/call', {'name': 'create_customer', 'arguments': {
            'name': 'Scoped Co', 'domain': f'scoped-{uuid.uuid4().hex[:6]}.test', 'vertical': 'saas_premium',
            'admin_email': f's_{uuid.uuid4().hex[:6]}@t.test', 'admin_name': 'S', 'data_origin': 'synthetic_test'}}, id_=4)
        created = json.loads(res['result']['content'][0]['text'])
        key, cid = created['api_key'], created['customer_id']
        assert key.startswith('csp_write_')
        # own tenant: allowed (process_data errors on "no data", not on auth)
        r, res = _rpc(client, 'tools/call', {'name': 'process_data', 'arguments': {'customer_id': cid}}, id_=5, key=key)
        assert 'No data found' in res['result']['content'][0]['text']
        # another tenant: refused
        r, res = _rpc(client, 'tools/call', {'name': 'process_data', 'arguments': {'customer_id': cid + 1000}}, id_=6, key=key)
        assert res['result'].get('isError') and 'does not have access' in res['result']['content'][0]['text']
        # garbage key: refused
        r, res = _rpc(client, 'tools/call', {'name': 'process_data', 'arguments': {'customer_id': cid}}, id_=7,
                      key='csp_write_not-a-real-key-at-all-0000000000000000')
        assert res['result'].get('isError') and 'Invalid or expired' in res['result']['content'][0]['text']

    def test_every_tool_call_over_http_leaves_an_audit_row(self, client):
        """Found on production 2026-11-16: over real HTTP the auth check runs before the tool opens
        its Flask app context, so audit.record() failed ("Working outside of application context"),
        swallowed the error as designed, and wrote nothing. Allowed and refused MCP calls alike left
        no trace, and refused ones never counted toward the denied-calls alert. The other tests call
        the auth check inside an app context, which is why none of them saw it."""
        import mcp_server.common as common
        from models import ToolAuditLog

        def rows(cid):
            with common.get_flask_app().app_context():
                return [(a.tool, a.key_kind, a.outcome, a.key_id, a.transport) for a in
                        ToolAuditLog.query.filter_by(surface='mcp', customer_id=cid).order_by(ToolAuditLog.id).all()]

        r, res = _rpc(client, 'tools/call', {'name': 'create_customer', 'arguments': {
            'name': 'Audited Co', 'domain': f'audited-{uuid.uuid4().hex[:6]}.test', 'vertical': 'saas_premium',
            'admin_email': f'a_{uuid.uuid4().hex[:6]}@t.test', 'admin_name': 'A', 'data_origin': 'synthetic_test'}}, id_=20)
        created = json.loads(res['result']['content'][0]['text'])
        key, cid = created['api_key'], created['customer_id']
        other = cid + 1000

        _rpc(client, 'tools/call', {'name': 'process_data', 'arguments': {'customer_id': cid}}, id_=21, key=key)          # allowed, customer key
        _rpc(client, 'tools/call', {'name': 'process_data', 'arguments': {'customer_id': cid}}, id_=22)                   # allowed, server key
        _rpc(client, 'tools/call', {'name': 'list_journeys', 'arguments': {'customer_id': cid}}, id_=23, key=None)        # refused, no key
        _rpc(client, 'tools/call', {'name': 'list_api_keys', 'arguments': {'customer_id': cid}}, id_=24, key=key)         # refused, not an admin key
        _rpc(client, 'tools/call', {'name': 'process_data', 'arguments': {'customer_id': cid}}, id_=25,
             key='csp_write_not-a-real-key-at-all-0000000000000000')                                                     # refused, made-up key
        _rpc(client, 'tools/call', {'name': 'list_journeys', 'arguments': {'customer_id': other}}, id_=26, key=key)       # refused, someone else's tenant

        mine = rows(cid)
        assert all(t == 'http' for *_, t in mine), mine
        seen = [(tool, kind, outcome) for tool, kind, outcome, _, _ in mine]
        assert seen == [('create_customer', 'n/a', 'allowed'),          # written by the tool itself, once the tenant exists
                        ('process_data', 'customer', 'allowed'), ('process_data', 'server', 'allowed'),
                        ('list_journeys', 'none', 'denied'), ('list_api_keys', 'customer', 'denied'),
                        ('process_data', 'none', 'denied')], seen
        key_ids = {kid for _, kind, _, kid, _ in mine if kind == 'customer'}
        assert len(key_ids) == 1 and None not in key_ids, 'a customer-key row names the key that made the call'
        assert [(tool, kind, outcome) for tool, kind, outcome, _, _ in rows(other)] == [('list_journeys', 'customer', 'denied')]

    def test_a_request_carrying_only_a_stale_session_id_gets_no_special_treatment(self, client):
        """Regression guard for the auth model, not just the transport: under
        stateful mode a request with NO Authorization header but a session id
        matching a PRIOR initialize's cached key would authenticate via
        mcp_server.auth._session_api_keys. Under stateless_http=True the
        server never hands out a session id in the first place, but a client
        could still send an arbitrary mcp-session-id header on its own
        initiative -- confirm that alone buys it nothing: no Authorization
        header still means no key, on any tool that requires one."""
        r, res = _rpc(client, 'tools/call', {'name': 'process_data', 'arguments': {'customer_id': 1}},
                      id_=8, session='client-supplied-session-id-not-from-the-server', key=None)
        assert res['result'].get('isError')
        assert 'API key' in res['result']['content'][0]['text'] or 'Bearer' in res['result']['content'][0]['text']


class TestApiKeyService:
    def test_generate_validate_scope_revoke(self, client):
        import mcp_server.common as _common
        from api_key_service import generate_api_key, validate_api_key, revoke_api_key, list_api_keys
        from mcp_server.auth import check_scope
        from models import Customer
        from extensions import db
        with _common.get_flask_app().app_context():
            c = Customer(customer_name='Keys', email=f'k_{uuid.uuid4().hex[:6]}@t.test', domain=f'k-{uuid.uuid4().hex[:6]}.test')
            db.session.add(c)
            db.session.commit()
            full, rec = generate_api_key(c.customer_id, created_by=None, name='CI', scopes=['read'])
            assert full.startswith('csp_read_') and rec.key_hash != full
            got = validate_api_key(full)
            assert got and got.id == rec.id and got.last_used_at is not None
            assert check_scope(got, 'read') and not check_scope(got, 'write')
            wrong = full[:-1] + ('0' if full[-1] != '0' else '1')     # guaranteed different (1-in-64 flake when it was always 'x')
            assert validate_api_key(wrong) is None
            assert [k['id'] for k in list_api_keys(c.customer_id)] == [rec.id]
            assert revoke_api_key(rec.id) is True
            assert validate_api_key(full) is None
            with pytest.raises(ValueError):
                generate_api_key(c.customer_id, None, 'bad', scopes=['root'])


if __name__ == '__main__':
    pytest.main([__file__, '-v'])


class TestLLMLedger:
    def test_record_usage_writes_a_row(self, client):
        """Every LLM call site must be proven tracked: the ledger table exists in
        this build (LLMUsageLog → create_all) and record_usage lands a row."""
        import mcp_server.common as _common
        from extensions import db
        from models import Customer, LLMUsageLog
        from utils.llm_budget_controller import record_usage, estimate_cost
        with _common.get_flask_app().app_context():
            c = Customer(customer_name='Ledger', email=f'l_{uuid.uuid4().hex[:6]}@t.test', domain=f'l-{uuid.uuid4().hex[:6]}.test')
            db.session.add(c)
            db.session.commit()
            record_usage(customer_id=c.customer_id, module='signal_engine_enrichment', tokens_in=5424, tokens_out=991,
                         model='claude-sonnet-5', success=True)
            row = LLMUsageLog.query.filter_by(customer_id=c.customer_id).one()
            assert row.module == 'signal_engine_enrichment' and row.tokens_in == 5424 and row.success is True
            assert float(row.cost_estimate_usd) == estimate_cost('claude-sonnet-5', 5424, 991) > 0
