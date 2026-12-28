"""Recompute Cairn report numbers from receipted records, without loading project code."""
from __future__ import annotations

import csv
import io
import json
import math
import random
import re
import statistics as S
import xml.etree.ElementTree as ET
from collections import defaultdict

GROUP = ('capability', 'size', 'session', 'wrapper', 'work_mem_mib')
METRICS = ('call_elapsed_s', 'task_elapsed_s', 'cpu_core_s', 'host_peak_mib', 'guest_peak_mib',
           'host_increment_mib', 'guest_increment_mib', 'host_extra_mib_s', 'guest_extra_mib_s',
           'host_after_mib', 'guest_after_mib', 'guest_disk_read_bytes', 'guest_disk_write_bytes',
           'guest_net_rx_bytes', 'guest_net_tx_bytes', 'egress_in_bytes', 'egress_out_bytes',
           'guest_after_process_count')
GAINS = ('b_gain_s', 'a_delay_s', 'sum_gain_s', 'makespan_gain_s')


def number(value):
    if isinstance(value, bool) or not math.isfinite(float(value)):
        raise ValueError('报告数值缺失或不是有限数值')
    return float(value)


def equal(actual, expected, label):
    if expected is None:
        if actual not in (None, ''):
            raise ValueError('缺失值被替换为数值：' + label)
    elif not math.isclose(number(actual), number(expected), rel_tol=1e-9, abs_tol=1e-8):
        raise ValueError('原始记录与分析产物不一致：' + label)


def flatten(record):
    row = {k: record.get(k) for k in (*GROUP, 'block', 'seed', 'run_id', 'status', *METRICS)}
    metrics = record.get('metrics', {})
    if not isinstance(metrics, dict):
        raise ValueError('原始指标必须是对象')
    for name in METRICS[2:]:
        row[name] = metrics.get(name)
    for scope in ('host', 'guest'):
        for suffix, key in (('peak_mib', 'observed_peak_mib'), ('increment_mib', 'increment_mib'),
                            ('extra_mib_s', 'extra_mib_s'), ('after_mib', 'after_mib')):
            row[scope + '_' + suffix] = metrics.get(scope, {}).get(key)
    return row


def summaries(records, recorded):
    groups = defaultdict(list)
    for record in records:
        row = flatten(record)
        groups[tuple(str(row[k]) for k in GROUP)].append(row)
    supplied = {tuple(str(row[k]) for k in GROUP): row for row in recorded}
    if len(supplied) != len(recorded) or set(supplied) != set(groups):
        raise ValueError('能力汇总矩阵缺失或重复')
    result = []
    for key, values in sorted(groups.items()):
        successes = [r for r in values if r['status'] == 'success']
        computed = dict(zip(GROUP, key), attempted_cells=len(values), successes=len(successes),
                        success_rate=len(successes) / len(values), failure_rate=1 - len(successes) / len(values))
        for metric in METRICS:
            nums = [number(r[metric]) for r in successes if r.get(metric) is not None]
            computed[metric + '_median'] = S.median(nums) if nums else None
        for name, value in computed.items():
            if name not in GROUP:
                equal(supplied[key].get(name), value, '/'.join(key) + '/' + name)
        result.append(computed)
    return result


def calibration(batches, receipt):
    base = {(r['capability'], r['block']): r for r in batches['off']}
    result = {}
    for mode in ('1s', '200ms'):
        for capability in ('idle', 'compute'):
            times, cpu = [], []
            for row in batches[mode]:
                if row['capability'] != capability:
                    continue
                prior = base[(capability, row['block'])]
                times.append(number(row['call_elapsed_s']) / number(prior['call_elapsed_s']) - 1)
                a, b = number(row['metrics']['cpu_core_s']), number(prior['metrics']['cpu_core_s'])
                cpu.append(a - b if capability == 'idle' else a / b - 1)
            if len(times) != 3:
                raise ValueError('采样校准必须保持三个配对块')
            elapsed, cores = S.median(times), S.median(cpu)
            equal(receipt['paired_overhead'][mode][capability], elapsed, mode + '/' + capability + '/elapsed')
            equal(receipt['paired_cpu_overhead'][mode][capability]['median'], cores, mode + '/' + capability + '/cpu')
            result[mode + '/' + capability] = {'elapsed_ratio': elapsed, 'cpu': cores,
                'cpu_unit': 'core_seconds_delta' if capability == 'idle' else 'relative_change'}
    recommended = 1.0 if (any(result['200ms/' + c]['elapsed_ratio'] > .05 for c in ('idle', 'compute'))
                         or result['200ms/compute']['cpu'] > .05) else .2
    equal(receipt['recommended_interval_s'], recommended, 'recommended_interval_s')
    return {'modes': result, 'recommended_interval_s': recommended}


