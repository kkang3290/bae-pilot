# 聊天渠道接入

BaePilot 支持本地 Mock 和下表 13 个渠道的一对一文本收发。使用机器人、企业应用或专业账号的授权接口。个人微信和 QQ 的好友列表、私人收件箱及客户端历史都不在接入范围内。当前验收使用合成事件、模拟平台网络和真实 PostgreSQL，尚未使用真实账号做端到端联调。

## 从一个测试会话开始

1. 在平台创建应用或机器人，开通接收私信和回复文本的权限。用有授权的测试账号取得下表的 ID。可以从平台的事件调试器、测试回调或授权结果中核对字段。不要使用昵称。服务会忽略白名单外的消息，无法通过管理 API 枚举陌生人。
2. 将 [配置模板](../examples/connectors.toml) 复制到 Git 忽略的 `.runtime/connectors.toml`。保留需要的账号与会话，取消对应注释，填入真实 ID。示例仅选中 Telegram。若同时保留 Mock，追加 [默认配置](../config.example.toml) 中的两段 Mock 表。全局选项写在第一段 `[[accounts]]` 之前。
3. 设置 `BAEPILOT_DATABASE_URL`、高熵的 `BAEPILOT_API_TOKEN` 和账号环境变量，见 [.env.example](../.env.example)。使用终端环境或密钥管理服务，程序不会自动加载 `.env`。凭据变更后重启。不要把密钥写进 TOML、回调路径或日志。
4. 旧数据库先停服并备份。确认 URL 和 schema 后，从项目根目录初始化或升级到 v5，再用单进程启动服务。

```bash
uv sync --locked
uv run --locked baepilot --config .runtime/connectors.toml init-db
uv run --locked baepilot --config .runtime/connectors.toml serve
```

5. 根据下表订阅事件或使用出站连接。用本机管理 API 查看注册结果。每个外部账号有独立的 `account_id` 和 `transport`。`available=true` 表示本地已加载，平台授权、连通性和收发权限仍需实测。`not_configured` 表示未启用。

```bash
BASE=http://127.0.0.1:8765
curl -fsS -H "Authorization: Bearer $BAEPILOT_API_TOKEN" "$BASE/api/v1/connectors"
```

6. 初次接入保持 `mode = "paused"`。从测试账号发一条新私信，先在本机核对会话与消息。以下路径对应模板里的示例 ID，需换成自己的值。

```bash
C="$BASE/api/v1/channels/telegram/accounts/work/conversations/257"
curl -fsS -H "Authorization: Bearer $BAEPILOT_API_TOKEN" "$C"
curl -fsS -H "Authorization: Bearer $BAEPILOT_API_TOKEN" "$C/messages"
```

确认可以向该测试账号发消息后，按[会话控制](api.md)用最新 `revision` 将模式改为 `auto`。再发一条新私信，查看 `$C/outbox` 并在平台核对收件结果。**Fake 只模拟模型，启用外部渠道后会真实投递。** TOML 的模式只在首次建会话时生效。已有会话的模式保存在数据库，恢复不会补发暂停期间的消息。

## 平台参数

`channel` 使用下表小写名称。`account_id` 是本地账号名，`self_id` 是平台身份，`conversation_id` 是本地白名单和回复目标使用的 ID。三个 ID 都需按字符串填写，允许 1–128 个英文字母、数字及 `_ . : @ -`，避免单独使用 `.` 或 `..`。`env_prefix` 以大写字母开头，可包含大写字母、数字和下划线，最长 64 位。下表列出后缀，如 `BP_TG` 加 `TOKEN` 对应 `BP_TG_TOKEN`。

