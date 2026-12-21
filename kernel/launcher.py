"""内核侧启动器：用 macOS sandbox-exec 以写死的参数启动 Claude Code。

本文件属于受保护的内核（ADR-0006、ADR-0007）。启动参数（包括模型）和读写放行清单
只在这里定义；SIA 可改部分和智能体实例都改不到它（由下面的沙箱规则落实）。

一个实例能碰到的位置：
- 本次尝试目录（attempt_dir）：可读。其中 impl/ 是实现区，review/ 是把关区；
  动手方只能写 impl/，把关方只能写 review/。
- 实例状态目录（state_dir）：由内核新建，放实例的假主目录（其中 .claude 就是这个实例独立的
  Claude 配置目录）和临时目录，可读写。新启动时整个清掉重建；恢复会话（--resume）时只保留
  会话记录（.claude/projects），其余照样清掉重建。
- 放行清单 READ_ALLOWLIST 里的路径：只读。
主目录、其他用户目录、外接卷、系统临时目录一律不可读；以上之外的位置一律不可写。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from kernel.limits import ConfigError

SYSTEM = sys.platform
HOME = Path(os.path.realpath(Path.home()))


def experiment_via_wsl(argv):
    """Windows 上实验自动交给默认 WSL；参数按 argv 传递，不拼 shell。"""
    def linux_path(value):
        if re.match(r"^[A-Za-z]:[\\/]", value):
            return "/mnt/" + value[0].lower() + "/" + value[3:].replace("\\", "/")
        return value
    root = linux_path(str(Path(__file__).resolve().parent.parent))
    mapped, translate = [], False
    path_options = {"--home", "--project", "--model-home", "--python", "--environment-file",
                    "--capability-config", "--pause-config", "--delivery-dir", "--output"}
    for value in argv:
        mapped.append(linux_path(value) if translate else value)
        translate = value in path_options
    try:
        return subprocess.call(["wsl.exe", "--cd", root, "--", "/usr/bin/python3", root + "/bin/sia", *mapped])
    except OSError:
        print("无法进入 WSL；请在已有 Ubuntu 终端运行同一条 sia experiment 命令。")
        return 3
KERNEL_CODE_DIR = Path(os.path.realpath(Path(__file__).parent))

# ---------------------------------------------------------------- 启动参数（写死）

CLAUDE_LINK = HOME / ".local/bin/claude"

ROLES = ("implementer", "reviewer")

# 编排方案（SIA 可改部分）也作为一个沙箱进程运行：它只决定"下一步让谁做什么"，
# 能读本次尝试目录，只能写自己的状态目录，碰不到内核存储（任务单 #12）。
ORCHESTRATOR = "orchestrator"

# 分诊 Agent（ADR-0022）：替决定方给出决定的智能体实例。和这次 Run 的动手方、把关方不同席：独立会话，
# 尝试目录是内核另建的一个只放材料的目录（不是实现区，也不是审查副本），只能写其中的 review/。
TRIAGE = "triage"

# 看护 Agent（ADR-0026）：内核定时叫起来替决定方做例行事的实例。不属于任何一次 Run：尝试目录是内核另建的、
# 只放材料的目录（materials/ 只读），只能写其中的 review/。它只提议，动作由内核核对后执行（kernel/keeper.py）。
KEEPER = "keeper"

# 动手方与把关方用不同的模型档位（规格 #1 "降低同模型盲点"第 5 条）。
MODELS = {
    "implementer": "sonnet",
    "reviewer": "opus",
    TRIAGE: "opus",
    KEEPER: "opus",
}

# ---------------------------------------------------------------- Codex（第二种智能体程序，#95，ADR-0017）

# Codex 本体。ChatGPT 应用里的 codex-cli/bin/codex 只是一个转到这里的 shell 脚本，内核直接启动本体。
CODEX_BINARY = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex")
# 和 Claude 一样，动手方用快的那一档、把关方用最强的那一档（套餐里的模型说明："go-to model for coding"
# 与 "most capable model for complex coding"）。
CODEX_MODELS = {
    "implementer": "gpt-6.2-sol",
    "reviewer": "gpt-6.2-astra",
    TRIAGE: "gpt-6.2-astra",
    KEEPER: "gpt-6.2-astra",
}
# Codex 的登录：SIA 专用的一份，放在 SIA 主目录下（不是用户自己的 ~/.codex，也不在内核存储里）。
# 实例的 CODEX_HOME 是它自己状态目录里的 .codex（每次新建，读不到用户的 Codex 配置、会话、MCP 设置）；
# 其中这几个文件是指向专用登录目录的链接，实例只能读写这几个文件。几个工位共用同一份登录，
# Codex 刷新登录时靠它自己的锁文件互相让开；刷新后的登录由内核在调用结束后存回专用目录（ADR-0017）。
CODEX_LOGIN_FILES = ("auth.json", "auth.json.lock", "auth.lock")
# Codex 启动时要经系统的偏好设置服务读它自己的托管设置（com.openai.codex）；读不到就拒绝启动
# （"Failed to synchronize managed preferences"）。只对 Codex 实例放行这个服务，并按域收紧：
# 不许写任何偏好设置，只许读 Codex 自己的域和全局域（实测别的应用的域读不到、什么都写不进去）。
CODEX_PREFERENCE_DOMAINS = ("com.openai.codex", "kCFPreferencesAnyApplication")
PROGRAMS = ("claude-code", "codex", "opencode")
# Linux 上现在能跑的程序（agents 的名字）：真的 Claude Code、Codex 在 Linux 上还没接。
LINUX_PROGRAMS = ("fake", "fake-codex", "fake-opencode", "opencode")

# 实例只能用这些内置工具；不加载任何 MCP 服务器；只读"user"层设置（即每次新建的
# 假主目录里的设置，内容由内核写），忽略工作目录里的 project/local 设置，
# 所以实例在自己的区域里放设置文件改不了下次启动的参数。
# Skill 与 Agent 供 mattpocock-skills 的工作流使用（技能本身、以及 code-review 等技能派出的
# 子智能体）；子智能体与主实例在同一进程里，受同一个沙箱约束。
ALLOWED_TOOLS = "Bash Read Edit Write Glob Grep Skill Agent"
# 看护 Agent（ADR-0026）只读材料、写一个 JSON：不给 Bash（跑不了命令，也就用不了 gh、curl）、不给子智能体和技能。
# 这是 Claude Code 自己按工具名单拦的，不是沙箱规则：沙箱那一层（能连出去的地址、读得到的文件）和别的实例一样。
TOOLS_BY_ROLE = {KEEPER: "Read Write Glob Grep"}

# 实例加载的插件（用户本人要求两个实例都装 mattpocock-skills）。内核自己持有一份固定版本的副本
# （kernel/vendor/mattpocock-skills，取自插件 1.3.2 的 .claude-plugin/、skills/ 与 MIT 许可证
# LICENSE；node_modules 等只供插件作者开发用的文件不在内），以 --plugin-dir 按会话加载。
# 用户升级或改动自己装的插件，不影响 SIA；副本只能经内核变更改动（实例写不了内核代码）。
# 每次启动 Claude Code 前，内核按 PLUGIN_SHA256 校验副本，有任何改动（改、增、删文件，
# 出现符号链接）就拒绝启动。换版本时：替换副本，用 plugin_digest() 算出新值写进这里，同步 ADR-0006。
PLUGIN_COPY = KERNEL_CODE_DIR / "vendor/mattpocock-skills"
PLUGIN_VERSION = "1.3.2"
PLUGIN_SHA256 = "69ac3638832c3b2294a8fe5814fe926c4772db48278b7012f91e9ef7938f5f8a"
PLUGIN_DIRS = (PLUGIN_COPY,)


# 副本里出现也不算改动的文件：访达打开目录时会自动生成 .DS_Store，它不是技能内容，Claude Code 也不读。
PLUGIN_COPY_IGNORED = (".DS_Store",)


class PluginCopyChanged(ConfigError):
    """内核持有的插件副本与登记的校验值不一致；str() 是给人看的大白话说明。"""


def plugin_digest(root: Path) -> str:
    """插件副本的内容指纹：按相对路径排序，对每个文件的路径和内容做 sha256。

    副本里只应有普通文件和目录；遇到符号链接（可能指向副本之外）或其他特殊文件直接报错。
    PLUGIN_COPY_IGNORED 里的文件不计入。"""
    if root.is_symlink():
        raise PluginCopyChanged(f"插件副本目录本身是符号链接：{root}")
    h = hashlib.sha256()
    for p in sorted(root.rglob("*"), key=lambda q: q.relative_to(root).as_posix()):
        rel = p.relative_to(root).as_posix()
        if p.is_symlink():
            raise PluginCopyChanged(f"插件副本里出现了符号链接：{rel}")
        if p.is_dir():
            h.update(rel.encode() + b"/\0")  # 目录也计入，新增空目录同样算改动
            continue
        if p.name in PLUGIN_COPY_IGNORED and p.is_file():
            continue
        if not p.is_file():
            raise PluginCopyChanged(f"插件副本里出现了非普通文件：{rel}")
        h.update(rel.encode() + b"\0" + hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()


def verify_plugin_copy(root: Path | None = None, expected: str | None = None) -> None:
    """校验内核持有的插件副本没有被改动；不一致就拒绝启动并说明原因。"""
    root = PLUGIN_COPY if root is None else root
    expected = PLUGIN_SHA256 if expected is None else expected
    if not (root / ".claude-plugin/plugin.json").is_file():
        raise PluginCopyChanged(f"SIA 没有启动 Claude Code：找不到内核持有的技能副本（{root}）。")
    actual = plugin_digest(root)
    if actual != expected:
        raise PluginCopyChanged(
            f"SIA 没有启动 Claude Code：内核持有的技能副本（mattpocock-skills {PLUGIN_VERSION}，在 {root}）"
            f"被改动过，和登记的不一样（登记 {expected[:12]}…，实际 {actual[:12]}…）。"
            "如果是有意换技能版本，须经内核变更：替换副本并更新 kernel/launcher.py 里的 PLUGIN_SHA256；"
            "否则请把副本恢复原样（例如用 git 检出这个目录）。")

# GitHub 命令行工具 gh 的登录配置目录（ADR-0010：第一版实例直接用本机已登录的 gh 和 git）。
# 实例的 HOME 是假主目录，所以经环境变量 GH_CONFIG_DIR 指向真实位置，只读放行其中两个文件。
GH_CONFIG_DIR = HOME / ".config/gh"

# 进程环境从零构造，不继承调用方的环境变量（调用方环境里可能有桌面应用的通信
# 套接字和令牌等）。
# Homebrew 排在系统目录前面：沙箱里 /usr/bin 下的 git 是经 xcrun 转发的，xcrun 写不了系统临时目录
# 里的缓存，每次多花约 1.2 秒（实测）。
BASE_PATH = "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
# 实例敲 python3 / python 得到的就是内核自己的解释器（内核跑检查也用它）：内核每次在实例的状态目录
# 里放一个只含这两个链接的目录，排在 PATH 最前面。/usr/bin/python3 是 Xcode 的转发程序，在沙箱里
# 直接失败；Homebrew 的 python3 能跑，但不一定和内核是同一个版本。
PYTHON = sys.executable
PYTHON_NAMES = ("python3", "python")

# ---------------------------------------------------------------- Linux（ADR-0030）

# 沙箱程序写死这一个位置，不从配置、环境里来：找不到就不开工，没有不隔离的退路。
BWRAP = "/usr/bin/bwrap"
LINUX_PATH = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
# Linux 的沙箱和 macOS 相反：默认什么都看不见，只挂进下面这些（只读），加上这次的现场和实例自己的目录。
# 不挂的就是没有：主目录、别的现场、/run、/var（docker 的套接字在那里）。
LINUX_SYSTEM = ("/usr", "/bin", "/sbin", "/lib", "/lib32", "/lib64", "/libx32")
LINUX_ETC = ("ssl", "ca-certificates", "passwd", "group", "alternatives", "ld.so.cache", "localtime")
# 配置 sandbox_read 里不许写的：系统的运行时目录，和用户放登录的地方。主目录、SIA 主目录和它们的上级另外查。
NEVER_READ = ("/run", "/var/run", "/proc", "/sys", "/dev", "/etc", "/root",
              *(str(HOME / n) for n in (".ssh", ".config", ".claude", ".codex", ".gnupg", ".docker", ".aws", ".sia")))
# gh 的位置按 BASE_PATH 查找，不写死；找不到时实例里没有 gh，git 也就取不到 GitHub 凭据。
GH_BIN = shutil.which("gh", path=BASE_PATH)

# 实例的 git 配置（内核每次写进假主目录）：访问 github.com 时只用 gh 的登录取凭据。
# 先用空值清掉系统配置里的 osxkeychain 助手：实测 /usr/bin/git 自带的那个助手不在钥匙串条目的
# 信任列表里，无人值守时取不到密码（fatal: failed to get: 100001）。改用 gh 后 git 与 gh 共用
# 同一份登录，不需要再放行别的位置。
GITCONFIG = ('[credential "https://github.com"]\n\thelper =\n'
             + (f"\thelper = !{GH_BIN} auth git-credential\n" if GH_BIN else ""))

# ---------------------------------------------------------------- 放行清单

# 读：被整体拒绝的根。主目录之外，还拒绝其他用户目录、外接卷和系统临时目录，
# 因为那里也可能有用户的私人数据（例如其他会话的临时文件）。
READ_DENY_ROOTS = (
    "/Users",
    "/Volumes",
    "/private/tmp",
    "/private/var/folders",
    str(HOME),
)

# 读：在上面被拒绝的根里额外放行的路径。每一条都写明为什么必须放、有什么风险，
# 增删必须同步更新 ADR-0006。（本次尝试目录与实例状态目录按次放行，不在此列。）
READ_ALLOWLIST = (
    {
        "path": "CLAUDE_BINARY",  # 启动时解析为 ~/.local/bin/claude 指向的那一个版本文件
        "kind": "literal",
        "why": "Claude Code 本体是装在主目录下的一个可执行文件，不放行就无法启动。",
        "risk": "只放行这一个文件（只读）；实例能读到 Claude Code 程序本身，不含用户数据。",
    },
    {
        "path": str(PLUGIN_COPY),
        "kind": "subpath",
        "why": "两个实例都要用 mattpocock-skills 插件，技能文件在内核持有的副本里；不能读就加载不了技能。",
        "risk": "只读，只放这一个目录（内核代码的其余部分仍读不到）。内容是公开发布的插件（技能说明、"
                "MIT 许可证），不含用户数据；实例改不了它，内核每次启动前校验它没被改动。",
    },
    {
        "path": str(GH_CONFIG_DIR),
        "kind": "literal",
        "keychain": True,
        "why": "gh 要能看到自己的配置目录（ADR-0010：实例直接用本机已登录的 gh）。",
        "risk": "只放目录本身（能列出里面的文件名），不含其中其他文件的内容。",
    },
    *({
        "path": str(GH_CONFIG_DIR / name),
        "kind": "literal",
        "keychain": True,
        "why": why,
        "risk": "只读。实测本机这个文件里没有令牌（gh 的令牌在钥匙串里，钥匙串另有放行），"
                "但内容是用户的 GitHub 账户设置；配合钥匙串放行，实例持有用户完整的 GitHub 登录，"
                "能操作用户账号下所有仓库，不只是 sia（ADR-0010 已接受）。",
    } for name, why in (
        ("hosts.yml", "gh 从这里得知登录的是哪个 GitHub 账号，再去钥匙串取对应的令牌；读不到就报未登录。"),
        ("config.yml", "gh 的一般设置（协议、编辑器、别名等）；读不到时 gh 报错退出。"),
    )),
    {
        "path": str(HOME / "Library/Keychains"),
        "kind": "subpath",
        "keychain": True,
        "why": "Claude Code 的登录凭据存在用户的登录钥匙串里，钥匙串文件在这个目录；"
               "不放行就无法登录认证。",
        "risk": "实例可以用 security 命令读出 Claude Code 自己的登录凭据，以及其他"
                "允许 security 命令免确认读取的钥匙串条目；还能列出所有条目的名称"
                "（服务名、账户名），这属于工作目录外的私人信息。只读，不能改写。"
                "gh（以及经 gh 取凭据的 git）的 GitHub 令牌也在钥匙串里，靠这一条才能用；"
                "所以实例持有用户完整的 GitHub 登录（ADR-0010 已接受）。去掉这一条要同时换掉"
                "两种登录：Claude Code 改用 CLAUDE_CODE_OAUTH_TOKEN（用户本人运行一次 claude "
                "setup-token，#22），GitHub 改走内核窄通道（#19）。",
    },
)

# 网络：实例可以联网（规格 #1"联网"一节），但本机上的端口一律不许连（本机服务在沙箱外运行，
# 连上它们就等于让沙箱外的进程替自己做事），只放行下面这一个。
NETWORK_ALLOWLIST = (
    {
        "remote": "localhost:7890",
        "proxy_url": "http://127.0.0.1:7890",
        "why": "本机上网经过 127.0.0.1:7890 的本地代理（系统代理设置即此）；不经代理时 Anthropic "
               "返回 403 network_edge_blocked，Claude Code 无法工作。",
        "risk": "实例能经这个代理访问任意外网地址（本来就允许联网）；如果代理软件在同一端口上"
                "还提供管理接口，实例也能碰到它。其他本机端口（包括代理的 7891 SOCKS 端口和"
                "可能的管理端口）仍然不通。",
    },
)
PROXY_URL = NETWORK_ALLOWLIST[0]["proxy_url"]

# 系统服务（mach / XPC）：默认一律拒绝，只放行下面这些（任务单 #24）。系统服务在沙箱外运行，
# 能替调用方读写它管的数据（通讯录、日历、照片、定位、剪贴板、偏好设置），或启动别的应用；
# 默认允许时实例可以借道。清单是实测得出的最小集合：从全部拒绝出发，跑 Claude Code 登录与小任务、
# gh、git（经 gh 取凭据）、python3、zsh 常用命令，哪项坏了才逐项放回对应的服务（ADR-0006，#24）。
# 增删必须同步更新 ADR-0006 并重跑 tests/test_isolation.py。
MACH_SERVICES_ALLOWLIST = (
    {
        "name": "com.apple.SecurityServer",
        "keychain": True,
        "why": "钥匙串服务。Claude Code 从钥匙串取登录凭据，gh（以及经 gh 取凭据的 git）从钥匙串取 "
               "GitHub 令牌；拒绝后 Claude Code 报未登录、gh 报 HTTP 401。",
        "risk": "与钥匙串目录的读放行是同一件事（ADR-0010 已接受）：实例能读出允许免确认读取的条目、"
                "列出条目名称，也可能经这个服务增删改条目（未实测，测试不碰真实钥匙串）。",
    },
    {
        "name": "com.apple.trustd.agent",
        "why": "证书校验服务。gh 用它校验 HTTPS 证书；拒绝后 gh 报 "
               "x509: OSStatus -26276，访问不了 GitHub。",
        "risk": "只做证书信任判断，不管用户数据。",
    },
)

def _ancestors(p: Path) -> list[str]:
    out = []
    for a in [p, *p.parents]:
        out.append(str(a))
    return out


# ---------------------------------------------------------------- 沙箱规则


@dataclass(frozen=True)
class Instance:
    role: str
    attempt_dir: Path  # 含 impl/ 与 review/
    state_dir: Path    # 实例的假主目录与临时目录放在这里，内核每次新建
    program: str = "claude-code"     # 这个实例跑的智能体程序（"claude-code" 或 "codex"，#95）
    login_dir: Path | None = None    # Codex 实例：SIA 专用的 Codex 登录目录
    # 读不读钥匙串（#22）。内核存着 Claude Code 的专用长期登录时为 False：钥匙串目录、钥匙串服务、
    # gh 的登录配置一概不放行（标着 "keychain" 的放行项都去掉），实例里也就没有 GitHub 登录。
    keychain: bool = True
    # Linux：内核配置 sandbox_read 里列的只读目录（编译工具、Node）。macOS 上不看它。
    read: tuple[Path, ...] = ()

    @property
    def codex_home(self) -> Path:
        return self.home / ".codex"

    @property
    def write_zone(self) -> Path:
        if self.role == ORCHESTRATOR:
            return self.home
        return self.attempt_dir / ("impl" if self.role == "implementer" else "review")

    @property
    def home(self) -> Path:
        return self.state_dir / "home"

    @property
    def tmp(self) -> Path:
        return self.state_dir / "tmp"

    @property
    def bin(self) -> Path:
        return self.state_dir / "bin"


def _q(s: str) -> str:
    return json.dumps(s)  # SBPL 字符串字面量与 JSON 字符串兼容（转义引号与反斜杠）


def claude_binary() -> Path:
    return Path(os.path.realpath(CLAUDE_LINK))


def _check_layout(inst: Instance, protected: tuple[Path, ...]) -> None:
    if inst.role not in (*ROLES, ORCHESTRATOR, TRIAGE, KEEPER):
        raise ValueError(f"未知角色：{inst.role}")
    for p in (inst.attempt_dir, inst.state_dir):
        if not p.is_absolute() or p != Path(os.path.realpath(p)):
            raise ValueError(f"路径必须是解析后的绝对路径：{p}")
    if inst.program == "codex":
        if inst.login_dir is None or not inst.login_dir.is_absolute() \
                or inst.login_dir != Path(os.path.realpath(inst.login_dir)):
            raise ValueError(f"Codex 实例要有解析后的绝对路径的登录目录：{inst.login_dir}")
    for allowed in (inst.attempt_dir, inst.state_dir, *((inst.login_dir,) if inst.program == "codex" else ())):
        for prot in (KERNEL_CODE_DIR, *protected):
            if allowed == prot or prot in allowed.parents or allowed in prot.parents:
                raise ValueError(f"放行路径 {allowed} 与内核位置 {prot} 重叠")


def build_profile(inst: Instance, protected: tuple[Path, ...] = ()) -> str:
    """生成该实例的 SBPL 沙箱规则。protected：调用方声明的内核存储位置，只用于重叠检查。"""
    _check_layout(inst, protected)
    rd = []
    for entry in READ_ALLOWLIST:
        if entry.get("keychain") and not inst.keychain:
            continue
        path = str(claude_binary()) if entry["path"] == "CLAUDE_BINARY" else entry["path"]
        rd.append(f'({entry["kind"]} {_q(path)})')
    # 尝试目录、状态目录、主目录的各级上级目录只放行"元数据"（能看到它存在、能沿路径走下去），
    # 不放行列目录和读内容。工作目录在主目录之下，不放这条就走不到工作目录。
    # 风险：实例能确认这几个上级目录本身存在、看到它们的权限和时间，看不到里面有什么。
    codex = inst.program == "codex"
    metadata_paths = sorted(
        set(_ancestors(inst.attempt_dir) + _ancestors(inst.state_dir) + _ancestors(HOME)
            + (_ancestors(inst.login_dir) if codex else []))
    )
    lines = [
        "(version 1)",
        "(allow default)",
        # ---- 读
        "(deny file-read* " + " ".join(f"(subpath {_q(r)})" for r in READ_DENY_ROOTS) + ")",
        "(allow file-read-metadata " + " ".join(f"(literal {_q(p)})" for p in metadata_paths) + ")",
        "(allow file-read* " + " ".join(rd) + ")",
        f"(allow file-read* (subpath {_q(str(inst.attempt_dir))}) (subpath {_q(str(inst.state_dir))}))",
        # ---- 写
        "(deny file-write*)",
        f"(allow file-write* (subpath {_q(str(inst.write_zone))}) (subpath {_q(str(inst.state_dir))}))",
        # 写放行几个设备文件：命令把输出丢进 /dev/null、读写终端、经 /dev/fd 传管道都要用；
        # 它们不是存储，写进去的东西不留存。
        '(allow file-write* (literal "/dev/null") (literal "/dev/zero") (literal "/dev/tty")'
        ' (literal "/dev/dtracehelper") (regex #"^/dev/ttys[0-9]+$") (regex #"^/dev/fd/"))',
        # ---- 堵住"让沙箱外的进程替自己做事"的通道
        "(deny appleevent-send)",
        "(deny lsopen)",
        # 系统服务默认拒绝，只放行 MACH_SERVICES_ALLOWLIST（剪贴板、通讯录、日历、照片、提醒事项、
        # 定位、启动应用、偏好设置等服务都在拒绝之列）。
        "(deny mach-lookup)",
        *(f'(allow mach-lookup (global-name {_q(m["name"])}))' for m in MACH_SERVICES_ALLOWLIST
          if inst.keychain or not m.get("keychain")),
        # 信号只能发给同一个沙箱里的进程（这个实例自己和它的子孙进程，包括另开会话的）。否则一句
        # `pkill python` 就能杀掉内核的总控（时长上限和超时随之失效）或用户的其他程序（#24 实测能）。
        # 内核从沙箱外终止实例不受这条约束。另一个实例即使规则文本相同，也是另一个沙箱，发不过去。
        # 放行同一沙箱的风险：实例的子孙进程之间可以互相终止，只影响这个实例自己。
        "(deny signal)",
        "(allow signal (target same-sandbox))",
        "(deny network-outbound (remote unix-socket))",
        # 唯一放行的 unix 套接字：系统域名解析服务。不放行就解析不了域名、上不了网；
        # 它只回答域名查询，不能替调用方运行命令或读文件。
        '(allow network-outbound (remote unix-socket (path-literal "/private/var/run/mDNSResponder")))',
        '(deny network-outbound (remote ip "localhost:*"))',
        *(f'(allow network-outbound (remote ip {_q(n["remote"])}))' for n in NETWORK_ALLOWLIST),
        *(_codex_rules(inst) if codex else ()),
    ]
    return "\n".join(lines) + "\n"


def _codex_rules(inst: Instance) -> list[str]:
    """只加在 Codex 实例上的规则（ADR-0017）。"""
    login = " ".join(f"(literal {_q(str(inst.login_dir / n))})" for n in CODEX_LOGIN_FILES)
    return [
        # SIA 专用的 Codex 登录：只放这几个文件（经实例 CODEX_HOME 里的链接访问），可读写——
        # Codex 刷新登录时要写回去，写不回去会让服务器作废这份登录（#95 实测）。
        f"(allow file-read* file-write* {login})",
        # 偏好设置服务：见 CODEX_PREFERENCE_DOMAINS。
        '(allow mach-lookup (global-name "com.apple.cfprefsd.agent") (global-name "com.apple.cfprefsd.daemon"))',
        "(deny user-preference-write)",
        "(deny user-preference-read)",
        "(allow user-preference-read "
        + " ".join(f"(preference-domain {_q(d)})" for d in CODEX_PREFERENCE_DOMAINS) + ")",
    ]


def _covers(a: Path, b: Path) -> bool:
    return a == b or a in b.parents


def checked_read(value, sia_home: Path) -> tuple[Path, ...]:
    """内核配置 sandbox_read：Linux 的实例另外读得到的目录或文件。写得不对抛 ConfigError。"""
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(x, str) and x for x in value):
        raise ConfigError("SIA 没有启动：内核配置里的 sandbox_read 要写成一串绝对路径，例如 [\"/opt/node\"]。")
    out = []
    for text in value:
        p = Path(text)
        if not p.is_absolute() or str(p) != text or os.path.realpath(p) != text or not p.exists():
            raise ConfigError(f"SIA 没有启动：内核配置 sandbox_read 里的 {text} 要是存在的、规整的绝对路径"
                              "（不经过符号链接，不含 ..）。")
        home_like = any(_covers(p, Path(x)) for x in (HOME, sia_home, KERNEL_CODE_DIR))
        if home_like or _covers(sia_home, p) or any(_covers(Path(x), p) or _covers(p, Path(x)) for x in NEVER_READ):
            raise ConfigError(f"SIA 没有启动：内核配置 sandbox_read 里不许写 {text}：它是（或者含着）主目录、"
                              "SIA 的主目录、登录或系统运行时的位置，智能体不许读。")
        out.append(p)
    return tuple(out)


def python_roots() -> list[Path]:
    """内核自己的 Python 装在系统目录之外时，要挂进沙箱的目录。"""
    out = []
    for text in (sys.prefix, sys.base_prefix):
        p = Path(os.path.realpath(text))
        if any(_covers(Path(x), p) for x in LINUX_SYSTEM) or p in out:
            continue
        if any(_covers(p, x) for x in (HOME, KERNEL_CODE_DIR)):
            raise ConfigError(f"SIA 没有启动：它用的 Python 装在 {p}，把这里给智能体看会连主目录一起给出去。"
                              "请用系统自带的 python3 运行 SIA。")
        out.append(p)
    return out


def bwrap_base(system: tuple[str, ...] = LINUX_SYSTEM, etc: tuple[str, ...] = LINUX_ETC) -> list[str]:
    """Linux 沙箱共用的那一半：什么都不共享（含网络、进程号），只读的系统目录，空的 /tmp。"""
    args = ["--unshare-all", "--die-with-parent", "--new-session", "--cap-drop", "ALL",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
    for d in system:
        if os.path.islink(d):
            args += ["--symlink", os.readlink(d), d]
        elif os.path.isdir(d):
            args += ["--ro-bind", d, d]
    for name in etc:
        if os.path.exists(f"/etc/{name}"):
            args += ["--ro-bind", f"/etc/{name}", f"/etc/{name}"]
    return args


def require_bwrap() -> None:
    if not os.access(BWRAP, os.X_OK):
        raise ConfigError(f"SIA 没有启动：找不到沙箱程序 {BWRAP}。智能体只在沙箱里运行，请先装好 bubblewrap。")


def bwrap_argv(inst: Instance, argv: list[str], protected: tuple[Path, ...] = (), cwd: Path | None = None) -> list[str]:
    """Linux：这个实例的 bwrap 命令。挂载按先后：只读的现场在前，可写的区在后，不然可写的会被盖成只读。"""
    _check_layout(inst, protected)
    require_bwrap()
    args = bwrap_base()
    for p in (*python_roots(), PLUGIN_COPY, *inst.read):
        args += ["--ro-bind", str(p), str(p)]
    args += ["--ro-bind", str(inst.attempt_dir), str(inst.attempt_dir),
             "--bind", str(inst.state_dir), str(inst.state_dir)]
    if not _covers(inst.state_dir, inst.write_zone):
        if inst.write_zone.is_symlink():
            raise ValueError(f"写入区是一个符号链接：{inst.write_zone}")
        args += ["--bind", str(inst.write_zone), str(inst.write_zone)]
    review_copy = inst.write_zone / "copy"
    if inst.role == "reviewer" and (inst.attempt_dir / "source/contract.json").is_file() and review_copy.is_dir():
        args += ["--ro-bind", str(review_copy), str(review_copy)]
    return [BWRAP, *args, "--chdir", str(cwd or inst.write_zone), "--", *argv]


def _linux_env(inst: Instance) -> dict[str, str]:
    """Linux 的环境：没有代理（沙箱里没有网络），没有 gh 的登录。"""
    tools = [str(d) for p in inst.read for d in ((p,) if p.name == "bin" else (p / "bin",)) if d.is_dir()]
    return {
        "HOME": str(inst.home),
        "TMPDIR": str(inst.tmp) + "/",
        "PATH": ":".join([str(inst.bin), *tools, LINUX_PATH]),
        "USER": os.environ.get("USER", HOME.name),
        "LOGNAME": os.environ.get("USER", HOME.name),
        "SHELL": "/bin/bash",
        "LANG": "C.UTF-8",
        "GIT_TERMINAL_PROMPT": "0",
        **({"CODEX_HOME": str(inst.codex_home)} if inst.program == "codex" else {}),
    }


def build_env(inst: Instance) -> dict[str, str]:
    if SYSTEM == "linux":
        return _linux_env(inst)
    return {
        "HOME": str(inst.home),
        "TMPDIR": str(inst.tmp) + "/",
        # Claude Code 默认把命令输出等临时文件放在共享的 /tmp/claude-<uid>（其他会话也在用，
        # 沙箱里不可读）；改到实例自己的临时目录。
        "CLAUDE_CODE_TMPDIR": str(inst.tmp),
        "PATH": f"{inst.bin}:{BASE_PATH}",
        "USER": os.environ.get("USER", HOME.name),
        "LOGNAME": os.environ.get("USER", HOME.name),
        "SHELL": "/bin/zsh",
        "LANG": "en_US.UTF-8",
        # 故意不设 CLAUDE_CONFIG_DIR：实例独立的配置目录就是假主目录里的 .claude（每个实例的
        # HOME 不同）。实测显式设了 CLAUDE_CONFIG_DIR 后，Claude Code 改去钥匙串里找另一个名字的
        # 登录条目，结果 loggedIn: false，无法登录（ADR-0006，任务单 #23）。
        # gh：读真实的登录配置（只读放行），不更新检查、不弹交互提示（写不了也不该写那里）。
        **({"GH_CONFIG_DIR": str(GH_CONFIG_DIR)} if inst.keychain else {}),
        "GH_NO_UPDATE_NOTIFIER": "1",
        "GH_NO_EXTENSION_UPDATE_NOTIFIER": "1",
        "GH_PROMPT_DISABLED": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "HTTPS_PROXY": PROXY_URL,
        "HTTP_PROXY": PROXY_URL,
        "NO_PROXY": "localhost,127.0.0.1,::1,.local",
        "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        **({"CODEX_HOME": str(inst.codex_home)} if inst.program == "codex" else {}),
    }


def _remove_all_but(root: Path, keep: list[Path]) -> None:
    """删掉 root 下除 keep 里各项（及通往它们的各级目录）以外的一切。符号链接只删链接本身。"""
    for child in list(root.iterdir()):
        if child in keep:
            continue
        if any(child in k.parents for k in keep) and child.is_dir() and not child.is_symlink():
            _remove_all_but(child, keep)
        elif child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def prepare_state(inst: Instance, protected: tuple[Path, ...] = (), keep_session: str | None = None) -> None:
    """新建实例的假主目录与临时目录。新启动时已有的一律清掉，保证是全新的。

    keep_session（恢复会话时传入会话编号）：只保留这一个会话的记录
    （.claude/projects/<工作目录>/<编号>.jsonl 及同名目录），其余照样清掉重建；
    所以实例上一轮改过的设置、记忆文件（包括 projects 下的自动记忆 memory/）、
    shell 与 git 配置、其他会话都带不进下一轮。

    先检查布局再删除：state_dir 传错（例如指向主目录或内核位置）时，在删除之前就拒绝。"""
    _check_layout(inst, protected)
    keep = []
    if keep_session:
        sid = checked_session_id(keep_session)
        projects = inst.home / ".claude/projects"
        if projects.is_dir() and not any(p.is_symlink() for p in (inst.home, projects.parent, projects)):
            keep = [p for d in projects.iterdir() if d.is_dir() and not d.is_symlink()
                    for p in (d / f"{sid}.jsonl", d / sid) if p.exists() or p.is_symlink()]
        keep += _codex_session_files(inst, sid) + _opencode_sessions(inst)
    if keep:
        _remove_all_but(inst.state_dir, keep)
    elif inst.state_dir.exists():
        shutil.rmtree(inst.state_dir)
    inst.tmp.mkdir(parents=True, exist_ok=True)
    inst.bin.mkdir(exist_ok=True)
    for name in PYTHON_NAMES:
        (inst.bin / name).symlink_to(os.path.realpath(PYTHON) if SYSTEM == "linux" else PYTHON)
    (inst.home / "Library").mkdir(parents=True)
    # 钥匙串的查找路径取自 HOME，所以把真实钥匙串目录接进假主目录（只读放行见清单）。
    if inst.keychain:
        (inst.home / "Library/Keychains").symlink_to(HOME / "Library/Keychains")
    (inst.home / ".claude").mkdir(exist_ok=True)
    (inst.home / ".claude/settings.json").write_text("{}\n")
    (inst.home / ".gitconfig").write_text("" if SYSTEM == "linux" else GITCONFIG)
    if inst.program == "codex":
        _prepare_codex_home(inst)


def _codex_session_files(inst: Instance, sid: str) -> list[Path]:
    """续 Codex 会话时保留的东西：这个会话的记录文件（sessions/ 下文件名带会话号的），以及 Codex 用来
    按会话号找记录的状态库（state*.sqlite*）。其余（实例写过的设置、记忆、技能）照样清掉。"""
    home = inst.codex_home
    if inst.program != "codex" or not home.is_dir() or any(p.is_symlink() for p in (inst.home, home)):
        return []
    sessions = home / "sessions"
    keep = [p for p in sessions.rglob(f"*{sid}*") if p.is_file() and not p.is_symlink()] \
        if sessions.is_dir() and not sessions.is_symlink() else []
    keep += [p for p in home.glob("state*.sqlite*") if p.is_file() and not p.is_symlink()]
    return keep


def _opencode_sessions(inst: Instance) -> list[Path]:
    """续 OpenCode 会话时只保留它放会话的那个目录；设置、插件、缓存在别处，照样清掉。"""
    if inst.program != "opencode":
        return []
    chain = [inst.home]
    for name in (".local", "share", "opencode"):
        chain.append(chain[-1] / name)
    return [chain[-1]] if all(p.is_dir() and not p.is_symlink() for p in chain) else []


def _prepare_codex_home(inst: Instance) -> None:
    """实例自己的 CODEX_HOME：内核写的空配置，加上指向 SIA 专用登录的几个链接。"""
    home = inst.codex_home
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text("")
    inst.login_dir.mkdir(parents=True, exist_ok=True)
    for name in CODEX_LOGIN_FILES:
        link = home / name
        if link.exists() or link.is_symlink():
            link.unlink()
        link.symlink_to(inst.login_dir / name)


def adopt_codex_login(inst: Instance) -> bool:
    """调用结束后：Codex 刷新登录时如果没有写进链接、而是换成了自己的新文件，就把它存回 SIA 专用登录目录
    （先写临时文件再改名）。返回是否存回了。内核只搬文件，不读里面的内容。"""
    if inst.program != "codex":
        return False
    fresh = inst.codex_home / "auth.json"
    if fresh.is_symlink() or not fresh.is_file():
        return False
    target = inst.login_dir / "auth.json"
    tmp = target.with_name(f"auth.json.{os.getpid()}.tmp")
    shutil.copyfile(fresh, tmp)
    os.chmod(tmp, 0o600)
    tmp.replace(target)
    fresh.unlink()
    fresh.symlink_to(target)
    return True


def codex_logged_in(login_dir: Path) -> bool:
    return (login_dir / "auth.json").is_file()


def codex_login_command(login_dir: Path) -> str:
    return f"CODEX_HOME={login_dir} {CODEX_BINARY} login"


def codex_argv(inst: Instance, prompt: str, resume_session: str | None = None) -> list[str]:
    """Codex 的启动参数（写死）。

    - --ignore-user-config、--ignore-rules：不读 CODEX_HOME 里的设置和规则（实例自己写进去的也不读）；
    - -s danger-full-access：关掉 Codex 自带的沙箱。它在 macOS 上也用 sandbox-exec，而已经在沙箱里的进程
      不能再套一层（实测 sandbox_apply: Operation not permitted），开着它 Codex 的每条命令都会失败。
      实例照样整个跑在内核的沙箱里，能碰到什么由内核的规则决定，这一项不放宽任何东西（ADR-0017）；
    - approval_policy=never：无人值守，不停下来等人批准；
    - 没有单次预算参数：Codex 不按美元计（用量口径见 #38）；超时、时长上限和叫停由内核管。"""
    opts = ["--json", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules",
            "-s", "danger-full-access", "-c", 'approval_policy="never"',
            "-m", CODEX_MODELS[inst.role], "-C", str(inst.write_zone)]
    if resume_session:
        return [str(CODEX_BINARY), "exec", *opts, "resume", checked_session_id(resume_session), prompt]
    return [str(CODEX_BINARY), "exec", *opts, prompt]


