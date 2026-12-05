# Gap Reader podcast

A private podcast that writes itself. Every morning, Claude searches the web and writes short audio briefs
(mostly from the last 12 months, about 1 in 5 a history piece) in a random mix of machine learning,
AI engineering, finance, game theory and philosophy. ElevenLabs narrates each one in a warm male
audiobook voice. The episodes show up in your podcast app, so they work with CarPlay, steering-wheel
buttons, a locked screen and offline.

To ask questions, open an episode's notes and tap **Ask Claude about this episode**. It opens the
Claude app with the brief loaded; tap the voice button to talk.

## How it works

```
GitHub Actions (daily, 09:23 UTC)
  └─ generate.py
       ├─ picks subjects at random (never the same one twice in a row) and a length: 1, 2, 4 or 10 min
       ├─ Claude (claude-opus-5-5 + web search) → finds a real recent source, writes the script as JSON
       ├─ ElevenLabs (Eleven v3 if available, male narrator) → MP3
       └─ rewrites docs/feed.xml + docs/episodes.json
  ├─ uploads the MP3s to the repo's "audio" release (keeps the repo small)
  ├─ deletes audio for episodes past the newest 60
  └─ commits docs/ → GitHub Pages serves the feed
```

## Costs (your accounts, billed to you)

| Service | What you pay | Notes |
|---|---|---|
| ElevenLabs | Creator plan, $22/month ($11 the first month) | About 275 minutes of the expressive voice a month |
| Claude API | Roughly 20–30 cents per brief | Web search is $10 per 1,000 searches plus tokens; a brief uses about 4 searches |
| GitHub | Free | Public repo, Actions and Pages |

At the default of **2 briefs a day** (about 7 minutes of audio a day, 225 minutes a month) you pay
about **$22 for ElevenLabs plus $12–18 for Claude** a month. For more, set `BRIEFS_PER_DAY` (step 5).
Over about 2 a day you'll need a bigger ElevenLabs plan (Pro, $99, about 1,200 minutes).
These are estimates; check your usage in each dashboard after the first week.

## One-time setup (about 20 minutes)

**1. ElevenLabs:** sign up at elevenlabs.io, choose the Creator plan, then go to your profile → API Keys →
create a key. Give it access to Text to Speech, Voices (read) and Models (read). Copy it.

**2. Claude API:** sign in at platform.claude.com (a Claude Console account is separate from your
claude.ai subscription). Add credits under Billing ($10–20 is plenty to start), then create an API key
under API Keys. Copy it.

**3. GitHub:** sign up at github.com if you don't have an account. Create a new repository named
`gap-reader`, set it to **Public** (free Pages needs that), and don't add a README.

**4. Upload the code:** in PowerShell, in this folder, run the two commands GitHub shows under
"…or push an existing repository from the command line". They look like:

```powershell
git remote add origin https://github.com/YOUR-NAME/gap-reader.git
```

```powershell
git push -u origin main
```

A browser window asks you to sign in to GitHub the first time.

**5. Add your keys:** in the repo, Settings → Secrets and variables → Actions:
- **Secrets** tab → New repository secret: `ANTHROPIC_API_KEY` (from step 2) and `ELEVENLABS_API_KEY` (from step 1).
- **Variables** tab (optional): `BRIEFS_PER_DAY`, e.g. `3`. Also optional: `ELEVEN_VOICE_ID` to force a
  specific voice from your ElevenLabs voice library, `CLAUDE_MODEL` to change the writing model.

**6. Turn on the website:** Settings → Pages → Source: "Deploy from a branch", Branch: `main`, folder `/docs` → Save.

**7. First run:** Actions tab → "Daily briefs" → Run workflow. It takes about 5–15 minutes. If the last
step fails with a permissions error, go to Settings → Actions → General → Workflow permissions →
"Read and write permissions", then run it again.

**8. Subscribe:** open `https://YOUR-NAME.github.io/gap-reader/` on your phone and copy the feed address.
- Apple Podcasts: Library → ⋯ → **Follow a Show by URL** → paste.
- Overcast or Pocket Casts: Add (+) → by URL → paste.

New episodes then arrive every morning on their own.

## Good to know

- The feed is unlisted (hidden from podcast directories and search engines), but because the repo is
  public, anyone who has the link can listen. The episodes are just your briefs, nothing personal.
- To change the narrator, set `ELEVEN_VOICE_ID`. To try a voice first, preview voices in the ElevenLabs app.
- To test without spending anything: `python generate.py --dry-run` makes fake episodes and silent audio
  (don't commit those).
- Every source is a real link from Claude's web search, listed in the show notes. Briefs are still
  AI-written: check a number or quote before you rely on it.
