"""Trusted numerical reporting and resumable, atomic experiment evidence delivery."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from decimal import Decimal
from pathlib import Path, PurePosixPath

from kernel import experiments as E, experiment_report as report, experiment_runtime as R
from kernel.experiment_budget import Budget


def sha(path):
    if Path(path).is_symlink() or not stat.S_ISREG(Path(path).stat().st_mode):
        raise ValueError('证据必须为普通文件：' + str(path))
    h = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def safe(root, relative):
    part = PurePosixPath(relative)
    if not relative or part.is_absolute() or '..' in part.parts or '\\' in relative or ':' in relative:
        raise ValueError('交付路径必须位于证据目录内：' + relative)
    path = Path(root).joinpath(*part.parts)
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError('交付证据不允许符号链接：' + relative)
    return path


def selected(a):
    digest = E.execution_digest(a)
    return {j['case']: j for j in E.successful_jobs(a, digest)}


def artifact(job, relative):
    expected = job['artifacts'].get(relative)
    if not expected:
        raise ValueError('数值来源没有原始哈希收据：' + job['case'] + '/' + relative)
    path = safe(Path(job['directory']) / 'artifacts', relative)
    if not path.is_file() or sha(path) != expected:
        raise ValueError('数值来源已经变化：' + str(path))
    return path.read_bytes()


def prepare(k, a):
    error = E.science_gate(k, a, require_review=False)
    if error:
        raise ValueError(error)
    jobs = selected(a)
    _, cases = E.validate_plan(a)
    for case, job in jobs.items():
        error = R.verify(cases[case], job['result'], Path(job['directory']) / 'artifacts')
        if error:
            raise ValueError(case + '：' + error)
    facts = report.build(a, jobs, artifact)
    draft = (Path(a['workspace']) / 'impl/REPORT.md').read_bytes()
    audit = report.audit_draft(draft.decode('utf-8'), facts)
    audit['draft_sha256'] = hashlib.sha256(draft).hexdigest()
    body = report.render(facts)
    files = {'REPORT.md': body.encode(), 'REPORT.original.md': draft,
             'facts.json': json.dumps(facts, ensure_ascii=False, indent=2).encode(),
             'report-audit.json': json.dumps(audit, ensure_ascii=False, indent=2).encode()}
    hashes = {name: hashlib.sha256(value).hexdigest() for name, value in files.items()}
    digest = E.digest({'files': hashes, 'execution_digest': E.execution_digest(a)})
    directory = Path(a['workspace']) / 'evidence/finalization' / digest
    if not directory.exists():
        directory.parent.mkdir(parents=True, exist_ok=True)
        temporary = Path(tempfile.mkdtemp(prefix='report-', dir=directory.parent))
        for name, value in files.items():
            (temporary / name).write_bytes(value)
        temporary.rename(directory)
    for name, value in hashes.items():
        if sha(safe(directory, name)) != value:
            raise ValueError('宿主生成的核验报告已变化，不能提交审查')
    prepared = {'directory': str(directory), 'digest': digest, 'files': hashes,
                'execution_digest': E.execution_digest(a)}
    a['experiment']['delivery_prepared'] = prepared
    k._save(a)
    return prepared


def review_error(a):
    p = a['experiment'].get('delivery_prepared')
    if not p or a['experiment'].get('reviewed_report_digest') != p['digest']:
        return '自动重算的正式报告尚未经过独立审查'
    if p['execution_digest'] != E.execution_digest(a):
        return '报告核验后实验版本发生变化'
    if E.digest({'files': p['files'], 'execution_digest': p['execution_digest']}) != p['digest']:
        return '报告来源摘要不匹配'
    for name, checksum in p['files'].items():
        if sha(safe(Path(p['directory']), name)) != checksum:
            return '正式报告在独立审查后发生变化'
    if sha(Path(a['workspace']) / 'impl/REPORT.md') != p['files']['REPORT.original.md']:
        return '报告原稿在数值核验后发生变化'
    return ''


def verify_package(directory, expected_sha=None, identity=None, check=None):
    directory = Path(directory)
    manifest_path = safe(directory, 'manifest.json')
    if expected_sha and sha(manifest_path) != expected_sha:
        raise ValueError('已发布证据包的清单发生变化')
    manifest = E.read(manifest_path)
    if (not isinstance(manifest, dict) or manifest.get('schema') != 1
            or not isinstance(manifest.get('files'), dict)
            or any(not isinstance(name, str) or not isinstance(checksum, str)
                   or not re.fullmatch(r'[0-9a-f]{64}', checksum)
                   for name, checksum in manifest.get('files', {}).items())):
        raise ValueError('证据包清单格式无效')
    if manifest.get('status') != 'complete' or (identity and manifest.get('identity') != identity):
        raise ValueError('证据包尚未完成或不属于当前验收版本')
    if E.digest(manifest['files']) != manifest['identity']:
        raise ValueError('证据包文件清单身份不匹配')
    for name in manifest['files']:
        parts = PurePosixPath(name)
        if not name or parts.is_absolute() or '..' in parts.parts or '\\' in name or ':' in name:
            raise ValueError('证据包清单路径无效')
    expected = set(manifest['files']) | {'manifest.json'}
    actual = set()
    for parent, dirs, names in os.walk(directory, followlinks=False):
        if check:
            check()
        for name in (*dirs, *names):
            path = Path(parent) / name
            if path.is_symlink():
                raise ValueError('证据包内存在符号链接')
        actual.update((Path(parent) / name).relative_to(directory).as_posix() for name in names)
    if actual != expected:
        raise ValueError('证据包存在漏文件或清单以外的文件')
    for name, checksum in manifest['files'].items():
        if check:
            check()
        # The complete walk above checked every directory and rejected symlinks;
        # repeating ancestor stats for every file makes Windows exports quadratic in path depth.
        if sha(directory / name) != checksum:
            raise ValueError('证据包文件校验失败：' + name)
    return manifest


def package_error(a):
    delivery = a['experiment'].get('delivery')
    if not delivery:
        return '证据包尚未完成，不能宣布实验成功'
    if delivery.get('report_digest') != a['experiment'].get('delivery_prepared', {}).get('digest'):
        return '证据包不属于当前独立审查过的报告'
    try:
        verify_package(delivery['directory'], delivery['manifest_sha256'])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return '最终交付核验失败：' + str(exc)
    return ''


def publish(k, a, time_left=None):
    error = review_error(a)
    if error:
        raise ValueError(error)
    p = a['experiment']['delivery_prepared']
    money = Budget(k.runs_dir / a['id'], a['experiment']['budget']).status()
    if money['reservations'] or Decimal(money['spent']) > Decimal(money['limit']):
        raise ValueError('费用存在未结算预留或超出原上限，不能交付')
    jobs = selected(a)
    workspace = Path(a['workspace'])
    sources = {}
    for name, checksum in p['files'].items():
        sources[name] = (safe(Path(p['directory']), name), checksum)
    for job in a['experiment']['jobs']:
        base = job['case'] if jobs.get(job['case']) == job else 'history/' + Path(job['directory']).name
        directory = Path(job['directory'])
        if E.read(directory / 'receipt.json') != job:
            raise ValueError('导出前原始作业收据不一致')
        sources[base + '/receipt.json'] = (directory / 'receipt.json', sha(directory / 'receipt.json'))
        for relative, checksum in job['artifacts'].items():
            sources[base + '/artifacts/' + relative] = (safe(directory / 'artifacts', relative), checksum)
    for path, name in ((workspace / 'source/contract.json', 'contract.json'),
                       (workspace / 'impl/experiment-plan.json', 'experiment-plan.json')):
        sources[name] = (path, sha(path))
    for name, checksum in a['experiment']['acceptance'].items():
        sources['acceptance/' + name] = (E.local_path(workspace / 'impl', name), checksum)
    review = next(h['result'] for h in reversed(a['history']) if h.get('role') == 'reviewer')
    delivery_record = {'attempt': a['id'], 'contract_hash': a['experiment']['contract_hash'],
                       'jobs': a['experiment']['jobs'], 'budget': money, 'report_digest': p['digest']}
    E.write(workspace / 'evidence/delivery.json', delivery_record)
    sources['delivery.json'] = (workspace / 'evidence/delivery.json', sha(workspace / 'evidence/delivery.json'))
    readme = '\n'.join(['# SIA 自动实验交付', '', '[正式报告](REPORT.md) · [原智能体报告](REPORT.original.md) · [重算事实](facts.json) · [更正记录](report-audit.json)', '',
        f'累计人民币保守记账：{money["spent"]} / {money["limit"]} 元；无未结算预留。金额不是网关发票。', '',
        '## 当前有效阶段', '', *[f'- [{name}]({name}/receipt.json)' for name in jobs], '',
        'history/保存被替代和失败作业的收据及全部已取证文件；原始证据不改写。',
        'manifest.json列出本包全部文件的SHA-256；正式报告数值均从原始记录重算。', ''])
    generated = {'money.json': json.dumps(money, ensure_ascii=False, indent=2).encode(),
                 'review.json': json.dumps(review, ensure_ascii=False, indent=2).encode(), 'README.md': readme.encode()}
    hashes = {name: checksum for name, (_, checksum) in sources.items()}
    hashes.update({name: hashlib.sha256(body).hexdigest() for name, body in generated.items()})
    identity = E.digest(hashes)
    root = a['experiment'].get('delivery_dir', str(k.home / 'deliveries'))
    target = Path(a['experiment'].get('delivery_output', str(Path(root) / a['id']))).absolute()
    if any(path.is_symlink() for path in (target, *target.parents)):
        raise ValueError('交付目标不允许经过符号链接')
    if target == k.home or k.kernel_dir in target.parents or workspace == target or workspace in target.parents:
        raise ValueError('交付目标不能覆盖内核存储或实验工作区')
    def check_stop():
        if k._stop_requested() or (time_left is not None and time_left() <= 0):
            raise InterruptedError('证据导出已暂停；原始现场与已复制文件保留，续做同一任务即可')
    if target.exists():
        verify_package(target, identity=identity, check=check_stop)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        state = a['experiment'].get('delivery_staging', {})
        staging = Path(state['directory']) if state.get('identity') == identity else None
        if staging is None or not staging.exists():
            staging = Path(tempfile.mkdtemp(prefix='.' + a['id'] + '.partial-', dir=target.parent))
            a['experiment']['delivery_staging'] = {'directory': str(staging), 'identity': identity}
            k._save(a)
        if staging.parent != target.parent or any(path.is_symlink() for path in (staging, *staging.parents)):
            raise ValueError('中断导出现场路径无效')
        # Validate each directory once; the private staging tree is never exposed to an agent.
        checked_dirs = set()
        def output(name):
            part = PurePosixPath(name)
            if part.is_absolute() or '..' in part.parts or '\\' in name or ':' in name:
                raise ValueError('导出文件路径无效')
            path = staging.joinpath(*part.parts)
            if path.parent not in checked_dirs:
                safe(staging, name)
                path.parent.mkdir(parents=True, exist_ok=True)
                checked_dirs.add(path.parent)
            if path.is_symlink():
                raise ValueError('导出文件不允许符号链接')
            return path
        for name, (source, checksum) in sources.items():
            check_stop()
            if source.is_symlink() or sha(source) != checksum:
                raise ValueError('导出期间原始证据变化：' + name)
            dest = output(name)
            if dest.is_file() and sha(dest) == checksum:
                continue
            temporary = dest.with_name(dest.name + '.copying')
            if temporary.is_symlink():
                raise ValueError('导出临时文件不允许符号链接')
            shutil.copyfile(source, temporary)
            if sha(temporary) != checksum:
                raise ValueError('导出副本校验失败：' + name)
            temporary.replace(dest)
        for name, body in generated.items():
            check_stop()
            output(name).write_bytes(body)
        manifest = {'schema': 1, 'status': 'complete', 'attempt': a['id'],
                    'identity': identity, 'report_digest': p['digest'], 'files': hashes}
        temporary = output('manifest.json.copying')
        temporary.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
        temporary.replace(staging / 'manifest.json')
        verify_package(staging, identity=identity, check=check_stop)
        check_stop()
        if Budget(k.runs_dir / a['id'], a['experiment']['budget']).status() != money:
            raise ValueError('导出期间费用账本变化，须重新结算后续做')
        staging.rename(target)
    delivery = {'directory': str(target), 'report': str(target / 'REPORT.md'), 'files': len(hashes),
                'manifest_sha256': sha(target / 'manifest.json'), 'report_digest': p['digest']}
    a['experiment']['delivery'] = delivery
    a['experiment'].pop('delivery_staging', None)
    k._save(a)
    return delivery
