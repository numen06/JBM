# ntfy 接入 JBM 标准推送

ntfy 是 JBM 的推送渠道，沿用原有收件人解析、消息队列、投递记录与消息中心。
业务调用无需维护 ntfy topic，不使用项目专属主题作为默认收件地址。

## 配置与路由

管理入口：https://feige.hz-aitech.com/jbm/messages/channels （需登录）。
配置类型为 8，填写服务地址、主题前缀、发布 Token、优先级并启用。
线上前缀为 `jbm`，服务为 `https://notify.hz-aitech.com`。

| JBM 收件人 | ntfy topic |
| --- | --- |
| `recUserId = 123` | `jbm-user-123` |
| `recUserIds = [123, 456]` | 分别发往 `jbm-user-123` 与 `jbm-user-456` |
| `recUserId = 0`（线上超级管理员） | `jbm-user-0` |
| 未指定收件人 | 按标准发送入口发送给当前登录用户 |

重复收件人去重；真实用户 0 不会回退为当前用户或被解释成广播。队列消息携带多人列表时也按人拆分。
消息中的 `topic` 覆盖被拒绝，避免绕过 JBM 收件人路由。主题前缀可在渠道配置中调整。

## 标准发送

沿用 `POST /push/pushMessage/sendPushMsg` 或 `POST /push/pushTest/send`，网关基础路径按环境添加：

```json
{
  "pushWay": "ntfy",
  "recUserIds": [123, 456],
  "title": "运行通知",
  "content": "任务已完成",
  "showInMessageCenter": true
}
```

现有发送测试页面可以选择 ntfy，收件人仍从 JBM 用户池选择。
`POST /push/notification/send/ntfy` 同样使用标准收件人路由，可通过 `syncDelivery: true`
获取即时发送结果；默认使用 RabbitMQ。`ntfyConfigId` 可选，用于选择已启用渠道配置。
`priority` 可按消息覆盖。

每个收件人分别记录成功或失败、ntfy 消息 ID、主题和回执状态。
多人发送中有失败时，总结果不会标为全部成功。
`sent` 表示 ntfy 已接收，不代表手机已展示或用户已读。

## 订阅权限

手机可以通过 WSS 订阅自己的用户主题。群发使用标准 `recUserIds` 收件人列表，不保留特殊广播用户 ID。
HTTPS 发布与 WSS 订阅互不冲突，手机中的服务器地址仍填写 HTTPS 地址。

JBM 收件人负责发送路由，ntfy 账号 ACL 负责读取权限。个人 topic 名称本身不是密码。
ntfy 账号需授予对应个人主题的只读权限；不要为普通用户开放 `jbm-user-*` 读取权限，
也不要共享管理员账号。本次未自动创建或同步 JBM 用户对应的 ntfy 登录账号。

发布 Token 仅用于写入，不能订阅。管理 API 返回 Token 掩码，原样保存会保留真实值。
发布账号应具有 `<前缀>-user-*` 的写权限。

## 数据库与验证

旧 MySQL 消息表必须有 `extend_data` 或 `extend` 字段以保存回执。
两者都不存在时，执行 `migrations/20260913_ntfy_delivery_details.sql` 并重启 Push。
迁移仅增加可空字段，应用回滚时保留字段即可。

运行 `.venv/Scripts/python.exe -m pytest push/tests/test_ntfy.py push/tests/test_push_compat.py -q`。
2026-09-13 修正版：33 项后端测试通过，JBM 和飞鸽前端构建通过。
线上验证标准发送入口 → RabbitMQ → Push 消费者 → 独立用户 topic 的 WSS 接收和消息记录。
后续核对真实账号发现超级管理员 ID 为 0，现已修正为 `jbm-user-0`，不能将其当作广播。
旧版 `dangxiao-alerts` 默认主题已从 JBM 配置移除。

## Android 后台接收

APP 登录后使用平台现有的 `/jbm-api/push/ws`。允许系统通知并开启消息中心的「后台消息提醒」后，Android 前台服务维护一条 WSS 连接，通知栏显示连接状态。关闭开关后保留站内消息。手动强行停止、系统杀进程和设备重启后需要重新打开 APP。投递验收要核对系统通知，不能只看发送接口返回的 sent。

订阅端默认关闭。下面是 DEBUG 的 JBM Push 服务配置，和 8 号发布渠道使用同一服务地址和主题前缀。

```yaml
jbm:
  push:
    ntfy-reader:
      enabled: true
      server-url: https://notify.hz-aitech.com
      topic-prefix: feige-debug
      token-file: /run/ntfy/reader
```

- DEBUG 的只读卷 `feige-debug-jbm-ntfy-reader` 挂载到 `/run/ntfy:ro`。重新创建容器时保留挂载和上述配置。使用部署环境的密钥管理工具轮换，令牌只对运行用户可读。
- DEBUG 的订阅和发布账号分别只读、只写 `feige-debug-user-*`。正式环境使用独立账号和前缀，禁止把读令牌放入渠道、APP、镜像或仓库。
- STOMP CONNECT 复用用户会话。SUBSCRIBE 的 `x-ntfy:1` 请求接入 ntfy，服务端按已认证用户 ID 确定唯一主题。短时重连允许 `x-ntfy-gap` 指定最多 120 秒的补收时间。退订、会话失效或连接关闭时取消订阅。
- 原有站内消息仍走 JBM。ntfy 渠道消息使用返回的消息 ID 对实时流和站内记录去重。直接向 ntfy 发送的内容不会自行生成 JBM 站内记录。
- 当前每个启用的连接占一个上游订阅。放量前核对 ntfy 对同一来源的订阅上限及反向代理的流式响应设置。上游异常时保留原 JBM 推送，按退避间隔恢复订阅。
- 回归时分别核对前台、退到桌面、熄屏、划掉任务、断网恢复、切换用户和退出。比对渠道回执的 messageId、STOMP 的 ntfy 消息 ID 和 Android 系统通知标签。禁用后台提醒后，后台收到的消息应只进入消息中心。

### 应用隔离

多应用部署配置 `jbm.push.app-routes` 或服务变量 `JBM_PUSH_APP_ROUTES`（JSON 对象）。键为该环境的应用 ID 字符串。每个值含 `client`（租户告警使用的应用客户端）、唯一的 `topic-prefix` 和可选的 `reader`（结构同上述 ntfy-reader）。订阅账号只读本应用前缀，8 号发布渠道只写本应用前缀。不同应用不得复用前缀。启用后不再使用全局订阅配置。

HTTP 和 WebSocket 使用已认证的应用 ID。客户端提交的 deliveryApp 由服务端覆盖。新消息的实时投递、列表、未读、标记和删除按应用和用户过滤。同一应用的不同终端共享已读状态。历史无归属记录继续按原收件人可见，不自动改写或重新推送。未指定应用的旧渠道作业仍走原渠道。