def pause_summary(records, recorded):
    keyed = {(r['pair_id'], r['strategy']): r for r in records}
    if len(keyed) != len(records):
        raise ValueError('暂停原始记录重复，不能选择最快的重试')
    grouped = defaultdict(list)
    for row in records:
        if row['strategy'] != 'resident':
            continue
        other = keyed[(row['pair_id'], 'snapshot')]
        if any(r.get('status') != 'success' or r.get('cleanup_complete') is not True for r in (row, other)):
            raise ValueError('暂停配对包含失败或未清理记录')
        for field in ('pair_id', 'wait_s', 'seed'):
            if row[field] != other[field]:
                raise ValueError('暂停配对条件不一致：' + field)
        ar, br, aa, bb = (number(row['t_a_complete']), number(row['t_b_complete']),
                          number(other['t_a_complete']), number(other['t_b_complete']))
        grouped[number(row['wait_s'])].append(dict(zip(GAINS, (br - bb, aa - ar, ar + br - aa - bb,
                                                               max(ar, br) - max(aa, bb)))))
    supplied = {number(r['wait_s']): r for r in recorded}
    if len(supplied) != len(recorded) or set(supplied) != set(grouped):
        raise ValueError('暂停汇总等待矩阵缺失或重复')
    result = []
    for wait, pairs in sorted(grouped.items()):
        source = supplied[wait]
        computed = {'wait_s': wait, 'successful_pairs': len(pairs)}
        equal(source['successful_pairs'], len(pairs), 'successful_pairs')
        for metric in GAINS:
            nums = [p[metric] for p in pairs]
            rng = random.Random(41001)
            means = sorted(S.mean(rng.choices(nums, k=len(nums))) for _ in range(2000))
            bounds = [means[49], means[1949]] if len(nums) >= 3 else None
            computed[metric + '_mean'], computed[metric + '_median'] = S.mean(nums), S.median(nums)
            ordered = sorted(nums)
            position = (len(ordered) - 1) * .95
            low, high = math.floor(position), math.ceil(position)
            computed[metric + '_p95'] = ordered[low] if low == high else ordered[low] + (ordered[high] - ordered[low]) * (position - low)
            computed[metric + '_max'] = max(ordered)
            computed[metric + '_mean_ci95'] = bounds
            for suffix in ('mean', 'median'):
                equal(source[metric + '_' + suffix], computed[metric + '_' + suffix], metric + '/' + suffix)
            original = json.loads(source[metric + '_mean_ci95']) if source[metric + '_mean_ci95'] else None
            if bounds is None:
                if original is not None:
                    raise ValueError('不足三个配对，不能生成区间')
            else:
                for actual, expected in zip(original, bounds):
                    equal(actual, expected, metric + '/ci95')
                if len(original) != 2:
                    raise ValueError('置信区间必须有两个端点')
        result.append(computed)
    return result


def pause_acceptance(protocol, plan, manifest, records, summary, baseline):
    if protocol != 'cairn-pause-v2':
        return {'status': 'passed', 'protocol': protocol}
    errors = []
    expected = {(wait, block, strategy) for wait in (8.0, 9.0, 10.0) for block in range(20)
                for strategy in ('resident', 'snapshot', 'parallel')}
    actual = {(number(r['wait_s']), r.get('block'), r.get('strategy')) for r in records}
    if len(records) != 180 or actual != expected:
        errors.append('矩阵不是180条、60个配对、每格20条')
    if manifest.get('status') != 'passed' or any(r.get('status') != 'success' or r.get('cleanup_complete') is not True for r in records):
        errors.append('正式批次存在失败或未完成清理')
    if baseline.get('process_read_errors', 0) != 0:
        errors.append('baseline process_read_errors 不为0')
    for row in summary:
        if row['successful_pairs'] != 20:
            errors.append(f"{row['wait_s']:g}s 有效配对不是20")
        if row['a_delay_s_mean'] > 5 or row['a_delay_s_p95'] > 6 or row['a_delay_s_max'] > 8:
            errors.append(f"{row['wait_s']:g}s A延迟门槛失败")
        if row['b_gain_s_mean'] <= 0 or row['sum_gain_s_mean'] < 5 or row['makespan_gain_s_mean'] < 1:
            errors.append(f"{row['wait_s']:g}s 收益门槛失败")
    return {'status': 'passed' if not errors else 'blocked', 'protocol': protocol, 'errors': errors,
            'planned_measurements': 180, 'successful_pairs': sum(r['successful_pairs'] for r in summary)}


