# ha-claude-bridge

> ⚠️ **AI generated only** — This project was written entirely by an AI assistant (Claude). It has not been manually reviewed line-by-line or extensively tested in the wild. Use at your own risk, expect rough edges, and please open issues / PRs if you hit problems.

A Telegram bot that runs as a standalone service next to Home Assistant and forwards your
messages to a Claude agent. The agent reaches your Home Assistant instance through MCP tools
(state, history, logbook, statistics, switching) and can optionally read and write notes in a
private Obsidian vault kept in a git repository, which the bridge commits and pushes for it.

This is **not** a Home Assistant integration: it is a separate container that talks to HA over
HTTP.

> **Language:** the system prompts and the bot's own texts are in German. The agent answers in
> German unless you change `src/ha_claude_bridge/prompts/system.md` (built-in agent) or
> `prompts/hermes.md` (Hermes backend).

## How it works

```
Telegram  ──polling──▶  bot.py
                          │
                          ▼
                       agent.py ──MCP/HTTP──▶  Home Assistant
                          │                    http://homeassistant.local:8123/api/mcp
                          │
                          ├── built-in Read/Write/Edit/Glob/Grep, cwd=/vault
                          │
                       vault_git.py ──▶ pull --rebase │ agent run │ commit + push
                                                              │
                                                              ▼
                                              github.com/<you>/<vault-repo> (private)
```

- **Conversations:** one agent session per Telegram chat and forum topic. `/reset` or
  `SESSION_TTL_MINUTES` of inactivity start a fresh one.
- **Allowlist:** only chats listed in `TELEGRAM_ALLOWED_CHAT_IDS` are answered; messages from
  other chats are dropped silently (with a `WARNING` log line naming the ID).
