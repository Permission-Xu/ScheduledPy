# ScheduledPy

一个零成本的 Windows 本地定时跑 Python 工具。它把每个任务的项目复制到独立目录，到点通过 Windows 计划任务启动 runner，再由 runner 开独立子进程运行你的脚本，跑完写日志、更新状态，并可推送通知（企业微信 / PushPlus / Server酱 / Webhook / 邮箱）。

> English summary: ScheduledPy is a free, local Windows GUI that schedules Python scripts with Windows Task Scheduler. Each job runs from an isolated copy of its project, writes its own log, records status in SQLite, and can push success/failure notifications (WeCom bot, PushPlus, ServerChan, generic JSON webhook, or email).

## 功能特性

- **图形界面管理任务**：添加、载入修改、更新、同步源码、立即运行、删除、刷新，都在一个窗口里完成。
- **四种计划**：一次、每天、每周、每小时第 N 分（可按周几筛选）。
- **每个任务一个独立目录**：`source/`、`logs/`、`venv/` 互不影响。
- **可选独立虚拟环境**：勾选后自动创建 venv；`requirements.txt` 按内容哈希判断是否需要重装。
- **复制项目时自动跳过缓存和构建产物**：`.git`、`__pycache__`、`venv`、`node_modules`、`build`、`dist` 以及常见浏览器缓存目录，避免超长路径导致复制失败。
- **运行状态入库**：状态、退出码、完成时间、日志路径写进 SQLite，主界面列表直接看。
- **实时日志中心**：立即运行时每个任务一个标签页，实时滚动输出。
- **汇总任务的子任务**：入口脚本名以 `run_all_` 开头时，展开可看子任务列表，双击某一项只跑它。
- **通知推送**：成功和失败都推；支持企业微信机器人（可 @ 手机号）、PushPlus、Server酱、通用 JSON Webhook。
- **邮箱推送（独立通道）**：全局 SMTP 配置 + 每个任务一个开关；成功失败都发，失败时附日志末尾。
- **业务结果推送**：脚本写入结果文件后，推送文案按业务字段生成。
- **同一任务不并发**：计划任务层面忽略新实例，运行器层面还有文件锁兜底。
- **可打包成单目录 EXE**：整个文件夹复制即可迁移，数据都在 EXE 旁边。

## 工作原理与实际执行流程

```text
图形界面（ScheduledPy.exe 或 python -m scheduled_py）
   │ 添加任务
   ├─ 1. 复制项目目录 → jobs/<任务ID>_<任务名>/source/
   ├─ 2. 写入 SQLite（jobs 表）
   └─ 3. schtasks /Create /TN \ScheduledPy\<任务ID> /XML ... /F
                                   │
                     到点（当前用户处于登录状态）
                                   ▼
        ScheduledPy.exe --run-job <任务ID>
        （源码运行时是 python -m scheduled_py --run-job <任务ID>）
                                   ▼
        runner.run_job()
          ├─ 建日志 logs/<时间戳>.log 和结果文件 logs/<时间戳>.result.json
          ├─ 抢锁 .running.lock（抢不到 → skipped，退出码 3，直接结束）
          ├─ 准备解释器：可选创建 venv、按需 pip install -r requirements.txt
          ├─ 子进程：<python> -u <入口脚本> <参数...>，工作目录 = source/
          │     stdout 和 stderr 全部写进日志
          ├─ 退出码 0 → success，否则 failed；runner 自身异常 → failed（退出码 1）
          ├─ 更新 runs / jobs 表（状态、退出码、完成时间、日志路径、错误）
          └─ 推送：原有通道 + 邮箱，各自独立，失败只写日志
```

### 1. 添加任务时发生了什么

1. 校验：入口脚本必须存在且位于项目目录内；项目目录不能是程序目录或 `jobs` 目录；所选 Python 解释器必须存在。
2. 生成任务 ID（时间戳 + 8 位随机十六进制），创建 `jobs/<任务ID>_<任务名>/`，把项目目录整体复制到 `source/`。
3. 写入 SQLite `jobs` 表。
4. 用 `schtasks /Create /TN \ScheduledPy\<任务ID> /XML <临时文件> /F` 创建 Windows 计划任务；创建失败会回滚数据库记录。
5. 计划任务的动作是 `ScheduledPy.exe --run-job <任务ID>`，工作目录是程序目录。