def baseline(manifest, supplied):
    rows = manifest['records']
    groups = ({role: [r for r in rows if r['strategy'] == 'calibrate_' + role] for role in ('a', 'b')}
              if manifest['stage'] == 'calibration' else {'all': rows})
    tolerance = number(manifest['config'].get('baseline_non_file_tolerance_mib', 128))
    equal(supplied['tolerance_mib'], tolerance, 'baseline/tolerance')
    if set(supplied['groups']) != set(groups):
        raise ValueError('基线分组不一致')
    for name, rows in groups.items():
        values = [number(r['baseline_non_file_mib']) for r in rows if r.get('baseline_non_file_mib') is not None]
        if not values or max(values) - min(values) > tolerance:
            raise ValueError('原始基线未通过原容差')
        stats = supplied['groups'][name]
        for key, value in {'samples': len(values), 'first_mib': values[0], 'last_mib': values[-1],
                           'range_mib': max(values) - min(values), 'end_minus_start_mib': values[-1] - values[0]}.items():
            equal(stats[key], value, 'baseline/' + name + '/' + key)
    if supplied['status'] != 'passed':
        raise ValueError('基线分析未通过')
    if supplied.get('process_read_errors', 0) != 0:
        raise ValueError('基线存在 process_read_errors，不能用于收益计算')
    return supplied


def build(attempt, jobs, read_artifact):
    """Every source lookup is resolved against the receipt's hashed allowlist."""
    stages = {j['stage_key']: j for j in jobs.values()}
    used = defaultdict(dict)
    def raw(stage, name):
        used[stage][name] = stages[stage]['artifacts'][name]
        return read_artifact(stages[stage], name)
    def obj(stage, name):
        return json.loads(raw(stage, name))
    def table(stage, name):
        return list(csv.DictReader(io.StringIO(raw(stage, name).decode('utf-8-sig'))))
    def records(stage):
        job = stages[stage]
        return [obj(stage, p) for p in sorted(job['artifacts']) if p.startswith('batch/artifacts/') and p.endswith('/run.json')]
    cap, wrapper = records('capability.main'), records('capability.wrapper')
    if obj('capability.main', 'batch/manifest.json') != obj('capability.analyze', 'analysis-input/manifest.json'):
        raise ValueError('能力分析副本与正式批次不一致')
    cap_summary = summaries(cap, table('capability.analyze', 'analysis-input/summary.csv'))
    wrapper_summary = summaries(wrapper, table('capability.wrapper', 'batch/summary.csv'))
    cal = calibration({mode: records('capability.calibrate-' + mode) for mode in ('off', '1s', '200ms')},
                      stages['capability.calibration-report']['result'])
    main = obj('pause.main', 'batch/manifest.json')
    plan = obj('pause.main', 'batch/plan.json')
    analyzed = obj('pause.analyze', 'analysis-input/manifest.json')
    if main != analyzed:
        raise ValueError('暂停分析副本与正式批次不一致')
    pause = pause_summary(main['records'], table('pause.analyze', 'analysis-input/summary.csv'))
    baselines = baseline(main, obj('pause.analyze', 'analysis-input/baseline-review.json'))
    calibration_baselines = baseline(obj('pause.calibrate', 'batch/manifest.json'),
                                    obj('pause.baselines', 'analysis-input/baseline-review.json'))
    tolerance = attempt['experiment']['thresholds']['pause']['baseline_non_file_tolerance_mib']
    for checked in (baselines, calibration_baselines):
        equal(checked['tolerance_mib'], tolerance, '原验收基线容差')
    protocol = plan.get('research_protocol', 'cairn-v1')
    acceptance = pause_acceptance(protocol, plan, main, records('pause.main'), pause, baselines)
    if acceptance['status'] != 'passed':
        raise ValueError('暂停协议冻结门槛未通过：' + '；'.join(acceptance['errors']))
    facts = {'schema': 1, 'attempt': attempt['id'], 'capability': cap_summary, 'wrapper': wrapper_summary,
             'calibration': cal, 'pause': pause, 'baseline': baselines, 'calibration_baseline': calibration_baselines,
             'protocol': protocol, 'acceptance': acceptance,
             'counts': {'capability_measurements': len(cap), 'capability_successes': sum(r['status'] == 'success' for r in cap),
                        'capability_warmups': sum(p.endswith('/warmup.json') for p in stages['capability.main']['artifacts']),
                        'wrapper_measurements': len(wrapper), 'pause_measurements': len(main['records']),
                        'pause_pairs': sum(r['successful_pairs'] for r in pause)},
             'sources': {stage: {'case': j['case'], 'receipt': j['directory'] + '/receipt.json',
                                  'artifact_hashes': used[stage]} for stage, j in stages.items()}}
    tests = ET.fromstring(raw('environment.unit-tests', 'unit-tests.xml')).findall('.//testcase')
    facts['unit_tests'] = {'total': len(tests),
        'failures': sum(t.find('failure') is not None or t.find('error') is not None for t in tests),
        'skipped': sum(t.find('skipped') is not None for t in tests)}
    return facts


