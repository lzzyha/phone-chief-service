# 103 手机主理人服务 / 103 Phone-Chief Service

无人值守荣耀手机（serial `AREMUT5421001023`）的唯一 HTTP 操作入口。别的 AI 通过 HTTP 下单（自然语言任务），本服务用自配 AI 大脑解析成具体 adb 操作，串行执行，回传结果。

纯 Python 标准库实现（`ThreadingHTTPServer` + `urllib` + `subprocess`），零第三方依赖，Windows 直接 `python server.py` 运行。

## 架构图 / Architecture

```
下单方 AI                 server.py                brain.py            adbops.py            手机
   |  POST /v1/tasks  ->  | 任务队列 tasks.jsonl  -> | 自然语言->ops JSON -> | 体检门禁->串行执行 -> | adb
   |  {"command":...}      | worker 线程取 queued     | (OpenAI 兼容 API)    | 每步校验 mCurrentFocus|
   |                       | -> 落盘 results.jsonl <- | 解析失败->failed回执 <- | 熔断->failed回执       |
   |  GET /v1/tasks/{id} <-+ 轮询 queued/running/done/failed
```

流程：**下单 → AI 解析（api_key 为空时截图类任务兜底直执行）→ 串行执行（一次一个任务）→ 回执**。

## API 文档 / API Reference

Base URL：`http://127.0.0.1:8765`

### 下单 / Create task

```bash
curl -s -X POST http://127.0.0.1:8765/v1/tasks ^
  -H "Content-Type: application/json" ^
  -d "{\"command\":\"截一张当前屏幕的图\",\"customer\":\"tester\"}"
# -> {"task_id":"a1b2c3d4e5f6","status":"queued"}
```

### 轮询 / Poll task

```bash
curl -s http://127.0.0.1:8765/v1/tasks/a1b2c3d4e5f6
# -> {"task_id":"a1b2c3d4e5f6","status":"queued|running|done|failed",
#     "command":"截一张当前屏幕的图","customer":"tester",
#     "result":[{"op":"screenshot","result":{...}}],"error":null}
```

### 健康检查 / Health

```bash
curl -s http://127.0.0.1:8765/v1/health
# -> {"service":"ok","phone_checkup":{"ok":true,"items":{connection,attendpeer_version,
#     alarms,mCurrentFocus,attendpeer_process},"fails":[]},"queue_len":0,...}
```

### 任务列表 / List tasks（调试）

```bash
curl -s http://127.0.0.1:8765/v1/tasks
```

## Web 管理页 / Web Dashboard

浏览器打开 <http://127.0.0.1:8765>（或 `/dashboard`）即可管理服务，单文件 `dashboard.html`，零外部依赖：

- **顶栏**：服务健康状态灯（绿=ok/红=down），显示手机连接、AttendPeer 版本、闹钟数
- **配置区**：API Key（可切换可见）/ Base URL / Model 三个输入框，「保存配置」热生效（无需重启，worker 每任务实时读 `config.json`）；GET 返回的 key 自动打码（前6位+`***`）
- **实时任务区**：3 秒轮询任务表格，状态徽章（queued/running/done/failed），running 行高亮，结果摘要截断 80 字
- **日志区**：深色终端风格，5 秒刷新，自动滚底（手动上滚暂停）
- **快捷下单**：自然语言命令 + 下单方 → `POST /v1/tasks`

管理接口：

```bash
curl -s http://127.0.0.1:8765/v1/config          # 打码后的配置
curl -s -X POST http://127.0.0.1:8765/v1/config \
  -H "Content-Type: application/json" \
  -d "{\"api_key\":\"sk-xxx\",\"base_url\":\"https://api.openai.com/v1\",\"model\":\"gpt-4o-mini\"}"
curl -s "http://127.0.0.1:8765/v1/logs?lines=200"   # service.log 最后 N 行（默认200，最大1000）
```

`start.bat` 启动服务后自动打开浏览器。

## 部署 / Deployment