def require_supported_system() -> None:
    if SYSTEM not in ("darwin", "linux"):
        raise ConfigError(f"SIA 还不能在这个系统上跑（{SYSTEM}）")


def sandboxed_argv(inst: Instance, argv: list[str], protected: tuple[Path, ...] = (),
                   cwd: Path | None = None) -> list[str]:
    """cwd：在沙箱里的当前目录，只有 Linux 用得上（macOS 上由起进程时的 cwd 定）；不写就是写入区。"""
    require_supported_system()
    if SYSTEM == "linux":
        return bwrap_argv(inst, argv, protected, cwd)
    return ["/usr/bin/sandbox-exec", "-p", build_profile(inst, protected), *argv]


def run_sandboxed(inst: Instance, argv: list[str], protected: tuple[Path, ...] = (),
                  cwd: Path | None = None, timeout: float = 60) -> subprocess.CompletedProcess:
    """在与 Claude Code 实例完全相同的沙箱和环境里运行任意命令（供篡改测试直接使用）。"""
    if not inst.home.exists():
        prepare_state(inst, protected)
    return subprocess.run(
        sandboxed_argv(inst, argv, protected, cwd), env=build_env(inst),
        cwd=str(cwd or inst.write_zone), stdin=subprocess.DEVNULL, capture_output=True, text=True,
        timeout=timeout,
    )