| 渠道与协议参考 | self_id | conversation_id | 环境变量后缀及含义 | 接收方式 |
|---|---|---|---|---|
| [微信 iLink](https://github.com/Tencent/openclaw-weixin/blob/main/docs/protocol.md) `wechat` | `ilink_bot_id` | `from_user_id` | `TOKEN` 为已授权的 bot_token | 长轮询 |
| [企业微信](https://developer.work.weixin.qq.com/document/path/90236) `wecom` | CorpID | 成员 UserID，即 FromUserName | `SECRET` 应用 Secret，`VERIFY_TOKEN` 回调 Token，`AES_KEY` 43 位 EncodingAESKey，`AGENT_ID` 数字 AgentId | 加密 XML 回调 |
| [QQ 机器人](https://github.com/tencent-connect/bot-docs/blob/main/docs/develop/api-v2/dev-prepare/interface-framework/event-emit.md) `qq` | AppID | `author.user_openid` | `SECRET` 为 ClientSecret | C2C_MESSAGE_CREATE 回调 |
| [飞书](https://open.feishu.cn/document/server-docs/im-v1/message/events/receive) `feishu` | App ID | 单聊 `chat_id` | `SECRET` 为 App Secret，`VERIFY_TOKEN`、`ENCRYPT_KEY` 为事件订阅配置 | 加密 v2 回调 |
| [Lark](https://open.larksuite.com/document/server-docs/im-v1/message/events/receive) `lark` | App ID | 单聊 `chat_id` | `SECRET`、`VERIFY_TOKEN`、`ENCRYPT_KEY`，同飞书 | 加密 v2 回调 |
| [钉钉](https://github.com/open-dingtalk/dingtalk-stream-sdk-python) `dingtalk` | 企业内部机器人 AppKey，需与 robotCode 一致 | `senderStaffId` | `SECRET` 为 AppSecret | Stream |
| [Telegram](https://core.telegram.org/bots/api#setwebhook) `telegram` | Bot Token 冒号前的数字 | 私聊 `chat.id` | `TOKEN` 为 Bot Token，`SECRET` 为自设随机 secret_token | Webhook |
| [Discord](https://docs.discord.com/developers/events/gateway) `discord` | 机器人用户 ID | DM 的 `channel_id` | `TOKEN` 为 Bot Token 原文 | Gateway |
| [Slack](https://docs.slack.dev/reference/events/message.im/) `slack` | Bot User ID | DM 的 `channel`，通常以 D 开头 | `TOKEN` 为 Bot OAuth Token，`SECRET` 为 Signing Secret，`TEAM_ID` 为工作区 ID | Events API |
| [LINE](https://developers.line.biz/en/docs/messaging-api/verify-webhook-signature/) `line` | 机器人 `destination` | `source.userId` | `TOKEN` 为 Channel Access Token，`SECRET` 为 Channel Secret | Messaging API 回调 |
| [WhatsApp Business](https://developers.facebook.com/documentation/business-messaging/whatsapp/overview) `whatsapp` | `phone_number_id` | `messages[].from` | `TOKEN` 为 Cloud API 访问令牌，`SECRET` 为 App Secret，`VERIFY_TOKEN` 为自设验证串 | Meta 回调 |
| [Messenger](https://developers.facebook.com/docs/graph-api/reference/page/messages) `messenger` | Page ID | `sender.id`，即 PSID | `TOKEN` 为 Page Access Token，`SECRET`、`VERIFY_TOKEN` 同上 | Meta 回调 |
| [Instagram](https://developers.facebook.com/docs/graph-api/webhooks/reference/instagram/) `instagram` | 专业账号 ID | `sender.id`，即 IGSID | `TOKEN` 为 Instagram Login 访问令牌，`SECRET`、`VERIFY_TOKEN` 同上 | Meta 回调 |

每个账号独立配置 `env_prefix`，Telegram 和 QQ 的每个机器人都要使用各自的 `SECRET`。本地 `(channel, account_id)` 首次绑定后会保留平台身份，包括企业微信 AgentId 和 Slack 工作区。换机器人或工作区时使用新的 `account_id`，避免继承旧聊天和待发任务。原身份可以轮换凭据。同一账号添加会话只需追加 `[[conversations]]`，不重复声明账号。不同渠道的联系人和记忆各自独立。

## 平台侧设置

### 仅需出站网络的渠道

`serve` 会自动启动这些账号的监听任务。断线后退避重连。不要同时让多个进程消费同一机器人。单独的 `demo`、`init-db`、`status` 不会启动监听。

- 微信使用已有 iLink 授权，服务地址固定为 `https://ilinkai.weixin.qq.com`。按[腾讯的绑定流程](https://github.com/Tencent/openclaw-weixin/blob/main/docs/protocol.md)取得 ID 和令牌，本项目不提供扫码登录。每批处理成功后才更新游标。回复需有原消息的 context_token，换令牌后旧上下文将无法解密。平台返回 -14 时暂停轮询一小时，请核对授权。
- 钉钉选择企业内部应用的机器人 Stream 模式，订阅 `/v1.0/im/bot/messages/get`，开通机器人单聊发送权限。通过员工 ID 发送 `sampleText`。
- Discord 使用机器人 Gateway，订阅 DIRECT_MESSAGES，校验 READY 身份。仅接收私信，通过[频道消息接口](https://docs.discord.com/developers/resources/message)回复，关闭自动提及。进程内可尝试恢复 Gateway 会话，重启不回放历史。

### 需要 HTTPS 回调的渠道

在受控反向代理上**只转发所启用账号的精确路径** `/webhooks/v1/{channel}/{account_id}`，例如 `https://bot.example.org/webhooks/v1/telegram/work`。上游保持 `127.0.0.1:8765`。不要公开 `/api/v1`、`/healthz` 或整个端口。保留原始请求体、查询串和签名头，在代理设置限流与超时，关闭请求体、查询串和凭据日志。正文上限 65,536 字节。保持服务器时钟同步。平台回调使用各自的签名或密钥，禁止向平台提供管理 token。

- 企业微信自建应用配置接收消息 URL、Token、EncodingAESKey，允许 GET 验证及 POST 加密 XML。确认可见范围和可信 IP，按成员 ID 发送应用消息，单条最多 2048 UTF-8 字节。
- QQ 机器人配置 Webhook 与单聊事件，保留 X-Bot-Appid、X-Signature-Timestamp 和 X-Signature-Ed25519。按照[腾讯 SDK](https://github.com/tencent-connect/botgo/blob/master/interaction/webhook/webhook.go)对地址验证、心跳和消息回调验签，按[原消息 ID 被动回复](https://github.com/tencent-connect/bot-docs/blob/main/docs/develop/api-v2/server-inter/message/send-receive/send.md)，受平台回复时限约束。
- 飞书和 Lark 使用企业自建应用，开启机器人、加密策略、单聊消息读取和[发送权限](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/create)，订阅 `im.message.receive_v1`。保留 X-Lark 系列请求头。两者使用各自的 API 域名。
- Telegram 通过 Bot API 的 `setWebhook` 设置 URL、`allowed_updates=["message"]` 和与 `SECRET` 一致的 `secret_token`，保留 X-Telegram-Bot-Api-Secret-Token。不要同时运行 getUpdates。
- Slack 安装应用，启用 Bot Events 的 `message.im`，授予 `im:history` 和 `chat:write`。保留[验签](https://docs.slack.dev/authentication/verifying-requests-from-slack/)所需的时间戳和签名，URL 验证同样需要签名。
- LINE 启用 Webhook，保留 X-Line-Signature。回复使用[推送接口](https://developers.line.biz/en/reference/messaging-api/#send-push-message)，受推送权限和额度限制。检查平台内置自动回复，避免重复发送。
- Meta 允许 GET 的 [Webhook 地址验证](https://developers.facebook.com/docs/graph-api/webhooks/getting-started)和 POST 的 X-Hub-Signature-256 验签。按产品订阅对应对象的 `messages`。当前发送使用 Graph API v25.0，Instagram 使用 `graph.instagram.com`。需自行开通业务权限并满足平台消息窗口。本项目不发送模板消息，也不自动注册或续订 Webhook。

## 投递、接管和排查

各平台共用全局发送容量 `max_parallel_sends`，并分别使用 [channel_limits](configuration.md#平台发送限额)。同一平台的不同账号共用该平台的限额。平台实际配额由账号和接口决定，请结合所用平台配置。等待期间消息仍可被新消息替代、暂停取消或到期取消。

- 仅处理白名单内的私聊。外部群聊、已识别的机器人回声和无关事件会被过滤。已接收的空白、超出 4000 字符或不支持的消息转为 `unsupported`，交给人工处理。不会下载附件。机器人通道无法可靠检测本人在其他客户端手动发言，人工接手前请用[管理 API](api.md)切为 `handoff`。
- 同一会话内按平台事件 ID 去重。超长或含特殊字符的消息 ID 用 SHA-256 映射。聊天内容仍会保存在 PostgreSQL，启用外部模型时上下文会发往相应服务。请先确认授权及[备份与保留策略](operations.md)。
- 只有调度器可以发消息，发送前重新校验白名单、模式、修订号和有效期。平台明确接收为 `sent`，不保证已读。明确拒绝为 `failed`。超时、HTTP 409 冲突、服务端异常或缺少可信成功回执为 `unknown`，阻塞该会话后续自动发送，不自动重发。
- 外部渠道均未实现按本地 send_id 查询回执。人工在平台核实后，向 `POST /api/v1/outbox/{send_id}/reconciliations` 提交 `{"confirmed_status":"sent"}` 或 `{"confirmed_status":"failed"}`。无法确认时保持 unknown，详见[核对流程](api.md#未知投递核对)。
- 本地 Mock 仍通过带管理凭据的 `POST /api/v1/mock/events` 注入[合成事件](../examples/message.json)。可模拟本人接管、校验机器人回声及查询独立回执，禁止用这个入口向真实渠道注入事件。