### 2. 计划任务的关键参数（决定"什么时候真的会跑"）

| 参数 | 值 | 影响 |
|---|---|---|
| LogonType | InteractiveToken | 只在当前用户登录时运行，注销后不跑 |
| RunLevel | LeastPrivilege | 不请求管理员权限 |
| MultipleInstancesPolicy | IgnoreNew | 上一次还没跑完时，到点的新实例直接忽略 |
| StartWhenAvailable | false | 错过的时间点不补跑 |
| WakeToRun | true | 允许唤醒睡眠中的电脑（还需电源设置允许唤醒定时器） |
| DisallowStartIfOnBatteries / StopIfGoingOnBatteries | false | 笔记本用电池也照常运行 |
| ExecutionTimeLimit | P7D | 单次最长 7 天 |
| AllowStartOnDemand | true | 允许手动触发 |

触发器：

- **一次**：TimeTrigger，开始时间 = 执行日期 + 时间。
- **每天**：CalendarTrigger，按天，间隔 1 天。
- **每周**：CalendarTrigger，按周，间隔 1 周，只在勾选的周几。
- **每小时**：CalendarTrigger（按天，或按勾选的周几）+ 每小时重复一次，从开始日期的 00:<分钟> 起算。

### 3. 到点之后 runner 做了什么

1. 读数据库里的任务；任务不存在或被禁用 → 退出码 2，不做任何事。
2. 建 `logs/<YYYYmmdd_HHMMSS>.log` 和同名的 `.result.json`（结果文件路径通过环境变量告诉脚本）。
3. 抢 `job_dir/.running.lock`（`O_CREAT | O_EXCL`）。抢不到说明同一任务还在跑 → 状态记为 `skipped`、退出码 3，直接结束，不推送。
4. 找入口脚本 `source/<入口脚本>`；不存在 → 失败，日志里会列出可能原因和 `source` 目录内容预览。
5. 准备解释器：没勾独立 venv 就直接用所选 `python.exe`；勾了则 `python -m venv`（已存在就跳过），并在 `requirements.txt` 的 sha256 变了时执行 `pip install -r`。
6. 启动子进程：`<python> -u <入口脚本> <参数...>`，工作目录 `source/`，stdout 和 stderr 全部写进日志。
7. 等子进程结束：退出码 0 → `success`，否则 `failed`。runner 自身出异常 → `failed`、退出码 1，traceback 写进日志。
8. 更新 `runs` 和 `jobs` 表（状态、退出码、完成时间、日志路径、错误信息）。
9. 读结果文件（如果有），生成推送标题和正文。
10. 推送：原有通道和邮箱各自独立执行，任何一个失败都只写日志，不影响任务退出码。
11. 进程退出码：脚本的退出码原样返回（runner 内部错误为 1，任务不存在或被禁用为 2，被跳过为 3）。

### 4. 立即运行

"立即运行选中任务"不走计划任务，而是在"实时日志中心"新开的标签页里启动同一个 runner 进程（`--run-job <任务ID>`，带子任务时加 `--only <序号>`），实时读取日志文件并追加显示。

## 环境要求

- Windows 10 / 11（依赖 `schtasks` 等系统能力）。
- Python 3.10 及以上（开发和打包用的是 3.11），需要 tkinter（Windows 官方安装包默认包含）。
- 打包 EXE 需要 PyInstaller；`build_exe.ps1` 会优先使用 `py -3.11` 里装了 PyInstaller 的解释器，找不到再用默认 `python`。
- 仓库已带图标，正常打包不需要额外依赖；只有重新生成图标（`tools/generate_icon.py`）才需要 Pillow。
- 任务脚本自己的依赖由 `requirements.txt` 或独立 venv 管理。

## 快速开始

源码运行：

```powershell
python -m scheduled_py        # 或双击 start_app.bat
```

打包成桌面 EXE：

```powershell
.\build_exe.ps1
```

