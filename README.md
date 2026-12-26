# Hack2Rise Auto-Poster

Every day at **09:00, 13:00 and 18:00 IST**, GitHub Actions takes the next event from your Hack2Rise
"top picks" sheet and promotes it on **Discord, Telegram, LinkedIn, Instagram, Bluesky and Mastodon**, and as a
short vertical video on **YouTube Shorts and Instagram Reels**.
For **WhatsApp** you get a ready-to-send message in your Telegram with a one-tap *Open in WhatsApp* button.

Each post leads with the event and gives students the facts they need to decide: **when registration closes
(with a countdown), prizes, online or offline and the city, team size and organiser**. It then sends them to
Hack2Rise ("Check it against your CIE timetable before you register").

- **Cost: zero.** GitHub Actions is free for public repos, every platform API used is free, and AI writing uses
  Gemini's free tier. If AI is unavailable, built-in templates write the post (no network, no cost). Keep billing
  **off** in Google AI Studio and nothing can ever be charged.
- **Accurate.** Deadlines are read from the sheet in IST. Events whose registration has closed (or that are over) are never posted.
  AI text that mentions an amount or date not in your sheet is rejected and rewritten, or replaced by the template.
- **You only fill in credentials.** Every platform is optional: a missing secret just skips that platform.
- **Never double-posts.** Every post is recorded in `state/posted_log.json`, committed back to the repo.
- **Fails safe.** One platform failing never stops the others; a broken poster link means a text-only post; you get
  a Telegram alert for anything that needs you.

```
cron (3x/day) -> read Google Sheet (or RSS) -> drop events whose registration closed -> pick the event for the slot
  -> skip what was already posted -> download the poster once -> write posts (Gemini, else templates)
  -> check length / links / invented facts -> make one 15 s vertical video if Shorts/Reels are on
  -> post to each platform (poster or video attached, text-only if refused)
  -> WhatsApp-ready message to your Telegram -> save state -> commit
```

<img src="docs/sample-card.jpg" width="360" alt="Instagram card in the vibrant Hack2Rise style"> <img src="docs/sample-card-ticket.jpg" width="360" alt="Instagram card in the ticket style">

*The Instagram card made when an event has no poster of its own: `vibrant` (default, left) or `ticket`
(`card.theme` in `config.yaml`).*

<img src="docs/sample-short.jpg" width="740" alt="Four moments from the 15 second Short: countdown, facts, summary, register">

*The Shorts/Reels video, made for free on the runner: a countdown hook, the event facts, the poster or summary,
then "Register now". An original music track is generated for each event, so there are no copyright claims.*

**Start here:** [docs/SETUP_CHECKLIST.md](docs/SETUP_CHECKLIST.md) is a tick-list of every step and secret.
[docs/HOW_IT_WORKS.md](docs/HOW_IT_WORKS.md) explains the whole flow with real example posts.

## Setup (about 20 minutes, once)

1. **This repo must be public** (Instagram fetches its image from a public URL; secrets stay hidden in public repos).
   Keep it separate from the website repo so the three daily state commits never redeploy the site.
