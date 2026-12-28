"""Install only the reviewed project handoff files; preserve all research sources."""
import hashlib
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
SIA = HERE.parents[1]
BINDING = {
    'schema': 1, 'project': 'cairnsandbox-main', 'protocol': 'cairn-v1',
    'source_root': '/home/daowinter/cairnsandbox-main',
    'windows_project': 'E:/lwy-1/prog/cairnsandbox-main',
    'sia_root': '/mnt/e/lwy-1/prog/sia-master', 'sia_home': '/home/daowinter/.sia-exp',
    'wsl_distribution': 'Ubuntu-22.04', 'wsl_user': 'daowinter',
    'prior_delivery': '/mnt/e/lwy-1/prog/sia-master/.sia/experiment-delivery/automatic/a-0001',
    'chatgpt_project_id': 'g-p-5d4f4bff0198819198d1310d8e1abcaf',
    'codex_project_id': '5286491f-d58f-42fb-93ff-e776fe42619a'
}


def planned(root):
    receipt_path = SIA/'tests/results/cairn-onboarding-install.json'
    old = json.loads(receipt_path.read_text()) if receipt_path.exists() else {}
    owned = {f['path']: f['sha256'] for r in old.get('roots', []) if r['root'] == str(root) for f in r['files']}
    files = {'.sia-research.json': (json.dumps(BINDING, ensure_ascii=False, indent=2)+'\n').encode()}
    for src, dest in (
        ('sia_research.py', 'scripts/sia_research.py'),
        ('sia-research.ps1', 'scripts/sia-research.ps1'),
        ('AGENTS.md.template', 'AGENTS.md'),
        ('sia-research.md.template', 'docs/research/sia-research.md'),
        ('sia-request-template.md', 'docs/research/sia-request-template.md'),
        ('sia-research-context.md', 'docs/research/sia-research-context.md')):
        text = (HERE/src).read_text(encoding='utf-8-sig').replace('@@SOURCE_ROOT@@', BINDING['source_root'])
        files[dest] = text.encode('utf-8-sig' if dest.endswith('.ps1') else 'utf-8')
    files['docs/research/sia-progress-alignment.json'] = (
        SIA/'tests/results/cairn-gpt-boundary-audit-2026-12-17.json').read_bytes()
    for rel, data in files.items():
        target = root/rel
        if target.exists() and target.read_bytes() != data:
            if hashlib.sha256(target.read_bytes()).hexdigest() != owned.get(rel):
                raise RuntimeError('Refusing to overwrite an existing different file: '+str(target))
    arch = root/'docs/011-architecture.md'
    text = arch.read_text(encoding='utf-8-sig')
    row = '| SIA研究接入 | `scripts/sia_research.py`、`scripts/sia-research.ps1`、`AGENTS.md`、`.sia-research.json` | WSL权威源码绑定、Windows提交入口、原模型复用、资源费用与研究进度；操作见[研究接入](research/sia-research.md)，背景见[进度对齐](research/sia-research-context.md) |\n'
    if row not in text:
        marker = '| --- | --- | --- |\n'
        assert marker in text
        files['docs/011-architecture.md'] = text.replace(marker, marker+row, 1).encode()
    text = files.get('docs/011-architecture.md', text.encode()).decode()
    additions = [
        ('本机实验环境', ['deploy/bench-shell.local.sh'], '本机环境入口；密钥和配置内容不进入研究需求或证据摘要'),
        ('历史部署备份', ['deploy/bench-shell.local.sh.bak.20261208-093555', 'deploy/cluster-shell.sh.bak.20261208-140909', 'deploy/docker-compose.yml.bak.20261203-133159', 'deploy/docker-compose.yml.bak.20261208-084214'], '既有历史备份，仅登记，不作为当前运行配置'),
        ('实验诊断与复验测试', ['tests/unit/test_browser_memory_diagnostic.py', 'tests/unit/test_browser_timeout_budget.py', 'tests/unit/test_capability_replay_phase.py', 'tests/unit/test_fcapi_startup.py', 'tests/unit/test_pause_boundary.py', 'tests/unit/test_pause_monitor.py', 'tests/unit/test_pause_observer_lifecycle.py', 'tests/unit/test_pause_refinement.py', 'tests/unit/test_pause_snapshot_cache.py', 'tests/unit/test_pause_tradeoff.py'], '浏览器内存与超时、重放、启动、暂停边界、观察器生命周期、缓存及配对验收')]
    for label, names, purpose in additions:
        missing = [n for n in names if n not in text]
        if missing:
            text = text.replace('| --- | --- | --- |\n', '| --- | --- | --- |\n| '+label+' | '+'、'.join('`'+n+'`' for n in missing)+' | '+purpose+' |\n', 1)
    files['docs/011-architecture.md'] = text.encode()
    changelog = root/'CHANGELOG.md'
    text = changelog.read_text(encoding='utf-8-sig')
    heading = '## 2026-12-17：SIA持续研究接入'
    if heading not in text:
        pos = text.index('\n## ')
        section = '\n'+heading+'\n\n- 新增项目内SIA提交入口，以WSL源码为准并复用现有模型；设计、运行、纠错和证据交付通过独立SIA实例执行，保留原验收和费用上限。\n- 对齐GPT边界复验与SIA原实验闭环，分开保留180/60、120/40两批结果，游戏方向仍标为调研；新增协议须先适配。详见[研究进度](docs/research/sia-research-context.md)。\n'
        files['CHANGELOG.md'] = (text[:pos]+section+text[pos:]).encode()
    return files


if __name__ == '__main__':
    roots = [Path(BINDING['source_root']), Path('/mnt/e/lwy-1/prog/cairnsandbox-main')]
    updates = [(root, planned(root)) for root in roots]
    # Validate both roots completely before creating any files.
    receipt = {'source_selection': 'WSL', 'new_experiment_started': False, 'sia_model_calls': 0, 'roots': []}
    for root, files in updates:
        entries = []
        for rel, data in files.items():
            target = root/rel
            if rel in ('CHANGELOG.md', 'docs/011-architecture.md'):
                backup = SIA/'tests/results/cairn-onboarding-backups'/('wsl' if root == roots[0] else 'windows')/rel
                backup.parent.mkdir(parents=True, exist_ok=True)
                if not backup.exists():
                    backup.write_bytes(target.read_bytes())
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            assert target.read_bytes() == data
            entries.append({'path': rel, 'sha256': hashlib.sha256(data).hexdigest()})
        receipt['roots'].append({'root': str(root), 'files': entries})
    (SIA/'tests/results/cairn-onboarding-install.json').write_text(json.dumps(receipt, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    print(json.dumps({'installed': True, 'roots': [str(r) for r in roots], 'files': [len(f) for _, f in updates]}))