构建完成后打开 `dist\ScheduledPy\ScheduledPy.exe`。打包后 `scheduled_py.sqlite3`、`jobs/`、任务日志和任务虚拟环境都生成在 EXE 旁边，复制整个 `dist\ScheduledPy\` 文件夹即可迁移。

用 `examples/download_demo.py` 或 `examples/result_notification_demo.py` 可以先建一个测试任务，验证成功、失败、日志和推送。

## 界面说明

| 字段 | 说明 |
|---|---|
| 任务名 | 留空时用入口脚本名 |
| 脚本 | 入口 `.py`，必须位于项目目录内 |
| 项目目录(整体复制) | 创建任务时整体复制到任务的 `source/` |
| Python | 运行任务用的解释器 |
| 参数 | 传给入口脚本的命令行参数 |
| 独立 venv | 勾选后为这个任务单独建虚拟环境 |
| 计划 | 一次 / 每天 / 每周 / 每小时 |
| 执行日期 / 开始日期 | "一次"是执行日期（只跑这一天，必须晚于当前时间）；其他类型是开始日期，之后自动重复 |
| 时间 | `HH:MM`；"每小时"只填分钟（0-59） |
| 周几 | "每周"至少选一天；"每小时"全选即每天每小时都跑 |
| 推送 | 原有通道：不推送 / 企业微信机器人 Webhook / PushPlus Token / Server酱 SendKey / 通用 JSON Webhook，右侧填对应的 URL 或密钥 |
| 推送@手机号 | 全局设置，多个用逗号分隔；只对企业微信机器人生效 |
| 邮件推送 | 这个任务是否发邮件（成功和失败都发）；右侧按钮打开全局邮箱设置 |

按钮：

- **添加并创建计划任务**：复制项目、写库、创建计划任务。
- **载入选中配置**：把选中任务的配置填进表单，改完点"更新选中设置"。
- **更新选中设置**：更新任务名、解释器、参数、计划、venv、推送和邮件开关，并同步计划任务。换入口脚本或项目目录要用"同步选中源码"或删除重建。
- **同步选中源码**：用原项目的最新代码覆盖任务的 `source/`，保留 `logs/`、`venv/`、计划、参数和推送配置；任务运行中不能同步。
- **立即运行选中任务**：在实时日志中心里跑一次。
- **打开日志 / 打开任务文件夹**：打开最近一次日志或任务目录。
- **删除选中任务**：只删除 Windows 计划任务和列表记录，任务文件夹保留，避免误删日志和脚本。

## 任务目录结构

```text
jobs/
  20260731123000_abcd1234_demo/
    source/            # 项目副本，计划任务真正运行的是这份
    logs/
      20260731_123000.log
      20260731_123000.result.json
    venv/              # 勾选独立 venv 时才有
    .running.lock      # 只在运行期间存在
