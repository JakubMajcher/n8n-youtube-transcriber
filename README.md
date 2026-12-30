# n8n YouTube Transcriber - n8n + Whisper large-v3

A self-contained project for producing full YouTube video transcripts: with timestamps, speaker labels and paragraphs, plus a simple page that shows live progress.

![Architecture](docs/architecture.svg)

The project has two parts:

- **`yt-transcriber`** - a small Python HTTP container. It downloads YouTube audio with `yt-dlp`, cuts it with ffmpeg into two chunk sets and serves the chunks to the n8n workflow. It also serves the form page and progress bar.
- **n8n workflow** (`workflow/youtube-transcript.json`) - validates the link and password, runs transcription through OpenRouter (Whisper), merges results, identifies speakers, builds paragraphs and returns ready-to-read HTML.

The repository contains no secrets or private instance data: no tokens, cookies, passwords, domains or workflow IDs. Every such place is a placeholder (`CHANGE_ME`, `.env`).

## How it works

```
browser
   |  http://HOST:YT_PORT  (form + progress)
   v
yt-transcriber --POST /start--> n8n (form /form/youtube-transcript)
   ^                                  |
   |  /jobs/<id>/chunks/<set>/<n>     |  loop over chunks (batch 4)
   +---------- audio base64 ----------+
                                      v
                              OpenRouter: Whisper large-v3
                                      |
                                      v
                       sentence merge + deduplication + speakers
                       (Gemini Flash Lite on text)
                                      |
                                      v
                        HTML with paragraphs, timestamps, speakers
```

Step by step:

1. `yt-transcriber` downloads audio (`yt-dlp`, optionally with cookies) and reads its duration with `ffprobe`.
2. Audio is cut into two sets:
   - **A** - 30 s chunks from the start,
   - **B** - 45 s chunks with a 15 s offset.

   Different cut boundaries make the model produce different errors, so merging the two yields a fuller transcript.
3. n8n fetches chunks from `yt-transcriber` and sends them to OpenRouter using `openai/whisper-large-v3`. Chunks are processed in batches of 4 (`batchSize: 4`), with retries on transient errors.
4. Sentences are built from Whisper segments, and results from both sets are merged:
   - duplicates are detected by text similarity (Jaccard >= 0.85 against the last 8 sentences; the version with better `avg_logprob` is kept),
   - immediately repeated phrases (>= 5 words) are removed.
5. Speaker identification works on text, not audio: batches of about 5,500 characters go to `google/gemini-3.5-flash-lite` with a request to assign speaker numbers. Numbering is consistent across the whole video.
6. A paragraph starts when the speaker changes, on a pause longer than 3 s, or after about 450 characters. Sentences starting with a lowercase letter are appended to the previous paragraph.
7. The `yt-transcriber` page shows the stage, chunk counter and estimated remaining time. When done, it embeds the finished transcript and closes the n8n execution.

Why `whisper-large-v3` and not `turbo`: turbo dropped individual utterances when voices overlapped. In tests `large-v3` performed clearly better on the same material.

## Requirements

- Docker and Docker Compose v2.
- An OpenRouter account and API key. A balance of at least a dozen USD is recommended - with a low balance OpenRouter limits the number of parallel requests. A 45-minute video costs roughly `$0.05-0.07` (Whisper + speaker identification).
- About 2 GB RAM is enough. Most of the memory is used by n8n, not by the transcriber itself.
- Internet access to YouTube and OpenRouter.
- Optional: a YouTube cookies file, if the server gets a bot check (`Sign in to confirm you're not a bot`).

## Quick start

### 1. Prepare the repository and `.env`

```bash
git clone <REPO_URL> n8n-youtube-transcriber
cd n8n-youtube-transcriber

cp .env.example .env
```

Fill in `.env`:

- `N8N_WEBHOOK_URL` - public n8n address, e.g. `http://localhost:5678` or `https://your-host:port`.
- `N8N_BASIC_AUTH_USER` and `N8N_BASIC_AUTH_PASSWORD` - login for n8n/the form.
- `N8N_RUNNERS_AUTH_TOKEN` - a long random secret, e.g. from `openssl rand -hex 32`.
- `N8N_PORT` and `YT_PORT` - host ports (default `5678` and `8790`).

Do not commit `.env`.

### 2. Prepare the data directory and optional cookies

```bash
mkdir -p data/n8n
sudo chown -R 1000:1000 data/n8n
```

Without cookies (most local tests, or when YouTube does not block you):

```bash
: > yt-transcriber/cookies.txt
```

With cookies (when YouTube requires sign-in):

1. Sign in to YouTube in your browser.
2. Export `youtube.com` cookies in Netscape format (`cookies.txt`), e.g. with the "Get cookies.txt LOCALLY" extension.
3. Copy the file to `yt-transcriber/cookies.txt` and set permissions:

```bash
chmod 600 yt-transcriber/cookies.txt
```

`cookies.txt` is ignored by git. Do not publish it.

### 3. Start the containers

```bash
docker compose up -d --build
```

Check:

```bash
curl http://localhost:8790/health     # {"ok": true}
curl http://localhost:5678/healthz    # {"status":"ok"}
```

### 4. Import the workflow in n8n

1. Open `http://localhost:5678` (or your `N8N_PORT`) and sign in with the credentials from `.env`.
2. Open workflow import and select `workflow/youtube-transcript.json`.
3. In the **"Validate input"** node, change `const password = 'CHANGE_ME';` to your own password. Form users will use this password.
4. Create an **OpenRouter API** credential with your own key.
5. Assign that credential in the nodes:
   - **"Transcribe (OpenRouter)"**,
   - **"Identify speakers"**.
6. Save and **activate** the workflow (so the form is available in production).