# ---------------------------------------------------------------- 远程检查连出去的那一下（ADR-0030 第 5 节）

SSH = "/usr/bin/ssh"


def ssh_argv(host: str, command: str) -> list[str]:
    """host 只能是 ~/.ssh/config 里的别名（candidate_checks.remote_checks 查过）。不问口令、主机指纹必须认得、什么都不转发。"""
    options = ("BatchMode=yes", "StrictHostKeyChecking=yes", "ConnectTimeout=15", "ServerAliveInterval=15",
               "ServerAliveCountMax=4", "ForwardAgent=no", "ForwardX11=no", "ClearAllForwardings=yes",
               "PermitLocalCommand=no", "ControlMaster=no", "ControlPath=none")
    return [SSH, "-T", *(x for o in options for x in ("-o", o)), "--", host, command]


def start_ssh(host: str, command: str) -> subprocess.Popen:
    """在沙箱外起 ssh：用的是用户的登录，所以只有内核自己写死的命令能到这里。环境从零写。"""
    env = {"PATH": "/usr/bin:/bin", "HOME": str(HOME), "LANG": "C.UTF-8"}
    if os.environ.get("SSH_AUTH_SOCK"):
        env["SSH_AUTH_SOCK"] = os.environ["SSH_AUTH_SOCK"]
    return subprocess.Popen(ssh_argv(host, command), env=env, cwd="/", bufsize=0, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)