2. **Settings → Actions → General → Workflow permissions → Read and write permissions** → Save.
3. **Make the source sheet** ([below](#source-google-sheet)) and publish it as CSV.
4. **Get credentials** for the platforms you want ([guide below](#credential-guide)). Start with Discord + Telegram.
5. **Add them as secrets:** **Settings → Secrets and variables → Actions → New repository secret**, using exactly
   the names in `.env.example`. Skip any you don't use.
6. **Turn platforms on** in `config.yaml` (`enabled: true`). Discord, Telegram and the WhatsApp relay are on by default.
7. **Check, then test** ([below](#testing)), then leave it. The schedule runs by itself.

### Source: Google Sheet

Copy [`docs/SHEET_TEMPLATE.csv`](docs/SHEET_TEMPLATE.csv) into a Google Sheet (**File → Import**). Columns:

| Column | Required | Example | Notes |
|---|---|---|---|
| `rank` | yes | `1` | Slot 1 posts the 1st open event, slot 2 the 2nd, slot 3 the 3rd. Ranks 4–10 are backups. |
| `title` | yes | `Smart India Hackathon 2026: internal round registrations open` | |
| `url` | yes | `https://hack2rise.tech/hackathons/sih-2026` | The "Register" link. Must start with http(s). |
| `summary` | | `Teams of 6 can register for the college-level round.` | One or two sentences. |
| `image_url` | | `https://…/poster.jpg` | The event poster: attached on every platform. Google Drive share links work. |
| `deadline` | | `20/12/2026 11:59 PM` | Registration close. **Past deadline = never posted.** |
| `event_date` | | `9-10 Jan 2027` | Shown as written if it is a range. |
| `mode` | | `Offline` | Online / Offline / Hybrid (also "in-person", "virtual"…). |
| `location` | | `Bengaluru` | |
| `team_size` | | `1-4` | `4` → "up to 4 members", `1` → "Solo". |
| `prize` | | `₹1,00,000 per problem statement` | Copied exactly, never rounded. |
| `organizer` | | `Ministry of Education` | |
| `hashtags` | | `SIH2026` | The event's own tag; `#Hack2Rise` is added automatically. |
| `video_url` | | `https://drive.google.com/file/d/…/view` | Optional clip of your own for Shorts/Reels (see below). Empty = a video is generated from the facts. |

- **Dates:** `20/12/2026` is read day-first (India). Also accepted: `2026-12-20`, `20 Dec 2026`, `Dec 20, 2026`,
  `20-12-2026 6:30 PM`, `11:59 PM, 20 Dec 2026`. A date without a time means 11:59 PM IST that day. A value
  that cannot be read safely (no year, two possible days) is shown as written and never used to skip an event.
  US-style sheets: set `source.date_order: mdy` in `config.yaml`.
- **Header names are forgiving:** `Last Date`, `Registration Deadline`, `Apply By` → deadline; `City`, `Venue` → location;
  `Prize Pool` → prize; `Organiser`, `Hosted By` → organizer; `link` → url; `poster` → image_url; and more.
- **Publish:** **File → Share → Publish to web → (the tab) → Comma-separated values (.csv) → Publish**. Put the link
  in the secret `SHEET_CSV_URL`. Update the sheet whenever you like; posted events are never repeated.
- No sheet? Put an RSS/Atom feed URL in `SOURCE_URL` instead (used only when `SHEET_CSV_URL` is empty).

## Credential guide

For each platform: where to click, which secret gets which value, and when it expires. After adding secrets, run
**Actions → post → Run workflow** with `mode = check`: it tests every credential and the sheet, and posts nothing.

### Discord
1. Server Settings → **Integrations → Webhooks → New Webhook** → pick the channel → **Copy Webhook URL**.
2. Secret `DISCORD_WEBHOOK_URL` = that URL.
- Never expires (unless the webhook is deleted). The check shows the webhook name.

### Telegram (channel + your private alerts)
1. In Telegram open **@BotFather** → `/newbot` → choose a name → copy the token → secret `TELEGRAM_BOT_TOKEN`.
2. Channel → **Administrators → Add admin** → your bot, with **Post Messages** on.
   Secret `TELEGRAM_CHANNEL_ID` = `@yourchannelname` (public) or the numeric id `-100…` (private).
3. Alerts and WhatsApp-ready messages come to you: open your bot and send `/start`, then open
   `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser and copy `"chat":{"id": …}` → secret `TELEGRAM_OWNER_CHAT_ID`.
- Never expires. The check confirms the bot is an admin allowed to post in the channel.

### WhatsApp (Group + Channel): relay
WhatsApp has **no official free API** for posting to Groups or Channels, and unofficial tools get numbers banned.
So each slot sends you a **"WhatsApp ready"** message on Telegram (poster first, then the text):
- **Group:** tap **Open in WhatsApp** → choose the group → Send.
- **Channel:** copy the text in the grey box → paste into your Channel, attach the poster.

Needs only `TELEGRAM_BOT_TOKEN` + `TELEGRAM_OWNER_CHAT_ID`.

### LinkedIn (personal profile)
1. [developers.linkedin.com](https://developers.linkedin.com) → **Create app**, linked to a LinkedIn **Company Page**
   (create a free "Hack2Rise" page if you don't have one).
2. **Products** tab → add **Share on LinkedIn** and **Sign In with LinkedIn using OpenID Connect**.
3. **Auth** tab → **OAuth 2.0 tools → Token generator** → scopes `openid profile w_member_social` → sign in → copy the
   access token → secret `LINKEDIN_ACCESS_TOKEN`. (`LINKEDIN_PERSON_URN` is optional; it is looked up automatically.)
4. `config.yaml` → `platforms.linkedin.enabled: true`.
- **Expires after about 60 days; this product has no refresh.** The weekly health check messages you 1 to 2 weeks before.
  Renewing takes 2 minutes: repeat step 3 and update the secret. The new token is detected automatically.
- The API version is chosen automatically (`version: auto`) and moves to an older one by itself if LinkedIn refuses.

### Instagram (Business or Creator account)
1. Switch the Instagram account to **Professional (Business or Creator)**.
2. [developers.facebook.com](https://developers.facebook.com) → **Create app** → add the **Instagram** product.
3. Easiest: **API setup with Instagram login** → add your account → **Generate token**.
   Secrets: `IG_ACCESS_TOKEN` = token, `IG_USER_ID` = the numeric account id shown there, `IG_API_HOST` = `graph.instagram.com`.
   (Facebook Login path: the account must be linked to a Facebook Page; use a long-lived token with `instagram_basic` +
   `instagram_content_publish` and leave `IG_API_HOST` empty.)
4. `config.yaml` → `platforms.instagram.enabled: true`. **The repo must be public.**
- The image is the event poster (fitted to Instagram's 4:5 – 1.91:1), or the Hack2Rise card when there is none.
- **Token lasts 60 days.** The health check warns 1 to 2 weeks before. Optional auto-refresh (Instagram Login tokens only):
  a fine-grained GitHub token with **Secrets: Read and write** on this repo → secret `GH_PAT`.
- If posting fails with *Page Publishing Authorization*, complete PPA for the linked Facebook Page in Meta Business Suite.

### YouTube Shorts
Free. Takes about 15 minutes, once. You need the Google account that owns the Hack2Rise YouTube channel.
1. [console.cloud.google.com](https://console.cloud.google.com) → **New project** (e.g. `hack2rise-poster`).
   **APIs & Services → Library** → search **YouTube Data API v3** → **Enable**.
2. **OAuth consent screen** (shown as *Google Auth Platform* in newer consoles) → **Get started** → app name `Hack2Rise
   poster`, your email → audience **External** → create. Under **Audience**, click **Publish app** so the status
   is **In production**. If it stays in *Testing*, Google expires the sign-in after 7 days and uploads stop.
3. **Clients** (or **Credentials → Create credentials → OAuth client ID**) → application type **Desktop app** →
   create → copy the **Client ID** and **Client secret**: secrets `YT_CLIENT_ID` and `YT_CLIENT_SECRET`.
4. On your own computer (once): clone this repo, then
   ```bash
   python -m venv .venv
   .venv\Scripts\activate          # Windows (macOS/Linux: source .venv/bin/activate)
   pip install -e .
   python -m hack2rise_poster youtube-auth
   ```
   Paste the client ID and secret when asked. A browser opens: pick the channel's account. Google warns that the app
   is unverified because it is your own: **Advanced → Go to Hack2Rise poster** → allow. The terminal prints the
   refresh token: secret `YT_REFRESH_TOKEN`.
5. `config.yaml` → `platforms.youtube.enabled: true`. Run `mode = check`: the YouTube row shows the channel name.
- **Uploads stay private until Google's free audit.** Google makes every video uploaded through a new, unaudited
  API project private. The bot tells you when this happens. To publish publicly, send the free
  [YouTube API audit form](https://support.google.com/youtube/contact/yt_api_form) (say: "uploads our own event
  Shorts to our own channel, 3 a day"). Until then you can make each Short public in YouTube Studio with one click.
- **What it uploads:** title `Event name | Closes Sun, 20 Dec | Prize …` (YouTube's 100-character limit), the
  description with the register link, up to 3 hashtags plus `#Shorts`, and search tags (event, city, mode,
  organiser, "hackathon india"…) within YouTube's 500-character limit. Category *Science & Technology*, not made for kids.
- **Quota:** 3 uploads a day fit in YouTube's free daily API quota with room to spare. If it ever runs out, the
  error says so and the next run (after midnight Pacific time, early afternoon IST) catches up.
- Never expires while the app is *In production*. Revoke it any time at myaccount.google.com/permissions.

### Instagram Reels
Uses the **same secrets as Instagram** above; nothing new to create. `config.yaml` →
`platforms.instagram_reels.enabled: true`. The video is uploaded straight from the runner (Instagram's resumable
upload), so it works even if the repo is private. The caption is the Instagram one with "link in bio"; the cover is
the moment the countdown and title are on screen. `share_to_feed: true` also shows it in your profile grid.

### Your own clip (optional, for Shorts and Reels)
Put a link in the sheet's `video_url` column (`video`, `clip` or `reel` also work): a direct `.mp4` link, or a Google
Drive file shared as **Anyone with the link**. The bot then improves it instead of generating a video: it fits it to
9:16 over a blurred copy of itself (no black bars), sharpens it, adds the Hack2Rise and deadline band at the top,
sets the loudness to what YouTube and Instagram expect (adds the music if the clip is silent), keeps up to 55 s
and ends with a 3.5 s "Register now" card. A clip that cannot be used (not public, not a video, under 3 s) is
reported in the log and the generated video is posted instead, so nothing is missed.

### Bluesky
Settings → **Privacy and security → App passwords → Add** → secrets `BLUESKY_HANDLE` (e.g. `hack2rise.bsky.social`)
and `BLUESKY_APP_PASSWORD`. Never use your main password. `platforms.bluesky.enabled: true`. Never expires.

### Mastodon
Preferences → **Development → New application** → scopes `write:statuses` and `write:media` → **Submit** → open it →
copy **Your access token** → secret `MASTODON_ACCESS_TOKEN`; secret `MASTODON_INSTANCE` = e.g. `mastodon.social`.
`platforms.mastodon.enabled: true`. Never expires. The check tells you if a scope is missing.

### Gemini (optional AI writing, free)
[aistudio.google.com](https://aistudio.google.com) → **Get API key → Create API key** → secret `GEMINI_API_KEY`.
Do **not** set up billing: then only the free tier is used and you can never be charged (we use 3–6 calls a day).
`ai.models` lists Google's `gemini-flash-latest` aliases first, so model retirements don't break anything; if every
listed model is refused, the poster asks Gemini which Flash models your key can use and tells you to update the list.

### Site link
`brand.site_url` in `config.yaml` is the Hack2Rise link in every call to action. When the site moves to its own domain,
set a repository **variable** (or secret) `SITE_URL` (**Settings → Secrets and variables → Actions → Variables**). No code change.

### X / Twitter
Not built: the free X API is too limited for reliable posting. The adapter always skips.

## Testing

**On GitHub (recommended):** Actions → **post** → **Run workflow**:
1. `mode = check`: a ✅/❌ table for every credential, Gemini, the sheet and today's posters, plus a
   **post-preview** download (bottom of the run page): one web page with every post for all 3 slots on every
   platform, and the Instagram cards. Posts nothing.
2. `mode = post`, `dry_run = true` (default): shows every post it *would* send in the log. Sends nothing.
3. `dry_run = false`, `platforms = discord,telegram`, aimed at private test channels first.
4. Then let the schedule run. Each run has a summary table (platform, status, AI or template).

**On your computer** (Python 3.11+):
```bash
pip install -e ".[dev]"
cp .env.example .env            # fill in what you have; .env is never committed
python -m hack2rise_poster dry-run --slot 1 --source-file fixtures/sample_sheet.csv   # zero credentials needed
python -m hack2rise_poster preview --source-file fixtures/sample_sheet.csv  # preview/index.html: every post, every slot
python -m hack2rise_poster test-credentials           # green/red table, posts nothing
python -m hack2rise_poster run --slot 1 --platforms discord   # real post
pytest -q && ruff check .
```

## Everyday changes

| Want to… | Edit |
|---|---|
| Change what gets posted | the Google Sheet |
| Change post times | the 3 `cron` lines in `.github/workflows/post.yml` (UTC; IST = UTC+5:30) and their `case` lines |
| Change tone, banned words | `memory/style_guide.md` (sent to the AI every run) |
| Change the no-AI posts | `memory/templates/<platform>.j2` |
| Turn a platform on or off | `config.yaml` → `platforms.<name>.enabled` |
| Call to action, tagline, colours, hashtags | `config.yaml` → `brand` |
| Instagram card look (vibrant / ticket) and its colours | `config.yaml` → `card` |
| See every post before it goes out | Run workflow → `mode = check` → download **post-preview** |
| Record an older token's real issue date | `python -m hack2rise_poster token-issued linkedin 2026-12-01` |

## Troubleshooting

| Symptom | Fix |
|---|---|
| `links` ❌ in the check, or "The link in every post is broken" | Students cannot open that page. Make the site public, or set the variable `SITE_URL` to the right address. |
| A platform shows `skipped: missing secret(s)` | Add the named secret (exact name) or leave the platform off. |
| `token expired or lacks permission` | Renew that platform's token (section above) and update the secret. |
| A Telegram "❌ … failed" alert | The other platforms still posted. Fix it; that platform catches up from the top of the sheet by itself. |
| `skipped (registration closed …)` in the log | Working as intended: that event's deadline has passed. |
| `nothing to post` / "📭 Nothing left to post" alert | Every open event up to rank 10 is posted, or every deadline has passed: refresh the sheet. |
| Green run but nothing posted, yellow warning on the run page | Setup is not finished: the run summary lists which secrets are missing. |
| `Source failed` | Re-publish the sheet as CSV, check `SHEET_CSV_URL`. |
| `poster not used (…): posting text only` | The `image_url` is not a direct, public image link. Posts still went out. |
| Instagram `repository is private` | Make the repo public (or host cards elsewhere and set `CARD_BASE_URL`). |
| YouTube: `YT_REFRESH_TOKEN was revoked or has expired` | The consent screen is still in *Testing*: **Publish app** (YouTube step 2), run `youtube-auth` again, update `YT_REFRESH_TOKEN`. |
| YouTube: `uploaded as private` | Normal until Google's free audit passes (YouTube section). Make it public in YouTube Studio meanwhile. |
| YouTube: `free daily quota is used up` | Nothing to do: the next run after midnight Pacific time uploads it. |
| `video not made: …` | Only YouTube and Reels are skipped; every other platform still posted. The message says why (usually the clip link). |
| `the row's video_url could not be used (…)` | Your `video_url` is not a public video file. The generated video was posted instead. |
| `Commit state` step fails to push | Settings → Actions → General → Workflow permissions → Read and write; no branch protection on `main`. |
| Scheduled runs stopped | GitHub pauses schedules after 60 days without activity; the weekly heartbeat prevents it. |
| Posts arrive a few minutes late | Normal: GitHub's scheduler can start late. Nothing is lost. |

## Design notes

- **Separate repo** from the website, so state commits don't redeploy it.
- **Scheduled runs are live, manual runs default to dry.** The workflow also sanitises the free-text `platforms` input.
- **No paid AI provider**, by requirement: Gemini free tier or templates only.
- **Template posts** are checked for length, links and placeholders. AI posts additionally get banned phrases, hashtag
  limits and the invented-facts check (amounts and dates must appear in the sheet row).
- **Discord** sends `allowed_mentions: {parse: []}` so sheet text can never ping `@everyone`.
- **Each platform keeps its own place in the sheet.** A platform that fails, or one you switch on later, never holds up
  the others.
- **Re-running a job is safe:** every run reads the newest `posted_log.json`, saved after each single post.
- **Token expiry** is tracked from the first day the poster sees a token (a short fingerprint, never the token itself).
- **Fonts:** the card uses Gabarito, Newsreader and IBM Plex, bundled under the SIL Open Font License
  (`src/hack2rise_poster/fonts/`). Characters Gabarito lacks (such as ₹) are drawn from IBM Plex automatically.
- **Video:** drawn frame by frame with Pillow and encoded by the static ffmpeg that ships in the `imageio-ffmpeg`
  wheel (H.264 + AAC, 1080×1920, 30 fps, about 2–3 MB for 15 s), so nothing has to be installed on the runner. Made
  once per event and shared by YouTube and Reels; it takes about 10 seconds. Nothing important is drawn in the
  bottom fifth, where the apps put their buttons and caption.
- **Card cleanup:** cards in `docs/cards/` accumulate (~130 KB each, only for events without a poster). Delete old ones anytime.

## What only your real accounts can confirm

Everything is covered by mocked tests that replay each API's real request and response shapes (no network). Only
your accounts can confirm: that each token has the right permissions, whether your Meta app or Page needs review or
PPA, that Instagram can fetch the public image URL, and when Google's audit lets Shorts go public. `mode = check` plus one `dry_run = false` run confirms all of it.
