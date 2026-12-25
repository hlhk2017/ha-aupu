# 奥普智能 Token 自动同步工具（Windows）

## 背景
Home Assistant 的「奥普智能」集成（domain `aupu`）需要一个来自「奥普智能」微信小程序的访问令牌（JWT，约 10 天过期）。
抓包和小程序包确认：没有可用的 refresh-token 接口；短信验证码在生产云端返回 `1320 Alibaba Cloud SMS service error`；微信一键登录依赖一次性 code。
因此最可靠的办法是：从 Reqable 抓到的真实小程序请求里提取新令牌，再写回 Home Assistant。

本工具完成这件事：自动扫描 Reqable 抓包 / HAR → 校验令牌 → 通过 HA 服务 `aupu.set_token` 写回并重载集成。

## 一次性前置（已部署到测试 HA，换机重装时需要）
集成 `aupu` 1.2.0 已增加受控服务 `set_token`、「令牌有效性」诊断传感器，并改为账号级配置项（自动加载账号下全部设备，可在配置/选项里多选筛选）。
若从旧版本覆盖回来，需要重新套用本目录的 `integration_patch/aupu` 或 `_backup` 中的改动，并重启 HA。

## 使用
1. 打开 Reqable，确保已开启抓包；在微信里打开一次「奥普智能」小程序并操作一下，
   让请求（请求头 `Authorization: Bearer ...` / 登录响应）被 Reqable 记录。
2. 运行本工具（`启动.bat`，或 `python aupu_token_sync.py`）。
3. 填写：
   - Home Assistant 地址：如 `http://homeassistant.local:8123`
   - HA 长效令牌：HA 个人资料 → 底部「长期访问令牌」里创建
   - 配置项 ID：可留空（只有一个奥普配置项时）
   - 设备 ID：可留空（只在 HA 里配置条目丢失、需要重建时用；多台设备时填 did，留空自动取第一台）
4. 点「立即同步」。看到「同步完成」即可，集成会自动重载、实体恢复。

> NOTE: 运行环境需要 `cryptography`（一键抓包用）与 `tkinter`（图形界面）；没有装 Reqable 的电脑无法复用其 CA，需要先装 Reqable 并信任根证书，或者直接用 `--once` 扫描导出 HAR。

## 命令行
```
python aupu_token_sync.py --detect        只检测令牌（打码输出）
python aupu_token_sync.py --detect --har-dir C:\path\to\capture.har
python aupu_token_sync.py --once          用已保存配置同步一次（适合计划任务）
python aupu_token_sync.py --once --force  强制写回
python aupu_token_sync.py --selftest      环境自检
python aupu_token_sync.py --capture       命令行一键抓取并推送
```
建议用 Windows 任务计划程序每天运行 `--once`，实现接近「自动续命」；令牌真过期后仍需重新抓一次（自动续期接口不存在）。

## 工作原理
- 取令牌：扫描 Reqable `capture\*.reqable` 明文抓包文件，以及 Reqable 最近导出的 `*.har` / 桌面 `*aupu*.har`；
  用正则提取 JWT，解码要求 payload 含 `sub`、`jti`、`exp` 且未过期，取有效期最长的候选。
- 校验：调用 `GET https://cn-north-1-prod.aupu.net:17606/iotservice/api/iot/family/list2`（Bearer 令牌）确认可用。
- 写回：`POST {HA}/api/services/aupu/set_token`（HA 长效令牌，JSON `{"token": "...", "reload": true}`），
  服务内部会校验令牌能访问原设备、更新配置项 `access_token` 并 `async_reload`。
- 条目丢失时：通过 `aupu` 配置流自动重建（菜单 `user` → `token` → 必要时选设备）。

## 配置与日志
- Windows：`%APPDATA%\AupuTokenSync\config.json`、`sync.log`
- macOS：`~/Library/Application Support/AupuTokenSync/`
- Linux：`~/.config/AupuTokenSync/`
- 令牌属于敏感信息，日志与界面均打码显示（`eyJhbGciOiJI...xxxxxx`）。
- 配置字段：`ha_url` / `ha_token` / `entry_id` / `device_id` / `reqable_dir` / `har_dir` / `validate_online` / `force_update` / `auto_interval_min` / `capture_port` / `capture_timeout` / `kill_runtime` / `last_token` / `last_sync_at`。

## 一键抓取（推荐，无需打开 Reqable）
工具内置本地抓包能力，点「🚀 一键抓取并同步」即可全自动完成：
1. 复用 Reqable 的 CA 证书（`%APPDATA%\Reqable\certificate\capture.bin`），给 `*.aupu.net` 动态签发证书，在本机起一个 HTTPS 中间人代理（默认端口 8899）。
2. 临时把 Windows 系统代理指向本机（带内网旁路，其它网站照常访问；带预检、自检、看门狗、atexit、启动自愈五重还原保护）。
3. 用 `weixin://launchapplet/?app_id=wx96dd1fa5e4b53f8a` 拉起「奥普智能」小程序，冷启动时结束 `WeChatAppEx.exe`。
4. 在解密后的明文流里扫描 `Bearer eyJ...` / 登录响应里的奥普 JWT（payload 含 `sub`/`jti`/`exp`）。
5. 推送 Home Assistant：有配置条目走 `aupu.set_token`；没有条目则走配置流重建。
6. 必定还原系统代理（异常退出也可恢复）。

命令：`python aupu_token_sync.py --capture`。

## Token 有效性传感器（集成 1.1.0 起）
集成新增 `sensor.<设备>_令牌有效性`：
- 状态：有效 / 即将过期（≤3 天） / 已过期 / 无效 / 未知
- 属性：`status`、`valid`、`expires_at`、`expires_in_days`、`token_hint`
原有的「令牌到期时间」时间戳传感器继续保留；`set_token` 服务写入新令牌后两者会随重载刷新。

## 目录说明
- `aupu_token_sync.py`：主程序源码（tkinter GUI + CLI）。
- `aupu_capture.py`：抓包模块源码（MITM + Windows 系统代理管理，由 yunmao_token_sync 移植）。
- `启动.bat`：Windows 启动脚本（优先 AupuTokenSync.exe，其次 pythonw/python）。
- `assets/`：窗口/程序图标（`applet.ico`、`applet_256.png`、`applet_64.png`，由小程序包内 `assets/images/img_logo_col.png` 合成）。
- `integration_patch/aupu/`：带 `set_token` 服务、令牌有效性传感器、账号级多设备与筛选的集成完整副本（1.2.0）。
- `_backup/`：修改前的原始集成文件备份（`__init__.py.orig`、`const.py.orig`、`services.yaml.orig`、`sensor.py.orig`、`manifest.json.orig`）。
- 未附带 `AupuTokenSync.exe`（在 Linux 环境无法打 Windows exe）；如需免 Python 运行，在 Windows 上安装 PyInstaller 后执行 `pyinstaller --noconfirm --windowed --name AupuTokenSync --icon assets/applet.ico aupu_token_sync.py`。
