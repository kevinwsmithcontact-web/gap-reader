# Gap Reader podcast ($0 version)

A private podcast that writes itself. Every morning, Claude searches the web and writes short audio briefs
(mostly from the last 12 months, about 1 in 5 a history piece) in a random mix of machine learning,
AI engineering, finance, game theory and philosophy. A free Microsoft neural voice narrates each one.
The episodes show up in your podcast app, so they work with CarPlay, steering-wheel buttons, a locked
screen and offline.

To ask questions, open an episode's notes and tap **Ask Claude about this episode**. It opens the
Claude app with the brief loaded; tap the voice button to talk.

## What it costs: $0 extra

| Piece | How it's free |
|---|---|
| Writing + web search | Claude Code runs on **your existing Claude plan** (Pro or Max) through a sign-in token. No API bill. It uses some of your normal Claude usage, at 04:23 UTC (11:23 PM Eastern) while you're asleep. |
| Voice | Microsoft's neural voices through `edge-tts`, the same voices as Edge's Read Aloud. No account or key. |
| Automation + hosting | GitHub Actions, Releases and Pages on a public repo: free. |

Trade-off: `edge-tts` uses Microsoft's public Read Aloud service, which isn't an official API. It's widely
used and has worked for years, but Microsoft could change it. If narration ever starts failing, tell
Claude and swap in another voice service.

## How it works

```
GitHub Actions (daily, 04:23 UTC)
  └─ generate.py
       ├─ picks subjects at random (never the same one twice in a row) and a length: 1, 2, 4 or 10 min
       ├─ claude -p … --allowedTools "WebSearch,WebFetch"   (search and read the web only, nothing else)
       │     → finds a real recent source, writes the script as JSON
       ├─ edge-tts (en-US-AndrewMultilingualNeural) → MP3
       └─ rewrites docs/feed.xml + docs/episodes.json
  ├─ uploads the MP3s to the repo's "audio" release (keeps the repo small)
  ├─ deletes audio for episodes past the newest 60
  └─ commits docs/ → GitHub Pages serves the feed
```

## One-time setup (about 15 minutes)

**1. GitHub:** sign up at github.com if you don't have an account. Create a new repository named
`gap-reader`, set it to **Public** (free Pages needs that), and don't add a README.

**2. Upload the code:** in PowerShell, in this folder, run the two commands GitHub shows under
"…or push an existing repository from the command line". They look like:

```powershell
git remote add origin https://github.com/YOUR-NAME/gap-reader.git
```

```powershell
git push -u origin main
```

A browser window asks you to sign in to GitHub the first time.

**3. Get your Claude token:** install the Claude Code command line if `claude` isn't found:

```powershell
irm https://claude.ai/install.ps1 | iex
```

Then run this, sign in with your Claude account in the browser, and copy the token it prints. It lasts one year.

```powershell
claude setup-token
```

**4. Add the token:** in the repo, Settings → Secrets and variables → Actions → **Secrets** tab → New repository
secret. Name: `CLAUDE_CODE_OAUTH_TOKEN`, value: the token. Treat it like a password: it lets the
automation use your Claude plan.

Optional, on the **Variables** tab:
- `BRIEFS_PER_DAY`: default `4` (about 15 minutes of audio a day).
- `VOICE`: default `en-US-AndrewMultilingualNeural`. Others: `en-US-BrianMultilingualNeural`,
  `en-US-ChristopherNeural`, `en-US-GuyNeural` (samples in `voice-samples/`).
- `VOICE_RATE`: default `-4%` (slightly slow). Try `+0%` or `+8%`.
- `CLAUDE_MODEL`: e.g. `opus` or `sonnet`. Blank uses your plan's default.

**5. Turn on the website:** Settings → Pages → Source: "Deploy from a branch", Branch: `main`, folder `/docs` → Save.

**6. First run:** Actions tab → "Daily briefs" → Run workflow. It takes about 5–15 minutes. If the last
step fails with a permissions error, go to Settings → Actions → General → Workflow permissions →
"Read and write permissions", then run it again.

**7. Subscribe:** open `https://YOUR-NAME.github.io/gap-reader/` on your phone and copy the feed address.
- Apple Podcasts: Library → ⋯ → **Follow a Show by URL** → paste.
- Overcast or Pocket Casts: Add (+) → by URL → paste.

New episodes then arrive every morning on their own. Renew the token once a year (step 3 and 4 again).

## Good to know

- The feed is unlisted (hidden from podcast directories and search engines), but because the repo is
  public, anyone who has the link can listen. The episodes are just your briefs, nothing personal.
  Your token stays secret: GitHub never shows secrets in logs or to visitors.
- Claude Code in the automation can only search and read web pages. It can't run commands or touch files.
- To test for free without Claude: `python generate.py --dry-run --voice-test` makes fake episodes with
  real narration (don't commit those).
- Every source is a real link from Claude's web search, listed in the show notes. Briefs are still
  AI-written: check a number or quote before you rely on it.