def fmt(value, digits=3):
    return '缺失' if value is None else f'{value:.{digits}f}'


def render(facts):
    c = facts['counts']
    lines = ['# Cairn 实验报告（SIA 自动核验版）', '',
        f'暂停协议：{facts.get("protocol", "cairn-v1")}；冻结门控：{facts.get("acceptance", {}).get("status", "passed")}。',
        '数值由宿主从有哈希收据的原始记录重新计算；未导入项目分析代码。全部研究结论仅适用于本批固定回放与部署。', '',
        f'能力组：{c["capability_measurements"]} 次测量，{c["capability_successes"]} 次成功，{c["capability_warmups"]} 次独立预热；封装对比 {c["wrapper_measurements"]} 次。',
        f'暂停组：{c["pause_measurements"]} 次测量，{c["pause_pairs"]} 个有效配对；原始基线容差检查通过。', '',
        '## 能力资源画像', '', '统计仅使用成功样本，失败保留在原始批次中。每个单元的重复次数与失败率单列；小样本结果仅作描述。', '',
        '| 能力 | 规模 | 会话 | 成功/尝试 | 调用时延中位/s | CPU中位/核秒 | 宿主峰值中位/MiB | guest峰值中位/MiB |',
        '|---|---|---|---:|---:|---:|---:|---:|']
    for r in facts['capability']:
        lines.append(f'| {r["capability"]} | {r["size"]} | {r["session"]} | {r["successes"]}/{r["attempted_cells"]} | '
                     + ' | '.join(fmt(r[m + '_median']) for m in ('call_elapsed_s', 'cpu_core_s', 'host_peak_mib', 'guest_peak_mib')) + ' |')
    lines += ['', '## 采样开销', '', '耗时和compute CPU为相对off的配对变化百分比；idle CPU为核秒差，单位分别列出。', '',
              '| 模式 | 负载 | 耗时变化/% | CPU变化 | CPU单位 |', '|---|---|---:|---:|---|']
    for name, r in facts['calibration']['modes'].items():
        cpu = r['cpu'] * 100 if r['cpu_unit'] == 'relative_change' else r['cpu']
        lines.append(f'| {name.split("/")[0]} | {name.split("/")[1]} | {fmt(r["elapsed_ratio"] * 100, 2)} | {fmt(cpu, 2)} | '
                     + ('%' if r['cpu_unit'] == 'relative_change' else '核秒') + ' |')
    lines += ['', f'原校准门控选择采样周期：{facts["calibration"]["recommended_interval_s"]} s。三个配对块仍不足以给出精细总体结论。', '',
              '## 封装对比', '', '| 能力 | 封装 | 成功/尝试 | 调用时延中位/s |', '|---|---|---:|---:|']
    for r in facts['wrapper']:
        lines.append(f'| {r["capability"]} | {r["wrapper"]} | {r["successes"]}/{r["attempted_cells"]} | {fmt(r["call_elapsed_s_median"])} |')
    lines += ['', '此处为调用路径的描述性统计；不能据此宣称LLM选择能力或统计显著性。', '', '## 暂停策略', '',
              '正的B提前/完成和改善/最后任务改善表示snapshot相对resident获益；正的A延后表示A变慢。parallel为额外对照。', '',
              '| 等待/s | 有效配对 | B提前均值/s | A延后均值/s | 完成和改善均值/s | 最后任务改善均值/s |',
              '|---:|---:|---:|---:|---:|---:|']
    interval_notes = []
    for r in facts['pause']:
        lines.append(f'| {r["wait_s"]:g} | {r["successful_pairs"]} | ' + ' | '.join(fmt(r[m + '_mean']) for m in GAINS) + ' |')
        for metric in ('sum_gain_s', 'makespan_gain_s'):
            bounds = r[metric + '_mean_ci95']
            interpretation = ('区间跨零，证据不足以判断稳定收益' if bounds[0] <= 0 <= bounds[1]
                              else '区间完全为正' if bounds[0] > 0 else '区间完全为负') if bounds else '样本不足，不报告区间'
            interval_notes.append(f'{r["wait_s"]:g}s / {metric} 的配对bootstrap 95%区间：'
                         + (f'[{fmt(bounds[0])}, {fmt(bounds[1])}]；{interpretation}。' if bounds else interpretation + '。'))
    for note in interval_notes:
        lines += ['', note]
    if facts.get('unit_tests'):
        tests = facts['unit_tests']
        lines += ['', f'原始JUnit测试：{tests["total"]}项，失败{tests["failures"]}项，跳过{tests["skipped"]}项。']
    lines += ['', '## 证据与限制', '',
              '[重算事实](facts.json) · [原稿差异核验](report-audit.json) · [原智能体报告](REPORT.original.md) · [原始收据和数据索引](README.md)', '',
              '原稿中的自由文本、未登记指标和科学推断保留在原稿中，未作为本报告的已核验数值结论。',
              '宿主cgroup内存与guest估计内存口径不同；采样峰值可能漏掉短峰；固定回放结果不能外推至所有任务或生产调度。',
              '不同阶段的原始运行时与源码指纹在各自收据中保存；历史失败和被替代批次均保留，不能拼接为本批成功。', '']
    return '\n'.join(lines)


