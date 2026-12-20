# TechPulse Auto-Poster

Every day at **09:00, 13:00 and 18:00 IST**, GitHub Actions takes the next item from the TechPulse top 3
and posts it to **Discord, Telegram, LinkedIn, Instagram, Bluesky and Mastodon**. For **WhatsApp** you get
a ready-to-send message in your Telegram with a one-tap *Open in WhatsApp* button.

- **Cost: zero.** GitHub Actions is free for public repos. Every platform API used is free. AI writing
  uses Gemini's free tier, and if that fails or runs out, built-in templates write the post (no network,
  no cost). Keep billing **off** in Google AI Studio and nothing can ever be charged.
- **No server, no n8n.** GitHub's scheduler runs everything.
- **You only fill in credentials.** Every platform is optional: a missing secret just skips that platform.
- **Never double-posts.** Every post is recorded in `state/posted_log.json`, which is committed back to the repo.

```
cron (3x/day) -> read Google Sheet / RSS -> pick item for the slot -> skip what was already posted
  -> write posts (Gemini, else templates) -> check length/links/banned words -> post to each platform
  -> WhatsApp-ready message to your Telegram -> save state -> commit
```

## Setup (about 20 minutes, once)

1. **Create a new public GitHub repo** (e.g. `techpulse-auto-poster`) and push this folder to it.
   Keep it separate from the website repo, so the 3 daily state commits never redeploy your site.
   Public is required for Instagram (the card image needs a public URL). Secrets stay hidden in public repos.
