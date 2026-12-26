# Setup checklist

Tick these in order. Steps 1–4 are enough to go live on Discord, Telegram and WhatsApp; add the other platforms
whenever you like. Every secret goes in **GitHub → this repo → Settings → Secrets and variables → Actions →
New repository secret**, with exactly the name shown. Details for each step are in the [README](../README.md#credential-guide).

## 1. Repository (once)

- [ ] The repository is **public** (needed for Instagram images; secrets stay private).
- [ ] **Settings → Actions → General → Workflow permissions → Read and write permissions** → Save.
- [ ] The **Actions** tab shows the `ci` run green ✅ (tests, lint, workflow lint).

## 2. Source sheet

- [ ] Google Sheet made from [`SHEET_TEMPLATE.csv`](SHEET_TEMPLATE.csv) (File → Import), one row per event, `rank` 1–10.
- [ ] `deadline` filled for every event, so closed events are skipped automatically.
- [ ] Published: **File → Share → Publish to web → the tab → CSV → Publish**.

| Secret | Value |
|---|---|
| `SHEET_CSV_URL` | the published CSV link |

## 3. Discord and Telegram

| Secret | Where it comes from | Expires |
|---|---|---|
| `DISCORD_WEBHOOK_URL` | Server Settings → Integrations → Webhooks → New Webhook → Copy Webhook URL | never |
| `TELEGRAM_BOT_TOKEN` | @BotFather → `/newbot` | never |
| `TELEGRAM_CHANNEL_ID` | `@channelname`, or `-100…` for a private channel. The bot must be an **admin with Post Messages**. | never |
| `TELEGRAM_OWNER_CHAT_ID` | send `/start` to your bot, then open `https://api.telegram.org/bot<TOKEN>/getUpdates` → `chat.id` | never |

The WhatsApp relay needs nothing more: it uses the bot and your owner chat id.

## 4. Check, preview, go live

- [ ] **Actions → post → Run workflow**, `mode = check` → every configured row ✅ (❌ rows say what to fix).
- [ ] On that run's page, download **post-preview** (bottom, under Artifacts), unzip, open `index.html`: every
      post for today's 3 slots on every platform, and the Instagram cards. Check one reads right.
- [ ] `mode = post`, `dry_run = true` → the log shows each post's full text. Read one.
- [ ] `dry_run = false`, `platforms = discord,telegram` → the posts appear (use test channels first if you prefer).
- [ ] Leave it: the schedule posts at 09:00, 13:00 and 18:00 IST.

## 5. Optional: AI writing (free)

| Secret | Where it comes from | Expires |
|---|---|---|
| `GEMINI_API_KEY` | aistudio.google.com → Get API key. **Do not enable billing.** | never |

## 6. Optional: more platforms

Add the secrets, then set `enabled: true` for the platform in `config.yaml` and commit.

| Platform | Secrets | Expires |
|---|---|---|
| LinkedIn | `LINKEDIN_ACCESS_TOKEN` (scopes `openid profile w_member_social`); optional `LINKEDIN_PERSON_URN` | ~60 days, warned 1–2 weeks before |
| Instagram | `IG_USER_ID`, `IG_ACCESS_TOKEN`, `IG_API_HOST` = `graph.instagram.com` for Instagram Login tokens | 60 days, warned 1–2 weeks before |
| Instagram auto-refresh | `GH_PAT` (fine-grained, **Secrets: Read and write** on this repo) | your choice |
| Bluesky | `BLUESKY_HANDLE`, `BLUESKY_APP_PASSWORD` (an App Password, never your login password) | never |
| Mastodon | `MASTODON_INSTANCE` (e.g. `mastodon.social`), `MASTODON_ACCESS_TOKEN` (scopes `write:statuses write:media`) | never |
| YouTube Shorts | `YT_CLIENT_ID`, `YT_CLIENT_SECRET`, `YT_REFRESH_TOKEN` (steps below) | never, once the app is *In production* |
| Instagram Reels | nothing new: the Instagram secrets above | as Instagram |

Run `mode = check` again after adding any of them.

**YouTube Shorts, once (about 15 minutes; full steps in the README's YouTube section):**

- [ ] console.cloud.google.com → new project → **Enable** *YouTube Data API v3*.
- [ ] OAuth consent screen → External → **Publish app** (status *In production*, or sign-in expires after 7 days).
- [ ] Create an OAuth client of type **Desktop app** → secrets `YT_CLIENT_ID`, `YT_CLIENT_SECRET`.
- [ ] On your computer: `pip install -e .` then `python -m hack2rise_poster youtube-auth` → secret `YT_REFRESH_TOKEN`.
- [ ] `platforms.youtube.enabled: true` → `mode = check` shows your channel.
- [ ] Send Google's free [YouTube API audit form](https://support.google.com/youtube/contact/yt_api_form): until it
      passes, uploads arrive **private** (make them public in YouTube Studio meanwhile).
- [ ] `mode = check` again: the **post-preview** now has each slot's video, title and tags. Watch one.

## 7. Optional settings

| Setting | Where | When |
|---|---|---|
| `SITE_URL` | repository **variable** (Variables tab) or secret | the Hack2Rise site moves to a new domain |
| `IG_API_VERSION` | secret | Meta retires the version in `config.yaml` (the error says so) |
| `CARD_BASE_URL` | secret | you host Instagram cards somewhere other than this public repo |
| `brand.cta`, `brand.tagline`, `brand.hashtags` | `config.yaml` | you want different wording |
| `source.date_order: mdy` | `config.yaml` | your sheet writes dates month-first (12/20/2026) |
| `video.seconds`, `video.music` | `config.yaml` | a longer Short (10–60 s), or no music / your own track |
| `platforms.youtube.privacy` | `config.yaml` | upload as `unlisted` or `private` instead of `public` |

## Every 60 days

- [ ] When Telegram says a LinkedIn or Instagram token expires soon: make a new one, update the secret. That's all.
