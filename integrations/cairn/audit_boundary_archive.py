"""Read-only reconciliation of the existing GPT boundary archive; no model calls."""
import argparse
import collections
import csv
import hashlib
import io
import json
import math
from pathlib import Path
import statistics
import zipfile


def audit(archive, source):
    with zipfile.ZipFile(archive) as z:
        name = next(n for n in z.namelist() if n.startswith('main-') and n.endswith('/manifest.json'))
        prefix = name.rsplit('/', 1)[0] + '/'
        manifest = json.loads(z.read(name))
        records = manifest['records']
        assert len(records) == 180
        assert all(r['status'] == 'success' and r['cleanup_complete'] and r['a_verified']
                   and r['b_verified'] and r['browser_identity_ok'] for r in records)
        pairs = collections.defaultdict(dict)
        for r in records:
            assert r['strategy'] not in pairs[r['pair_id']]
            pairs[r['pair_id']][r['strategy']] = r
        assert len(pairs) == 60
        assert all(set(p) == {'resident', 'snapshot', 'parallel'} for p in pairs.values())
        assert all(len({(r['wait_s'], r['block'], r['seed']) for r in p.values()}) == 1
                   for p in pairs.values())
        assert len({(r['wait_s'], r['block']) for r in records}) == 60
        assert collections.Counter(float(r['wait_s']) for r in records) == {8.: 60, 9.: 60, 10.: 60}
        rows = list(csv.DictReader(io.StringIO(z.read(prefix + 'boundary-summary.csv').decode('utf-8-sig'))))
        assert len(rows) == 3
        summary = []
        for row in rows:
            wait = float(row['wait_s'])
            values = []
            for pair in pairs.values():
                a, b = pair['resident'], pair['snapshot']
                if float(a['wait_s']) != wait:
                    continue
                ar, br, aa, bb = [float(v) for v in
                    (a['t_a_complete'], a['t_b_complete'], b['t_a_complete'], b['t_b_complete'])]
                values.append((br-bb, aa-ar, ar+br-aa-bb, max(ar, br)-max(aa, bb)))
            assert len(values) == int(row['successful_pairs']) == 20
            result = {'wait_s': wait, 'pairs': len(values)}
            for i, metric in enumerate(('b_gain_s', 'a_delay_s', 'sum_gain_s', 'makespan_gain_s')):
                mean = statistics.mean(v[i] for v in values)
                assert abs(mean - float(row[metric + '_mean'])) < 1e-8
                result[metric + '_mean'] = mean
            ordered = sorted(v[1] for v in values)
            idx = (len(ordered)-1)*.95
            p95 = ordered[int(idx)] + (ordered[math.ceil(idx)]-ordered[int(idx)])*(idx-int(idx))
            assert abs(p95-float(row['a_delay_s_p95'])) < 1e-8
            result['a_delay_s_p95'] = p95
            summary.append(result)
        plan = json.loads(z.read('plan.json'))
        reference = json.loads(z.read('reference/plan.json'))
        assert plan['reservations'] == reference['reservations']
        assert plan['reservations']['budget_mib'] == 1225.6044921875
        receipts = {}
        for name in ('final.result.json', 'main.result.json', 'boundary-analysis.result.json',
                     'main-budget-check.result.json', 'observer-lifecycle.result.json'):
            receipt = json.loads(z.read(name))
            assert receipt['status'] == 'passed'
            receipts[name] = receipt
        matches, differences = [], []
        for name, expected in plan['source_hashes'].items():
            path = source / name
            actual = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
            (matches if actual == expected else differences).append(name)
        return {'status': 'passed', 'scope': 'matrix, success/cleanup/verification, paired means, A-delay P95, frozen reservations and existing stage receipts; CI not independently recomputed',
                'archive': str(archive), 'archive_sha256': hashlib.sha256(archive.read_bytes()).hexdigest(),
                'records': 180, 'pairs': 60, 'summary': summary,
                'budget_mib': plan['reservations']['budget_mib'], 'receipts': receipts,
                'current_source_matching_files': matches, 'current_source_different_files': differences}


if __name__ == '__main__':
    p = argparse.ArgumentParser()
    p.add_argument('archive', type=Path)
    p.add_argument('source', type=Path)
    p.add_argument('output', type=Path)
    args = p.parse_args()
    result = audit(args.archive, args.source)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({k: v for k, v in result.items() if k not in ('receipts', 'current_source_matching_files')}, ensure_ascii=False, indent=2))