```

## 推送通知

| 通道 | 填什么 | 说明 |
|---|---|---|
| 企业微信机器人 Webhook | 群机器人的 Webhook URL | 推荐；`推送@手机号` 里的号码必须在该企业通讯录内，且机器人在同一群 |
| PushPlus Token | Token | 绑定微信后推送 |
| Server酱 SendKey | SendKey | 绑定微信后推送 |
| 通用 JSON Webhook | 你的转发服务地址 | POST `{"title", "content", "job_id", "job_name"}` |

没有结果文件时，成功推送 `SUCCESS: 任务名`，失败推送 `FAILED: 任务名`，正文包含任务名、状态、退出码、完成时间和日志路径。

### 邮箱推送

邮箱推送是独立于上面通道的另一个功能，不影响原有的"推送"下拉。

- 主界面"邮件推送"一行：勾选"本任务成功/失败都发邮件"后，这个任务每次跑完都会发一封邮件；不勾选就不发。
- "邮箱推送设置"里填收件邮箱、发件账号、授权码、SMTP 服务器、端口和加密方式（SSL 465 或 STARTTLS 587），常见邮箱可直接选预设；保存后点"发送测试邮件"验证。
- 邮件主题和正文与上面的推送一致；失败时会在正文末尾附上日志最后几十行（最多 60 行、12000 字符）。
- 发信失败只写进任务日志，不影响任务退出码；同一任务重复触发被跳过时不发邮件。
- 配置存在程序目录的 `scheduled_py.sqlite3` 的 `settings` 表里，授权码是明文，只保存在本机。

发件账号要用"客户端授权码 / 客户端专用密码"，不是邮箱登录密码。以 163 邮箱为例：网页版邮箱 → 设置 → POP3/SMTP/IMAP → 开启 SMTP 服务 → 按提示用绑定手机发短信验证 → 得到客户端授权码。

注意：有些域名只用于收信（例如通过 Cloudflare Email Routing 转发到其他邮箱的域名），不能当发件账号。

## 结果文件协议

runner 会把结果文件路径放进环境变量 `SCHEDULED_PY_RESULT_FILE`。脚本往里写一个 JSON 对象，runner 优先按业务结果生成推送文案：

| 字段（按顺序取第一个非空） | 含义 |
|---|---|
| `data_name` / `name` / `title` | 数据名称，缺省用任务名 |
| `fetch_date` / `date` / `biz_date` / `business_date` | 获取日期，缺省用当天 |
| `fetch_time` / `time` | 获取时间，缺省用完成时间 |
| `row_count` / `count` / `rows` / `total` | 条数，会格式化成千分位 |
| `message` / `summary` | 备注 |

示例见 `examples/result_notification_demo.py`。成功时推送形如：

```text
库存数据于 09:03 获取成功
获取日期：2026-08-03
获取条数：18,372
```

## 环境变量

runner 启动子进程时会设置：

| 变量 | 内容 |
|---|---|
| `SCHEDULED_PY_JOB_ID` | 任务 ID |
| `SCHEDULED_PY_JOB_NAME` | 任务名 |
| `SCHEDULED_PY_JOB_DIR` | 任务目录 |
| `SCHEDULED_PY_SOURCE_DIR` | 任务的 `source/` 目录（子进程的工作目录） |
| `SCHEDULED_PY_LOG_FILE` | 本次运行的日志文件 |
| `SCHEDULED_PY_RESULT_FILE` | 本次运行的结果文件 |

另外会补上 `PYTHONIOENCODING=utf-8`、`PYTHONUTF8=1`、`PYTHONUNBUFFERED=1`，避免中文乱码和输出缓冲。

## 汇总任务与子任务

- 入口脚本名以 `run_all_` 开头时，任务可以展开。
- 展开时执行 `<python> -u <入口脚本> --list`（60 秒超时），解析形如 `1. 名称 | ...` 的行。
- 双击某个子任务只跑它：runner 会给入口脚本追加 `--only <序号>`。
- 如果 `jobs/outputs/` 下的 `progress.json`（数组元素含 `name` 和 `status`）存在，列表里会带上每个子任务最近一次的状态。

## 日志与排错

- 每次运行的日志在任务的 `logs/` 目录，主界面列表里也有一列直接显示路径。
- 任务没跑：电脑关机或用户已注销；计划任务被禁用；"一次"任务的时间已过。
- `Entry script not found`：任务的 `source/` 被删除或移动 → 用"同步选中源码"修复，或删除任务后重建。
- 创建任务失败：项目里缓存目录太多导致路径超长（工具已自动跳过常见缓存目录）。
- 推送没收到：看日志末尾的 `Notification result` 和 `Email result`。
- 状态是 `skipped`、退出码 3：同一任务上一次还没跑完。

## 安全与隐私

- 数据库、任务目录和日志都在本机，里面会有任务名、路径、推送密钥、邮箱授权码和你的业务代码，不要把整个程序目录外传。
- 邮箱授权码以明文保存在本机的 `scheduled_py.sqlite3` 里。
- 建议只在自己信任的机器上使用。

## 已知限制

- 只支持 Windows。
- 任务只在当前用户登录时运行；电脑关机不跑，错过的时间点不补跑。
- 单次运行最长 7 天。
- 邮箱发信量受服务商限制，任务多时注意每日额度。

## 仓库结构

```text
scheduled_py/             # 工具源码
  app.py                  # 图形界面
  cli.py                  # 入口：--run-job 或启动界面
  runner.py               # 任务执行器
  scheduler.py            # Windows 计划任务 XML
  notifications.py        # 推送通道和邮箱
  db.py                   # SQLite
  config.py               # 路径
  utils.py
scheduled_py_launcher.py  # 打包入口
build_exe.ps1             # PyInstaller 打包脚本
start_app.bat             # 源码方式启动
assets/                   # 图标
tools/generate_icon.py    # 生成图标
examples/                 # 示例脚本
jobs/.gitkeep             # 任务目录占位
```

## 共创者

- kk（项目发起人）
- MiniMax Code
- ChatGPT

## 许可证

MIT，见 [LICENSE](LICENSE)。
