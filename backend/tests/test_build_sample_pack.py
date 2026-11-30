"""
demo/build_sample_pack.py — the five-file sample pack a tenant can be loaded from.

The pack is built from a demo manifest with its timeline anchored on a given end date. The properties that
matter to whoever loads it, none of which need a database: the same arguments write the same bytes, the
manifest file is never edited, every file passes the loader's own column checks, the KPI history ends on or
before the end date and every renewal falls after it, and signals and outcomes agree with each other.
"""
import csv
import hashlib
import io
import os
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

# The app's modules are imported inside the fixtures and tests, not here. Importing them while pytest
# collects would create their loggers before Alembic's fileConfig (run by the first test that boots the
# server) switches existing loggers off, and a later test that reads utils.csv_ingest's warnings would see none.

FILES = ('account_details.csv', 'kpi_measurements.csv', 'enhanced_qualitative_signals.csv', 'outcomes.csv', 'stakeholders.csv')
END = '2026-11-30'


def _rows(out: Path, name: str) -> list:
    return list(csv.DictReader(io.StringIO((out / name).read_text(encoding='utf-8'))))


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture(scope='module')
def bsp():
    from demo import build_sample_pack
    return build_sample_pack


@pytest.fixture(scope='module')
def built(tmp_path_factory, bsp):
    cfg = bsp.load_config()
    a, b = tmp_path_factory.mktemp('pack_a'), tmp_path_factory.mktemp('pack_b')
    manifest_path = BACKEND / cfg['manifest']
    before = _sha(manifest_path)
    first, second = bsp.build(a, END, cfg), bsp.build(b, END, cfg)
    return {'cfg': cfg, 'a': a, 'b': b, 'first': first, 'second': second, 'manifest_path': manifest_path, 'manifest_before': before}


def test_it_writes_the_five_files_and_every_check_passes(built):
    assert built['first']['problems'] == []
    assert set(built['first']['counts']) == set(FILES)
    for name in FILES:
        assert built['first']['counts'][name] == len(_rows(built['a'], name)) > 0, name


def test_the_same_arguments_write_the_same_bytes(built):
    for name in FILES:
        assert _sha(built['a'] / name) == _sha(built['b'] / name), name
    assert built['first']['report'] == built['second']['report']


def test_the_manifest_file_is_never_edited(built):
    assert _sha(built['manifest_path']) == built['manifest_before']


def test_the_pack_follows_the_manifest(built):
    from demo.generate import expand_accounts, load_manifest
    from demo.manifest_v2 import plan_communications
    manifest = load_manifest(built['manifest_path'])
    manifest['timeline']['t0'] = END
    accounts = expand_accounts(manifest)
    typed = [c for c in plan_communications(manifest, accounts) if c['expected_subtypes']]
    assert len(_rows(built['a'], 'account_details.csv')) == len(accounts)
    assert len(_rows(built['a'], 'enhanced_qualitative_signals.csv')) == len(typed)


def test_the_kpi_history_ends_by_the_end_date_and_every_renewal_falls_after_it(built):
    assert max(r['measured_at'] for r in _rows(built['a'], 'kpi_measurements.csv'))[:10] <= END
    renewals = [r['renewal_date'] for r in _rows(built['a'], 'account_details.csv')]
    assert renewals and min(renewals) > END


def test_a_later_end_date_moves_the_whole_pack(bsp, built, tmp_path):
    later = '2027-02-15'
    result = bsp.build(tmp_path, later, built['cfg'])
    assert result['problems'] == []
    assert max(r['measured_at'] for r in _rows(tmp_path, 'kpi_measurements.csv'))[:10] <= later
    assert max(r['measured_at'] for r in _rows(tmp_path, 'kpi_measurements.csv')) > max(
        r['measured_at'] for r in _rows(built['a'], 'kpi_measurements.csv'))
    assert min(r['renewal_date'] for r in _rows(tmp_path, 'account_details.csv')) > later


def test_signals_outcomes_and_stakeholders_agree_with_the_accounts_file(built):
    out = built['a']
    ids = {r['source_account_id'] for r in _rows(out, 'account_details.csv')}
    for name in FILES[1:]:
        assert {r['source_account_id'] for r in _rows(out, name)} <= ids, name
    refs = {r['source_ref'] for r in _rows(out, 'enhanced_qualitative_signals.csv')}
    assert len(refs) == len(_rows(out, 'enhanced_qualitative_signals.csv')), 'signal refs must be unique'
    linked = [r['linked_signal_refs'] for r in _rows(out, 'outcomes.csv') if r['linked_signal_refs']]
    assert linked and all(ref in refs for ref in linked)
    named = {(r['source_account_id'], n) for r in _rows(out, 'account_details.csv') for n in (r['primary_champion_name'], r['executive_sponsor']) if n}
    assert not {(r['source_account_id'], r['stakeholder_name']) for r in _rows(out, 'stakeholders.csv')} & named


def test_a_contact_already_named_by_the_accounts_file_is_refused(bsp, built, tmp_path):
    sid, person = next((sid, p) for sid, people in built['cfg']['extra_contacts'].items() for p in people)
    acct = next(r for r in _rows(built['a'], 'account_details.csv') if r['source_account_id'] == sid)
    cfg = {**built['cfg'], 'extra_contacts': {sid: [{**person, 'name': acct['primary_champion_name']}]}}
    with pytest.raises(AssertionError, match='already created'):
        bsp.build(tmp_path, END, cfg)


def test_main_runs_from_any_directory_and_exits_zero_when_every_check_passes(bsp, built, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)                       # main() changes directory itself; this puts it back afterwards
    assert bsp.main(['pack', END]) == 0
    assert 'PROBLEMS: none' in capsys.readouterr().out
    for name in FILES:
        assert _sha(tmp_path / 'pack' / name) == _sha(built['a'] / name), name
    with pytest.raises(SystemExit):
        bsp.main(['pack', 'not-a-date'])
