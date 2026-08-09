# 华为 4G CPE 短信 → 飞书转发器（树莓派）

轮询华为 4G CPE（HiLink 管理页，默认 `192.168.8.1`）的短信收件箱，把新短信推送到飞书群机器人，并**自动识别短信最大容量、在快满时自动清理旧短信**，避免"收件箱满导致收不到新短信"。

## 工作原理

1. **取短信**：通过 HiLink 私有接口 `/api/sms/sms-list` 拉取收件箱（复用开源库 `huawei-lte-api`，自动处理登录加密、Session、CSRF Token，兼容新旧固件）。
2. **转飞书**：新短信通过飞书群"自定义机器人" webhook 推送，支持签名校验。
3. **识别容量（你关心的最大容量问题）**：
   - 调 `/api/sms/sms-count-contact`（老固件回退 `/api/sms/sms-count`），读取 `LocalMax`（设备允许的最大条数）和 `LocalUsed`（已用条数）。
   - **最大容量不需要你事先知道**，程序每次运行都从设备实时读取。CPE 系列常见为 500 条，随行 WiFi 常见 200 条，但以设备返回值为准。
   - 运行 `python3 main.py --info` 可直接查看你这台设备的实际容量。
4. **自动清理**：已用量 ≥ `LocalMax × threshold`（默认 80%）时，从最旧的短信开始删除，降到 70% 以下为止。删除有两条安全底线：
   - **只删已成功转发到飞书的短信**（以本地 state.json 记录为准）；
   - **始终保留最新 `keep_newest` 条**（默认 20 条）。

## 部署步骤（树莓派）

### 方式一：一键脚本（推荐）

```bash
# 1. 把本目录拷贝到树莓派（目录位置随意，脚本会自动探测）
scp -r huawei-sms2feishu root@树莓派IP:/root/

# 2. 运行部署脚本：装依赖 → 生成 config.ini → 验证 → 注册开机自启服务
cd /root/huawei-sms2feishu
bash deploy.sh        # 交互式，关键步骤会询问；免交互加 -y
```

脚本会自动用当前用户和项目目录生成 systemd 服务（不会出现 `User=pi` 找不到用户的问题），
已存在的 `config.ini` 不会被覆盖。部署完成后可用 `journalctl -u sms2feishu -f` 看日志。

### 方式二：手动部署

```bash
# 1. 把本目录拷贝到树莓派，例如 /root/huawei-sms2feishu（本项目按 root 运行编写）
scp -r huawei-sms2feishu root@树莓派IP:/root/

# 2. 安装依赖
cd /root/huawei-sms2feishu
apt install -y python3-pip          # 若没有 pip
pip3 install -r requirements.txt
# 较新的系统若提示 externally-managed-environment，改用：
#   python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
#   （并同步修改 sms2feishu.service 里的 python3 路径为 /root/huawei-sms2feishu/.venv/bin/python3）

# 3. 填写配置
cp config.example.ini config.ini
nano config.ini      # 填 CPE 密码、飞书 webhook（和签名密钥，如果开了签名校验）

# 4. 验证
python3 main.py --info          # 应显示设备型号和"已用 x / 最大 y 条"
python3 main.py --test-feishu   # 飞书群应收到一条测试消息

# 5. 正式运行（前台观察一两轮，确认无误后 Ctrl+C）
python3 main.py

# 6. 注册为开机自启服务（可选）
cp sms2feishu.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now sms2feishu
systemctl status sms2feishu     # 查看状态
journalctl -u sms2feishu -f     # 跟踪日志
```

> 服务文件默认以 root 运行、项目目录为 `/root/huawei-sms2feishu`。如果你把项目放在别的目录或用别的用户运行，
> 请同步修改 `sms2feishu.service` 里的 `User=`、`WorkingDirectory=` 和 `ExecStart=` 三处。
> （此前版本写的是 `User=pi`，若系统里不存在 pi 用户，服务会报 `status=217/USER` 启动失败。）

## 常用命令

| 命令 | 作用 |
|---|---|
| `python3 main.py` | 常驻轮询（默认 30 秒一轮） |
| `python3 main.py --once` | 只跑一轮（想省资源可改用 cron：`* * * * * cd ~/huawei-sms2feishu && python3 main.py --once`） |
| `python3 main.py --info` | 查看设备型号、固件版本、短信容量 |
| `python3 main.py --clean-now` | 立即清理旧短信（忽略阈值；仍只删已转发的、保留最新 20 条） |
| `python3 main.py --test-feishu` | 飞书连通性测试 |

## 配置说明（config.ini）

- `[cpe]`：CPE 地址与 Web 登录账号密码。若改过管理地址/用户名请同步修改。
- `[feishu]`：webhook 必填；机器人若开启"签名校验"则 secret 必填，若开启"自定义关键词"，请确保关键词包含在消息里（默认消息以"【CPE短信】"开头，可把关键词设为"短信"）。
- `[capacity].threshold`：清理触发比例，默认 0.8（即 80% 时开始清理）。
- `[capacity].keep_newest`：任何情况下都保留的最新短信条数。

## 注意事项

- 首次运行默认把收件箱里**已有的短信全部转发一遍**（`first_run_forward_all=true`），不想补发就改成 `false`。
- 程序每轮重新登录 CPE，不会长期占用 Web 管理会话；但如果你在浏览器里也登录着管理页，个别固件可能会互踢登录态，属正常现象，程序会自动重登。
- 清理是逐条调用删除接口，几百条时需要一点时间，期间请勿断电重启 CPE。
- 删除不可恢复。程序已做"只删已转发"的保护，但建议重要短信自行留存。
- `config.ini` 含 CPE 密码和飞书 webhook，注意文件权限：`chmod 600 config.ini`。
- 若 `--info` 显示"未能识别容量"，说明该固件未返回 `LocalMax` 字段，此时自动清理不会触发，可用 `--clean-now` 手动清理，或在配置里把 threshold 调小并结合 `--once` 定期手动执行。
