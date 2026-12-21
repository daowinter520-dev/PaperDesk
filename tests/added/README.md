# tests/added/：经 Kernel Line 加进来的测试

SIA 的 Run 给 Kernel 加测试，只能加在这里，文件名 `test_*.py`。别处的测试（`tests/test_*.py`、`kernel/fake_agent.py`）
是现有的测试，Run 不能改、不能删、不能在那边新建——那些要由 SIA 之外的会话做。

## 这里的测试怎么跑

- **永远只在外层沙箱里跑**：批准之后换上之前、以后每一个候选的检查、`bin/test --added`，都是。
  沙箱里只能写一次性目录，读不到用户主目录和 SIA 主目录，**不能联网**，不能起智能体实例（沙箱里不能再套沙箱）。
- 这个目录不是包（没有 `__init__.py`，也不要加）。`bin/test` 平常的跑法和 `python3 -m unittest` 发现不了这里的文件。
- 自己跑：`python3 bin/test --added`（它会把仓库抄进一次性目录、把自己放进沙箱再跑）。

## 一个测试该长什么样

和 `tests/` 里别的测试一样写：`unittest.TestCase`、`setUp`、临时目录、`Path(__file__)` 找仓库根、
在沙箱里起子进程跑 `bin/sia` 或 `python3 -c …` 都可以。把关只查一条：**只导入 Python 标准库、`kernel`、`guard`、`tests`**
（不许相对导入、`import *`、第三方包、`sia`）。另外和所有文件一样：每行不能太宽、不能有看不见的字符。

写的时候记住它在沙箱里：

- 要起实例、要联网、要读主目录的检查在这里过不了，不要写在这里；
- 临时文件放 `tempfile` 给的目录（环境变量 `TMPDIR` 指着那个一次性目录）；
- 环境是从零写的：没有你的 `PATH` 之外的变量、没有凭据。
- 可以 `from tests.test_xxx import …` 借用现有测试里的帮手；借来的帮手如果要起实例，同样过不了。

## 这次改的是核心文件

核心文件（`kernel/kernel_line.py` 里 FROZEN 列的）现有的测试，Kernel 会原样在候选上跑一遍：旧 Kernel 上通过的，
候选上必须也通过。所以改了行为、而现有测试钉着旧行为的改动，这条线现在做不了；新行为的测试加在这里。
