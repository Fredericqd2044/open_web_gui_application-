# Sessions and background-task filtering

How the adapter decides whether a request from Open WebUI may use CloudMR, and how it maps conversations to CloudMR sessions.

## Request flow for `POST /v1/chat/completions`

1. **Adapter API key**: `Authorization: Bearer …` must match `ADAPTER_API_KEY`, or the adapter returns 401.
2. **Open WebUI identity**: `X-OpenWebUI-User-Jwt` must be an HS256 JWT signed with `FORWARD_USER_INFO_HEADER_JWT_SECRET`, with `iss=open-webui` and `sub`, `iat` and `exp` present. Otherwise the adapter returns 401.
3. **User ID**: taken from the JWT's `sub` claim. Plain `X-OpenWebUI-User-*` headers are ignored.
4. **Body**: the body must be a JSON object, `messages` must be a list, and `stream`, if present, must be a boolean. Otherwise the adapter returns 400.
5. **Classification**: based on `X-CloudMR-Task` (see below). This step fails closed.
   - An unclassified request gets a 400.
   - A background task gets a harmless local reply. It never gets a session or a CloudMR call.
6. **Chat ID**: `X-OpenWebUI-Chat-Id` must appear exactly once and must be a canonical lowercase UUID, which is how Open WebUI identifies a saved chat. Temporary (`local:…`) and channel (`channel:…`) chats get a "saved conversation required" reply and no session.
7. **CloudMR authentication**: if the user has no linked, unexpired CloudMR token (after a refresh attempt), they get the "CloudMR authentication is required" reply with a single-use linking URL, and no session is created.
8. **Session**: the adapter gets or creates the session for (user, CloudMR account, chat).
9. **Reply**: by default, a mock response; CloudMR Brain is not contacted. With `CLOUDMR_BRAIN_CALLS_ENABLED=true` and working CloudMR sign-in, the adapter calls `POST {CLOUDMR_API_BASE_URL}/api/agent/chat` instead (see below).

## Real chat calls (off by default)

- **Request:** `{"message": <latest user message only>, "sessionId": <stable session ID>, "context": {"appId": "mroptimum", "page": "jobs", "jobId": null}}` with `Authorization: Bearer <the user's verified CloudMR ID token>`. The backend's `functions/agent/chat.py` takes the user from the token (`custom:userId`) and forwards to the AgentCore runtime configured in the stack (`BrainAgentRuntimeArn`).
- **Conversation memory** lives in CloudMR Brain (AgentCore memory), not here. Only the latest message is sent; Open WebUI's message history is never resent. The message limit is 8000 characters (Brain's `AgentRequest`).
- **Stable session ID:** `uuid5(namespace, [Open WebUI user, Cognito sub, custom:userId, chat ID])`. The same chat keeps its CloudMR session after an adapter restart, idle cleanup, or an hourly re-link of the same account, so the agent remembers the conversation. A different user, account or chat gives a different ID. The backend also namespaces sessions by user: `runtimeSessionId = sha256([custom:userId, sessionId])`.
- **Replies:** the agent's `message`. Actions are listed as plain text only: `open_job` and `download_result` show the job ID; `approve_submission` says that approving and submitting from this chat is not available yet. No links, no download URLs, no approvals.
- **No job submission:** the context never carries a setup or a `submissionApproval`, so the backend cannot submit a job through this adapter.
- **Failures** get fixed texts and are never retried: 503/502/504, network errors or a malformed reply give "could not answer right now; nothing was submitted"; 400/413 give "could not process this request"; a 401 forgets the stored token and shows the reconnect link. Logs hold the trace ID, status, latency, tool names and action types, never the message, token or session ID.
- **Which agent answers** depends on the backend stack, not on the adapter. On 2026-12-15 the test backend (`abcde12345`) forwarded to the personal runtime `<personal runtime>`, which did not yet have conversation memory.

Classification (step 5) runs before chat-ID validation (step 6). Some background tasks, such as `function_calling`, have no chat ID, and they need a harmless reply rather than a "saved conversation required" reply.

## Background-task classification

Open WebUI sends its internal model calls to the same model as the user's chat. These include titles, tags, follow-ups and search queries. They carry the parent chat's ID, so the chat ID alone cannot tell them apart from user messages.

The adapter's connection in Open WebUI (Admin, then Settings, then Connections, then `http://cloudmr-adapter:8000/v1`) has this custom header:

```json
{"X-CloudMR-Task": "v1:{{TASK}}"}
```

