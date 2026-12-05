"""
scripts/verify_tenant.py's "every intervention cites the evidence it fired on" check.

A playbook triggered by a KPI reading or a profile date has no journey episodes by design: it cites
facts (Intervention.trigger_facts, served as trigger.facts). The check used to read episode ids only,
so it failed a healthy tenant for every such row. These tests feed it rows built by the real
playbooks.governance.row_view, so a rename of the trigger fields there fails here too.
"""
import os
import sys
from datetime import datetime

import pytest

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND not in sys.path:
    sys.path.insert(0, BACKEND)

# The app's modules are imported inside the helpers, not at collection: see tests/test_build_sample_pack.py.

KPI_FACT = {'kind': 'kpi', 'key': 'kpi:ADOPT-1:2026-11-01', 'code': 'ADOPT-1', 'name': 'Active seat share', 'value': 41.0,
            'op': '<', 'threshold': 55, 'periods': 2, 'measured_at': '2026-11-01',
            'text': 'Active seat share is 41 for 2 readings in a row (measured 2026-11-01); the trigger is < 55'}
DATE_FACT = {'kind': 'date', 'key': 'date:renewal_date:2027-01-15', 'field': 'renewal_date', 'label': 'renewal',
             'date': '2027-01-15', 'days_until': 46, 'text': 'Renewal (2027-01-15) is in 46 days; the trigger is within 90 days'}


@pytest.fixture(scope='module')
def vt():
    from scripts import verify_tenant
    return verify_tenant


def _view(intervention_id, episode_ids=None, facts=None):
    """The row exactly as list_interventions serves it. The model instance is transient (never added to a session)."""
    from models import Intervention
    from playbooks.governance import row_view
    return row_view(Intervention(id=intervention_id, customer_id=1, account_id=7, playbook_id='pb', state='proposed',
                                 trigger_episode_ids=episode_ids if episode_ids is not None else [], trigger_facts=facts,
                                 proposed_at=datetime(2026, 11, 1)))


def test_a_row_triggered_by_a_kpi_reading_cites_its_facts(vt):
    row = _view(1, episode_ids=[], facts=[KPI_FACT])
    assert row['trigger']['episode_ids'] == [] and row['trigger']['facts'] == [KPI_FACT]
    assert vt.cites_evidence(row)
    assert vt.uncited_interventions([row]) == []


def test_a_row_triggered_by_a_date_cites_its_facts(vt):
    assert vt.uncited_interventions([_view(2, episode_ids=[], facts=[DATE_FACT])]) == []


def test_a_row_triggered_by_evidence_cites_its_episodes(vt):
    row = _view(3, episode_ids=['sig:12', 'sig:14'], facts=None)
    assert row['trigger']['facts'] == []
    assert vt.uncited_interventions([row]) == []


def test_a_row_with_both_is_cited(vt):
    assert vt.uncited_interventions([_view(4, episode_ids=['sig:1'], facts=[KPI_FACT])]) == []


def test_a_row_with_neither_episodes_nor_facts_is_still_reported(vt):
    for facts in (None, []):
        row = _view(5, episode_ids=[], facts=facts)
        assert not vt.cites_evidence(row)
        assert vt.uncited_interventions([row]) == [5]


def test_only_the_rows_that_cite_nothing_are_listed(vt):
    rows = [_view(10, episode_ids=['sig:1']), _view(11, episode_ids=[], facts=[KPI_FACT]),
            _view(12, episode_ids=[], facts=None), _view(13, episode_ids=[], facts=[DATE_FACT]), _view(14, episode_ids=[], facts=[])]
    assert vt.uncited_interventions(rows) == [12, 14]


def test_a_row_without_a_trigger_block_is_reported_rather_than_raising(vt):
    assert vt.uncited_interventions([{'intervention_id': 20}, {'intervention_id': 21, 'trigger': None}]) == [20, 21]
