#!/usr/bin/env python3
"""Build a sample pack: the five files a tenant can be loaded from. No database writes, no model call,
nothing sent anywhere.

    cd backend && .venv/bin/python demo/build_sample_pack.py demo/out/sandbox-sample-pack 2026-11-30

The second argument is the end date: the day the KPI history ends, with every renewal after it. Build the
pack with the day it will be loaded, or the newest KPI reading will already be old when it arrives.

What goes into it is `demo/sample_pack.json`: the demo manifest to start from (its accounts, KPI history,
communications and outcomes), the vertical to check against, and the people a CRM export would add. The
manifest file is never edited; a copy is changed in memory. The demo generator writes the older alias
column names, so this rewrites them to the canonical names in `config/csv_schemas.json`, builds the signals
file from the manifest's own labelled communications (typed rows load without a model call), links outcomes
only to signals that are in the file, and adds stakeholders the accounts file does not name.

The same arguments always write the same bytes (check with `diff -r`). Exit status is 0 only when every
check at the end passes; the checks use the loader's own registry, taxonomy and KPI catalog.
"""
from __future__ import annotations

import argparse
import copy
import csv
import io
import json
import os
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from demo.generate import expand_accounts, generate, load_manifest          # noqa: E402
from demo.manifest_v2 import plan_communications                              # noqa: E402
from utils.csv_ingest import when                                             # noqa: E402
from utils.csv_upload import _missing_required, get_registry, known_columns   # noqa: E402
from utils.taxonomy_loader import get_taxonomy                                # noqa: E402
from utils.vertical_registry import get_kpis                                  # noqa: E402

DEFAULT_CONFIG = BACKEND / 'demo' / 'sample_pack.json'
KPI_COLUMNS = ['source_account_id', 'kpi_code', 'kpi_name', 'measured_at', 'value']


def _read(text: str) -> list:
    return list(csv.DictReader(io.StringIO(text)))


def _write(out: Path, name: str, columns: list, rows: list) -> int:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=columns, lineterminator='\n', extrasaction='raise')
    w.writeheader()
    w.writerows(rows)
    (out / name).write_text(buf.getvalue(), encoding='utf-8')
    return len(rows)


def load_config(path=DEFAULT_CONFIG) -> dict:
    with open(path, encoding='utf-8') as f:
        return json.load(f)