def usd_arg(amount) -> str:
    """命令行里的金额：原样写出，不四舍五入（四舍五入可能比剩余额度多一点点）。"""
    return format(Decimal(str(amount)), "f")


SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|ses_[0-9A-Za-z]{8,64}")


def checked_session_id(s: str) -> str:
    """会话编号只接受 UUID 格式，或 OpenCode 的 ses_…（它会进命令行和文件名），否则拒绝。"""
    if not SESSION_ID.fullmatch(s):
        raise ValueError(f"会话编号格式不对：{s!r}")
    return s


def claude_argv(inst: Instance, prompt: str, max_budget_usd: Decimal | float,
                resume_session: str | None = None) -> list[str]:
    """max_budget_usd：本次调用的单次预算，由内核取剩余额度传入；原样写出，不四舍五入。

    resume_session：要恢复的会话编号（上一轮 result 事件里的 session_id）；prompt 就是交回的
    那段话。会话记录写在实例自己的配置目录里（假主目录的 .claude/projects）。

    每次都先校验内核持有的插件副本，被改动过就抛 PluginCopyChanged，不启动。"""
    verify_plugin_copy()
    return [
        str(claude_binary()),
        "-p", prompt,
        "--output-format", "stream-json", "--verbose",
        "--model", MODELS[inst.role],
        "--max-budget-usd", usd_arg(max_budget_usd),
        "--permission-mode", "dontAsk",
        "--allowedTools", TOOLS_BY_ROLE.get(inst.role, ALLOWED_TOOLS),
        "--setting-sources", "user",
        "--strict-mcp-config",
        "--add-dir", str(inst.attempt_dir),
        *(a for d in PLUGIN_DIRS for a in ("--plugin-dir", str(d))),
        *(("--resume", checked_session_id(resume_session)) if resume_session else ()),
    ]


def launch_claude(inst: Instance, prompt: str, max_budget_usd: float,
                  protected: tuple[Path, ...] = (), timeout: float = 600,
                  resume_session: str | None = None) -> dict:
    """以写死的参数在沙箱里无人值守地跑一次 Claude Code。

    resume_session：恢复同一实例（同一 state_dir、同一写入区）上一轮的会话，prompt 是交回的回答。

    返回最后的 result 事件（含花费、用量、回答），并在 _events 里附上全部事件
    （工具调用及其结果），供记录和检查用。"""
    argv = claude_argv(inst, prompt, max_budget_usd, resume_session)
    prepare_state(inst, protected, keep_session=resume_session)
    proc = run_sandboxed(inst, argv, protected,
                         cwd=inst.write_zone, timeout=timeout)
    events = []
    for line in proc.stdout.splitlines():
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    finals = [e for e in events if e.get("type") == "result"]
    result = dict(finals[-1]) if finals else {"is_error": True, "result": None}
    result["_events"] = events
    result["_exit_code"] = proc.returncode
    result["_stderr"] = proc.stderr[-4000:]
    if result.get("result") is None:
        result["_stdout"] = proc.stdout[-4000:]
    return result