def audit_draft(text, facts):
    """Compare recognizable draft tables; unstructured draft prose is not certified."""
    differences, checked = [], 0
    candidates = {(r['capability'], r['size']): r for r in facts['capability'] if r['session'] == 'fresh_session'}
    def compare(label, printed, value):
        nonlocal checked
        try:
            parsed = float(printed.replace('−', '-').replace('%', ''))
        except ValueError:
            return
        checked += 1
        digits = len(printed.rstrip('%').split('.')[1]) if '.' in printed else 0
        if value is None or abs(parsed - value) > .5 * 10 ** -digits + 1e-9:
            differences.append({'location': label, 'draft': printed, 'verified': value})
    for line in text.splitlines():
        cells = [c.strip() for c in line.strip().strip('|').split('|')]
        if not line.strip().startswith('|'):
            continue
        if len(cells) == 7 and tuple(cells[:2]) in candidates:
            r = candidates[tuple(cells[:2])]
            for printed, metric in zip(cells[2:], ('call_elapsed_s', 'cpu_core_s', 'host_peak_mib', 'guest_peak_mib', 'host_after_mib')):
                compare('/'.join(cells[:2]) + '/' + metric, printed, r[metric + '_median'])
        if len(cells) == 4 and cells[0].replace(' ', '') in ('1s', '200ms'):
            mode = cells[0].replace(' ', '')
            for printed, field, kind in ((cells[1], 'elapsed_ratio', 'idle'), (cells[2], 'elapsed_ratio', 'compute'), (cells[3], 'cpu', 'compute')):
                compare(mode + '/' + kind + '/' + field, printed, facts['calibration']['modes'][mode + '/' + kind][field] * 100)
        wait = re.fullmatch(r'(\d+(?:\.\d+)?)\s*s?', cells[0])
        if len(cells) == 6 and wait:
            row = next((r for r in facts['pause'] if r['wait_s'] == float(wait[1])), None)
            if row:
                compare('pause/' + cells[0] + '/pairs', cells[1], row['successful_pairs'])
                for printed, metric in zip(cells[2:], GAINS):
                    compare('pause/' + cells[0] + '/' + metric, printed, row[metric + '_mean'])
    for match in re.finditer(r'200\s*ms\s+compute[^%\n]*?([+−-]?\d+(?:\.\d+)?)%', text):
        compare('prose/200ms/compute', match[1], facts['calibration']['modes']['200ms/compute']['elapsed_ratio'] * 100)
    return {'schema': 1, 'strategy': 'recompute_and_render', 'checked_draft_cells': checked, 'corrections': differences,
            'unstructured_draft_prose_certified': False, 'original_report_preserved': True}