- **Tool filter:** the HA MCP server offers ~67 tools, a chat needs about ten. `ha_mcp.py`
  fetches the real tool list at startup, keeps only an allowlist (reading, history, statistics,
  `call_service`) and forwards calls unchanged. This keeps the prompt small (see
  [Costs](#costs)).
- **Vault (optional):** the vault repo is cloned to `/vault` and is the agent's working
  directory. The agent uses the Agent SDK's built-in file tools; it gets no git access itself.
  Before a run the bridge pulls, after a run that changed files it commits and pushes.
- **Progress:** when a run takes longer than ~4 s, the bot posts a silent status message
  ("🧠 arbeite…") as a reply to the question and updates it with the agent's tool steps. It is
  deleted as soon as the answer arrives.

### Alternative backend: Hermes Agent

With `HERMES_URL` and `HERMES_API_KEY` set, questions are answered by a
[Hermes Agent](https://hermes-agent.nousresearch.com) instance instead of the built-in Claude
agent, for example the same one that serves Home Assistant Voice. Telegram and voice then share
memory, skills and vault.

```
Telegram ──polling──▶ bot.py ──▶ hermes.py ──POST /v1/responses (SSE)──▶ Hermes Agent
                                                                           ├─ HA plugin + HA MCP
                                                                           ├─ vault
                                                                           └─ model of your choice
```

- One Hermes conversation per chat and topic; Hermes keeps the history server-side.
- `prompts/hermes.md` is sent along as `instructions` (Telegram HTML rules, translating raw HA
  values).
- Not needed with Hermes: `ANTHROPIC_API_KEY`, the HA tool filter, and the `VAULT_*` variables
  (Hermes maintains the vault itself).
- Fallback: clear `HERMES_URL` and set `ANTHROPIC_API_KEY`, and the built-in agent takes over
  again without a new image.

## Requirements

- **Docker** with Compose on a host that can reach Home Assistant.
- **A Telegram bot token** for a bot of its own (see below). Do not reuse the bot Home Assistant
  already uses for notifications.
- **An Anthropic API key** from [platform.claude.com](https://platform.claude.com)
  (Settings → API keys). A claude.ai login or Pro/Max subscription cannot be used for Agent SDK
  applications; the bridge is billed per token. Not needed with the Hermes backend.
- **A Home Assistant long-lived access token** and an MCP server in HA that offers history and
  logbook tools (see below).
- *(Optional)* **A private git repository for the vault** and a **fine-grained personal access
  token** with write access to it.

### Telegram bot

Telegram allows only one active `getUpdates` poller per token. If Home Assistant already polls
its own bot (for example for inline-button callbacks), a second poller on the same token fails
with HTTP 409. So create a separate bot:

1. In Telegram, talk to **@BotFather**, send `/newbot` and pick a name. The token you get back
   is `TELEGRAM_BOT_TOKEN`.
2. Send `/setprivacy` to @BotFather, choose the bot, select **Disable**. Otherwise the bot only
   sees messages starting with `/` in groups.
3. Add the bot to your group. Sharing a group with the HA bot is fine: the 409 conflict is per
   token, not per chat, and bots never receive other bots' messages.
4. Find the chat ID: post a message in the group, then (zsh; prompts for the token)

   ```bash
   read -s "T?Bot token: " && curl -s "https://api.telegram.org/bot$T/getUpdates" | jq '.result[].message.chat.id'; unset T
   ```

   Put it into `TELEGRAM_ALLOWED_CHAT_IDS` (comma-separated list for several chats).

### Home Assistant MCP server

The bridge needs the **custom integrations** `mcp_server_http_transport` and `mcp_assist`.
The **core integration** [`mcp_server`](https://www.home-assistant.io/integrations/mcp_server/)
is **not enough**: it only exposes the Assist API tools (`GetLiveContext`, `HassTurnOn`, …),
that is current state and switching, but no history, no logbook and no automation configs.
With the custom integrations, `/api/mcp` offers ~67 tools including `get_history`,
`get_logbook`, `get_statistics` and `get_automation_config`.

1. Make sure both integrations are loaded (Settings → Devices & services).
2. Create a long-lived access token: click your user name (bottom left) → **Security** →
   **Long-lived access tokens** → **Create token**. Give it a telling name such as
   `ha-claude-bridge`, separate from tokens for other clients, so you can revoke one without the
   other. The value is shown once; put it into `.env` as `HA_TOKEN`.
3. Verify (zsh; prompts for the token):

   ```bash
   read -s "T?HA token: " && curl -s -X POST "http://homeassistant.local:8123/api/mcp" \
     -H "Authorization: Bearer $T" \
     -H 'Content-Type: application/json' \
     -H 'Accept: application/json, text/event-stream' \
     -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'; unset T
   ```

   Expect ~67 tools including `get_history`. If there are far fewer and no `get_history`, only
   the core integration is running.

### Vault repository (optional)

Authentication uses a **fine-grained personal access token**, not an SSH deploy key:

1. <https://github.com/settings/personal-access-tokens> → **Generate new token**.
2. **Repository access:** only select repositories → your vault repo.
3. **Permissions:** Contents → **Read and write**. Nothing else.
4. Token into `VAULT_GIT_TOKEN`, repo URL (`https://github.com/<you>/<vault-repo>.git`) into
   `VAULT_GIT_URL`.

The bridge writes the token to `~/.git-credentials` (mode `0600`) inside the container, so it
never appears in `argv` or in git error messages. Leave `VAULT_GIT_URL` empty to disable the
vault entirely.

## Configuration

All configuration comes from environment variables, usually via `.env` (copy
[`.env.example`](.env.example)). It is validated at startup, not on the first message.

| Variable | Default | Description |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | *required* | Token of the bridge's own bot. |
| `TELEGRAM_ALLOWED_CHAT_IDS` | *required* | Comma-separated chat IDs that may talk to the bot. |
| `ANTHROPIC_API_KEY` | *required* without Hermes | API key from platform.claude.com. |
| `HA_URL` | *required* | Base URL of Home Assistant, e.g. `http://homeassistant.local:8123`. |
| `HA_TOKEN` | *required* | Long-lived access token. |
| `HA_MCP_PATH` | `/api/mcp` | Path of the MCP endpoint, must start with `/`. |
| `VAULT_PATH` | `/vault` | Where the vault is cloned inside the container. |
| `VAULT_GIT_URL` | *empty* | HTTPS URL of the vault repo. Empty disables the vault. |
| `VAULT_GIT_TOKEN` | *empty* | Fine-grained PAT; required when `VAULT_GIT_URL` is set. |
| `VAULT_GIT_BRANCH` | `main` | Branch to pull from and push to. |
| `VAULT_GIT_AUTHOR_NAME` | `ha-claude-bridge` | Author name of the bridge's commits. |
| `VAULT_GIT_AUTHOR_EMAIL` | `bot@example.com` | Author e-mail of the bridge's commits. |
| `CLAUDE_MODEL` | `claude-sonnet-5` | Model of the built-in agent. |
| `CLAUDE_EFFORT` | `medium` | `low`, `medium`, `high`, `xhigh` or `max`. |
| `MAX_BUDGET_USD` | *none* | Hard cost cap per question in USD. Empty means no cap. |
| `MAX_TURNS` | `15` | Maximum tool rounds per message before the run is aborted. |
| `SESSION_TTL_MINUTES` | `30` | After this much inactivity the next message starts a new session. |
| `LOG_LEVEL` | `INFO` | `DEBUG` also logs every tool call with its parameters. |
| `HERMES_URL` | *empty* | Base URL of a Hermes Agent API server. Set, Hermes answers instead of the built-in agent. |
| `HERMES_API_KEY` | *empty* | Required when `HERMES_URL` is set. |
| `HERMES_EFFORT` | *Hermes default* | `low` … `max`, sent as `reasoning_effort`. |
| `HERMES_TIMEOUT_SECONDS` | `900` | Timeout for one Hermes request. |

Changes take effect after `docker compose up -d --force-recreate ha-claude-bridge`.

## Running with Docker Compose

Images are built for `linux/amd64` and `linux/arm64` and published to
`ghcr.io/denny99/ha-claude-bridge` by the release workflow.

1. Copy `docker-compose.yml` and `.env.example` to the host, rename `.env.example` to `.env`
   and fill in your values.
2. If you use the vault, create the mount directory **before** the first start and give it to
   uid 1002. Otherwise Docker creates it as root and the non-root container cannot clone into
   it:

   ```bash
   mkdir -p ./data/vault
   sudo chown -R 1002:1002 ./data
   ```

3. Start:

   ```bash
   docker compose up -d
   docker logs -f ha-claude-bridge
   ```

   The image is about 770 MB because the Agent SDK ships a native Claude binary, so the first
   pull takes a while.

The container must be able to reach `HA_URL`. If Home Assistant runs with `network_mode: host`
on the same machine, use the host's LAN address rather than `localhost`.

**Health check:** the bridge probes Telegram about every 30 s and touches
`/tmp/ha-claude-bridge.alive` on success. After three failures in a row it stops touching the
file, and the container turns `unhealthy` after roughly 90 s.

## Usage

Any free text in an allowed chat goes to the agent. Two commands of its own:

- `/reset` — drops the current session for this chat or topic.
- `/status` — model (or Hermes backend), uptime, HA reachability, vault state, active sessions.

All other slash commands are ignored silently, so the bridge can share a group with the Home
Assistant bot.

If the process restarts in the middle of a run, a status message without an answer may stay in
the chat: the bridge starts with `drop_pending_updates=True` and does not answer the question
again.

## Costs

Measured with the built-in agent: one question costs **3.5–4.5 US cents** (Sonnet 5, cold
prompt cache). Three levers decide this:

- **The prompt cache saves money, it does not cost it.** A run is several model calls; each
  tool call sends the full context again. The 5-minute cache breaks even at two calls, which
  every question exceeds. Without it a question costs about twice as much.
- **`tools` and `allowed_tools` are different things.** `tools` decides which built-in tools
  land in the context; `allowed_tools` is only a permission and does not shrink the context.
  Without `tools`, the SDK ships 26 tools: measured 19,336 instead of 5,812 prefix tokens.
- **The HA MCP server offers 67 tools, the chat needs ten.** Their schemas cost ~18,000 tokens
  per cold question, hence the in-process filter in `ha_mcp.py`. The allowlist covers reading,
  history, statistics and `call_service`, but no writing of automations, scripts, scenes,
  dashboards or config files. Each extra tool costs roughly 0.1 cent per question;
  `TELEGRAM_TOOLS` in `ha_mcp.py` is the place to add one. If the filter fails at startup, the
  server is attached unfiltered: more expensive, but the bot keeps answering, and the log says
  why.

`MAX_BUDGET_USD=0.25` (as in `.env.example`) only catches outliers.

## Troubleshooting

| Symptom | Cause |
|---|---|
| `Conflict: terminated by other getUpdates request` (HTTP 409) | Two pollers on one token. Create a separate bot for the bridge; switching to webhooks does not help, webhook and `getUpdates` exclude each other too. |
| Bot does not answer in the group | Privacy mode is on. Check `getMe`: `can_read_all_group_messages` must be `true`. |
| Bot reacts to nothing | Chat ID is not in `TELEGRAM_ALLOWED_CHAT_IDS`; the log shows a `WARNING` with the ID. |
| Chat ID changed | Telegram converted the group to a supergroup. The new ID is **not** the old one with `-100` prepended; read it again via `getUpdates` (stop the container first, or it consumes the updates) and update `TELEGRAM_ALLOWED_CHAT_IDS`. |
| Agent finds entities but no history | The core `mcp_server` integration is running instead of `mcp_server_http_transport`. Check `tools/list` as shown above. |
| Vault commits do not arrive | PAT lacks `Contents: Read and write`, or is restricted to the wrong repo. |
| `PermissionError` on vault clone | The mount directory was not created before the first start or belongs to root. Run the `mkdir`/`chown` from above, then `docker compose up -d --force-recreate`. |

When an answer looks wrong, set `LOG_LEVEL=DEBUG` and read `docker logs ha-claude-bridge`: it
then shows every tool call the agent made against HA and the vault.

## Development and tests

Requires [uv](https://docs.astral.sh/uv/) and Python 3.12.

```bash
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest
```

Commits follow [Conventional Commits](https://www.conventionalcommits.org/); releases, the
changelog and the container image are produced by python-semantic-release on every push to
`main`. See [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md).

## License

MIT — see [LICENSE](LICENSE)
