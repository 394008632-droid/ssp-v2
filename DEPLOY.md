# 服务器部署指南

本机断网、代理掉线、Windows 计划任务都会影响长期运行，放到 Linux 服务器上最省心。
下面是最短可用路径。

---

## 0. 前置条件

| 项目 | 要求 |
|---|---|
| 系统 | Ubuntu 22.04+ / Debian 12+（其他发行版同理）|
| Python | **3.11 或更高** |
| 网络 | 能直连 `openrouter.ai` 与 `polymarket.com`（**境外服务器不需要代理**）|
| 磁盘 | 50 MB（账本和日志会慢慢增长，可忽略）|

验证网络：

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://openrouter.ai/api/v1/models
curl -s -o /dev/null -w '%{http_code}\n' https://gamma-api.polymarket.com/events?limit=1
```

两个都要返回 `200`。如果服务器在国内，需要配好代理（见文末）。

---

## 1. 上传代码

```bash
sudo mkdir -p /opt/soccer-signal-pipeline
sudo chown "$USER" /opt/soccer-signal-pipeline
# 从本机上传（在 Windows 上执行）：
#   scp -r D:\soccer-signal-pipeline\* user@server:/opt/soccer-signal-pipeline/
```

不想用 scp 的话，打包再传也行：

```powershell
# Windows 侧
Compress-Archive -Path D:\soccer-signal-pipeline\* -DestinationPath ssp.zip -Force
# 然后 scp ssp.zip 到服务器解压
```

---

## 2. 安装

```bash
cd /opt/soccer-signal-pipeline
python3 --version                       # 必须 >= 3.11

python3 -m venv .venv
.venv/bin/pip install -U pip
.venv/bin/pip install -e .
```

如果服务器连不上 PyPI，可以用国内镜像：

```bash
.venv/bin/pip install -e . -i https://pypi.tuna.tsinghua.edu.cn/simple
```

---

## 3. 配置 API Key

只需一个 key（所有模型都走 OpenRouter 网关）：

```bash
cat > /opt/soccer-signal-pipeline/.env <<'EOF'
OPENROUTER_API_KEY=sk-or-v1-你的key
EOF
chmod 600 /opt/soccer-signal-pipeline/.env
```

key 在本机 `C:\Users\39400\.env` 里那行 `OPENROUTER_API_KEY=` 后面。

> 注意：本项目会从 `当前目录` 向上查找 `.env`，所以放在项目根目录即可。

---

## 4. 先做冒烟测试

不要直接开跑，先确认三件事：

```bash
cd /opt/soccer-signal-pipeline

# 1) 配置能加载（--simulate 是关键：只要求 OpenRouter 的 key）
.venv/bin/ssp validate-config --simulate

# 2) 模型 key 通（会真实探测各模型是否可用）
.venv/bin/ssp list-models

# 3) 跑一轮真实信号（单次，不循环）
.venv/bin/ssp run --auto --simulate --out signals
```

第三条会真实调用模型并写 `signals/latest.json`。看到信号输出（`side` 可能是 `none`，正常）就说明整条链路通了。

---

## 5. 装成系统服务（开机自启 + 崩溃自动重启）

```bash
sudo useradd -r -s /usr/sbin/nologin ssp || true
sudo chown -R ssp:ssp /opt/soccer-signal-pipeline

sudo cp /opt/soccer-signal-pipeline/deploy/ssp-loop.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ssp-loop
```

查看状态：

```bash
sudo systemctl status ssp-loop
sudo journalctl -u ssp-loop -f          # 实时日志
```

**这套 systemd 配置取代了 Windows 上的看门狗**：进程崩溃 20 秒后自动重启，服务器重启后自动拉起。

> 如果你的服务器不需要开机自启，只想临时跑：
> ```bash
> cd /opt/soccer-signal-pipeline
> nohup .venv/bin/python -m soccer_signal_pipeline loop \
>     --simulate --window 24 --every 1800 --cycles 0 --out signals \
>     > logs/nohup.log 2>&1 &
> ```

---

## 6. 日常查看

```bash
cd /opt/soccer-signal-pipeline

# 战绩（会按新旧规则、模型版本、置信度分层）
.venv/bin/ssp results

# 最新一条信号
.venv/bin/ssp show-latest

# 手动结算（loop 每轮会自动做，一般不用）
.venv/bin/ssp settle

# 日志
sudo journalctl -u ssp-loop --since '1 hour ago'
tail -f logs/loop_err.log
```

---

## 7. 需要备份的就两个东西

| 路径 | 内容 |
|---|---|
| `signals/predictions.jsonl` | **预测账本**（所有战绩的来源）|
| `config/default.yaml` | 策略参数 |

```bash
# 建议加个每日备份
crontab -e
# 0 4 * * * cp /opt/soccer-signal-pipeline/signals/predictions.jsonl /var/backups/pred-$(date +\%F).jsonl
```

---

## 8. 关键参数说明

在 `config/default.yaml` 的 `decision` 段：

```yaml
decision:
  allow_sides: [home, draw]     # away 已停用（历史 0/9）
  min_confidence_by_side: {draw: high}
  min_entry_price: 0.35         # 避开已验证的亏损区间
  max_entry_price: 0.65
  min_edge: 0.02                # 低于此值的 edge 是噪音