Open WebUI fills in `{{TASK}}` from the request's server-side `metadata.task`. The browser cannot set it. This behaviour was checked against the running image, `sha256:ff7f7cbb…`, by calling its own `get_custom_headers()`:

| Request | Header value | Classification |
|---|---|---|
| user chat message | `v1:` | `USER_CHAT`, the only kind allowed to use CloudMR |
| title / follow-ups / tags / emoji / search query / image prompt / autocomplete / function calling / MoA | `v1:<task>` | `BACKGROUND` |
| unknown but well-formed task, e.g. from a newer Open WebUI | `v1:<other>` | `BACKGROUND` (`unknown`) |
| header missing, duplicated, wrong prefix, unrendered `{{TASK}}`, bad characters | — | `UNCLASSIFIED`, returns 400 |

The `v1:` prefix is there so a normal chat produces a non-empty, recognisable value. Without the prefix, an empty value would look the same as a missing or stripped header.

`Classification.may_use_cloudmr` is the single check that every future CloudMR call (session, Brain, job submission) must pass.

Background replies use the formats Open WebUI's parsers expect:

| Task | Reply |
|---|---|
| title | `{}` (Open WebUI falls back to using the user's message as the title) |
| follow-ups | `{"follow_ups": []}` |
| tags | `{"tags": []}` |
| search queries | `{"queries": []}` |
| anything else | `""` |

**Re-verify after any Open WebUI upgrade.** In particular, check `open_webui/constants.py` (`TASKS`) and `open_webui/utils/headers.py` (`{{TASK}}`). Also check that editing the connection in the admin UI keeps the `headers` field. If the header ever goes missing, every chat fails with a 400, which is the fail-closed behaviour.

Requests that carry no `task` and are therefore classified as user chats include:

- scheduled automations
- sub-agents
- "internal" requests

None of these exist in this deployment. Revisit this list before enabling real CloudMR calls.

## Session mapping (`session_manager.py`)

- The key is `(open_webui_user_id, cloudmr_account_id, chat_id)`. The value is a random UUID4 CloudMR session ID.
  - The same user and chat get the same session.
  - A different chat or a different user always gets a different session, even when chat IDs collide.
- **Account switching**: `set_token()` with a different `account_id` deletes all of that user's sessions for other accounts. Because the account is part of the key, the old sessions also could not be looked up any more. Refreshing the token for the same account keeps the user's sessions.
- **Token expiry**: a token within 30 s (`TOKEN_EXPIRY_MARGIN_SECONDS`) of expiring is treated as expired. `set_token()` rejects tokens that are already inside that margin, and also non-finite or non-numeric expiry values.
- **Logout**: `logout(user_id)` (alias `clear_user`) removes the token and every session for that user.
- **Bounds**:
  - Sessions idle for 24 h are dropped.
  - Each user keeps at most 100 sessions; the least recently used is evicted first.
  - There are at most 10 000 sessions in total.
  - Cleanup of expired tokens and idle sessions runs at most once a minute, triggered by requests.
- **Thread safety**: a single `RLock` guards every read and write. Concurrent creation for the same key produces exactly one session (this is tested).
- **Secrecy**: the token is excluded from `repr`/`str`. Exceptions and logs never include tokens. Logs show only 8-character prefixes of user and session IDs.
- **Where tokens come from**: only `AccountLinkService` calls `set_token()`, and only after verifying a Cognito ID token (see [account-linking.md](account-linking.md)). Its epoch guard (`expected_epoch`) and the atomic `get_session_context()` snapshot are described there. Tests inject mock tokens directly. There is no bypass and no hardcoded token.

### In-memory limitations

- **Restarts**: restarting or recreating the container loses every linked token and session. Users would have to sign in to CloudMR again, and conversations would get new CloudMR session IDs, which means the Brain loses conversation context.
- **One process only**: `server.py` runs the chat API (:8000) and the linking page (:8001) in one process. With several workers or replicas, each process has its own store, so a user could appear unauthenticated or get different session IDs depending on which process handles the request. Shared state (e.g. Redis) is needed before scaling out.
- **Memory**: tokens live in plain process memory. Anyone who can inspect the process or a core dump could read them.
- **Eviction**: an evicted or idle-expired session means the next message in that chat starts a new CloudMR session.

## Tests

```bash
docker build --target test -t cloudmr-adapter:test . && docker run --rm cloudmr-adapter:test
```

The tests use only test secrets, mock tokens and mock transports. An autouse fixture fails any test that tries to make a real outbound HTTP request.
