"""Non-billable readiness check. Never reads account files or changes the machine."""
import shutil
import subprocess
import sys
from pathlib import Path


def check():
    if sys.platform != 'linux' or sys.version_info < (3, 10):
        raise ValueError('需要 Linux / WSL 和 Python 3.10 或更高版本。')
    from kernel import launcher
    from .cover import render
    launcher.verify_plugin_copy()
    if not all(shutil.which(x) for x in ('bwrap', 'pdftotext', 'pdftoppm')):
        raise ValueError('请在 Ubuntu 中安装 bubblewrap 和 poppler-utils。')
    render([{'title': '封面渲染检查'}])
    binary = shutil.which('opencode')
    if not binary or not binary.startswith('/usr/'):
        raise ValueError('请将 Linux 版 OpenCode 或其符号链接安装到 /usr/local/bin/opencode。')
    real = Path(binary).resolve()
    if not str(real).startswith(('/usr/', '/opt/')):
        raise ValueError('OpenCode 的真实程序必须位于 /usr 或 /opt 中。')
    cmd = [launcher.BWRAP, *launcher.bwrap_base(), '--clearenv', '--setenv', 'HOME', '/tmp',
           '--setenv', 'PATH', '/usr/local/bin:/usr/bin:/bin', '--chdir', '/tmp']
    if str(real).startswith('/opt/'):
        cmd += ['--ro-bind', str(real), str(real)]
    try:
        res = subprocess.run(cmd + ['--', binary, '--version'], capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError('沙箱内启动 OpenCode 失败，请检查 Linux 依赖和运行权限。') from None
    if res.returncode:
        raise ValueError('沙箱内启动 OpenCode 失败：' + res.stderr.decode(errors='replace')[:300])
    return binary


if __name__ == '__main__':
    try:
        check()
    except Exception as exc:
        sys.exit('检查未通过：' + str(exc))
    print('检查通过：Python、SIA 插件、封面生成、PDF 工具和沙箱内的 OpenCode 可用。未访问模型或微信。')
