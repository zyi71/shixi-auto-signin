# 实习签到自动化

使用 Python 和 Playwright 操作江西现代职业技术学院实习管理平台移动端，读取当天两次签到记录，按配置上传证明图片、提交签到，并通过钉钉机器人推送执行结果。

每次启动执行一次，浏览器在完成后退出。定时运行需要由 CNB 或服务器调度；仅将源码放到 GitHub 不会自动启动签到。

## 功能

- 支持学校账号登录、登录状态复用和失效后重新登录。
- 支持读取状态、提交前准备、手动指定次数和按北京时间选择次数。
- 提交前检查网站当天记录，已完成的目标次数自动跳过。
- 支持证明图片上传、WGS84 坐标配置、定位地址就绪检查。
- 支持钉钉机器人加签、执行结果推送和基于本地记录的通知去重。
- 保存每次运行的 JSON 结果和页面截图。
- 支持当天两次签到均完成、填写区已隐藏时继续查询记录。

## 本地运行

需要 Python 3.11 或以上版本。在项目目录创建虚拟环境并安装依赖：

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install --with-deps chromium
cp .env.example .env
```

Windows PowerShell 可使用以下方式激活环境和复制配置：

```powershell
.\.venv\Scripts\Activate.ps1
Copy-Item .env.example .env
```

编辑 `.env`，填写学校账号、密码及其他必要参数，然后读取当天记录：

```bash
python opener.py --mode open
```

Windows 已安装 Edge 时，可以设置 `SHIXI_BROWSER_CHANNEL=msedge`。使用 Playwright 安装的 Chromium 时将其留空。

## 配置

程序从环境变量和 `.env` 读取配置，环境变量优先。仓库仅提供空白模板。

| 变量 | 说明 |
| --- | --- |
| `SHIXI_USERNAME` | 学校登录账号 |
| `SHIXI_PASSWORD` | 学校登录密码；可在 `.env` 中使用引号 |
| `SHIXI_DATA_DIR` | 运行数据目录，默认 `./data` |
| `SHIXI_BROWSER_CHANNEL` | 浏览器通道；留空使用 Chromium |
| `SHIXI_LATITUDE` / `SHIXI_LONGITUDE` | 可选的 WGS84 纬度、经度；需要同时填写 |
| `SHIXI_FIRST_TIME` | 第一次签到时间，默认北京时间 `09:00` |
| `SHIXI_SECOND_TIME` | 第二次签到时间，默认北京时间 `18:00` |
| `SHIXI_PROOF_PATH` | 证明图片路径；留空自动生成 128×128 的纯白 PNG |
| `SHIXI_DINGTALK_WEBHOOK` | 可选的钉钉群机器人 Webhook |
| `SHIXI_DINGTALK_SECRET` | 机器人启用加签时填写的密钥 |

经纬度同时留空时，程序使用浏览器定位。程序会为学校平台授予定位权限；提交前还会等待页面中的地址文字和签到按钮就绪。

## 执行方式

```bash
# 读取当天记录
python opener.py --mode open

# 上传证明图片、检查定位，停在提交前
python opener.py --mode prepare --slot second

# 提交指定次数
python opener.py --mode submit --slot first
python opener.py --mode submit --slot second

# 根据两个北京时间选择当前应执行的次数
python opener.py --mode submit --scheduled

# 单独测试钉钉通知
python opener.py --test-notification
```

按默认时间配置，09:00 前返回 `not_due`，09:00 至 18:00 前处理第一次，18:00 起处理第二次。第二次任务发现当天第一次仍未完成时返回 `first_required`。程序根据当前北京时间处理当天记录，不会修改历史签到时间。

`--env-file` 可指定配置文件；`--data-dir` 可指定数据目录；`--headed` 用于本地显示浏览器。

## CNB 定时运行

仓库提供 `.cnb.yml` 和 `Dockerfile.cnb`。模板包含登录检查、手动触发和每天北京时间 09:00、18:00 的定时入口。

1. 将项目导入你自己的 CNB 仓库，使用 `main` 分支。
2. 新建专门的 CNB 密钥仓库，将 `cnb-secrets.example.yml` 复制为其中的 `shixi.yml`，填写实际配置。
3. 将 `.cnb.yml` 中 `your-org/shixi-signin-secrets` 替换为该密钥仓库的真实路径，并确保流水线执行者可访问它。
4. 提交 `.cnb.yml`，查看登录检查结果。
5. 在 CNB 的“云原生构建 → 更多 → 定时任务”中核对任务，也可以从该页面手动触发测试。

CNB 模板在 `/tmp/shixi-data` 写入运行数据，该目录随构建容器结束而清理。每次运行会正常登录并查询学校当天记录。通知去重和文件锁仅在同一数据目录内有效，不提供不同容器间的共享锁或通知去重。

`push` 事件只读取状态；`web_trigger` 和定时事件运行 `--mode submit --scheduled`。

## Docker 运行

`Dockerfile` 用于本地或自有服务器，`Dockerfile.cnb` 用于 CNB 构建环境。先准备 `.env` 和可写的运行数据目录：

```bash
docker build -t shixi-auto-signin .
mkdir -p data
chmod 700 data
docker run --rm --init --shm-size=256m \
  --user "$(id -u):$(id -g)" \
  --mount type=bind,src="$PWD/.env",dst=/app/.env,readonly \
  --mount type=bind,src="$PWD/data",dst=/app/data \
  shixi-auto-signin --mode open
```

提交时将镜像后的参数改为 `--mode submit --scheduled`。自有服务器需要另行配置调度器，并使用北京时间设置对应的执行时间。

## 运行记录与状态

`data/latest.json` 保存最近一次结果，`data/runs/` 按次保存 `result.json` 和 `page.png`。`session.json` 保存登录状态，`attendance.json` 保存提交尝试记录，`notifications.json` 保存通知去重记录。这些文件均在 Git 忽略列表中。

| `status` | 含义 |
| --- | --- |
| `opened` | 已读取当天记录 |
| `prepared` | 图片上传和定位检查通过，停在提交前 |
| `signed` | 提交后已确认该次签到时间 |
| `already_signed` | 网站显示当天该次签到已完成 |
| `not_due` | 尚未到第一次签到时间 |
| `first_required` | 第二次任务发现第一次未完成 |
| `submission_uncertain` | 先核对网站记录，再处理已有提交尝试 |
| `auth_required` / `login_failed` | 需要配置或核对登录凭据 |
| `verification_required` | 网站要求验证码或动态码 |
| `timeout` / `data_unavailable` | 页面或当天记录未正常加载 |

签到成功以 `status` 和 `attendance` 为准。`notification.status=sent` 表示钉钉接口确认接收；`already_sent` 表示本地已有相同通知的成功记录。签到流程成功但通知失败时，进程返回退出码 `4`。

提交响应丢失后，下一次运行会先查询网站记录。网站已有完成记录时跳过再次提交；结果仍不明确时保留 `submission_uncertain`，需要结合网站记录核对。

## 测试

```bash
python -m unittest discover -s tests -v
```

测试使用本地模拟页面和实际浏览器，覆盖登录、两次签到、已完成页面、图片上传、定位、重复运行、提交响应丢失、通知重试及状态恢复。Windows 默认使用 Edge，Linux 默认使用 Chromium；可通过 `TEST_BROWSER_CHANNEL` 指定浏览器通道。
