# 成员平台集成验收

## 已安装包的 SDK 与浏览器验收

`test_member_mcp_host.py` 只启动本机回环服务与临时数据库。两个测试都用已安装的 CLI。只在测试进程里固定请求标识、模拟终端输入并接管浏览器启动，授权码兑换、权限检查、持久化与撤销都通过实际实现。

| 用例 | 验收内容 |
| --- | --- |
| `test_installed_member_mcp` | Python MCP SDK 通过 stdio 协商、列出并调用全部 7 个工具。用中文检索与准备草稿，CLI 能读取同一份草稿。退出后原 MCP 会话再请求应被拒绝。 |
| `test_installed_member_browser` | 两个隔离 Chromium 上下文分别登录临时成员和管理员、修改初始密码。管理员从空项目目录建项目并开放招募。成员授权 CLI、校验和准备草稿，网页核对确认后提交。开始审批并要求补件后，验证审批人只读、申请人补件重提获批或撤回、终态只读和 CLI 回读。 |

在有成员服务测试依赖的独立开发环境中，从仓库根目录运行。下面的 `mcp` 与 `playwright` 只供测试驱动使用。另建的 `.venv-cli-check` 只安装 wheel。首次在空目录构建，如已有同名测试环境，请另选新名称。不要把 `MEMBER_PLATFORM_TEST_BIN_DIR` 指向不可信的程序目录。

```sh
python -m pip install -r server/requirements.txt 'setuptools>=68' wheel 'mcp==1.28.0' 'playwright==1.58.0'
python -m playwright install chromium
python -m venv .venv-cli-check
python -m pip wheel --no-deps --no-index --no-build-isolation ./infra/interface/alethicinsight-cli -w .venv-cli-check/wheels
```

构建或安装失败即停止。构建目录必须恰好包含一个本包 wheel，混入旧版本时另建全新目录重跑。测试将安装元数据和两个命令的版本与源码 `alethicinsight_cli/__init__.py` 对照，并核对 MCP 握手版本。

在 POSIX shell 继续运行

```sh
export MEMBER_PLATFORM_TEST_BIN_DIR="$PWD/.venv-cli-check/bin"
(
  set -- .venv-cli-check/wheels/alethicinsight_cli-*.whl
  [ "$#" -eq 1 ] && [ -f "$1" ] || { echo "Expected exactly one CLI wheel" >&2; exit 1; }
  "$MEMBER_PLATFORM_TEST_BIN_DIR/python" -m pip install --no-deps --no-index "$1"
) &&
python -m pytest -q -ra integration/test_member_mcp_host.py
```

在 Windows PowerShell 继续运行

```powershell
$env:MEMBER_PLATFORM_TEST_BIN_DIR = (Resolve-Path .venv-cli-check/Scripts).Path
$wheels = @(Get-ChildItem .venv-cli-check/wheels/alethicinsight_cli-*.whl -File)
if ($wheels.Count -ne 1) { throw "Expected exactly one CLI wheel" }
& "$env:MEMBER_PLATFORM_TEST_BIN_DIR/python.exe" -m pip install --no-deps --no-index $wheels[0].FullName
if ($LASTEXITCODE -ne 0) { throw "CLI installation failed" }
python -m pytest -q -ra integration/test_member_mcp_host.py
```

若已安装 Chrome，可省略下载 Chromium，并在测试前设 `MEMBER_PLATFORM_TEST_BROWSER=chrome`。Windows 测试虚拟环境路径中请避免 `#!`，否则 pip 生成的启动器可能直接退出。受限环境无法创建硬链接或目录联接时，单元测试会列出跳过项。持续集成要求真实链接测试和 Node 测试无跳过。上述自动化用例不涉及线上账号、外部模型或真实用户的人工确认。

## 显式跨仓 HTTP 组合验收

成员平台与考试平台是独立仓库、独立服务。`test_cross_product_http.py` 不属于普通成员测试；只有明确提供考试平台源码 checkout 时才运行。CLI/MCP 仍为成员仓内的内部接口包，不需要第三个仓库。

## 前置条件

- 使用已具备成员仓 `server/requirements.txt`、考试仓 `server/requirements.txt` 依赖的 Python 环境；先核对现有环境，不要为此测试盲目安装依赖。
- 普通成员测试包含 Node.js 驱动的前端检查，需要 Node.js；CLI wheel 验收需要现有 `setuptools>=68`、`wheel`、`pip` 和 Python `venv` 支持。
- `EXAM_PLATFORM_SOURCE` 必须指向考试平台（`recruitment-exam-platform`）的独立源码 checkout **根目录**，该目录下应存在 `server/app/main.py`、`server/app/routes/campaigns.py` 和 `server/app/routes/exam.py`。不能指向成员仓或考试仓的 `server` 子目录。
- checkout 只用来读取/运行源码，不使用实际服务、账号、数据库或生产密钥，也不执行部署。

以下命令都从本成员仓根目录运行。

## 普通成员与 CLI/MCP 验收

这两组测试不要求 `EXAM_PLATFORM_SOURCE`，也不默认寻找其他仓库：

```sh
python -m pytest -q server/tests
python -m pytest -q infra/interface/alethicinsight-cli/tests
```

成员测试默认使用本仓 `infra/interface/alethicinsight-cli`。不要在普通验收中设置 `MEMBER_PLATFORM_TEST_CLI_SOURCE` 指向其他 checkout。

CLI 全套测试已包括 wheel 独立安装：将包源码复制到临时目录，使用 `pip wheel --no-index --no-deps --no-build-isolation` 构建，再在全新 venv 中使用 `pip install --no-index --no-deps` 安装 wheel。从源码目录之外运行 `alethicinsight-cli`、`alethicinsight-mcp` 两个 console entry，检查元数据、缺少配置时的错误、MCP 协议和真实 loopback HTTP 请求，不借用源树导入。可单独重跑已安装 wheel 相关用例：

```sh
python -m pytest -q infra/interface/alethicinsight-cli/tests/test_m36_org_mcp.py -k installed
```

## 跨仓真实 HTTP 验收

Git Bash / POSIX shell 示例（将路径换成自己的考试 checkout）：

```sh
EXAM_PLATFORM_SOURCE='/path/to/recruitment-exam-platform' \
  python -m pytest -q integration/test_cross_product_http.py
```

PowerShell 示例：

```powershell
$env:EXAM_PLATFORM_SOURCE = 'C:/path/to/recruitment-exam-platform'
python -m pytest -q integration/test_cross_product_http.py
Remove-Item Env:EXAM_PLATFORM_SOURCE
```

未设置、空值或错误的 `EXAM_PLATFORM_SOURCE` 会明确报错，不会 skip，也不会回退搜索相邻仓库。直接运行仓根的无参数 `pytest` 会收集 integration，因此应选择上述独立测试路径；若要一次运行所有测试，必须显式配置考试源码路径。

测试在 pytest 临时目录中创建两套合成数据库和随机密钥，通过各自独立的进程、工作目录、`PYTHONPATH` 和环境变量启动两个 loopback HTTP 服务。子进程不继承调用者的业务环境配置。验收覆盖账号初始化、首次修改密码、成员账号管理、跨产品 token 拒绝、路由边界、数据库表隔离，以及停止/重启任意服务不影响另一服务。测试结束时终止子进程；不会读取 checkout 中的数据目录或 `.env`。
