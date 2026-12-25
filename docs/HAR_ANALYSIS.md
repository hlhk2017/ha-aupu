# 抓包分析：奥普智能小程序（2026-12-25）

抓包文件：`capture.har`（210 条，其中 AUPU 相关 27 条 + 23 条 `aupu-file` 图片）。抓包时间 2026-12-25 10:41–10:42（Asia/Shanghai），操作者：前进到设备页、开关照明/小夜灯/外接灯、切换运行模式、查询家庭/设备列表。**没有登录、没有刷新令牌、没有抓包到 MQTT WebSocket 帧**。

## 1. 域名与请求分布

- `cn-north-1-prod.aupu.net:17606`：业务接口（HTTPS）
  - `POST /iotservice/api/iot/wss/getWssToken`（`{}`）
  - `GET /iotservice/api/iot/family/list2`
  - `GET /iotservice/api/iot/room/and/device/list?id=<familyId>`
  - `GET /authserver/auth/user/terminal/info`
  - `POST /appapi/iot/control`（16 次）
  - `POST /appapi/app/EventTracking`
- `aii5h05kuofsj.ats.iot.cn-north-1.amazonaws.com.cn`：AWS IoT（MQTT over WSS 握手，1 条 HTTP 记录）
- `aupu-file.xjiangiot.com` / `aupu-file.obs...myhuaweicloud.com`：产品图/资源

## 2. 请求头

```
Authorization: Bearer <JWT>            # len 230，HS512，payload: {jti, sub, auth, exp}
App-Authorization: Credential=<appId>/1.0.0/<unix秒>,Signature=<base64(hex字符串)>
User-Agent: ... MicroMessenger/7.0.20 ... wx96dd1fa5e4b53f8a
Referer: https://servicewechat.com/wx96dd1fa5e4b53f8a/30/page-frame.html
Content-Type: application/json
```

JWT：`exp = 1799030460`，签发约 `1798166487`（2026-12-25 10:41:27 +08），有效期约 10 天；`sub` 为账号用户名，`jti` 与 `/authserver/auth/user/terminal/info` 返回的 `userUuid` 一致。

App-Authorization 的 Credential 时间戳与请求同秒变化，属于每请求签名。**实测**：只带 `Authorization: Bearer`、不带 App-Authorization，`family/list2`、`room/and/device/list`、`getWssToken`、`authserver/.../info` 与 MQTT 连接全部成功，所以集成不实现/不内置该签名（没有签名密钥，也避免拷贝厂商密钥）。

## 3. 业务接口

统一响应：`{"version":1,"status":0,"msg":"OK","timestamp":...,"result":{...},"ok":true}`；`status != 0` 为业务错误，401/403 或含 token/未登录/认证提示时按认证失败处理。

### 家庭与设备

`family/list2` → `result.list[].family {id,name,...}, identity, device, room`。抓包账户有两个家庭：一个 0 台设备、一个 2 台设备。

`room/and/device/list?id=<familyId>` → `result.device[]`：
- `did=<did1>, pid=10412, productName=奥普浴霸S5, deviceName=奥普浴霸S5, sn=<sn1>, moduleVersion=29, status=4, roomId=<room1>（主卫）`
- `did=<did2>, pid=10412, productName=奥普浴霸S5, deviceName=奥普浴霸S52, sn=<sn2>, moduleVersion=29, status=4, roomId=<room2>（客卫）`

`result.room[]` 提供房间名映射。`status=4` 为在线（沿用 aupu-cloud 的校准：4 在线、5 离线，其他未知）。

### 状态通道凭据

`POST /iotservice/api/iot/wss/getWssToken` 返回 `result` 三字段：
`x-amz-customauthorizer-name`、`x-amz-customauthorizer-signature`、`tokenKeyName`。

MQTT 连接方式（只读实测验证）：`transport=websockets`，`tls`，`ws path=/mqtt`，把三个字段作为 WebSocket headers；订阅 `$aws/things/<did>/shadow/get/accepted`、`/get/rejected`、`/update/documents`，发布 `$aws/things/<did>/shadow/get` `{"clientToken": "..."}` 即可拿到完整 Shadow 文档（`state.reported/desired`、`metadata` 含每字段时间戳、`version`）。

### 控制

`POST /appapi/iot/control`：

```json
{"did":100000001,"tag":"propertiesTag","topicName":"$aws/things/100000001/shadow/update",
 "sendBody":{"state":{"desired":{"100000001":{"3":{"properties":{"2":0}}}}}}}
```

抓包中 16 次控制（同一台 `100000001`）与去重后的功能点：

| function/prop | 抓到的值 | 含义（结合 Shadow 与 aupu-cloud 档案） |
| --- | --- | --- |
| `2/1` | true / false | 照明 |
| `3/2` | 0, 2, 18, 7, 4 | 运行功能：关闭 / 吹风 / AI恒温暖 / 换气 / 恒温干燥 |
| `6/3` | true / false | 外接灯光 |
| `6/4` | true / false | 小夜灯 |

控制接口响应 `result: null, ok: true` 只代表云端接受，实际执行要看 Shadow 回报。

## 4. S5（pid 10412）只读 Shadow 实测字段

通过对 `100000001` 做只读 Shadow 查询（未发控制），`reported`（按功能号）包含：

