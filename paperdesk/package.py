"""Release source code only. Never traverse user data, project runs or credential stores."""
from pathlib import Path
import argparse
from zipfile import ZipFile, ZIP_DEFLATED
from kernel import launcher

ROOT = Path(__file__).resolve().parents[1]
FILES = ('PaperDesk.cmd', 'Enable-Autostart.cmd', 'Check-Setup.cmd', 'docs/paperdesk.md',
         'bin/sia', 'kernel/windows_memory.cs', 'kernel/keeper_policy.md', 'kernel/paper_template.md',
         'paperdesk/background.cmd', 'paperdesk/paperdesk.service', 'paperdesk/static/app.js',
         'paperdesk/static/reader.js', 'paperdesk/static/reader.css', 'paperdesk/SIA-Reading.css',
         'paperdesk/static/index.html', 'paperdesk/static/style.css', 'tests/__init__.py',
         'tests/test_reader.js', 'tests/test_papers.py', 'tests/test_papers_runtime.py', 'tests/test_paperdesk.py')


def build(target):
    launcher.verify_plugin_copy()
    paths = [ROOT / name for name in FILES]
    for directory in ('kernel', 'guard', 'sia', 'sia/tests', 'paperdesk'):
        paths.extend((ROOT / directory).glob('*.py'))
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
        archive.write(ROOT / 'docs/paperdesk.md', 'README.md')
        for p in sorted(paths):
            archive.write(p, p.relative_to(ROOT).as_posix())
    with ZipFile(target) as archive:
        if bad := archive.testzip():
            raise ValueError(f'Corrupted archive member: {bad}')
        print(f'{len(archive.namelist())} entries, {target.stat().st_size} bytes')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('target', type=Path)
    build(parser.parse_args().target)
