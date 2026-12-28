"""Project-side SIA handoff client. It never calls a model or copies credentials."""
import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

PROTOCOL = 'cairn-v1'


def parser():
    p = argparse.ArgumentParser(description='Cairn研究：提交给独立SIA实例，复用原模型连接')
    commands = p.add_subparsers(dest='action', required=True)
    commands.add_parser('info')
    commands.add_parser('probe')
    new = commands.add_parser('new-request')
    new.add_argument('file', nargs='?', default='.sia/requests/new-research.md')
    submit = commands.add_parser('submit')
    submit.add_argument('file')
    submit.add_argument('--dry-run', action='store_true')
    for name in ('status', 'events'):
        commands.add_parser(name).add_argument('number', nargs='?', type=int)
    for name in ('resume', 'deliver'):
        commands.add_parser(name).add_argument('number', type=int)
    answer = commands.add_parser('answer')
    answer.add_argument('question', type=int)
    answer.add_argument('text')
    answer.add_argument('--no-resume', action='store_true')
    commands.add_parser('stop')
    return p


def configuration(root):
    binding = json.loads((root / '.sia-research.json').read_text(encoding='utf-8-sig'))
    if binding.get('schema') != 1 or binding.get('protocol') != PROTOCOL:
        raise ValueError('研究接入协议未登记；先配置项目适配，不能套用旧实验冒充新研究')
    source, sia_root, home = (Path(binding[k]).expanduser().resolve() for k in ('source_root', 'sia_root', 'sia_home'))
    if source != root.resolve():
        raise ValueError('当前目录不是登记的研究源码；请通过Windows代理入口或进入权威源码目录')
    config = json.loads((home / 'kernel/config.json').read_text(encoding='utf-8-sig'))
    settings = config.get('experiment', {})
    if Path(settings.get('project', '')).resolve() != source or settings.get('profile') != 'cairn':
        raise ValueError('SIA实例绑定的项目/协议不匹配，未提交任务；先修正绑定')
    if config.get('agent', {}).get('adapter') != 'opencode':
        raise ValueError('本接入要求实验智能体使用OpenCode；不自动切换到Codex或其他账号')
    if not (sia_root / 'bin/sia').is_file():
        raise ValueError('登记的SIA入口不存在')
    return binding, config, settings, sia_root, home


def main(argv=None, root=None):
    args = parser().parse_args(argv)
    root = Path(root or Path(__file__).resolve().parents[1])
    try:
        binding, config, settings, sia_root, home = configuration(root)
        base = [sys.executable, str(sia_root / 'bin/sia'), '--home', str(home)]
        if args.action == 'info':
            print(json.dumps({'project': binding['project'], 'source_root': str(root.resolve()),
                'windows_project': binding.get('windows_project'), 'sia_home': str(home),
                'protocol': PROTOCOL, 'adapter': 'opencode', 'model': config['opencode']['model'],
                'resources': settings['resources'], 'budget': settings['budget'],
                'delivery_dir': settings.get('delivery_dir', str(home / 'deliveries')),
                'prior_delivery': binding.get('prior_delivery'),
                'delegation': 'Codex澄清/接入/提交；SIA设计/实现/实验/纠错/交付'}, ensure_ascii=False, indent=2))
            return 0
        if args.action == 'new-request':
            path = Path(args.file).expanduser()
            path = path if path.is_absolute() else root / path
            path.parent.mkdir(parents=True, exist_ok=True)
            template = root / 'docs/research/sia-request-template.md'
            with path.open('x', encoding='utf-8') as stream:
                stream.write(template.read_text(encoding='utf-8-sig'))
            print('需求文件已创建，请填写后提交：' + str(path))
            return 0
        if args.action == 'submit':
            path = Path(args.file).expanduser()
            path = path if path.is_absolute() else root / path
            text = path.read_text(encoding='utf-8-sig').strip()
            if not text or len(text.encode()) > 32000:
                raise ValueError('需求须为非空UTF-8文本，且不超过32000字节')
            if re.search(r'【[^】]*(?:填写|TODO|在这里)[^】]*】', text):
                raise ValueError('需求模板还有未填写字段，未启动任务')
            protocol = re.search(r'^协议\s*[:：]\s*(\S+)\s*$', text, re.M)
            if not protocol or protocol[1] != PROTOCOL:
                raise ValueError('当前只登记cairn-v1实验协议；新研究协议须先适配和验证')
            if args.dry_run:
                print(json.dumps({'submitted': False, 'source_root': str(root.resolve()),
                    'protocol': PROTOCOL, 'sia_home': str(home), 'model': config['opencode']['model'],
                    'budget_cny': settings['budget']['limit'], 'request_sha256': hashlib.sha256(text.encode()).hexdigest(),
                    'request_bytes': len(text.encode()), 'action': 'experiment start'}, ensure_ascii=False, indent=2))
                return 0
            command = base + ['experiment', 'start', text]
        elif args.action == 'stop':
            command = base + ['stop']
        elif args.action == 'answer':
            command = base + ['experiment', 'answer', str(args.question), args.text]
            if args.no_resume:
                command.append('--no-resume')
        else:
            command = base + ['experiment', args.action]
            if getattr(args, 'number', None) is not None:
                command.append(str(args.number))
        return subprocess.run(command, cwd=sia_root, check=False).returncode
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print('SIA研究入口：' + str(exc), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