- `2/1` bool：照明
- `3/1` int、`3/2` int（0=关闭）、`3/3` int（35，设定温度）
- `4/1` int（25，设备温度）
- `5/1` int、`5/2` int（5，吹风风速）
- `6/*`：`3` bool（外接灯）、`4` bool（小夜灯）、`5` int（1，换气档位）、`6` 字符串（人感场景）、`7` int（50，感应灵敏度/距离）、`9` bool（假日模式）、`10` 字符串（预约暖房）、`11` 字符串（普通预约）、`12` bool（无人待机）、`14` 字符串（感应夜灯）、`23` int（0/1，人体感应）、`15/16/...` 等其他字段

用 aupu-cloud 的 `scene_settings` 解码器测试：

- `6/10`（预约暖房）：可解码 → 18 预约、07:00、不重复、35℃、60 分钟
- `6/14`（感应夜灯）：可解码 → 关闭、18:00–06:00、人离 30 秒关、每天
- `6/7`（感应参数）：可解码 → 灵敏度 低、距离 2 米
- `6/11`（普通预约）：**布局不符**（S5 为 32 字节，T5-Pro 解码器要求 49 字节）→ S5 不提供
- `6/6`（人感场景）：**布局不符**（74 个十六进制字符，T5-Pro 解码器要求 146 字符）→ S5 不提供
- `6/23`（人体感应）与 T5-Pro 同名字段类型一致（int 0/1）

结论：S5 与 T5-Pro 共享大部分属性号，但 `6/6`、`6/11` 自定义 blob 布局不同；S5 档案只开放已实证/可安全解码的实体。

## 5. 令牌与刷新结论

- 抓包期间（约 1 分钟）只使用同一枚 JWT，无刷新请求；JWT 有效期约 10 天。
- 没看到 refresh-token 接口；aupu-cloud 项目的调查也得出同样结论。因此集成不做伪刷新：到期前 24 小时触发 HA reauth 提示，到期或被拒后进入重新授权（短信 / 新令牌）。
- `getWssToken` 返回的 AWS 自定义授权头与账号令牌相关，每次建立 MQTT 会话重新获取即可，不在配置项里缓存。

## 5.1 小程序包补充（wx96dd1fa5e4b53f8a v30）

- 包为 PC 微信 V1MMWX 加密：`PBKDF2-HMAC-SHA1(appid, "saltiest", 1000, 32)` 派生 AES-256-CBC key，固定 IV `the iv: 16 bytes`，魔数后前 1024 字节 AES（取 1023 字节），其余按 `ord(appid[-2])` 单字节 XOR；解出标准 `0xBE` wxapkg 后按 4 字节文件名长度索引解包。
- `app-config.json` 的 `appName.default = "奥普智能"`（因此集成改名奥普智能）；logo 在 `assets/images/img_logo.png`（横版）与 `img_logo_col.png`（竖版），均为 RGBA 黑色透明底。
- 登录模块 81120：`smscode` GET（`areaCode: 86, appKey: "AP", phoneNum, type: "LOG"`）、`loginByPhone` POST（`areaCode: 86, appKey: "AP", phone, randomCode`）、`wx-quick-login` POST（`code, jsCode, appKey: AP_PROD/AP_TEST`）、`authserver/auth/user/terminal/info`、`updateinfo`、`cancel`。
- 登录页逻辑：`serverType=PRODUCTION` 时只展示微信一键登录（`getPhoneNumber` 拿到的 code + `wx.login` jsCode），手机号登录入口只在 `serverType=TEST` 时渲染；但生产云端接口用同样的路径/字段可直接调用（参考项目与本次非发送探测均确认）。
- 请求层（模块 91721/42576）：业务请求默认带 `App-Authorization: Credential=<appKey>/1.0.0/<ts>,Signature=<base64(hex(HMAC_SHA256("appKey=...&sdkversion=1.0.0&apptype=android&timestamp=...", key)))>`；`Authorization` 仅在已有 token 时添加。集成不内置该签名密钥（Bearer 已实测够用）。
- 代理/一键登录：`wx-quick-login` 依赖微信 `getPhoneNumber` 一次性 code 与 `wx.login` jsCode，HA 端无法伪造，因此不实现。
- 实测非发送探测（无 token / 无 App-Authorization）：`smscode` 空号 → `status 1310 The phone number is empty`；非法号 → `status 1320 Alibaba Cloud SMS service error`；`loginByPhone` 空参 → HTTP 400；错误验证码 → `status 1011 The verification code is error`。真实短信发送与验证码兑换待主人确认后测试。

## 6. 与 aupu-cloud 项目的对照

| 方面 | aupu-cloud | 本集成（aupu） |
| --- | --- | --- |
| 目标产品 | Q360T5-Pro（10363） | S5/S52（10412）为主，兼容 10363 |
| 登录 | 短信验证码（/applicationApi/...）+ 已有令牌 | 相同（字段与小程序包逐项核对，接口可达，真实短信待确认） |
| 传输 | REST 控制 + 云 MQTT Shadow，或缓存 MQTT 凭据 + 局域网 ICMP/ARP 核验 | REST 控制 + 云 MQTT Shadow（S5 抓包无局域网信息，不需要 ICMP/ARP） |
| 令牌更新 | 无 refresh，reauth 重新登录/新令牌 | 相同，并新增 JWT `exp` 诊断传感器、到期前 24 小时主动触发 reauth、每次重连刷新 WSS 凭据 |
| 品牌图 | 无 | `brand/` 8 张 PNG |
| S5 特化 | 不支持（过滤 10363 以外的 pid） | 支持 10412，按产品档案裁剪实体 |