```

循环命令参数：

| 参数 | 含义 |
|---|---|
| `--simulate` | 真实模型 + 真实盘口（**必须**，否则用假数据）|
| `--window 24` | 发现未来 24 小时内的比赛 |
| `--every 1800` | 每 30 分钟一轮 |
| `--cycles 0` | 无限循环 |

`runtime.analyse_within_hours: 6` 控制「只在赛前 6 小时内分析」。

---

## 9. Windows 服务器（你的情况）

Windows 没有 systemd，用**计划任务**替代。项目里已经带了两个脚本，一条命令搞定。

### 9.1 上传并解压

```powershell
# 本机
scp "$env:TEMP\ssp.tar.gz" Administrator@43.161.234.71:C:/Users/Administrator/Desktop/
```

登录服务器后解压（PowerShell）：

```powershell
cd C:\Users\Administrator\Desktop
tar -xzf ssp.tar.gz -C ssp --force-local 2>$null
# 若 tar 不认盘符，用：
#   Expand-Archive 需要 zip；tar 在 Win10+ 是自带 bsdtar，直接 cd 到目标再解压
```

更稳妥的做法是先建目录再进去解压：

```powershell
mkdir C:\ssp -Force
cd C:\ssp
tar -xzf C:\Users\Administrator\Desktop\ssp.tar.gz
```

> 建议放 `C:\ssp` 而不是桌面：桌面路径带用户名，换账号就找不到了。

### 9.2 一键安装

**以管理员身份**打开 PowerShell：

```powershell
cd C:\ssp
powershell -ExecutionPolicy Bypass -File deploy\setup-windows-server.ps1
```

脚本会依次做：

| 步骤 | 内容 |
|---|---|
| 1 | 检查 Python 版本（需 3.11+）|
| 2 | 建 `.venv` 并 `pip install -e .` |
| 3 | 检查 `.env` 里的 key |
| 4 | `validate-config --simulate` + 探测 Polymarket |
| 5 | 注册计划任务 `SoccerSignalWatchdog`（每 10 分钟自愈）|
| 6 | 立即启动循环 |

`.env` 需要你先建：

```powershell
"OPENROUTER_API_KEY=sk-or-v1-你的key" | Out-File -FilePath C:\ssp\.env -Encoding ascii
```

> **必须用 `-Encoding ascii`**。PowerShell 默认会写 UTF-16 或带 BOM 的 UTF-8，虽然本项目能容忍，但 ascii 最省事。

### 9.3 验证

```powershell
# 进程
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -like '*soccer_signal_pipeline*loop*' }

# 战绩
C:\ssp\.venv\Scripts\python -m soccer_signal_pipeline results

# 看门狗日志（谁重启过、为什么）
Get-Content C:\ssp\logs\watchdog.log -Tail 20

# 循环日志
Get-Content C:\ssp\logs\loop_err.log -Tail 30
```

### 9.4 计划任务说明

| 设置 | 值 | 原因 |
|---|---|---|
| 触发 | 每 10 分钟 | 进程死了 10 分钟内被拉起 |
| 动作 | `watchdog.ps1 -Once` | 检查一次就退出，不常驻 |
| 电池限制 | **已关闭** | schtasks 默认「用电池时不启动」，笔记本会因此停摆 |
| 执行时限 | 无限制 | 默认 3 小时后会被杀掉 |

**为什么不是开机自启一个常驻进程？** 因为 Windows 上「常驻 + 崩溃自愈」需要一个守护进程看着它，而计划任务的定时检查更简单可靠——本机用这套连续跑了三周。

### 9.5 手动控制

```powershell
# 强制重启
schtasks /Run /TN SoccerSignalWatchdog

# 停掉循环（计划任务会在 10 分钟内又拉起，需先禁用任务）
schtasks /Change /TN SoccerSignalWatchdog /DISABLE
Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -like '*soccer_signal_pipeline*loop*' } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force }

# 重新启用
schtasks /Change /TN SoccerSignalWatchdog /ENABLE
```

### 9.6 关机重启后会不会自动恢复

会。计划任务由 Windows 任务计划服务托管，不依赖登录会话：

- 开机后 ≤10 分钟自动恢复
- 电池模式也运行（已关掉限制）
- 唯一前提：`.venv` 和 `.env` 还在原路径，别移动目录

---

## 10. 如果服务器在国内

需要代理，两种做法：

**A. 全局代理（最简单）**

在 `/etc/systemd/system/ssp-loop.service` 的 `[Service]` 段加：

```ini
Environment=HTTPS_PROXY=http://127.0.0.1:7890
Environment=HTTP_PROXY=http://127.0.0.1:7890
```

然后 `sudo systemctl daemon-reload && sudo systemctl restart ssp-loop`。

**B. 用境外服务器**（推荐）

香港/新加坡/日本的小机型即可（1 核 1G 足够），直连不需要任何代理。

---

## 11. 常见问题

**Q: 日志里大量 `could not load tag`**
→ 网络问题。检查 `curl` 那两个地址是否 200。国内服务器基本都是这个原因。

**Q: `found 0 match(es)` 连续很多轮**
→ 先确认是真的没比赛（国际比赛日、周一二赛程空档），再查网络。

**Q: 想看某场比赛为什么没下注**
```bash
grep '比赛关键词' logs/loop_err.log | tail -20
```
会显示具体是哪道门槛拦下的（spread / 深度 / 买价区间 / edge）。

**Q: 想停掉**
```bash
sudo systemctl stop ssp-loop
sudo systemctl disable ssp-loop
```
