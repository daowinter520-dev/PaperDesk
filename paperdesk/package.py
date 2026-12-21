"""Release source code only. Never traverse user data, project runs or credential stores."""
from pathlib import Path
import argparse
import hashlib
import tempfile
from io import BytesIO
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED
from kernel import launcher

ROOT = Path(__file__).resolve().parents[1]
FILES = ('paperdesk/static/edition.js', 'paperdesk/static/edition.css', 'tests/test_edition.py',
         'Stop-PaperDesk.cmd', 'Restart-PaperDesk.cmd', 'Disable-Autostart.cmd',
         'paperdesk/static/thread.js', 'paperdesk/static/thread.css', 'tests/test_task_chat.py',
         'paperdesk/static/service.js', 'paperdesk/static/service.css', 'tests/test_service.py',
         'PaperDesk.cmd', 'Enable-Autostart.cmd', 'Check-Setup.cmd', 'docs/paperdesk.md',
         'bin/sia', 'kernel/windows_memory.cs', 'kernel/keeper_policy.md', 'kernel/paper_template.md',
         'paperdesk/background.cmd', 'paperdesk/paperdesk.service', 'paperdesk/static/app.js',
         'paperdesk/static/preview.js', 'paperdesk/static/preview.css', 'tests/test_preview.py',
         'paperdesk/static/wechat.js', 'docs/paper-summary-skill.md', 'tests/test_wechat_center.py', 'tests/test_cover.py',
         'paperdesk/static/reader.js', 'paperdesk/static/reader.css', 'paperdesk/SIA-Reading.css',
         'paperdesk/static/index.html', 'paperdesk/static/style.css', 'tests/__init__.py',
         'tests/test_reader.js', 'tests/test_opencode_limits.py', 'tests/test_papers.py', 'tests/test_papers_runtime.py', 'tests/test_paper_recovery.py',
         'tests/test_brief.py', 'tests/test_paper_p1.py', 'tests/test_paperdesk.py', 'tests/test_paper_summary_skill.py')


# Never ship arbitrary local helper scripts, including private configuration in .py files.
MODULES = {
    'guard': '__init__ __main__ logic',
    'kernel': '''__init__ __main__ agents boundaries candidate_checks claude_login cli core_review decision
        desks experiment_budget experiment_cli experiment_delivery experiment_report experiment_runtime
        experiments fake_agent filelock gates github_channel keeper kernel_approval kernel_flow kernel_line
        kernel_summary kernels launcher limits login_check merge order_drafts own_commands ownership paper_cli
        paper_figures paper_reading paper_recovery paper_sources paper_summary_skill papers parallel picking plan_usage project_queues projects
        publish query records roundtrip_check seats self_check supervisor survivors triage version_flow versions
        workflow_host zone_copy''',
    'paperdesk': '__init__ __main__ brief check cover desk edition figures model_config outbox package report service task_chat wechat wechat_center worker',
    'sia': '__init__ commands domain orchestrate workflow',
    'sia/tests': '__init__ test_commands test_workflow',
}


def put(archive, name, data, *, executable=False):
    # Use fixed timestamps and Unix modes: the core digest identifies a build.
    entry = ZipInfo(name)
    entry.create_system = 3
    entry.external_attr = (0o100755 if executable else 0o100644) << 16
    archive.writestr(entry, data, compress_type=ZIP_DEFLATED, compresslevel=9)


def build(target, *, mac=False):
    launcher.verify_plugin_copy()
    paths = [ROOT / name for name in FILES]
    if mac:
        paths += [ROOT / name for name in ('macos/paperdesk-lima.service', 'macos/guest.sh',
                  'macos/lima.yaml', 'macos/launcher.sh', 'docs/paperdesk-macos.md', 'tests/test_macos.py')]
    for directory, modules in MODULES.items():
        paths.extend(ROOT / directory / (name + '.py') for name in modules.split())
    paths.extend(ROOT / 'paperdesk/static/vendor' / pattern for pattern in (
        'katex.min.js', 'katex.min.css','highlight.min.js','markdown-it.umd.min.js',
        'katex-0.19.1.LICENSE','cdn-assets-11.13.0.LICENSE','markdown-it-15.1.0.LICENSE'))
    paths.extend(launcher.PLUGIN_COPY.rglob('*'))
    for p in paths:
        if (p.is_symlink() or p.resolve() != p or not p.exists() or '__pycache__' in p.parts
                or p.name in ('.env', '.DS_Store') or p.suffix in ('.pyc', '.key', '.pem')):
            raise ValueError(f'Unexpected bundle source: {p}')
    target.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(target, 'x', compression=ZIP_DEFLATED, compresslevel=9) as archive:
        if mac:
            put(archive, 'README.md', (ROOT / 'docs/paperdesk-macos.md').read_bytes())
        else:
            archive.write(ROOT / 'docs/paperdesk.md', 'README.md')
        for p in sorted(paths):
            name = p.relative_to(ROOT).as_posix()
            if not mac:
                archive.write(p, name)
            elif p.is_file():
                put(archive, name, p.read_bytes(), executable=name == 'bin/sia')
    with ZipFile(target) as archive:
        if bad := archive.testzip():
            raise ValueError(f'Corrupted archive member: {bad}')
        print(f'{len(archive.namelist())} entries, {target.stat().st_size} bytes')


COMMANDS = {'PaperDesk': 'start', 'Install': 'install', 'Stop': 'stop', 'Restart': 'restart', 'Check-Setup': 'check',
            'Enable-Autostart': 'enable', 'Disable-Autostart': 'disable', 'Open-Vault': 'vault'}


def build_macos(target):
    prefix = 'PaperDesk-macOS/'
    with tempfile.TemporaryDirectory() as tmp:
        core = Path(tmp) / 'core.zip'
        build(core, mac=True)
        data = core.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
    target.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(target, 'x') as archive, ZipFile(BytesIO(data)) as source:
        put(archive, prefix + 'runtime/core.zip', data)
        put(archive, prefix + 'runtime/core.sha256', (digest + '\n').encode())
        for name in ('launcher.sh', 'guest.sh', 'lima.yaml'):
            put(archive, prefix + 'runtime/' + name, source.read('macos/' + name))
        put(archive, prefix + 'README.md', source.read('docs/paperdesk-macos.md'))
        put(archive, prefix + 'PaperDesk-Guide.md', source.read('docs/paperdesk.md'))
        for name, action in COMMANDS.items():
            script = ('#!/bin/bash\nset -e\ncd "$(dirname "$0")"\n'
                      f'exec /bin/bash ./runtime/launcher.sh {action}\n')
            put(archive, prefix + name + '.command', script.encode(), executable=True)
    with ZipFile(target) as archive:
        if bad := archive.testzip():
            raise ValueError(f'Corrupted archive member: {bad}')
    print(f'macOS: {target.stat().st_size} bytes, core SHA-256: {digest}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('target', type=Path)
    parser.add_argument('--macos', action='store_true', help='Build the macOS + Lima launcher bundle')
    args = parser.parse_args()
    (build_macos if args.macos else build)(args.target)
