# CloudMR account linking

How an Open WebUI user connects their own CloudMR account to the adapter. The CloudMR facts below come from a read-only review of the `cloudmr-brain` source (commit `4e3f633`). No live endpoint or AWS API was called.

## 1. What the adapter relies on in CloudMR

Summary only; the CloudMR backend source is private.

- **Sign-in:** `POST /api/auth/login` with email (or user name) and password, run by the backend against Cognito. There is no hosted login or OAuth code flow, so the adapter uses its own sign-in page.
- **Refresh:** `POST /api/auth/refresh` (disabled in the adapter, see section 4). There is no logout or revocation endpoint.
- **Token for CloudMR APIs:** the Cognito **ID token**, as `Authorization: Bearer`. API Gateway checks it with a Cognito authorizer.
- **Token checks done by the adapter:** issuer `https://cognito-idp.<region>.amazonaws.com/<pool>`, `aud` = app client ID, `token_use=id`, RS256 keys from the pool's JWKS. The ID token lasts about 60 minutes.
- **Configuration:** `CLOUDMR_API_BASE_URL`, `COGNITO_REGION`, `COGNITO_USER_POOL_ID`, `COGNITO_APP_CLIENT_ID`. Get the values from the CloudMR team lead; they are not stored in this repository.

### CloudMR identity: `sub` is not the resource owner

| Identity | Source | Used for |
|---|---|---|
| Open WebUI user ID | Signed identity JWT (`sub`) or Open WebUI's cookie check | Who is chatting; key of everything in the adapter |
| Cognito `sub` | Verified ID token | Cognito user identity |
| `custom:userId` | Verified ID token | **CloudMR resource owner.** A UUID created once at registration (`functions/auth/register.py`), immutable (`template.yaml`: `userId`, `Mutable: false`) and the DynamoDB user key. `get_user_id_from_event` prefers it (`functions/common/auth.py`), and ownership checks compare it to `pipeline.user_id`. Brain's tests use a `sub` that differs from it on purpose (`test_submit_tools.py`, `test_correction_workflow.py`) |
| Open WebUI chat ID | `X-OpenWebUI-Chat-Id` (canonical UUID) | Picks the CloudMR session |
| CloudMR `sessionId` | Stable UUID (uuid5) per (user, sub, custom:userId, chat), so a chat keeps its CloudMR conversation memory across adapter restarts | Body of `/api/agent/chat`. Brain also namespaces it by user: `runtimeSessionId = sha256([custom:userId, sessionId])` (`functions/agent/chat.py`) |

The adapter therefore requires `custom:userId` in every ID token, using the same character rules as `sub`, and stores it next to `sub`. It never takes it from the login response's `user_id` field. A token without it cannot be linked: the user sees "This CloudMR account has no CloudMR user ID". Brain itself would fall back to `sub`, which would be a different owner. Changing either value counts as an account switch.

### Backend findings

Security findings about the CloudMR backend were reported to the CloudMR team privately; they are not listed in this public repository.

## 2. Chosen approach

The preferred option, hosted login with OAuth code flow, PKCE, state and nonce, needs AWS changes: a user pool domain, OAuth flows, callback URLs, and probably a new app client. **That is a blocker, so it was not done.** The adapter instead uses the existing `/api/auth/login` through a **dedicated sign-in page**, never through chat.

```
Open WebUI chat ──(API key + signed identity JWT)──▶ adapter :8000 (Docker network only)
   │ reply: "CloudMR authentication is required" + link
   ▼
http://127.0.0.1:8001/link/start?code=<single-use, 10 min, bound to user>
   │ adapter asks Open WebUI (internal network) whose browser session cookie this is
   │ code burned; must belong to that same user
   ▼ 303 → /link   (fresh page session: HttpOnly, SameSite=Strict, CSRF token)
POST /link/login (Origin + CSRF + identity re-checked) ──▶ CloudMR /api/auth/login
   │ ID token verified against Cognito JWKS → sub = CloudMR account ID, exp = expiry
   ▼
SessionManager.set_token(user, id_token, exp, sub, refresh_token, expected_epoch)
```

### Binding the page to the browser's Open WebUI identity

