# BaePilot

[简体中文](README.md) · **English**

**A local-first framework for emotionally aware conversation agents.**

Less guessing. More understanding.

BaePilot uses LangGraph to coordinate how the agent interprets a conversation, chooses a communication strategy, drafts a reply, and reviews it. A background task updates memory. In automatic mode, the agent replies in authorized conversations without waiting for approval on each message.

> **The default setup uses the Mock connector, the Fake model provider, and PostgreSQL.** You can enable [13 external chat platforms](docs/connectors.md) per account for one-to-one text messaging through bots and business apps. Tests use synthetic messages and simulated platform connections. Keep private conversations out of demos and tests.

## Quick start

You need Python 3.11 or later and a reachable **PostgreSQL 16** database. **Python 3.14 is recommended.** The tested environment is macOS on Apple silicon with Python 3.14.10. Some binary dependencies were unavailable for Python 3.15 in that environment. Other combinations of Python, operating system, and PostgreSQL major version remain unverified.

The initial installation requires internet access. The default Fake and Mock setup needs no model API key and contacts no external model or messaging service. It still connects to PostgreSQL.

Install **uv 0.13.9** using the [uv installation guide](https://docs.astral.sh/uv/getting-started/installation/). The project pins this version of uv. The `.python-version` file selects Python 3.14.10. uv manages the project's `.venv` and can download the selected interpreter while leaving your system Python in place.

```bash
uv sync --locked --all-extras
```

If you use Docker Compose, you can start a database **for development and testing with synthetic data only**. Generate the password on first use and keep it for subsequent starts with the same volume.

```bash
export BAEPILOT_POSTGRES_PASSWORD="$(uv run --locked python -c 'import secrets; print(secrets.token_hex(24))')"
# If port 5432 is in use, run export BAEPILOT_POSTGRES_PORT=55432 first
export BAEPILOT_POSTGRES_PORT="${BAEPILOT_POSTGRES_PORT:-5432}"
docker compose up -d --wait postgres
export BAEPILOT_DATABASE_URL="postgresql://baepilot:${BAEPILOT_POSTGRES_PASSWORD}@127.0.0.1:${BAEPILOT_POSTGRES_PORT}/baepilot"
uv run --locked baepilot demo
```

To use an existing development database, set `BAEPILOT_DATABASE_URL` to its connection URL. The database and role must already exist, and the role needs permission to create schemas.

The Compose service listens only on loopback and uses a persistent volume. Stop it with `docker compose stop postgres`. Changing the password environment variable leaves the password in an existing volume unchanged. Avoid deleting the volume and keep the example superuser out of production.

The project declares its dependencies in `pyproject.toml` and uses `uv.lock` as its only lockfile. The `dev` group contains development tools. The Anthropic SDK and local semantic search dependencies are optional. Installing `--all-extras` includes the dependencies for the full test suite without calling a model or downloading the retrieval model files. Use `uv add` and `uv remove` to manage dependencies and `uv run --locked` to run commands. Let uv maintain the lockfile. See the [development guide](docs/development.md) for the build policy. Redis is unnecessary.

The `demo` command creates a temporary PostgreSQL schema and uses synthetic messages to check automatic replies, complex conversations, duplicate events, human takeover, and reconciliation of uncertain deliveries. It verifies the schema's ownership marker before cleaning up. It reads only the database URL, ignores external model settings, and leaves the application schema untouched. If PostgreSQL is unavailable, the demo fails.

## Connect a chat platform

- WeChat iLink, WeCom, QQ Bot, Feishu, Lark, and DingTalk.
- Telegram, Discord, Slack, LINE, WhatsApp Business, Messenger, and Instagram professional accounts.

Choose a platform in the [account template](examples/connectors.toml). Follow the [connector guide](docs/connectors.md) to set credentials and allowlist specific conversations. WeChat iLink, DingTalk, and Discord use outbound connections. The other platforms require HTTPS webhooks.

The [default configuration](config.example.toml) enables only Mock. For an external account, start in `paused` mode and verify the test conversation first. **Switching to `auto` can send real messages even with the Fake provider.**

## Long-term relationship memory

BaePilot stores a recent snapshot and a separate history for each conversation. That history can include shared experiences, individual preferences, commitments, and feelings each person explicitly expressed. When you ask about the past, the agent can compare earlier and later statements or retrieve shared experiences in chronological order.

The [relationship timeline](docs/relationship-memory.md#关系时间线) shows dates, speakers, and original wording. Models can miss or misinterpret details. Use the management API to check, add, or correct memories.

**Upgrading an existing database?** Stop the service and back up the database before running `init-db` below. Upgrades from v1 through v4 to v5 preserve existing data without reanalyzing past conversations. New schemas start at v5. See [memory design, offline examples, and manual edits](docs/relationship-memory.md).

### Dynamic relationship profiles

The agent distinguishes recurring preferences from one-time requests. For example, someone who usually wants you to listen first might explicitly ask for advice today. The agent can honor that request for this turn and still remember the usual preference for next time.

Profiles use stored preferences and messages from both participants. They retain the original evidence, versions, corrections, and retractions. Building a profile requires no additional migration or model call. See [profile design, queries, and offline examples](docs/relationship-profile.md).

### Writing style and response patterns

The agent can learn from messages you wrote manually in the same conversation. It uses the other person's preceding messages to learn how you respond to jokes, offer comfort, or help someone make a decision. For instance, you might usually ask what matters most to them, or you might compare the trade-offs and suggest a small experiment. Recent habits carry more weight. Learning runs locally without additional model calls.

Run the following command from the repository root to see how two different chat histories affect replies to the same message, roughly “I slept in again, haha.” The preview also covers hurt feelings and difficult choices. It uses synthetic data and the Fake provider, requires no database, and sends no messages.

```bash
uv run --locked python examples/style_preview.py
```

Use the [sample conversation](examples/style_history.json) to prepare your own history, then [preview it locally and enable learning per conversation](docs/writing-style.md). You can also learn solely from messages the service receives, inspect the results, turn learning off, or choose a starting message.

### Local semantic search

The optional Chinese retrieval model can match different ways of describing the same event, such as “our first outing” and “our first trip.” Run this command once from the repository root to download and verify the model, approximately 24 MB. Setup reads no conversations and requires neither a database nor a model API key.

```bash
uv run --locked --extra semantic baepilot --config config.example.toml setup-semantic
```

Start the service with `--extra semantic` or `--all-extras`. The default `auto` mode combines local vector search with keyword search when the files and dependencies are available. Otherwise it uses keyword search. Neither the service nor the tests download the model automatically. See [retrieval modes and limitations](docs/relationship-memory.md#本地语义检索).

## Start the local API

Keep PostgreSQL running and leave `BAEPILOT_DATABASE_URL` set in the current shell.

```bash
export BAEPILOT_API_TOKEN="$(uv run --locked python -c 'import secrets; print(secrets.token_urlsafe(32))')"
uv run --locked baepilot --config config.example.toml init-db
uv run --locked --extra semantic baepilot --config config.example.toml serve
```

The API listens on `127.0.0.1:8765` by default. Run a single process with one Uvicorn worker. The default application schema is `baepilot`. Set `BAEPILOT_DATABASE_SCHEMA` to override it.

Management and data endpoints require a bearer token. The health check at `/healthz` is public on the local listener. The application reads environment variables and does not load `.env` automatically. Use `.env.example` as a template. Docker Compose has its own rules for loading `.env`.

In another terminal, set `BAEPILOT_API_TOKEN` to the same value as the server, then submit the sample message and inspect the outbox.

```bash
curl -i -sS -X POST http://127.0.0.1:8765/api/v1/mock/events \
  -H "Authorization: Bearer $BAEPILOT_API_TOKEN" \
  -H 'Content-Type: application/json' \
  --data-binary @examples/message.json

curl -sS \
  -H "Authorization: Bearer $BAEPILOT_API_TOKEN" \
  http://127.0.0.1:8765/api/v1/channels/mock/accounts/demo-account/conversations/demo-chat/outbox
```

A `202` response confirms that the event was stored. Follow the `Location` header to check its processing status. By default, the service waits for about 0.5 seconds of silence to group consecutive messages, up to about 2 seconds in total. If the outbox is still empty, repeat the GET request after processing finishes. Replaying the same event will not generate another reply. Change `event_id` to test a new message.

## Runtime architecture

The [architecture diagram](docs/architecture.md#分层) shows three independently bounded groups of tasks in one process. By default, up to 4 replies can be generated, 8 messages sent and 2 conversations' memories updated at once. A slow send leaves generation capacity available to other conversations. The next turn in the same conversation waits for the in-flight delivery result. Memory updates follow source order.

- The recent memory snapshot, long-term retrieval, profile and writing style are read concurrently. By default, PostgreSQL uses up to 5 connections, one for writes and the instance lock plus up to 4 read-only sessions.
- With `planning_mode = "auto"`, Anthropic combines understanding and strategy into one plan. A typical deep reply uses three calls for planning, drafting and independent review. Fake keeps the two planning steps separate by default. Set `"combined"` to try the combined path offline.
- Each platform has a configurable concurrency limit and minimum interval between claims. PostgreSQL preserves the next permitted time across restarts. See [channel limits](docs/configuration.md#平台发送限额).

## What's included

- LangGraph routes each turn using all pending messages. Simple greetings can go directly to reply generation. Complex exchanges go through understanding, strategy, drafting, and review, with at most one rewrite.
- Five roles share the work. Understanding, Strategy, Talk, and Review run in the foreground. Memory runs asynchronously.
- PostgreSQL stores events, conversation revisions, durable jobs, runs, outbox entries, memories with source references, audit logs, and Mock receipts.
- The storage layer uses JSONB, BIGINT identity columns and source ID arrays, TIMESTAMPTZ, short transactions, and a session-level advisory lock.
- Exact conversation allowlists, automatic replies, pause and stop controls, human takeover, and filtering of the bot's own messages.
- Consecutive messages are grouped. Generation, dispatch and receipt recording stay ordered within each conversation. New messages or a takeover can interrupt generation. The dispatcher checks the revision again before sending.
- Each role receives the context it needs. Budgeting removes whole optional messages while protecting the current turn, recent snapshot, and evidence. A request that exceeds the hard limit is never retried unchanged.
- Uncertain deliveries block further automatic sends in that conversation until reconciled. A timeout never triggers a blind resend.
- Mock and 13 external connectors enabled per account, a Fake provider, and an optional Anthropic provider.
- A local management API, CLI, synthetic demo, and integration tests against PostgreSQL.

A single background Memory call can update both the recent snapshot and long-term records. A backlog may require multiple batches and additional calls. Foreground and background tasks share the same local hybrid retrieval system. See [storage and migrations](docs/database.md).

The default context budget is 32,000 characters. Above 90% of that budget, BaePilot trims optional history, usually aiming for 80%. It keeps every pending message for the turn, even outside the recent history window, along with the latest outbound message, recent snapshot, and original evidence for selected facts. This avoids an extra summarization call on every turn.

If the required content still exceeds the limit, the turn fails. The service hands the conversation to a human only if the revision is still current. Character counts differ from token counts, and trimming can lose nuance. See [context management](docs/context.md) for the budgeting rules, source checks, and retrieval limits.

## Enable an external model

The default is `provider=fake`. Setting `ANTHROPIC_API_KEY` alone leaves that default in place. To enable Anthropic, set `BAEPILOT_PROVIDER=anthropic` and include `--extra anthropic` or `--all-extras` in the `uv run` command that starts the service. BaePilot uses the official Anthropic Python SDK and defaults to `claude-opus-5-5`.

Enabling the provider sends the required conversation context to the model service and can incur charges. Server-side fallback on refusal is enabled by default. It can use a fallback model and incur additional charges. You can disable it in the [configuration](docs/configuration.md). Tests simulate the SDK's network calls and do not verify a live, paid model request.

## Verification

Use a dedicated development or test database containing only synthetic data. **Never point the test suite at production.** Each database test creates and removes its own schema. Database tests fail explicitly if the test URL is missing.

```bash
export BAEPILOT_TEST_DATABASE_URL="$BAEPILOT_DATABASE_URL"
uv lock --check
uv pip check
uv run --locked --all-extras pytest
uv run --locked ruff check .
uv run --locked ruff format --check .
uv audit --locked
uv run --locked baepilot demo
```

## Documentation

The detailed guides below, CLI help, and sample conversations are currently in Simplified Chinese.

| Guide | Contents |
|---|---|
| [Architecture](docs/architecture.md) | Layers, state transitions, persistence, and recovery |
| [Relationship memory](docs/relationship-memory.md) | Experiences, preferences, commitments, retrieval, and corrections |
| [Dynamic relationship profiles](docs/relationship-profile.md) | Preferences by context, original statements, and corrections |
| [Writing style and response patterns](docs/writing-style.md) | Importing examples, previewing style, and controlling what the agent learns |
| [Storage and memory](docs/database.md) | PostgreSQL, transactions, locks, graph databases, and memory limits |
| [Agents](docs/agents.md) | Roles, outputs, routing, and memory |
| [Context management](docs/context.md) | Role inputs, budgets, history trimming, and evidence protection |
| [Connectors](docs/connectors.md) | Account setup, webhooks, permissions, and delivery reconciliation for 13 platforms |
| [Configuration](docs/configuration.md) | Allowlists, identity, budgets, and secrets |
| [API](docs/api.md) | Authentication, events, queries, and control examples |
| [Development](docs/development.md) | Environment setup, testing, and extending the framework |
| [Operations](docs/operations.md) | Human takeover, uncertain deliveries, backups, and data cleanup |
| [Roadmap](docs/roadmap.md) | Planned features and work needed for production |

## Current limitations

BaePilot runs in a single process with PostgreSQL and handles incoming one-to-one text conversations. Group chats, multimedia, proactive messaging, automatic contact merging across platforms, personal inbox management, and distributed deployments are outside the current scope.

Configure encryption at rest separately. For remote PostgreSQL connections, configure TLS and grant the application only the permissions it needs. External delivery has no exactly-once guarantee. A successful send confirms platform acceptance and gives no indication that the recipient has read the message.