2. **Make the source sheet** ([below](#source-google-sheet)) and publish it as CSV.
3. **Get credentials** for the platforms you want ([guide below](#credential-guide)). Start with Discord + Telegram.
4. **Add them as secrets:** repo **Settings → Secrets and variables → Actions → New repository secret**.
   Use exactly the names in `.env.example`. Skip any you don't use.
5. **Turn platforms on** in `config.yaml` (`enabled: true`). Discord, Telegram and the WhatsApp relay are on by default.
6. **Test** ([below](#testing)), then just leave it. The schedule runs by itself.

### Source: Google Sheet

Make a sheet with these columns (first row = headers):

| rank | title | url | summary | image_url |
|---|---|---|---|---|
| 1 | Smart India Hackathon 2026 registrations open | https://final-techpullse.vercel.app/hackathons/sih-2026 | Teams of 6, ₹1,00,000 per problem. | (optional) |

- Slot 1 posts rank 1, slot 2 rank 2, slot 3 rank 3. Add ranks 4 to 10 as backups: if a top item was already
  posted, the next unposted backup is used. Update the sheet whenever you like; posted items are never repeated.
- **File → Share → Publish to web → (choose the tab) → Comma-separated values (.csv) → Publish.** Copy the link
  into the secret `SHEET_CSV_URL`.
- Prefer RSS? Put a feed URL in `SOURCE_URL` instead (used only when `SHEET_CSV_URL` is empty).

## Credential guide

For each platform: where to click, which secret gets which value, how to test, when it expires.
After adding secrets, run **Actions → post → Run workflow** with `dry_run=true`, or `test-credentials` locally.

### Discord
1. Server Settings → **Integrations → Webhooks → New Webhook** → pick the channel → **Copy Webhook URL**.
2. Secret `DISCORD_WEBHOOK_URL` = that URL.
- Never expires (unless you delete the webhook). Test: `test-credentials` shows the webhook name.

### Telegram (channel + your private alerts)
1. In Telegram, open **@BotFather** → `/newbot` → choose a name → copy the token → secret `TELEGRAM_BOT_TOKEN`.
2. Channel: **Channel → Administrators → Add admin →** your bot, with **Post Messages** on.
   Secret `TELEGRAM_CHANNEL_ID` = `@yourchannelname` (public) or the numeric id `-100…` (private).
3. Your alerts + WhatsApp-ready messages: open your bot and send `/start`. Then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser and copy `"chat":{"id": …}` from your message →
   secret `TELEGRAM_OWNER_CHAT_ID`. (Private channel id: post something in the channel and it appears there too.)
- Never expires. Test: `test-credentials` shows the bot and channel name.

### WhatsApp (Group + Channel): relay
WhatsApp has **no official free API** for posting to Groups or Channels, and unofficial tools get numbers banned
and have shipped malware. So nothing posts to WhatsApp directly. Instead, each slot sends you a **"WhatsApp ready"**
message on Telegram:
- **Group:** tap **Open in WhatsApp** → choose the group → Send (one tap + one choice).
- **Channel:** copy the text in the grey box → paste into your Channel.

Needs only `TELEGRAM_BOT_TOKEN` + `TELEGRAM_OWNER_CHAT_ID`.

### LinkedIn (personal profile)
1. [developers.linkedin.com](https://developers.linkedin.com) → **Create app**. It must be linked to a LinkedIn
   **Company Page** (create a free "TechPulse" page if you don't have one).
2. **Products** tab → add **Share on LinkedIn** and **Sign In with LinkedIn using OpenID Connect**.
3. **Auth** tab → **OAuth 2.0 tools → Token generator** → scopes `openid profile w_member_social` → sign in → copy the
   access token → secret `LINKEDIN_ACCESS_TOKEN`. (`LINKEDIN_PERSON_URN` is optional; it is looked up automatically.)
4. `config.yaml` → `platforms.linkedin.enabled: true`.
- **Expires after about 60 days. There is no refresh on this product.** The weekly health check messages you on
  Telegram 7 days before. Renewing takes 2 minutes: repeat step 3 and update the secret. The new token is detected
  automatically and the countdown resets.
- If LinkedIn rejects the API version, the error tells you: set `platforms.linkedin.version` to a recent `YYYYMM`
  (default `auto` already uses the month from two months ago).

### Instagram (Business or Creator account)
1. Switch the Instagram account to **Professional (Business or Creator)**.
2. [developers.facebook.com](https://developers.facebook.com) → **Create app** → add the **Instagram** product.
3. Easiest path: **API setup with Instagram login** → add your account → **Generate token**.
   Secrets: `IG_ACCESS_TOKEN` = token, `IG_USER_ID` = the numeric account id shown there,
   `IG_API_HOST` = `graph.instagram.com`.
   (Facebook Login path: the account must be linked to a Facebook Page; get a long-lived token with
   `instagram_basic` + `instagram_content_publish` and leave `IG_API_HOST` empty.)
4. `config.yaml` → `platforms.instagram.enabled: true`. **The repo must be public** (the card image URL).
- Posting to your **own** account works with the app in development mode with you as admin/tester. Meta changes
  review rules often: confirm in the Meta docs.
- **Token lasts 60 days.** Health check warns 7 days before. Optional auto-refresh (Instagram Login tokens only): create a
  fine-grained GitHub token with **Secrets: Read and write** on this repo → secret `GH_PAT`. The weekly job then
  refreshes the token and updates `IG_ACCESS_TOKEN` itself.
- If posting fails with *Page Publishing Authorization*, complete PPA for the linked Facebook Page in Meta Business Suite.

### Bluesky
Settings → **Privacy and security → App passwords → Add** → secrets `BLUESKY_HANDLE` (e.g. `techpulse.bsky.social`)
and `BLUESKY_APP_PASSWORD`. Never use your main password. `platforms.bluesky.enabled: true`. Never expires.

### Mastodon
Preferences → **Development → New application** → scope `write:statuses` → **Submit** → open it → copy
**Your access token** → secret `MASTODON_ACCESS_TOKEN`; secret `MASTODON_INSTANCE` = e.g. `mastodon.social`.
`platforms.mastodon.enabled: true`. Never expires.

### Gemini (optional AI writing, free)
[aistudio.google.com](https://aistudio.google.com) → **Get API key → Create API key** → secret `GEMINI_API_KEY`.
Do **not** set up billing: then only the free tier is used and you can never be charged. Check the Rate Limits page
there for current free limits (we use about 3 to 6 calls a day). If a model name stops working,
edit `ai.models` in `config.yaml`; `test-credentials` lists which configured models your key can use.

### X / Twitter
Not built: the free X API is too limited for reliable posting. The adapter is a stub that always skips.

## Testing

**On GitHub (recommended):** Actions → **post** → **Run workflow**:
1. `dry_run=true` (default): shows every post it *would* send in the log, sends nothing.
2. `dry_run=false`, `platforms=discord,telegram`, aimed at private test channels first.
3. Then let the schedule run. Each run has a summary table (platform, status, AI or template).

**On your computer** (Python 3.11+):
```bash
pip install -e ".[dev]"
cp .env.example .env            # fill in what you have; .env is never committed
python -m techpulse_poster dry-run --slot 1            # works with zero credentials (uses a sample feed)
python -m techpulse_poster test-credentials           # green/red table, posts nothing
python -m techpulse_poster run --slot 1 --platforms discord   # real post
pytest -q && ruff check .
```

## Everyday changes

| Want to… | Edit |
|---|---|
| Change post times | the 3 `cron` lines in `.github/workflows/post.yml` (UTC; IST = UTC+5:30) and their `case` lines |
| Change tone, banned words, hashtags | `memory/style_guide.md` (fed to the AI every run) |
| Change the no-AI fallback posts | `memory/templates/<platform>.j2` |
| Turn a platform on or off | `config.yaml` → `platforms.<name>.enabled` |
| Brand colours, site link, hashtags | `config.yaml` → `brand` |
| Record an older token's real issue date | `python -m techpulse_poster token-issued linkedin 2026-12-01` |

## Troubleshooting

| Symptom | Fix |
|---|---|
| A platform shows `skipped: missing secret(s)` | Add the named secret (exact name) or leave it off. |
| `token expired or lacks permission` | Renew that platform's token (section above) and update the secret. |
| You get a Telegram "❌ … failed" alert | The other platforms still posted. Read the error, fix, and it retries that platform at the next slot. |
| `nothing to post` | Every item up to rank 10 is already posted: refresh the sheet. |
| `Source failed` | Re-publish the sheet as CSV, check `SHEET_CSV_URL`. |
| Instagram `repository is private` | Make the repo public (or host cards elsewhere and set `CARD_BASE_URL`). |
| `Commit state` step fails to push | Repo Settings → Actions → General → Workflow permissions → Read and write; no branch protection on the default branch. |
| Scheduled runs stopped | GitHub pauses schedules after 60 days of no activity; the weekly heartbeat prevents it. Re-enable under Actions if needed. |
| Posts arrive a few minutes late | Normal: GitHub cron can start late. Nothing is lost. |

## Assumptions and deviations (flagged)

- **Separate repo** from the TechPulse website, so state commits don't redeploy it.
- **LinkedIn version `auto`** instead of the spec's fixed `202504`, which is past LinkedIn's ~1-year support window by
  Dec 2026. Pin any `YYYYMM` in `config.yaml` to override.
- **Scheduled runs are live, manual runs default to dry.** The spec's one-line expression would have made every run a
  dry run; the workflow uses a small shell step instead (it also sanitises the free-text `platforms` input).
- **No paid AI provider.** The spec's optional Anthropic provider was left out because the requirement is zero API cost.
- **Instagram API version** defaults to `v23.0` (configurable via `config.yaml` or `IG_API_VERSION`).
- **Discord payload** adds `allowed_mentions: {parse: []}` so text from the source can never ping `@everyone`.
- **Template posts** are checked for length, links and placeholders, but not for banned words or hashtags: those could
  only come from quoted source text and must not block a post. AI posts get the full check.
- **Token expiry** is tracked from the first day the poster sees a token (a short fingerprint, never the token itself).
- **Card cleanup:** cards in `docs/cards/` accumulate (~60–100 KB each, ~3 a day). Delete old ones whenever you like.

## Not verifiable offline

Everything above is covered by mocked tests (115 tests, no real network). These need your real accounts:
the live API responses of each platform, Gemini model names available to your key, whether your Meta app/Page needs
review or PPA, LinkedIn's currently accepted version, and the raw.githubusercontent.com image URL being fetched by Instagram.
`test-credentials` plus one manual run with `dry_run=false` checks all of these.