Browsers send cookies by host, not port. When Open WebUI is used at `127.0.0.1:3000`, its HttpOnly `token` session cookie is also sent to `127.0.0.1:8001`. The adapter never validates that cookie itself, because it doesn't have Open WebUI's secret. It sends it, as a Cookie header (so Open WebUI doesn't echo it back), to Open WebUI's internal `GET /api/v1/auths/`. In this Open WebUI build that endpoint:

- uses `get_human_user`, which accepts only interactive browser sessions (`auth_type=jwt`, `typ=session`) and rejects API keys and automation or sub-agent tokens;
- runs `is_valid_token`, which checks the session stamp and session record (revocation).

The cookie is never logged, never stored and never placed in a URL.

| Threat | Mitigation |
|---|---|
| Link copied from the chat and opened by another person or browser | The code is bound to the issuing user ID. The opener's Open WebUI session must belong to the same user, and a mismatch burns the code |
| Replay | Codes are single-use (atomically popped) and expire after 10 min. Only SHA-256 digests are stored. At most 5 live codes per user |
| Login CSRF / linking the attacker's CloudMR account to the victim | The POST needs the page session (SameSite=Strict cookie), its CSRF token, `Origin` exactly equal to `http://127.0.0.1:8001`, and `Sec-Fetch-Site` same-origin |
| Session fixation | The page-session ID is generated on the server after verification. Every request re-verifies that the browser's Open WebUI user matches the page session's user. A planted session belonging to someone else is destroyed |
| Open WebUI user signs out or switches mid-flow | Identity is re-checked on every request; a mismatch ends the page session |
| DNS rebinding | Only `Host: 127.0.0.1:8001` is served |
| Brute force | 5 failed sign-ins end the page session. 404 and 401 show the same message (no account enumeration) |
| Clickjacking, leaks | CSP `frame-ancestors 'none'`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store`. The code is removed from the address bar by redirect. The link server writes no access log |
| Trusting browser data | User ID comes only from verified Open WebUI identity; account ID and expiry only from the verified Cognito token. Extra form fields are ignored (tested) |
| Credentials in chat | The chat only ever contains the link. The page tells users never to type their password into the chat |

## 3. Cognito token verification (`cognito_auth.py`)

- **Issuer and keys come from configuration only.** `COGNITO_REGION` and `COGNITO_USER_POOL_ID` are validated by regex, and the pool prefix must match the region. The JWKS URL is built from them and is always HTTPS. Tokens carrying `jku`, `x5u`, `jwk` or `x5c` headers are rejected.
- **Algorithm:** only RS256. `none`, HS256 (key confusion), RS384, PS256 and ES256 are rejected.
- **Claims checked:**
  - the exact issuer;
  - `aud` must be exactly the string `COGNITO_APP_CLIENT_ID`; a list that merely contains it is rejected;
  - `token_use` equal to `id`;
  - `sub`, `iss`, `aud`, `exp`, `iat`, `token_use` and `custom:userId` must all be present;
  - `exp` must not have passed and `iat` must not be in the future;
  - `sub` and `custom:userId` must each be 1–128 characters from `[A-Za-z0-9._@+:-]`.
- **JWKS caching:** keys are cached for 1 h.
  - An unknown `kid` triggers a re-fetch, at most once a minute, so key rotation works but forged kids can't flood the JWKS endpoint.
  - Only RSA `sig` keys are used, at most 20.
  - A response over 64 KB is rejected.
  - When the JWKS can't be fetched, the request **fails closed**; an expired cache is never used.
- **Fail-closed configuration:** without `CLOUDMR_LIVE_AUTH_ENABLED=true` *and* all of `CLOUDMR_API_BASE_URL` (HTTPS), `COGNITO_REGION`, `COGNITO_USER_POOL_ID` and `COGNITO_APP_CLIENT_ID`, linking is disabled. The page then says so and nothing is contacted. There is no bypass, mock mode or unverified decode in production code (tested).

## 4. SessionManager integration

- `set_token(user, id_token, exp, sub, refresh_token=…, expected_epoch=…, cloudmr_user_id=…)`. `cloudmr_user_id` is mandatory. Sessions are keyed by `(Open WebUI user, sub, custom:userId, chat)`.
  - The **epoch** is a per-user counter that goes up on every link, refresh, switch or logout. An operation that started before a change is rejected (`StaleCredentialsError`). A slow sign-in therefore can't restore credentials after a concurrent logout, and two concurrent sign-ins can't both win.
- `get_session_context(user, chat)` returns token, account, session and epoch in one locked snapshot. A future Brain call must use that snapshot and check `is_current(user, epoch)` before storing any result.
- **Refresh is disabled in production** (`CLOUDMR_TOKEN_REFRESH_ENABLED` unset or not `true`). It stays off until a backend logging issue (reported privately to the CloudMR team) is fixed. With refresh disabled, the refresh token from `/api/auth/login` is discarded immediately. When the ID token expires (60 min, minus a 30 s margin), the next chat shows a fresh linking link and the user signs in again.
- **When enabled** (tested with mocks only), the stored refresh token is used through the existing `/api/auth/refresh` once the ID token is within the 30 s margin.
  - The new ID token is verified, and its `sub` **and** `custom:userId` must equal the linked account's; otherwise the account is unlinked.
  - A 401 also unlinks the account.
  - After a network failure the link is kept, but the user stays unauthenticated for that request.
  - The refresh token is never kept for more than 30 days after linking.
- **Logout** (the page's *Disconnect*) removes the tokens and all sessions. There is no CloudMR revocation endpoint, so tokens issued by Cognito stay valid until they expire. The adapter simply forgets them.

## 5. Background requests that look like user chats

`X-CloudMR-Task` classifies titles, tags, follow-ups and similar tasks reliably (see `sessions-and-task-filtering.md`). It does **not** catch the following, checked against the running Open WebUI build:

- **Automations.** These were **disabled on 2026-12-07**: `automations.enable` and `automations.webhooks.enable` were set to `false` in Open WebUI's config table while it was stopped. A DB backup is in the volume (`webui.db.bak-before-automations-off-*`), and the setting persisted across two restarts. The scheduler re-reads `automations.enable` from the DB on every poll, and no environment variable overrides it. If automations are ever re-enabled, the problem below comes back: An automation runs as the owner with a `typ=automation` token and no `task`. The identity JWT, `{{AUTH_TYPE}}` (`jwt`) and `{{TASK}}` (empty) it forwards look exactly like a browser chat, and no header template variable exposes the token type.
- **Sub-agents** (`subagents.enable = false` here) use `typ=subagent` and the same headers.
- **API-key chats** look like normal chats. They are initiated by the user, but through a script rather than the browser.

**Before enabling real Brain calls:**

1. Keep automations disabled (done), or remove `cloudmr-brain` from the models automations may use.
2. Keep sub-agents disabled (`subagents.enable = false`). Also keep channels (`false`) and memory background review (`false`; it would be tagged `memory_review` and so answered locally anyway) as they are.
3. Keep every CloudMR action that spends compute behind CloudMR's own approval flow (the HMAC approvals in Brain). Never auto-approve.
4. Re-run this investigation after every Open WebUI upgrade.

The adapter alone **cannot** guarantee these requests are excluded.

## 6. Switches

All switches must be exactly `true` to turn on. Each is independent of the others.

| Variable | Production value | Effect |
|---|---|---|
| `CLOUDMR_LIVE_AUTH_ENABLED` | `true` | The linking page shows the sign-in form and calls `/api/auth/login` |
| `CLOUDMR_TOKEN_REFRESH_ENABLED` | `false` | Refresh tokens are discarded |
| `CLOUDMR_BRAIN_CALLS_ENABLED` | `false` | Exactly `true` turns on real chat calls to `/api/agent/chat`, chat only (no job submission). It also needs working CloudMR sign-in; otherwise an error is logged and replies stay mock. Only `app_state.agent_client` is built with `agent_calls_enabled=True`; the sign-in client still refuses `/api/agent/chat` |

## 7. Limitations

- **Same host required:** linking only works when Open WebUI is opened at `http://127.0.0.1:3000`, so its cookie goes to `127.0.0.1:8001`. Using `localhost:3000` gives a "Sign in to Open WebUI first" page. This is configurable with `CLOUDMR_LINK_PUBLIC_ORIGIN`.
- **Adapter trusts Open WebUI for identity:** a compromised Open WebUI could vouch for any user. That's already true for the chat path.
- **Tokens in memory only:** a restart unlinks everyone. Keep exactly one process.
- **Link codes in chat history:** they stay in the chat after they expire. Background tasks send the conversation, including the link, back to the adapter itself. If a different model were configured as Open WebUI's task model, expired codes would reach that model's provider. They're useless without the user's browser session.
- **Verification status:** the real JWKS has been fetched and checked: key format, `kid` matching, forged and HS256 tokens rejected, and the re-fetch rate limit. A real sign-in and a real ID token are **not verified until the project owner completes the manual browser test**. Until then, the issuer, audience, `token_use` and `custom:userId` checks have only been exercised with generated keys.
- **Re-sign-in every hour** while refresh is disabled.