### 系统级常驻（推荐，开机自启，与 WorkBuddy 等宿主无关）

用 Windows 任务计划程序注册登录自启任务（用户级，无需管理员）：

```powershell
$action = New-ScheduledTaskAction -Execute "C:\Users\<user>\AppData\Local\Programs\Python\Python312\pythonw.exe" `
  -Argument "D:\03_Test03_db\android_scrcpy\103\chief\service\server.py" `
  -WorkingDirectory "D:\03_Test03_db\android_scrcpy\103\chief\service"
$trigger = New-ScheduledTaskTrigger -AtLogOn -User <user>
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName "PhoneChiefService" -Action $action -Trigger $trigger `
  -Settings $settings -Description "103 手机主理人服务（HTTP 8765）" -Force
```

- `pythonw.exe` 无窗口静默运行；`-AtLogOn` 登录即启动；`-ExecutionTimeLimit Zero` 无超时；`-RestartCount 3` 崩溃 1 分钟内自动拉起
- 管理：`Get-ScheduledTask -TaskName PhoneChiefService`（状态）、`Start-ScheduledTask`（手动启动）、`Stop-ScheduledTask`（停止）、`Unregister-ScheduledTask -TaskName PhoneChiefService`（卸载）
- **已在本机注册并验证**（State: Running，health 200）

### 前台运行（调试）

```bash
python server.py
```

### 后台运行

```bash
start.bat          # 后台启动 + 打印 health
```

服务落盘 `tasks.jsonl`（队列快照）与 `results.jsonl`（追加回执），重启自动恢复未跑完任务，不丢任务。

## 配置 / Configuration

编辑 `config.json`（模板见 `config.example.json`），**只需配 AI key 即可用**：

| 字段 | 说明 |
|---|---|
| `api_key` | OpenAI 兼容 API key；留空时截图/前台/体检类任务走兜底直执行，其余任务 failed |
| `base_url` | API 地址，默认 `https://api.openai.com/v1`（可换任意 OpenAI 兼容服务） |
| `model` | 模型名，默认 `gpt-4o-mini` |
| `adb_path` | adb.exe 路径 |
| `serial` | 手机序列号 |
| `port` | 服务端口，默认 8765 |
| `screenshot_dir` | 截图落盘目录 |
| `min_alarm_count` | AttendPeer 闹钟数下限，默认 8 |

## 铁律清单 / Iron Rules

1. **小红书（com.xingin.xhs）自动化默认拒绝**——任何 open_app/run_adb 触及即 failed 回执。
2. **AttendPeer 禁 force-stop / clear data**——黑名单拦截。
3. **启动 App 只用 resolve-activity + am start -n，禁 monkey**。
4. **二进制传输一律 base64 中转**（截图：exec-out → base64 → 落盘并校验 PNG 头）。
5. **每步校验 mCurrentFocus，丢失即熔断**。
6. **熔断条件**：锁屏 / 密码锁 / 前台异常 / AttendPeer stopped=true → 停止并写 failed 回执说明原因，不硬闯。
7. **run_adb 白名单**：仅 `dumpsys / settings / pm grant|list|path|dump / appops / run-as / cat / base64 / ls / getprop / cmd package / am start`；黑名单拦截 `input / monkey / broadcast / force-stop / clear / kill / reboot / su / rm` 等。
8. **操作前体检**：连接 / AttendPeer 版本 / 闹钟数（≥8）/ mCurrentFocus / 进程——任一 FAIL 先写 failed 回执。

## 文件清单 / Files

| 文件 | 职责 |
|---|---|
| `server.py` | HTTP 服务、任务队列、串行 worker、落盘 |
| `dashboard.html` | Web 管理页（浏览器配置 + 监控） |
| `brain.py` | AI 大脑：自然语言 → ops JSON（清代理调用） |
| `adbops.py` | 体检 / 截图 / open_app / get_foreground / run_adb 白名单执行 |
| `config.json` | 运行配置 |
| `config.example.json` | 配置模板 |
| `start.bat` | 后台启动脚本 |
