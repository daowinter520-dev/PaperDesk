"""现有测试里，测的就是 macOS 本身、在别的系统上不用跑的（ADR-0030）。

    python3 tests/added/test_linux_skips.py     # 在 Linux 上跑名单之外的全部测试，加 tests/added/test_linux_*.py

别的没过的不许写进名单：那是毛病，要改。名单是照着测试的代码列的，哪一条其实不该在这里，以 Linux 上跑的为准。"""

import os
import subprocess
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

# "tests.模块"、"tests.模块:类" 或 "tests.模块:类.测试": 一句理由
MAC_ONLY = {
    "tests.test_isolation": "macOS 的沙箱（sandbox-exec、launchd、钥匙串、剪贴板）隔不隔得住；Linux 的在 test_linux_isolation.py",
    **{f"tests.{name}": "Kernel Line 换上之前的检查要 macOS 的外层沙箱（sandbox-exec），Linux 上没有就不换上" for name in (
        "test_kernel_flow:ApprovedChangeIsSwitchedIn", "test_kernel_flow:InsideTheBox",
        "test_kernel_flow:MergedButNotRecorded", "test_kernel_flow:RolledBackByTheGuard",
        "test_kernel_flow:Refused.test_a_new_check_that_fails_is_refused",
        "test_kernel_flow:Refused.test_a_stored_kernel_already_sitting_under_the_name_must_match_the_fingerprint",
        "test_kernel_flow:Refused.test_candidate_code_does_not_run_before_approval_and_then_only_inside_a_box",
        "test_kernel_flow:PureParts.test_a_double_forked_daemon_is_still_found",
        "test_kernel_flow:PureParts.test_a_process_that_keeps_hopping_is_at_least_noticed",
        "test_kernel_flow_core:NotPassed", "test_kernel_flow_core:PassedReviewThenApproval",
        "test_kernel_flow_core:Waits", "test_kernel_scope_all:InstalledByItself",
        "test_kernel_checks_env:InTheCheckEnvironment."
        "test_what_cannot_run_there_is_set_aside_and_said_and_the_candidate_is_installed")},
    **{f"tests.{name}": "Linux 上还不能用 Claude Code 和 Codex，更早的一关就说了" for name in (
        "test_codex:CodexPieces.test_real_codex_in_config_without_sia_login_is_refused_with_the_command",
        "test_real_channels:SkillCopyCheck.test_changed_copy_gives_a_plain_refusal_not_a_crash")},
    "tests.test_own_commands:KernelStaysInCharge."
    "test_a_command_that_never_reads_a_large_input_is_still_stopped_at_the_timeout":
        "测试把三十万个字放在一个命令行参数里，Linux 不收这么长的",
    "tests.test_parallel:LaunchedSeedAndOldHomes": "从只会 macOS 的旧 Kernel 起步",
}


def covers(entry: str, test_id: str) -> bool:
    name = entry.replace(":", ".")
    return test_id == name or test_id.startswith(name + ".")


def all_ids() -> list[str]:
    def flat(suite):
        for x in suite:
            if isinstance(x, unittest.TestSuite):
                yield from flat(x)
            else:
                yield x.id()
    return sorted(set(flat(unittest.TestLoader().discover(str(REPO), top_level_dir=str(REPO)))))


class TheList(unittest.TestCase):
    def test_every_name_exists_and_has_a_reason(self):
        ids = all_ids()
        for entry, why in MAC_ONLY.items():
            self.assertTrue(why.strip(), entry)
            self.assertTrue(any(covers(entry, i) for i in ids), f"没有这条测试：{entry}")


def main() -> int:
    os.chdir(REPO)
    sys.path.insert(0, str(REPO))
    rest = [i for i in all_ids() if not any(covers(e, i) for e in MAC_ONLY)]
    codes = [subprocess.run([sys.executable, "bin/test", *rest]).returncode]
    for f in sorted((REPO / "tests" / "added").glob("test_linux_*.py")):
        print(f"\n{f.name}", flush=True)
        codes.append(subprocess.run([sys.executable, "-m", "unittest", "-v", str(f.relative_to(REPO))]).returncode)
    return 0 if not any(codes) else 1


if __name__ == "__main__":
    sys.exit(main())
