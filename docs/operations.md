# 本地运行与维护

## 启动与停止

```bash
export BAEPILOT_DATABASE_URL="<你自行配置的 PostgreSQL URL>"
export BAEPILOT_API_TOKEN="<你自行生成的高熵 token>"
uv run --locked baepilot --config config.example.toml init-db
uv run --locked --extra semantic baepilot --config config.example.toml serve
```

不要真的使用上面的说明性占位字符串。初始化命令不需要管理 token 或真实模型凭据；只有 HTTP 服务要求 token。端口默认 8765，可通过 `serve --port 8766` 更改，host 只能是 loopback。使用 Ctrl-C 正常退出；本项目不安装系统服务。

启用混合检索前先[安装本地模型](relationship-memory.md#本地语义检索)。默认 `auto` 缺少模型时仍可启动。通过 `GET /api/v1/status` 的 `data.memory_retrieval` 确认启动模式为 `hybrid` 或 `lexical`。若推理失败或超时，默认只对当次请求回退到关键词检索，日志记录 `semantic_fallback`。

**只允许一个实例和一个 Uvicorn worker。** 同 database/schema 第二实例会报 `database_in_use`，CLI `status` 也需要获得独占实例锁。服务运行时用 HTTP `/api/v1/status`，不要同时开 CLI 仓储。锁由 PostgreSQL session advisory lock 实现，连接关闭自动释放，不存在本地锁文件；不要手动解锁仍在运行的实例。必须使用数据库直连或保持会话的连接方式，不支持 PgBouncer transaction pooling。专用写连接断开后不自动重连继续发送，需排障重启并按 unknown 核对遗留发送。

连接预算为每个实例 1 条专用写连接加至多 `db_read_pool_size` 条只读连接，默认合计最多 5 条。另给备份和运维留出余量。

v1 至 v4 旧库需先停服、备份，再显式执行 `init-db`。详见[长期关系记忆的升级步骤](relationship-memory.md#初始化和升级)。

## 停止开关与人工接管

- 停止全部自动回复：使用全局 runtime-controls 设 stopped。
- 只暂停某账号：提供 channel、account_id 的账号级控制。
- 单会话临时暂停/本人接管：修改会话 mode=paused/handoff。
- Mock 可以模拟本人发言触发接管。外部渠道忽略群聊和已识别的机器人回声，不能可靠感知本人在平台的手动操作，介入前请显式切换为 handoff。

所有修改都带最新 expected_revision；409 时重新读取状态再决定，不循环强行覆盖。控制生效后不再认领新的发送，pending 草稿被取消；已经进入外部网络的调用无法保证撤回，响应的 in_flight 用于提示。在途结果仍必须被记录。

恢复全部相关控制层为 auto；单会话还必须在配置白名单中。恢复**不会补发旧积压**。等待新的入站消息，不要复用旧 event_id 期待它重新执行。

## 看哪里判断成功

1. `POST /api/v1/mock/events` 返回 202：只是持久化接收。
2. 事件 status=handled：生成阶段处理完，不是发送回执。
3. `C/runs`：查看最新运行的状态和错误代码。生成完成后可看角色 trace 和调用次数。被打断的旧轮可显示为 `superseded` 且 `result` 为空。
4. `C/outbox`：查看 pending/sending/sent/failed/unknown 等状态。
5. Mock 下 sent 来自独立模拟收件回执，不是模型自己声称成功。

`GET /healthz` 只说明应用进程可响应。`GET /api/v1/connectors` 显示本地配置。外部账号请按[接入指南](connectors.md)逐个核对订阅、连接、消息和平台回执。

## unknown 的处理

发送超时、异常，或进程在 sending 状态退出，无法判断外部是否已经接收，保守记为 unknown。本会话后续自动发送被阻塞，**不要直接重发**。

先 POST `/api/v1/outbox/{send_id}/reconciliations`，body 为 `{}`，请求 Connector 查询。Mock 只能确认已有回执；缺少回执并不能证明未投递，继续 unknown。实际渠道不支持查询时需要人工在渠道中核实。

仅有明确证据时可由管理者提交 confirmed_status=sent 或 failed。核对写入审计，成功才创建已发送消息并安排记忆；不重新发同一 send_id。核对之后也不补发未知期间消息，等待新消息。无法核实时保持 unknown，必要时保持 handoff。

外部渠道没有天然 exactly-once 保证，sent 也只表示渠道接收，不代表对方已读。

## 任务与恢复

事件、任务、运行和 Outbox 均在 PostgreSQL 中。重启时：

- pending 工作保留；安全的 running 生成/记忆任务重新排队，已有更新任务时以更新任务为准。
- running 运行记录标 interrupted，允许重新生成，但不是 LangGraph 节点级 checkpoint 恢复。
- sending 发送标 unknown，绝不自动当成 failed 重发。
- 草稿过期或 revision 不一致时不能发送。

临时模型或网络错误采用有限指数退避。达到 max_job_attempts 后，仍属于当前 revision 的前台失败转 handoff。**必要上下文超限和前台调用预算耗尽都不重试**。两种情况都记录 failed，仅对仍为当前 revision 且为 auto 的前台会话立即 handoff。超限不会创建 Outbox 或把当前消息确认为 handled。接管会将未处理消息置为 ignored_control。后台 Memory 超限终止该任务，保留旧快照及 memory_version，不撤销 sent、不接管前台。新消息可能创建新任务，调用限制无法约束全会话累计费用。恢复 auto 后仍需新的入站，不补发旧积压。详见 [上下文管理](context.md)。

接收 HTTP 202 仍只代表已入库。后来后台上下文超限不会把先前响应改成 HTTP 413；通过会话状态和 runs 的安全错误码判断处理结果。进程退出期间如遇硬终止，下次启动按持久状态恢复。

## 数据、隐私与备份

数据库保存聊天正文、模型输出、模拟回执和带证据记忆，均可能是敏感内容。连接 URL 含凭据，应从环境/秘密管理提供，不打印到日志。生产使用专用最小权限角色；远程连接配置 TLS 验证，限制网络入口。本地 Compose 只绑定 loopback，但其开发角色不可用于生产。PostgreSQL **不代表已经启用静态加密**；数据库宿主、数据卷、备份和凭据安全由部署者配置。

当前面向合成数据开发，没有自动保留期、逐会话删除/导出、审计脱敏导出或备份轮换功能。**不要在完善授权、保留/删除及备份策略前接入真实私人聊天。** 不是生产隐私合规方案。

备份建议：先全局停止、查看在途与 unknown，再正常停止应用以协调外部投递。用匹配服务端的 PostgreSQL 工具执行 pg_dump（可按专用 schema 导出 custom format），在独立目标用 pg_restore 验证恢复。pg_dump 可生成数据库一致性快照，但不保证与外部消息平台原子一致。凭据通过受保护的 pg_service.conf / .pgpass 等提供，不把含密码 URL 写在命令行或备份名中。备份可能包含全部聊天，应限制权限、加密、设定过期和销毁策略。

清理开发数据时先停止实例并备份，核对实际数据库服务器、库名、schema 和所有权后再由管理员处理。本项目不提供自动删正式 schema/数据库或 Docker volume 的命令。删除 schema/数据库/卷会丢失历史，不要把恢复模式与删库重置混为一谈。

`demo` 只清理它自己创建并标记的临时 PostgreSQL schema，清理前核对标记和 schema owner，不使用配置中的正式业务 schema。硬终止可能留下临时 schema，不应按前缀盲删，需核对所有权与实例状态。

## 日志与常见问题

默认不打印正文、完整模型输入或 token；日志主要为任务/请求标识和错误代码。上下文模块以 INFO 的 `context_prepared` LogRecord 附加字段记录 role、original_chars、final_chars、retained_messages、folded_messages、retained_memories，统计以角色投影后的输入为基线；超限使用 WARNING `context_overflow`，只带大小/计数信息。这些字段可由日志 handler 提取，不新增 API 字段，也不代表 token 或缓存计量。CLI 关闭 HTTP access log，避免 URL 中的会话标识进入常规访问日志。数据库仍保留完整业务数据，不等于数据未持久化。

| 现象 | 检查 |
|---|---|
| api_token_required | 设置高熵 BAEPILOT_API_TOKEN，拒绝示例占位值 |
| 401 / 429 | token 是否一致；是否超过单实例尝试上限 |
| 409 revision_conflict | 重新 GET 会话或 controls 后再操作 |
| queue_full | 排查慢任务/模型，等待或暂停输入；不要盲增上限 |
| 没有自动回复 | 精确白名单、所有 mode、unknown、静默窗口、未来发送间隔 |
| pending 长时间不发 | 是否到 not_before、是否已过 TTL、Worker 是否运行 |
| context_too_large | 必要输入超出字符硬限；该任务不重试。看 runs/会话模式，前台接管后核对配置和记忆体积，不能通过重放旧 event_id 补发 |
| model_budget_exhausted | 剩余调用次数不足以完成本轮。核对 model_max_calls，合并规划的完整深路径用 3 次，含升级和改写最多 6 次。分开规划分别用 4 次和 7 次。不会发送未审核的深路径草稿 |
| incomplete_snapshot | 内部快照不完整，不能确认消息或创建待发送回复；保留运行记录定位，不手工推进 last_processed |
| model_* / invalid_model_output | 看运行错误代码；不能用 Fake 成功掩盖真实服务失败 |
| connector_credentials_missing / invalid_connector_credentials | 按渠道检查 env_prefix 和对应环境变量后重启 |
| duplicate_telegram_secret / duplicate_qq_secret / duplicate_connector_identity | 每个机器人使用独立身份和回调密钥 |
| connector_identity_changed | 旧账号名绑定了其他身份，核对 self_id、工作区或应用 ID，换机器人使用新 account_id |
| invalid_webhook_signature / stale_webhook | 核对平台验签配置、代理转发的原文与请求头、服务器时间 |
| connector_disconnected | 检查出站 HTTPS 或 WebSocket 连通性和平台授权，监听任务会退避重连 |
| database_upgrade_required | 停服并备份，确认库名和 schema 后运行 init-db 升到 v5 |
| relationship_revision_conflict | 重新读取当前记忆及其来源，检查 expected_memory_id 和来源先后顺序 |
| temporary_profile_preference | 该原话包含临时限定。请选用能独立支持长期沟通习惯的明确原话 |
| database_in_use | 使用已运行实例的 API 或先正常停止原实例 |
| database_unavailable / database_error | 核对 PostgreSQL 连接、凭据、权限、TLS 与会话状态；数据库故障需排障恢复，不切换替代存储 |
| unsupported_database_version | 核对目标 schema 和布局版本，不覆盖既有表 |

日志中的异常类名只用于定位；不要为了排障把真实正文、密钥或整个数据库发到外部 issue。
