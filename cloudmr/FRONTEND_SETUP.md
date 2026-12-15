# CloudMR Open WebUI: local setup

How to run the CloudMR chat frontend (Open WebUI with the CloudMR changes), the CloudMR adapter and the gateway on your own machine, starting from nothing, and connect them to the team's existing CloudMR backend.

You need no AWS credentials, and nothing in this guide creates or changes AWS resources. Everything runs locally in Docker. The only remote calls go to the team's deployed CloudMR API, the S3 upload URLs it hands out, and public image registries.

**Contents**

1. [Architecture](#1-architecture)
2. [Repositories and branches](#2-repositories-and-branches)
3. [Prerequisites](#3-prerequisites)
4. [Configuration](#4-configuration)
5. [Install and start from a fresh install](#5-install-and-start-from-a-fresh-install)
6. [Authenticate with the team CloudMR backend](#6-authenticate-with-the-team-cloudmr-backend)
7. [Test real agent replies and memory](#7-test-real-agent-replies-and-memory)
8. [Upload `.dat` files](#8-upload-dat-files)
9. [Limitations and troubleshooting](#9-limitations-and-troubleshooting)

---

## 1. Architecture

```
 Browser ── http://localhost:3001 ──▶ gateway (nginx)
   │                                    ├── /                    ─▶ webui   :8080  Open WebUI + CloudMR frontend
   │                                    └── /cloudmr-api/uploads ─▶ adapter :8010  .dat upload API (JSON only)
   │
   ├── http://localhost:8002 ─────────▶ adapter :8001  CloudMR sign-in ("linking") page
   │
   └── HTTPS PUT (file bytes) ────────▶ S3, through presigned URLs from CloudMR

 webui ── http://adapter:8000/v1 ─────▶ adapter :8000  OpenAI-compatible chat API (model "cloudmr-brain")
 adapter ── HTTPS ─────────────────────▶ team CloudMR API (API Gateway + Cognito): login, /api/agent/chat, uploads
```

All three containers share one private Docker network. Only the gateway (3001) and the linking page (8002) are published, on `127.0.0.1` only.

| Component | Image / source | Responsibility |
|---|---|---|
| **gateway** | `nginx:alpine`, config `cloudmr/gateway.nginx.conf.template` | Serves Open WebUI on exactly one host name (`localhost:<WEBUI_PORT>`) and redirects any other host name, so the session cookie also reaches the linking page. Streams chat replies. Routes `/cloudmr-api/uploads` to the adapter, on the same origin so no CORS is needed, and strips cookies from those requests. |
| **webui** | `cloudmr/Dockerfile.frontend-overlay`: the official Open WebUI v0.13.5 image, pinned by digest, with `/app/build` replaced by our compiled frontend | Chat UI, Open WebUI accounts, chat history, Open WebUI's own memories and RAG for normal files. Its only model connection is the adapter. It forwards a signed user identity (`X-OpenWebUI-User-Jwt`), the chat ID, the task type (`X-CloudMR-Task`) and the user message ID (`X-CloudMR-User-Message-Id`). The CloudMR frontend sends `.dat` attachments to the adapter's upload API instead of Open WebUI's file pipeline. |
| **adapter** | `cloudmr/adapter/` (Python/FastAPI, one process) | **:8000**: OpenAI-compatible API. It checks the API key and identity JWT, answers Open WebUI's background tasks (titles, tags, follow-ups) locally, and sends real user messages to CloudMR Brain (`/api/agent/chat`) with a stable CloudMR session per chat. **:8001**: the linking page, where the user signs in with their CloudMR account; the Cognito ID token is verified and kept in memory only. **:8010**: the `.dat` upload API: it registers the file with CloudMR, returns presigned S3 part URLs, finalizes the upload, checks that the file is in the user's CloudMR data, and passes the file IDs to Brain with the next message. |
| **Team CloudMR backend** | Existing AWS deployment (stack `cloudmrhub-brain`), not part of this setup | Cognito accounts, Brain agent, data records and S3 storage. **Not modified.** |

## 2. Repositories and branches

Everything is in **one repository and one branch**:

| Repository | Branch | Contents |
|---|---|---|
| `https://github.com/Fredericqd2044/open_web_gui_application-` | `cloudmr-integration` | Open WebUI v0.13.5 (upstream commit `926f826`) with the CloudMR frontend, the adapter, Docker configuration and this guide |
| `https://github.com/cloudmrhub/cloudmr-brain` (private) | — | CloudMR backend. For reference only; you don't build or deploy it. |

`main` holds the earlier frontend-only version. The branch `feature/cloudmr-brain-adapter` is a teammate's separate approach, an adapter inside Open WebUI's backend. It is independent of this setup.

```
cloudmr/
├── FRONTEND_SETUP.md               this guide
├── docker-compose.yml              gateway + webui + adapter
├── .env.example                    configuration template (copy to cloudmr/.env)
├── gateway.nginx.conf.template     gateway configuration
├── Dockerfile.frontend-overlay     pinned Open WebUI image + compiled frontend
├── scripts/build-frontend.sh       frontend build in Docker
├── adapter/                        CloudMR adapter (Python/FastAPI), its tests and docs
├── dev-gateway.nginx.conf          maintainer's own local setup (not needed by teammates)
└── vite.hmr.config.ts              hot-reload dev server (frontend development only)
src/lib/cloudmr/                    .dat upload client (MD5, multipart upload)
```

The adapter's own design notes are in `cloudmr/adapter/docs/`.

## 3. Prerequisites

| Requirement | Version or size | Notes |
|---|---|---|
| Docker Desktop (macOS/Windows) or Docker Engine (Linux) | Tested with Docker 28.3, Compose v2.39 | `docker compose version` must work (Compose **v2**). |
| Memory for Docker | **4 GB** with the prebuilt images; **8 GB** to build from source | The running stack uses about 1.2 GB. Only the frontend build (section 5, step 5) needs 8 GB: its container is limited to 7 GB with a 6 GB Node.js heap. |
| Disk | About 10 GB free | Image archive 1.5–1.6 GB, plus about 6.5 GB once loaded. A source build needs about 3 GB more. |
| CPU architecture | `arm64` (Apple Silicon, ARM Linux) or `amd64` (Intel/AMD: Windows, Linux, Intel Macs) | There is one image archive per architecture. Check yours with `docker version --format '{{.Server.Arch}}'`. |
| Git, `openssl` | Any recent version | `openssl` is only used to generate secrets. |
| Network | Internet access | Docker Hub (`nginx:alpine`), the CloudMR API and S3 at runtime. A source build also needs `ghcr.io`, npm, PyPI and the Pyodide CDN. |
| Node.js / Python on the host | **Not needed** | Everything runs in containers. |
| A CloudMR account | On the team deployment | Needed for [section 6](#6-authenticate-with-the-team-cloudmr-backend). Ask the team lead if you don't have one. |

## 4. Configuration

All configuration is in one file, `cloudmr/.env`, read by `cloudmr/docker-compose.yml`. Start from [`cloudmr/.env.example`](.env.example). `cloudmr/.env` is git-ignored: never commit it, paste it into a chat or issue, or send it to anyone.

| Variable | Used by | Value |
|---|---|---|
| `WEBUI_SECRET_KEY` | webui | **Generate** (`openssl rand -hex 32`). Signs Open WebUI sessions. |
| `ADAPTER_API_KEY` | webui, adapter | **Generate.** The API key Open WebUI uses for the adapter. |
| `FORWARD_USER_INFO_HEADER_JWT_SECRET` | webui, adapter | **Generate.** Signs the forwarded user identity. |
| `CLOUDMR_API_BASE_URL` | adapter | From the team lead: `https://<api-id>.execute-api.<region>.amazonaws.com/Prod` |
| `COGNITO_REGION` | adapter | From the team lead (`us-east-1`) |
| `COGNITO_USER_POOL_ID` | adapter | From the team lead |
| `COGNITO_APP_CLIENT_ID` | adapter | From the team lead |
| `CLOUDMR_LIVE_AUTH_ENABLED` | adapter | `true`: enables the CloudMR sign-in page |
| `CLOUDMR_TOKEN_REFRESH_ENABLED` | adapter | `false`: keep it off ([section 9](#9-limitations-and-troubleshooting)) |
| `CLOUDMR_BRAIN_CALLS_ENABLED` | adapter | `true`: real Brain replies. Chat only; never submits jobs. |
| `CLOUDMR_UPLOADS_ENABLED` | adapter | `true`: `.dat` uploads |
| `CLOUDMR_UPLOAD_CLOUDAPP_NAME` | adapter | `MR Optimum` |
| `CLOUDMR_UPLOAD_MAX_BYTES` | adapter | `2147483648` (2 GiB) |
| `WEBUI_PORT` / `LINK_PORT` | all | `3001` / `8002`. Change them only if those ports are taken. |
| `CLOUDMR_IMAGE_TAG` | compose | Optional. Image version; defaults to the release in the compose file (`2026.12.15`). `local` = your own build. |

The three generated secrets are **your own**. Each teammate generates new ones. They are local to your machine and give no access to CloudMR. The CloudMR and Cognito values are identifiers of the shared deployment, not secrets, but this repository is public, so they are not written here.

The compose file sets the rest of the configuration itself, so there is nothing to click in the admin panel:

- **Model connection.** `OPENAI_API_BASE_URLS=http://adapter:8000/v1`, with the adapter API key and the custom headers `X-CloudMR-Task: v1:{{TASK}}` and `X-CloudMR-User-Message-Id: {{USER_MESSAGE_ID}}`. Ollama is off.
- **Identity forwarding.** `ENABLE_FORWARD_USER_INFO_HEADERS=true` and the JWT secret, with a 300 s lifetime.
- **Background features that would reach CloudMR as fake user messages are off.** These are automations, automation webhooks, sub-agents, channels and memory background review.
- **New accounts** after the first one are `pending` until an admin approves them.
- **Fixed internal wiring:** `OPEN_WEBUI_PUBLIC_URL=http://localhost:<WEBUI_PORT>`, `OPEN_WEBUI_INTERNAL_URL=http://webui:8080`, `CLOUDMR_LINK_PUBLIC_ORIGIN=http://localhost:<LINK_PORT>`.

> **The Open WebUI settings above are applied on the first start of an empty data volume only.** Open WebUI then keeps them in its database. To change them later, use Admin Settings → Connections or Settings → General, or start over with `docker compose ... down -v`, which **deletes all local chats and accounts**. The adapter's settings are read on every start.

## 5. Install and start from a fresh install

Run every command from the frontend repository root unless the step says otherwise.

**1. Clone the repository.**

```bash
git clone -b cloudmr-integration https://github.com/Fredericqd2044/open_web_gui_application-.git cloudmr-open-webui
cd cloudmr-open-webui
```

**2. Create `cloudmr/.env` and generate your secrets.**

```bash
cp cloudmr/.env.example cloudmr/.env && chmod 600 cloudmr/.env
for k in WEBUI_SECRET_KEY ADAPTER_API_KEY FORWARD_USER_INFO_HEADER_JWT_SECRET; do
  sed -i.bak "s/^$k=\$/$k=$(openssl rand -hex 32)/" cloudmr/.env
done
rm cloudmr/.env.bak
```

Then open `cloudmr/.env` in an editor and fill in `CLOUDMR_API_BASE_URL`, `COGNITO_REGION`, `COGNITO_USER_POOL_ID` and `COGNITO_APP_CLIENT_ID` with the values from the team lead. To check the result without printing any values:

```bash
grep -cE '^(WEBUI_SECRET_KEY|ADAPTER_API_KEY|FORWARD_USER_INFO_HEADER_JWT_SECRET)=[0-9a-f]{64}$' cloudmr/.env   # must print 3
grep -c '<' cloudmr/.env                                                                                         # must print 0
```

**3. Load the prebuilt images.** Get the archive for your architecture from the team's shared folder: `cloudmr-images-2026.12.15-arm64.tar.gz` or `cloudmr-images-2026.12.15-amd64.tar.gz`, plus `SHA256SUMS`. Then run:

```bash
docker version --format '{{.Server.Arch}}'           # arm64 or amd64: pick the matching archive
shasum -a 256 -c SHA256SUMS --ignore-missing          # Linux: sha256sum -c SHA256SUMS --ignore-missing
docker load -i cloudmr-images-2026.12.15-<arch>.tar.gz
docker image ls | grep -E 'cloudmr-(webui|adapter) +2026.12.15'   # both images listed
```

**4. Start the stack** from the repository root:

```bash
docker compose -f cloudmr/docker-compose.yml --env-file cloudmr/.env up -d --wait --no-build
```

`--no-build` makes Compose use the loaded images and never build anything. `--wait` returns once Open WebUI and the adapter report healthy and the gateway has started. The first start takes about 1–2 minutes, while Open WebUI initializes its database.

**5. (Alternative) Build from source.** Skip this if you loaded the images. It is for maintainers who changed the frontend or adapter, or when no archive is available. It needs 8 GB of Docker memory and takes 15–30 minutes.

```bash
cloudmr/scripts/build-frontend.sh            # compiles the frontend into ./build
CLOUDMR_IMAGE_TAG=local docker compose -f cloudmr/docker-compose.yml --env-file cloudmr/.env up -d --wait --build
```

The script copies the source into a `node:22-bookworm-slim` container, runs `npm ci`, fetches the Pyodide packages, runs the Vite build, and writes `./build`. Nothing else in your checkout changes. Stop all other containers first.

If the build stops with exit code 137 (container killed) or with `JavaScript heap out of memory` (exit code 134), it ran out of memory. Make sure Docker has at least 8 GB. The defaults (`BUILD_MEMORY=7g`, `NODE_HEAP_MB=6144`) are the smallest verified settings; a 5 GB heap is not enough. With `CLOUDMR_IMAGE_TAG=local`, the stack uses your own images (`cloudmr-webui:local`, `cloudmr-adapter:local`) instead of the shared ones.

**6. Check that it is running.**

```bash
docker compose -f cloudmr/docker-compose.yml --env-file cloudmr/.env ps
docker compose -f cloudmr/docker-compose.yml --env-file cloudmr/.env logs adapter | grep -E "CloudMR|uploads"
curl -s -o /dev/null -w "%{http_code}\n" http://localhost:3001/                       # 200
curl -s -o /dev/null -w "%{http_code}\n" http://localhost:3001/cloudmr-api/uploads/status   # 401 (not signed in)
```

The adapter log should include `CloudMR Brain calls: enabled (chat only, no job submission)` and `CloudMR .dat uploads: enabled (app='MR Optimum', max 2048 MB)`.

**7. Open http://localhost:3001.** Use exactly `localhost`, not `127.0.0.1`; [section 9](#9-limitations-and-troubleshooting) explains why. Create your account; on a fresh volume, the first account becomes the local admin.

**Everyday commands**

```bash
# Stop, keeping all data:
docker compose -f cloudmr/docker-compose.yml --env-file cloudmr/.env down

# Start again later:
docker compose -f cloudmr/docker-compose.yml --env-file cloudmr/.env up -d --wait --no-build

# New image release: load the new archive, set CLOUDMR_IMAGE_TAG=<version> in
# cloudmr/.env (or pull the branch, which updates the default), then:
docker compose -f cloudmr/docker-compose.yml --env-file cloudmr/.env up -d --wait --no-build

# Maintainers, after changing the adapter source (signs everyone out of CloudMR):
CLOUDMR_IMAGE_TAG=local docker compose -f cloudmr/docker-compose.yml --env-file cloudmr/.env up -d --wait --build adapter

# Follow the logs:
docker compose -f cloudmr/docker-compose.yml --env-file cloudmr/.env logs -f adapter

# Delete everything, including local chats and Open WebUI accounts:
docker compose -f cloudmr/docker-compose.yml --env-file cloudmr/.env down -v
```

**Adapter unit tests** (optional):

```bash
docker build --target test -t cloudmr-adapter:test cloudmr/adapter && docker run --rm cloudmr-adapter:test
```

## 6. Authenticate with the team CloudMR backend

There are two separate accounts.

1. **Open WebUI account** (local to your machine). Create it at http://localhost:3001; this is created in step 7 of section 5. It is stored only in your local Docker volume.
2. **CloudMR account** (the team deployment). You link it once per adapter start:
   1. Start a **new, saved chat** (not a temporary chat) with the model **`cloudmr-brain`**, and send any message.
   2. The reply is **"CloudMR authentication is required."** with a **Connect your CloudMR account** link to `http://localhost:8002/link/start?code=…`.
   3. Open the link **in the same browser**, while still signed in to Open WebUI. The link works once, for 10 minutes.
   4. Sign in with your CloudMR email (or user name) and password **on that page**. Never type your CloudMR password into the chat.
   5. The page confirms the link. Go back to the chat and send your message again.

You don't need a CloudMR token, an AWS key or a password in any file. The adapter receives the Cognito ID token from the sign-in, verifies it against the deployment's Cognito keys, and keeps it **in memory only**. The same page has a **Disconnect** button.

You must sign in again:

- when the ID token expires (about 60 minutes; refresh is deliberately disabled), and
- after every adapter restart or rebuild.

In both cases the chat shows a new link.

## 7. Test real agent replies and memory

**Real replies**

1. Check that the adapter log says `CloudMR Brain calls: enabled` (section 5, step 6). If it says `disabled (replies are mock)`, replies start with *"Hello! I am CloudMR Brain (Mock Mode)."*
2. In a linked chat with `cloudmr-brain`, ask something only Brain can answer, for example *"What can you help me with in CloudMR?"* or *"List my CloudMR data files."* The reply should come from Brain and stream in after a few seconds.
3. Check the adapter log for each message. You should see `user chat: ... brain_call=chat`, followed by `brain chat: ... status=...`, and no `brain chat failed`:

   ```bash
   docker compose -f cloudmr/docker-compose.yml --env-file cloudmr/.env logs --since 5m adapter
   ```

**Conversation memory.** Brain keeps memory per CloudMR session. The adapter maps each Open WebUI chat to one stable session ID, derived from your Open WebUI user, your CloudMR account and the chat ID.

1. In one chat: *"Remember that my test subject is phantom-A."* Then, in the same chat: *"What is my test subject?"* Brain should answer phantom-A.
2. Start a **new** chat and ask the same question. Brain shouldn't know. A new chat is a new session.
3. Restart the adapter (`docker compose ... restart adapter`), sign in again through the new link, and ask in the **first** chat again. Brain should still remember, because the session ID is stable across restarts.

**What does *not* reach Brain.** Only the text of your latest message, plus the `.dat` file note, is sent to Brain. Open WebUI's own *Memories* (Settings → Personalization), system prompts and earlier messages stay in Open WebUI. Brain's memory is its own session memory.

**Background tasks.** Chat titles, tags and follow-up suggestions are answered by the adapter locally (`X-CloudMR-Task`). They never reach Brain and don't add to its memory.

**Jobs.** This build never approves or submits a CloudMR computation job, even if Brain proposes one.

## 8. Upload `.dat` files

**Test files.** Use Siemens raw `.dat` files, for example the team's *BrainSingleSlice* Signal/Noise pair. They are not stored in any repository, so ask the team lead for the shared copy. Give every upload a **unique file name**, such as `yourname-20261215-BrainSingleSliceSignal.dat`. Otherwise you may shadow files that already exist in the team account.

**Upload a file**

1. Link your CloudMR account first (section 6).
2. In a saved chat with `cloudmr-brain`, attach the `.dat` file with **+** or drag and drop.
3. The chip shows **CloudMR file** with a progress bar: about 10% for the MD5 checksum in the browser, then the upload. The browser sends the file directly to S3 in 10 MiB parts, three at a time, with retries. The file never passes through Open WebUI or the adapter, and Open WebUI does not index or embed it.
4. When the chip is complete, write your message, for example *"Describe the file I attached."*, and send it.

   The adapter attaches the file to that message and gives Brain the CloudMR file ID, sent as `selectedFileIds`, with a short note. Brain can refer to the file by ID; this build doesn't start reconstructions or other jobs.

**Rules**

| Rule | Value |
|---|---|
| Extension | `.dat` only. Other files use Open WebUI's normal file handling. |
| Size | Up to 2 GiB (`CLOUDMR_UPLOAD_MAX_BYTES`) |
| Name | Letters, digits, space and `. _ ( ) + -`; it must start with a letter or digit; at most 196 characters; no `..` |
| Files per message | Up to 10 |

**Check the upload**

- The file appears in your CloudMR data for **MR Optimum** in the CloudMR web app, under your account.
- The upload status endpoint (`GET /cloudmr-api/uploads/status`) needs your Open WebUI token, so the simplest check is the UI.
- In the adapter log, look for `cloudmr upload initiated`, `cloudmr upload finalized` and, after you send, `cloudmr uploads attached` and `user chat attachments`. Only shortened IDs are logged, never URLs or tokens.

**Errors**

- **"Connect CloudMR"** toast: you aren't linked, or the sign-in expired. Click the action, sign in, and attach the file again.
- **Upload failed, or a network error:** remove the chip and attach the file again.
- **Removing a chip during the upload:** cancels it locally. CloudMR has no abort endpoint, so the parts already uploaded remain in S3 as an unfinished multipart upload.

## 9. Limitations and troubleshooting

### Current limitations

- **Sign-in is held in memory only.** An adapter restart or rebuild unlinks everyone. Run exactly one adapter process.
- **Re-sign-in about every hour.** Token refresh is off on purpose until a backend issue, reported to the CloudMR team, is fixed. Leave `CLOUDMR_TOKEN_REFRESH_ENABLED=false`.
- **One host name.** Open WebUI must be opened at `http://localhost:<WEBUI_PORT>`. Browsers share cookies across ports of the same host. The linking page at `localhost:<LINK_PORT>` relies on this to see your Open WebUI session.

  The side effect: **two Open WebUI instances on `localhost` (any ports) in the same browser overwrite each other's sign-in.** Use another browser or profile, or open the other instance on `127.0.0.1`.
- **Saved chats only.** Temporary chats have no chat ID and get *"CloudMR requires a saved conversation."*
- **Chat only.** No job submission or approval from Open WebUI.
- **Uploads**
  - Only `.dat` files go to CloudMR.
  - A cancelled upload leaves orphaned S3 parts, because CloudMR has no abort endpoint.
  - The adapter only finalizes uploads it started for your account, and checks that the finished file appears in your CloudMR data list.
  - The upload API is reached through the gateway only.
- **Open WebUI settings are seeded only on the first start** of a data volume (section 4).
- **Unsafe Open WebUI features.** Don't re-enable automations, sub-agents or channels while Brain calls are on. Their requests look like user messages to the adapter and would reach Brain.
- **Local development only.** Everything is HTTP on `127.0.0.1`. Production deployment needs HTTPS and a real host name, and the adapter switches would need reviewing.
- **Build memory.** The frontend build needs about 6–7 GB. On an 8 GB machine, stop **all** other containers while it runs.

### Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `build-frontend.sh` stops with exit code 137, `JavaScript heap out of memory`, or Docker Desktop restarts | The build ran out of memory | Give Docker 8 GB or more and stop all other containers during the build. Don't go below the default limits. |
| `pull access denied for cloudmr-webui` or `No such image: cloudmr-webui:2026.12.15` | The image archive isn't loaded, or `CLOUDMR_IMAGE_TAG` doesn't match the loaded version | Run `docker load` (section 5, step 3). Check with `docker image ls \| grep cloudmr`. |
| `exec format error`, or a warning that the image platform doesn't match | Archive for the wrong architecture | Load the archive matching `docker version --format '{{.Server.Arch}}'` |
| A source build fails with `"/build": not found` or an empty context | The frontend hasn't been built yet | Run `cloudmr/scripts/build-frontend.sh` first |
| `required variable ... is missing a value` | A secret is empty in `cloudmr/.env` | Run the secret-generation loop again (section 5, step 2) |
| `Bind for 127.0.0.1:3001 failed: port is already allocated` | Another container or app uses the port | Change `WEBUI_PORT` or `LINK_PORT` in `cloudmr/.env`. Use the new port in the browser. |
| The browser is redirected from `127.0.0.1:3001` to `localhost:3001` | This is intended | Always use `localhost` |
| No `cloudmr-brain` in the model list | The data volume existed before, so the connection wasn't seeded; or the API key differs | Admin Settings → Connections: URL `http://adapter:8000/v1`, key = `ADAPTER_API_KEY`, headers as in section 4. Or start over with `down -v`. |
| Every reply is "CloudMR authentication is required." | Not linked, the token expired, or the adapter restarted | Follow the link (section 6) |
| The linking page says the browser is not signed in to Open WebUI | Open WebUI was opened on another host name, the session ended, or another `localhost` Open WebUI replaced the cookie | Sign in at `http://localhost:<WEBUI_PORT>` in the same browser, then ask the chat for a new link |
| The linking page says sign-in is not configured | Cognito or API values are missing or malformed, or `CLOUDMR_LIVE_AUTH_ENABLED` isn't exactly `true` | Fix `cloudmr/.env`, then `up -d adapter` |
| Sign-in fails with "Invalid username or password" | Wrong credentials, or the account is disabled or pending in CloudMR | Check with the team lead. Accounts created by an admin may need a password change in the CloudMR web app first. |
| Replies are mock text | `CLOUDMR_BRAIN_CALLS_ENABLED` isn't `true`, or sign-in isn't configured | Check the adapter startup log |
| "CloudMR requires a saved conversation." | Temporary chat | Use a normal chat |
| `.dat` attach shows "Connect CloudMR" | Not linked | Link, then attach again |
| `.dat` stays at 0% or fails at the upload step | S3 isn't reachable, or a proxy or VPN blocks `*.s3.amazonaws.com` | Check the network. The browser must reach S3 directly. |
| `/cloudmr-api/uploads/status` returns 400 `invalid_host` | The request didn't come through the gateway's host name | Use `http://localhost:<WEBUI_PORT>` |
| The chat reply hangs, then times out | Brain is slow or unavailable | Check `logs adapter` for `brain chat failed: reason=…` |
| Changes to the Open WebUI environment have no effect | Settings are persisted after the first start | Change them in the admin UI, or use `down -v` (this deletes local data) |