def build(out, end_date: str, cfg: dict) -> dict:
    """Write the five files into `out`. Returns {'counts': {file: rows}, 'report': [lines], 'problems': [text]}."""
    out = Path(out)
    source_platform = cfg['source_platform']
    manifest = copy.deepcopy(load_manifest(BACKEND / cfg['manifest']))
    manifest['timeline']['t0'] = end_date
    files = generate(manifest)
    accounts = expand_accounts(manifest)
    comms = plan_communications(manifest, accounts)
    out.mkdir(parents=True, exist_ok=True)

    # accounts: already canonical; make the CSM email match the CSM name, and give each contract a term
    acct_rows = _read(files['account_details.csv'])
    for r in acct_rows:
        first, _, last = r['csm_name'].partition(' ')
        r['csm_email'] = f'{first}.{last}'.lower().replace(' ', '.') + '@example.com'
        renewal = datetime.fromisoformat(r['renewal_date'])
        r['contract_start'] = (renewal - timedelta(days=cfg['contract_term_days'])).date().isoformat()
    account_cols = list(acct_rows[0].keys())

    # KPIs: drop pillar (catalog-owned, ignored on load)
    kpi_rows = [{k: r[k] for k in KPI_COLUMNS} for r in _read(files['kpi_measurements.csv'])]

    # signals: typed rows from the manifest's labelled communications
    signal_rows, typed_refs = [], set()
    for c in comms:
        subtypes = c['expected_subtypes']
        if not subtypes:
            continue
        who = (c['participants'] or [{}])[0]
        ref = c['source_ref'].replace('demo:', 'sample:', 1)
        typed_refs.add(c['ref'])
        signal_rows.append({
            'source_account_id': c['source_account_id'],
            'occurred_at': str(c['occurred_at']).replace(' ', 'T'),
            'signal_type': subtypes[0],
            'content': c['text'],
            'source_type': c['source_type'],
            'source_platform': source_platform,
            'source_ref': ref,
            'stakeholder_name': who.get('name', ''),
            'stakeholder_title': who.get('role', ''),
            'sentiment_score': c['expected_sentiment'],
        })

    # outcomes: canonical names; link only to signals that are in the signals file
    outcome_rows = []
    for i, r in enumerate(_read(files['outcomes.csv']), 1):
        ref = r['linked_signal_id']
        outcome_rows.append({
            'source_account_id': r['source_account_id'],
            'occurred_at': r['outcome_date'],
            'outcome_type': r['outcome_type'],
            'revenue': r['revenue_value'],
            'title': r['title'],
            'source_ref': f'sample:outcome_{i}',
            'note': r['evidence'],
            'linked_signal_refs': f'sample:{ref}' if ref in typed_refs else '',
        })

    # stakeholders: the loader already creates the champion, executive sponsor and CSM an account row names, and
    # stakeholders.csv de-duplicates on (account, name). So this file carries the OTHER people a CRM contacts export
    # would hold (sample_pack.json -> extra_contacts).
    account_ids = {r['source_account_id'] for r in acct_rows}
    named = {(r['source_account_id'], n) for r in acct_rows for n in (r['primary_champion_name'], r['executive_sponsor']) if n}
    stakeholder_rows = []
    for sid, people in cfg['extra_contacts'].items():
        assert sid in account_ids, sid
        for p in people:
            assert (sid, p['name']) not in named, f"{p['name']} is already created from the accounts file"
            stakeholder_rows.append({'source_account_id': sid, 'stakeholder_name': p['name'], 'title': p['title'], 'role': p['role'],
                                     'influence_score': p['influence_score'], 'department': p['department'],
                                     'source_platform': source_platform})

    counts = {
        'account_details.csv': _write(out, 'account_details.csv', account_cols, acct_rows),
        'kpi_measurements.csv': _write(out, 'kpi_measurements.csv', KPI_COLUMNS, kpi_rows),
        'enhanced_qualitative_signals.csv': _write(out, 'enhanced_qualitative_signals.csv', list(signal_rows[0].keys()), signal_rows),
        'outcomes.csv': _write(out, 'outcomes.csv', list(outcome_rows[0].keys()), outcome_rows),
        'stakeholders.csv': _write(out, 'stakeholders.csv', list(stakeholder_rows[0].keys()), stakeholder_rows),
    }

    # checks, using the loader's own registry, taxonomy and KPI catalog
    registry, tax, catalog = get_registry(), get_taxonomy(cfg['vertical']), get_kpis(cfg['vertical'])
    report, problems = [], []
    for name in counts:
        rows = _read((out / name).read_text(encoding='utf-8'))
        headers = set(rows[0].keys())
        missing = _missing_required(registry[name], headers)
        unknown = sorted(h for h in headers if h not in known_columns(name) and h != 'attributes')
        report.append(f'{name:<36} rows={len(rows):<6} missing_required={missing or None}  folded_into_attributes={unknown or None}')
        if missing:
            problems.append(f'{name}: missing {missing}')
    for name in counts:
        if name == 'account_details.csv':
            continue
        stray = {r['source_account_id'] for r in _read((out / name).read_text(encoding='utf-8'))} - account_ids
        if stray:
            problems.append(f'{name}: unknown accounts {sorted(stray)}')
    signal_refs = {s['source_ref'] for s in signal_rows}
    checks = (
        ('KPI codes not in the catalog', sorted({r['kpi_code'] for r in kpi_rows} - set(catalog))),
        ('KPI rows with an unparseable date', [r for r in kpi_rows if when(r, 'measured_at') is None]),
        ('KPI rows with a blank value', [r for r in kpi_rows if not r['value']]),
        ('signal types the taxonomy does not know', sorted({r['signal_type'] for r in signal_rows if not tax.signal_role(r['signal_type'])})),
        ('outcome types outside the revenue buckets', sorted({r['outcome_type'] for r in outcome_rows if not tax.revenue_bucket(r['outcome_type'])})),
        ('outcomes linked to a signal that is not in the file', [r['source_ref'] for r in outcome_rows if r['linked_signal_refs'] and r['linked_signal_refs'] not in signal_refs]),
    )
    for label, bad in checks:
        report.append(f'{label}: {len(bad)}')
        if bad:
            problems.append(f'{label}: {bad}')

    kpi_dates = sorted({r['measured_at'] for r in kpi_rows})
    n_codes, n_accounts = len({r['kpi_code'] for r in kpi_rows}), len({r['source_account_id'] for r in kpi_rows})
    report.append(f'KPI dates: {kpi_dates[0]} to {kpi_dates[-1]} ({len(kpi_dates)} dates, {n_codes} codes, {n_accounts} accounts)')
    report.append(f"signals: {len(signal_rows)} typed rows; {dict(Counter(r['signal_type'] for r in signal_rows).most_common(6))}")
    report.append(f"renewals: {min(r['renewal_date'] for r in acct_rows)} to {max(r['renewal_date'] for r in acct_rows)} | ARR total: {sum(float(r['arr']) for r in acct_rows)}")
    return {'counts': counts, 'report': report, 'problems': problems}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('out_dir', help='where the five files are written (demo/out/ is not tracked by git)')
    ap.add_argument('end_date', help='YYYY-MM-DD: the day the KPI history ends; every renewal falls after it')
    ap.add_argument('--config', default=str(DEFAULT_CONFIG), help='the pack definition (default: demo/sample_pack.json)')
    args = ap.parse_args(argv)
    try:
        datetime.fromisoformat(args.end_date)
    except ValueError:
        ap.error('end_date must be a date like 2026-11-30')
    out = Path(args.out_dir).resolve()          # relative to where this was run, before the chdir below
    os.chdir(BACKEND)
    result = build(out, args.end_date, load_config(args.config))
    print('\n'.join(result['report']))
    print('PROBLEMS:', result['problems'] or 'none')
    return 1 if result['problems'] else 0


if __name__ == '__main__':
    sys.exit(main())
