# 奥普智能 Home Assistant 集成（`aupu`）

基于 2026-12-25 奥普智能小程序抓包（`capture.har`）和小程序包（`wx96dd1fa5e4b53f8a` v30）做的 Home Assistant 自定义集成：UI 配置（短信验证码 / 粘贴令牌）、账号令牌到期跟踪与重新授权、云 MQTT Shadow 实时状态、REST 控制，带从小程序包提取的官方品牌图。协议与编解码思路参考了社区项目 [akachenyyds/aupu-cloud](https://github.com/akachenyyds/aupu-cloud)（MIT，基于 App 接口），但本集成的目标域名、产品档案和令牌生命周期处理按本次抓包重写。

## 抓包分析摘要

完整记录见 [docs/HAR_ANALYSIS.md](docs/HAR_ANALYSIS.md)。要点：

| 项目 | 结论 |
| --- | --- |
| 云端地址 | `https://cn-north-1-prod.aupu.net:17606` |
| 认 证 | `Authorization: Bearer <JWT>`，HS512，payload 含 `jti/sub/exp`，本次抓到 `exp - iat ≈ 10 天` |
| App-Authorization | 抓包里每请求带 `Credential=.../1.0.0/时间戳, Signature=...`；实测只带 Bearer 即可访问全部用到的接口，因此不内置签名密钥 |
| 设备发现 | `GET /iotservice/api/iot/family/list2` → `GET /iotservice/api/iot/room/and/device/list?id=<family>` |
| 设备状态 | `POST /iotservice/api/iot/wss/getWssToken` 取 AWS IoT 自定义授权头 → WSS `aii5h05kuofsj.ats.iot.cn-north-1.amazonaws.com.cn:443/mqtt` → Shadow `$aws/things/<did>/shadow/+` |
| 控制 | `POST /appapi/iot/control`，`tag=propertiesTag`，`topicName=$aws/things/<did>/shadow/update`，`sendBody.state.desired.<did>.<function>.properties.<prop>` |
| 本次设备 | pid `10412`（奥普浴霸 S5），账户下 2 台（主卫 S5、客卫 S52） |
| S5 已验证控制点 | 照明 `2/1`，运行功能 `3/2`（抓到 0/2/4/7/18），设定温度 `3/3`，吹风风速 `5/2`，换气档位 `6/5`，小夜灯 `6/4`，外接灯光 `6/3` |
| 令牌刷新 | 抓包中没有 refresh-token 接口；JWT 到期只能重新登录（重新授权）。`getWssToken` 凭据在每次 MQTT 重连时重新获取 |

与现有 `aupu_cloud`（pid 10363 / Q360T5-Pro）的差异：S5 上报的 `6/6`（人感场景）与 `6/11`（普通预约）字节布局和 T5-Pro 不一致，本集成对 S5 **不启用**这两组开关；`6/14`、`6/7`、`6/10` 的试解码结果与 S5 实时上报名义一致，予以启用。S5 的运行功能选项只放抓包里实际出现过的 5 个（关闭 / AI恒温暖 / 换气 / 吹风 / 恒温干燥）。

## 支持设备与实体

- `10412`：奥普浴霸 S5 / S52（抓包 + 只读实测）
- `10363`：奥普 Q360T5-Pro（沿用 aupu-cloud 档案，本次未实测）

一个配置项代表整个奥普账号：添加/重载时自动发现账号下所有受支持的设备并逐个加载（每台设备一个云 MQTT Shadow 会话），可在配置流程或「配置 → 选项」的多选列表里筛选，全部勾选 = 加载全部设备（以后新增的设备也会自动加载）。每台实体（S5 共 19 个启用实体 + 1 个默认禁用的外接灯）：

- `light`：照明、小夜灯、外接灯光（默认禁用）
- `climate`：AI恒温暖（30–42℃，整数；范围沿用 T5-Pro 档案）
- `select`：运行功能、换气档位、吹风风速（后两者只在对应功能开启时可用）、感应灵敏度、感应探测范围
- `sensor`：设备温度、设定温度、状态更新时间、令牌到期时间（诊断）、令牌有效性（诊断，有效 / 即将过期 / 已过期 / 无效 / 未知，带 `valid`/`expires_at`/`expires_in_days`/`token_hint` 属性）
- `binary_sensor`：设备在线（诊断）、人体感应
- `switch`（配置类）：感应夜灯、无人待机模式、假日模式、预约暖房
- 服务：`aupu.set_token`（令牌自动同步工具调用：校验令牌可访问原设备后写回配置项并重载）、`aupu.configure_motion_night_light`、`aupu.configure_schedule`；`aupu.configure_human_scene` 仅对 Q360T5-Pro 有意义

## 安装与配置

1. **HACS 安装（推荐）**：HACS → 集成 → 右上角菜单「自定义存储库」，仓库填 `https://github.com/hlhk2017/ha-aupu`，类别选「集成」，安装后重启 Home Assistant。
   手动安装：备份现有同名目录，将 `custom_components/aupu` 复制到 HA 的 `/config/custom_components/aupu`。
2. 重启 Home Assistant（首次加载自定义组件需要）。
3. 「设置 → 设备与服务 → 添加集成」搜索 **奥普智能**。
4. 登录方式二选一：
   - **手机号 + 验证码**：奥普智能小程序绑定的大陆手机号，提交后发一条短信（不会自动重发）；本地流程 10 分钟有效、最多 5 次尝试。
   - **已有访问令牌**：粘贴小程序抓包里的 Bearer JWT。
5. 登录后自动发现账号下全部受支持设备：只有一台时直接创建；有多台时进入「选择要加载的设备」多选页，默认全选（= 加载全部），取消勾选即筛选。之后可在集成卡片的「配置 → 选项」里随时修改筛选，保存后自动重载；被排除设备的实体会从实体注册表中移除。

品牌图位于 `custom_components/aupu/brand/`（`icon.png`/`icon@2x.png`/`logo.png`/`logo@2x.png` 及 dark 版本），来自小程序包内 `assets/images/img_logo_col.png`（图标）与 `img_logo.png`（logo），dark 版本为白色反相；HA 会通过 `/api/brands/integration/aupu/...` 自动提供，无需额外配置。

## 令牌更新策略

抓包只看到 10 天期 JWT，没有可用的 refresh-token 接口，因此不能无声自动续期；集成做了以下处理：

1. 启动时解析 JWT `exp` 并显示为「令牌到期时间」诊断传感器。
2. 剩余有效期 ≤ 24 小时时，自动向 HA 发起重新授权（reauth）通知/流程，实体继续可用直到真正到期。
3. 到期后或云接口返回 401/403/令牌错误时抛 `ConfigEntryAuthFailed`，实体变为不可用并进入 reauth 流程。
4. reauth 菜单支持「手机号+验证码」或「输入新访问令牌」，只接受仍能访问原 `did` 的账户，成功后保留设备与实体身份。
5. 配置项右上角「重新配置」（reconfigure）也可直接换新令牌，同样校验设备归属后重载。
6. 每次 MQTT 新建/重连都会重新调用 `getWssToken`，不会长期缓存旧 WSS 凭据；WSS 鉴权被拒会走重新授权。
7. 令牌变化经配置流程写入后自动重载配置项，新 `exp` 立即生效。

## 测试环境验证记录（2026-12-25）

- 测试 HA：局域网测试实例，HA `2026.12.2`，Docker 容器 `homeassistant`。
- 部署：复制到 `custom_components/aupu` 并重启；日志无 `aupu` 报错，修复后无 HA 2026.12 弃用警告。
- 配置流程（REST API 驱动，等价于 UI）：`user` 菜单 → `token` → 自动发现 2 台设备 → 多选页默认全选 → 创建账号级配置项「奥普智能」（`device_ids: []` = 加载全部设备）。
- 设备状态（真实云端只读 Shadow 查询 + HA `/api/states`）：18 个启用实体，状态与云端一致——照明/小夜灯 off、运行功能 关闭、设备温度 25℃、设定温度 35℃、感应灵敏度 低、探测范围 2 米、人体感应 off、设备在线 on、令牌到期 2027-01-04 02:41 UTC、状态更新时间 2026-12-25 02:43:05 UTC；换气档位/吹风风速在非对应模式下显示 unavailable（符合设计）。
- 品牌接口：`/api/brands/integration/aupu/icon.png` 与 `logo.png` 均 200 PNG。
- 令牌更新流程：reconfigure 提交非法令牌 → 表单报 `invalid_auth`；提交有效令牌 → `reconfigure_successful`，配置项保持 loaded，实体保留、重连后状态恢复。
- 单元测试（HA 容器 Python 3.14 + paho-mqtt 2.1.0）：
  - `tests/test_core.py`：32 项通过（JWT 过期拦截、控制载荷与抓包逐字段对照、S5 档案、Shadow 解码、控制确认逻辑、离线/模式校验、无操作跳过发送）。
  - `tests/test_expiry.py`：6 项通过（过期抛 `ConfigEntryAuthFailed`、24 小时内触发一次 reauth、远未到期不触发、诊断到期时间、非 JWT 容忍）。
- 小程序包补充验证（2026-12-25 第二轮）：
  - V1MMWX 解密解包（appid `wx96dd1fa5e4b53f8a`），确认登录接口：`GET /applicationApi/authserver/auth/user/terminal/smscode`（`areaCode=86&appKey=AP&phoneNum=...&type=LOG`）与 `POST /applicationApi/authserver/auth/user/terminal/loginByPhone`（`areaCode=86&appKey=AP&phone=...&randomCode=...`），与 `auth.py` 字段逐项一致；登录响应为 `{token, user}`。小程序 UI 只在 `serverType=TEST` 显示手机号登录按钮，但生产云接口本身可访问。
  - 非发送探测（不带令牌/App-Authorization）：空手机号 → `status 1310 The phone number is empty`；无效手机号 → `status 1320 Alibaba Cloud SMS service error`；错误验证码登录 → `status 1011 The verification code is error`。说明接口可达、参数契约正确、无需 App-Authorization；**未触发真实短信发送**。
  - 集成名改为「奥普智能」，品牌图替换为小程序包提取的官方 logo（黑→白 dark 版）。
- 未做/未验证：
  - **没有向真实浴霸发送任何控制指令**（未获得物理控制授权），控制链路仅以抓包载荷对照 + 模拟 Shadow 回报验证。
  - 真实短信发送测试（2026-12-25 11:22，目标为测试账号绑定手机号）：不带 App-Authorization 与带正确 App-Authorization（签名已与 HAR 样本核对一致）各请求一次，均返回 `HTTP 200 status 1320 Alibaba Cloud SMS service error`，未下发验证码；生产云端短信服务疑似未开通/模板异常，未自动重试。界面在 `serverType=PRODUCTION` 隐藏手机登录也与这一现象吻合；目前可用登录方式以抓包令牌/重新配置为主。
  - Q360T5-Pro（10363）档案本次未实测。
  - S5 的 30–42℃ 温度范围借用 T5-Pro 档案；S5 人感场景/普通预约因布局不同未启用。

## 目录结构

```
custom_components/aupu/   集成源码（manifest、config_flow、client、coordinator、各平台、brand）
tests/                    可在 HA 容器内直接运行的校验脚本
token_sync/               奥普令牌自动同步工具（GUI/CLI + MITM 抓包 + integration_patch + _backup）
docs/HAR_ANALYSIS.md      抓包逐项分析
```

## 令牌自动同步工具（`token_sync/`）

按 `yunmao_token_sync` 的形式移植，部署位置：
`token_sync/`（可复制到 HA 所在机器的 `config/Agent文件/tools/aupu_token_sync` 或任意目录运行）。

- 从 Reqable `.reqable` 抓包 / HAR 中提取奥普 JWT（payload 含 `sub`/`jti`/`exp`），在线调用 `family/list2` 校验后，通过 `POST /api/services/aupu/set_token` 写回 HA 并重载集成。
- 支持 `--detect` / `--once` / `--capture` / `--selftest`；图形界面支持定时自动同步（`auto_interval_min`）。
- 一键抓包内置本地 HTTPS MITM 代理（复用 Reqable CA、临时 Windows 系统代理并带看门狗还原），调起 `wx96dd1fa5e4b53f8a` 小程序抓取令牌。
- 工具目录含 `assets/` 小程序官方 logo 图标、`integration_patch/aupu`（与当前集成同步）及 `_backup` 原始文件。
  - 2026-12-25 在测试 HA 上实测：`--detect` 从 HAR 找到 1 个候选令牌且在线校验 `status=0`；`--once --force` 经 `aupu.set_token` 写回并重载成功；`aupu.set_token` 对非法令牌拒绝（HTTP 500 服务校验失败），对有效令牌返回 200，配置项保持 loaded。

## 多设备与筛选（1.2.0 起）

- 旧版（v1）单设备配置项启动时自动迁移为 v2 账号级配置项：`{access_token, device_ids: []}`，`device_ids=[]` 表示加载账号下全部设备。测试环境迁移后自动加载 2 台：主卫「奥普浴霸S5」、客卫「奥普浴霸S52」，每台 19 个启用实体，共 38 个。
- 配置流程：令牌/短信登录后若发现多台设备，进入「选择要加载的设备」多选页（默认全选）；全选存 `device_ids: []`，部分选择存被选中的 `did` 列表。
- 选项流程（集成卡片 → 配置 → 选项）：同样的多选列表，修改后通过更新监听自动重载；被取消勾选设备的实体从实体注册表移除（测试：仅选客卫 → 19 个实体只剩「奥普浴霸S52」；恢复全选 → 38 个实体两台都回来）。
- 重新授权/重新配置/`set_token` 会校验新令牌 `sub` 属于同一账号、且仍能访问已筛选设备；筛选配置保持不变。
- 注意：每台设备各自维护一条 WSS MQTT Shadow 会话；令牌到期前 24 小时的重新授权提示由账号级管理器统一触发一次。

## 许可与致谢

本集成基于 [akachenyyds/aupu-cloud](https://github.com/akachenyyds/aupu-cloud)（MIT License）的协议整理、MQTT Shadow 会话与 `scene_settings` 编解码实现改写，遵循 MIT License（见 [LICENSE](LICENSE)）。与奥普官方、Home Assistant 官方无隶属关系；账号数据与设备标识请勿提交到仓库。