The workflow uses the form path `youtube-transcript`, i.e. `http://HOST:PORT/form/youtube-transcript`. If you change the path, also update `N8N_FORM_PATH` in `.env` and the links in the **"Validate input"** node.

### 5. Use it

Main entry point - the page with progress:

```
http://HOST:YT_PORT
```

Paste a video link and the password set in the workflow. You will see the stage, chunk progress and the finished transcript.

Fallback entry point - the n8n form directly:

```
http://HOST:N8N_PORT/form/youtube-transcript
```

## Configuration

Variables in `.env`:

| Variable | Meaning | Default |
|---|---|---|
| `N8N_WEBHOOK_URL` | public n8n address used in form links | required |
| `N8N_BASIC_AUTH_USER` | n8n basic auth user | `admin` |
| `N8N_BASIC_AUTH_PASSWORD` | n8n basic auth password | required |
| `N8N_PORT` | n8n host port | `5678` |
| `YT_PORT` | `yt-transcriber` page/API host port | `8790` |
| `N8N_RUNNERS_AUTH_TOKEN` | shared secret for n8n and task-runners | required |
| `GENERIC_TIMEZONE` | n8n timezone | `Europe/Warsaw` |
| `N8N_FORM_PATH` | n8n form path | `/form/youtube-transcript` |

Key constants in code:

- `CHUNK_SETS` in `yt-transcriber/app.py` - audio cut sets. Default `(("a", 30, 0), ("b", 45, 15))`.
- `MAX_JOB_AGE` - after how many seconds `yt-transcriber` removes working files (default 3 h).
- `RECENT` and Jaccard thresholds in the **"Collect sentences"** node - sentence deduplication.
- `MAX_RETRIES` in the **"Check result"** node - number of chunk retries.
- `batchSize` in the **"Chunk loop"** node and in HTTP Request - number of parallel chunks (default 4; higher = faster but more RAM and risk of OpenRouter rate limits).

## `yt-transcriber` API

The container listens on internal port `8790`. It is published externally as `YT_PORT`.

| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | `{"ok": true}` |
| `GET` | `/` | form and progress page |
| `POST` | `/start` | JSON `{"link": "...", "password": "..."}` -> `{"id", "signature"}`; starts an n8n execution |
| `GET` | `/progress/<id>` | stage, `done`, `total`, `updated` |
| `GET` | `/status/<id>?signature=...` | execution status from n8n (`form-waiting`, `success`, `error`, ...) |
| `GET` | `/result/<id>?signature=...` | proxy of the finished result page from n8n |
| `POST` | `/result/<id>?signature=...` | closes the n8n form execution |
| `POST` | `/extract` | JSON `{"url": "..."}` -> `job_id`, `title`, `duration`, chunk list |
| `GET` | `/jobs/<job_id>/chunks/<set>/<n>` | audio chunk in base64 (e.g. `/chunks/a/0`) |
| `GET` | `/jobs/<job_id>/chunks/<n>` | shortcut for set `a` |
| `POST` | `/progress/<id>` | internal progress update from n8n |

`/jobs/...` is used by the workflow and requires no password - do not expose `YT_PORT` more widely than necessary, or put a reverse proxy with access control in front of it. The form has its own password in the workflow.

## Cleaning up old executions (optional)

n8n executions that wait to show the result (`waiting`) can stay in the database if the browser tab does not close cleanly. The workflow has standard n8n retention enabled in `.env` (`48 h`, max `300` executions).

Additionally, you can run `scripts/cleanup_old_executions.js`, which removes **only executions of this workflow**:

- older than 24 h,
- and `waiting` ones older than 1 h.

```bash
# Find the workflow ID in the URL after opening the workflow in n8n:
# http://HOST:N8N_PORT/workflow/<WORKFLOW_ID>
```

A sample cron entry is in `scripts/yt-transcript-cleanup.cron`. Replace `/opt/yt-transcriber` and `WORKFLOW_ID` in it, copy it to `/etc/cron.d/yt-transcript-cleanup` and set permissions `0644`.

The script requires the `n8nio/n8n:3.2.2` image (it uses the bundled `sqlite3` module). Manual run:

```bash
docker run --rm \
  -e WORKFLOW_ID=<ID> \
  -v "$PWD/data/n8n:/data" \
  -v "$PWD/scripts:/scripts" \
  --entrypoint node n8nio/n8n:3.2.2 /scripts/cleanup_old_executions.js
```

## Troubleshooting

**YouTube: bot check / "Sign in to confirm you're not a bot"**
Add `yt-transcriber/cookies.txt` (see above) and restart the container:
`docker compose restart yt-transcriber`.

**OpenRouter returns 401/402/429**
Check the key and balance. With a low balance OpenRouter may limit the number of parallel requests; reduce `batchSize` in the workflow or top up the account. Chunks with transient errors are retried, but after all attempts are exhausted the transcript will contain an error notice.

**The page shows "Waiting for server" or stays on `form-waiting` forever**
Check that n8n is running (`curl http://HOST:N8N_PORT/healthz`) and that `N8N_WEBHOOK_URL` points to an address reachable from the browser. Close/refresh old tabs from earlier versions. The cleanup script removes stuck `waiting` executions older than 1 h.

**Credential is missing after workflow import**
This is expected - the repository contains no credentials. Create an OpenRouter API credential and select it in both HTTP nodes.

**"Incorrect password"**
Change `const password = 'CHANGE_ME';` in the **"Validate input"** node to your password and save the workflow.

**"Task execution aborted because runner became unresponsive"**
Loops in Code must be cheap computationally. The project's repeat cleanup is linear (`O(n)`); do not replace it with an unbounded nested loop over all words.

## License

This project is licensed under the GNU General Public License v3.0. See [LICENSE](LICENSE) for the full text.
