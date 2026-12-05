"""Gap Reader: writes today's audio briefs and rebuilds the podcast feed.

Each run:
  1. picks a random mix of subjects (no fixed rotation, never the same subject twice in a row)
  2. has Claude Code (on your Claude subscription, no API bill) search the web and write a spoken
     brief for each one (mostly things published in the last 12 months, about 1 in 5 a history piece)
  3. narrates it as an MP3 with a free Microsoft neural voice (edge-tts, no account needed)
  4. rewrites docs/feed.xml and docs/episodes.json
  5. adds each brief's token use and estimated API cost to docs/usage.csv (monitoring only)

Run locally with `python generate.py --dry-run` to test the feed without calling any paid API.
"""

import argparse
import datetime as dt
import html
import json
import os
import random
import re
import sys
import urllib.parse
from pathlib import Path

import asyncio
import subprocess

ROOT = Path(__file__).parent
DOCS = ROOT / "docs"
OUT = ROOT / "out"  # MP3s made this run; the workflow uploads them to the "audio" release
STATE = DOCS / "episodes.json"
KEEP_EPISODES = 60
USAGE_LOG = DOCS / "usage.csv"  # monitoring only: one row per brief, kept forever
USAGE_SUMMARY = DOCS / "usage-summary.csv"  # rebuilt each run: totals per day, per week and all time

CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL") or ""  # empty = your plan's default model
BRIEFS_PER_DAY = int(os.environ.get("BRIEFS_PER_DAY") or 4)  # about 15 minutes of audio a day on average
REPO = os.environ.get("GITHUB_REPOSITORY", "you/gap-reader")
OWNER, NAME = REPO.split("/", 1)
SITE = os.environ.get("SITE_URL") or f"https://{OWNER.lower()}.github.io/{NAME}/"
AUDIO_BASE = f"https://github.com/{REPO}/releases/download/audio/"
VOICE = os.environ.get("VOICE") or "en-US-AndrewMultilingualNeural"
VOICE_RATE = os.environ.get("VOICE_RATE") or "-4%"  # a touch slower than default, easier to follow while driving
BITRATE = 48000  # edge-tts MP3 is 48 kbps, used to work out episode length

LISTENER = (
    "The listener is a self-taught builder who makes AI agents and is starting an AI automation "
    "business for small and medium businesses. They listen between gym sets and while driving, so "
    "every brief must be easy to follow by ear alone. They care about understanding how things "
    "actually work and what is new, not hype."
)

# weight = how often the subject comes up; current = topics from the last 12 months; history = classics
SUBJECTS = {
    "Machine learning": {
        "weight": 1.2,
        "current": [
            "a notable machine learning research paper from the past year (arXiv, NeurIPS, ICML, ICLR)",
            "a major model release from the past year and what is technically new about it",
            "a benchmark or evaluation result from the past year that changed what people believe",
            "a past-year finding about how large language models work inside (interpretability, scaling, reasoning)",
        ],
        "history": ["a landmark machine learning paper and why it still matters", "a classic algorithm and its origin story"],
    },
    "AI engineering": {
        "weight": 1.2,
        "current": [
            "a practical agent-building technique or design pattern published in the past year",
            "an engineering write-up from an AI lab or company in the past year about building with LLMs",
            "a past-year development in agent tooling, protocols, or evaluation frameworks",
            "a past-year production AI failure or postmortem and the lesson for builders",
            "a past-year technique for cutting inference cost or latency",
        ],
        "history": ["a classic software or systems idea that explains how modern AI apps are built"],
    },
    "Finance": {
        "weight": 1.2,
        "current": [
            "a market or macroeconomic event from the past year and the economics behind it",
            "a finance or economics research paper from the past year",
            "a big corporate deal, earnings story, or bankruptcy from the past year, explained",
            "how AI changed a part of finance or markets in the past year",
        ],
        "history": ["a landmark finance paper or idea", "a famous financial crisis and what caused it"],
    },
    "Game theory": {
        "weight": 0.8,
        "current": [
            "a real strategic situation from the past year (trade, tariffs, auctions, elections, AI lab competition) seen through game theory",
            "a game theory or mechanism design paper from the past year",
            "past-year research on AI agents negotiating, cooperating, or playing games",
        ],
        "history": ["a classic game and its equilibrium, told through a real story", "a famous auction or bargaining result"],
    },
    "Philosophy": {
        "weight": 0.8,
        "current": [
            "a live debate from the past year in AI ethics or philosophy of mind",
            "a philosophy paper or book from the past year",
            "a classic philosophical idea applied to a news story from the past year",
        ],
        "history": ["a famous thought experiment", "a key idea from Nietzsche, Rand, the Stoics, or another major thinker"],
    },
}
LENGTHS = [(1, 0.15), (2, 0.35), (4, 0.35), (10, 0.15)]  # minutes, chance
HISTORY_SHARE = 0.2


# ---------- state ----------
def load_state():
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {"episodes": [], "voice": None}


def save_state(state):
    state["episodes"] = state["episodes"][:KEEP_EPISODES]
    STATE.write_text(json.dumps(state, indent=1, ensure_ascii=False), encoding="utf-8")


# ---------- picking ----------
def weighted(pairs):
    total = sum(w for _, w in pairs)
    r = random.random() * total
    for item, w in pairs:
        r -= w
        if r <= 0:
            return item
    return pairs[-1][0]


def plan_day(state, n):
    last = state["episodes"][0]["subject"] if state["episodes"] else None
    plan = []
    for _ in range(n):
        options = [(s, cfg["weight"]) for s, cfg in SUBJECTS.items() if s != last]
        subject = weighted(options)
        era = "history" if random.random() < HISTORY_SHARE else "current"
        kind = random.choice(SUBJECTS[subject][era])
        plan.append({"subject": subject, "era": era, "kind": kind, "minutes": weighted(LENGTHS)})
        last = subject
    return plan


# ---------- writing (Claude) ----------
def brief_prompt(item, avoid, today):
    since = (today - dt.timedelta(days=365)).isoformat()
    words = item["minutes"] * 150
    when = (
        f"It MUST be about something published or announced between {since} and {today.isoformat()}. "
        "Use WebSearch first to find it, and check the date. Prefer primary sources (the paper, the lab's post, "
        "the filing) over commentary; use WebFetch to read the source if you need detail."
        if item["era"] == "current"
        else "This is a history piece: a landmark older work or event. Use WebSearch to confirm names, dates and facts."
    )
    return f"""You write "Gap Reader", short audio briefs read by a warm male audiobook narrator.
{LISTENER}

Today is {today.isoformat()}. Write ONE brief in the subject "{item['subject']}" about {item['kind']}.
{when}
Do not repeat these recent topics: {avoid or 'none'}.

The script:
- About {words} words. Written for the ear like a great audiobook or radio essay: warm, conversational, varied rhythm,
  natural transitions ("Here's the twist.", "So what did they actually find?"). Use commas, dashes and short
  sentences to give the narrator natural pauses and emphasis.
- Open with a concrete hook (a story, a puzzle, a number that surprises), then the core idea, how they know it,
  and why it matters now. Where it fits naturally, say what it means for someone building AI systems or a business.
- Define every piece of jargon in the same sentence it appears.
- No lists, markdown, parentheses, brackets, URLs, abbreviations or symbols. Write numbers and formulas the way you would say them.
- End with one sentence starting "The takeaway:" and then one open question starting "Something to think about:".
- Never invent a source, quote, number or date. If search can't confirm something, leave it out.

Your final reply must be ONLY this JSON, nothing before or after:
{{"title": "short catchy title", "published": "YYYY-MM-DD or YYYY-MM of the main source",
 "sources": [{{"title": "source title", "url": "https://..."}}],
 "summary": "two plain sentences for the show notes", "script": "the full narration, paragraphs separated by blank lines"}}"""


def read_usage(out):
    """Pulls the token counts and estimated cost out of Claude Code's JSON reply."""
    u = out.get("usage") or {}
    return {
        "input_tokens": int(u.get("input_tokens") or 0),
        "output_tokens": int(u.get("output_tokens") or 0),
        "cache_write_tokens": int(u.get("cache_creation_input_tokens") or 0),
        "cache_read_tokens": int(u.get("cache_read_input_tokens") or 0),
        "est_cost_usd": float(out.get("total_cost_usd") or 0),  # what the API would charge; your plan pays nothing extra
        "turns": int(out.get("num_turns") or 0),
        "seconds": round((out.get("duration_ms") or 0) / 1000),
    }


def write_brief(item, avoid, today, meter):
    """Runs Claude Code in print mode. It signs in with CLAUDE_CODE_OAUTH_TOKEN (your Claude plan) and
    may only search and read the web: no shell, no file access. Fills `meter` with the usage as soon as
    the reply arrives, so a brief that fails afterwards is still counted."""
    cmd = ["claude", "-p", brief_prompt(item, avoid, today), "--output-format", "json",
           "--allowedTools", "WebSearch,WebFetch", "--max-turns", "25"]
    if CLAUDE_MODEL:
        cmd += ["--model", CLAUDE_MODEL]
    run = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=900)
    try:
        out = json.loads(run.stdout)
    except ValueError:
        out = None
    if isinstance(out, dict):
        meter.update(read_usage(out))
    if run.returncode != 0:
        raise RuntimeError(f"Claude Code exited {run.returncode}: {(run.stderr or run.stdout)[-400:]}")
    if not isinstance(out, dict):
        raise RuntimeError("Claude Code's reply wasn't JSON")
    if out.get("is_error"):
        raise RuntimeError(f"Claude Code reported an error: {str(out.get('result'))[:300]}")
    text = out.get("result") or ""
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise RuntimeError("no JSON in the reply")
    data = json.loads(m.group(0))
    if not data.get("script") or not data.get("title"):
        raise RuntimeError("the reply was missing the title or script")
    data["sources"] = [s for s in data.get("sources", []) if str(s.get("url", "")).startswith("https://")]
    return data


# ---------- narration (free Microsoft neural voice) ----------
def narrate(script, path):
    import edge_tts

    text = re.sub(r"\[[^\]]{1,30}\]\s*", "", script)
    async def go():
        await edge_tts.Communicate(text, VOICE, rate=VOICE_RATE).save(str(path))
    for attempt in range(3):
        try:
            asyncio.run(go())
            if path.exists() and path.stat().st_size > 1000:
                return
        except Exception as e:
            err = e
    raise RuntimeError(f"narration failed: {err if 'err' in locals() else 'empty audio'}")


# ---------- feed ----------
def strip_tags(s):
    return re.sub(r"\[[^\]]{1,30}\]\s*", "", s)


def ask_link(ep):
    prompt = (
        f'I just listened to a short audio brief called "{ep["title"]}" ({ep["subject"]}). '
        f"Summary: {ep['summary']} "
        + (f"Main source: {ep['sources'][0]['title']} {ep['sources'][0]['url']}. " if ep["sources"] else "")
        + "Be my tutor: ask me what I took away from it first, then answer my questions about it. "
        "Keep answers short and spoken-friendly."
    )
    return "https://claude.ai/new?q=" + urllib.parse.quote(prompt[:1500])


def rfc822(iso):
    return dt.datetime.fromisoformat(iso).strftime("%a, %d %b %Y %H:%M:%S +0000")


def build_feed(state):
    x = html.escape
    items = []
    for ep in state["episodes"]:
        sources = "".join(f'<li><a href="{x(s["url"])}">{x(s["title"])}</a></li>' for s in ep["sources"])
        notes = (
            f"<p>{x(ep['summary'])}</p>"
            f"<p><b>{x(ep['subject'])}</b> · {x(ep.get('era_label', ''))} · source from {x(ep.get('published', ''))}</p>"
            + (f"<p>Sources:</p><ul>{sources}</ul>" if sources else "")
            + f'<p><a href="{x(ask_link(ep))}">Ask Claude about this episode</a> (opens the Claude app; tap the voice button to talk)</p>'
        )
        secs = ep["seconds"]
        items.append(f"""  <item>
   <title>{x(ep['title'])}</title>
   <guid isPermaLink="false">{x(ep['id'])}</guid>
   <pubDate>{rfc822(ep['created'])}</pubDate>
   <enclosure url="{x(AUDIO_BASE + ep['file'])}" length="{ep['bytes']}" type="audio/mpeg"/>
   <itunes:duration>{secs // 60}:{secs % 60:02d}</itunes:duration>
   <itunes:summary>{x(ep['summary'])}</itunes:summary>
   <description><![CDATA[{notes}]]></description>
   <content:encoded><![CDATA[{notes}]]></content:encoded>
  </item>""")
    feed = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" xmlns:content="http://purl.org/rss/1.0/modules/content/">
 <channel>
  <title>Gap Reader</title>
  <link>{x(SITE)}</link>
  <language>en-us</language>
  <description>Short, current briefs on machine learning, AI engineering, finance, game theory and philosophy. New episodes every morning.</description>
  <itunes:author>Gap Reader</itunes:author>
  <itunes:summary>Short, current briefs on machine learning, AI engineering, finance, game theory and philosophy.</itunes:summary>
  <itunes:image href="{x(SITE)}cover.png"/>
  <itunes:explicit>false</itunes:explicit>
  <itunes:block>Yes</itunes:block>
  <itunes:category text="Education"/>
{chr(10).join(items)}
 </channel>
</rss>
"""
    (DOCS / "feed.xml").write_text(feed, encoding="utf-8")


def make_cover():
    path = DOCS / "cover.png"
    if path.exists():
        return
    from PIL import Image, ImageDraw, ImageFont

    img = Image.new("RGB", (1400, 1400), "#101318")
    d = ImageDraw.Draw(img)
    colors = ["#1f8a5b", "#2f6fd6", "#8a4bd6", "#d9822b", "#c8371e"]
    for i, c in enumerate(colors):
        d.rectangle([140 + i * 230, 260, 140 + i * 230 + 190, 760], fill=c)
    def font(names, size):
        for n in names:
            try:
                return ImageFont.truetype(n, size)
            except OSError:
                pass
        return ImageFont.load_default(size=size)

    big = font(["DejaVuSans-Bold.ttf", "arialbd.ttf", "Arial Bold.ttf"], 190)
    small = font(["DejaVuSans.ttf", "arial.ttf", "Arial.ttf"], 62)
    d.text((140, 850), "Gap Reader", fill="#eceae5", font=big)
    d.text((146, 1100), "Current ideas in the gaps of your day", fill="#9aa0a8", font=small)
    img.save(path)


# ---------- usage tracking (monitoring only: nothing here changes how briefs are made) ----------
USAGE_FIELDS = ["date", "week", "episode_id", "subject", "minutes", "title", "status",
                "input_tokens", "output_tokens", "cache_write_tokens", "cache_read_tokens",
                "total_tokens", "est_cost_usd", "turns", "seconds", "note"]


def log_usage(rows):
    """Appends this run's rows to docs/usage.csv and rebuilds docs/usage-summary.csv.
    A problem here is reported and ignored, so it can never stop the episodes from publishing."""
    import csv
    try:
        new = not USAGE_LOG.exists()
        with USAGE_LOG.open("a", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=USAGE_FIELDS, extrasaction="ignore")
            if new:
                w.writeheader()
            w.writerows(rows)
        summarize_usage()
    except Exception as e:
        print(f"  usage log not updated (episodes unaffected): {e}", file=sys.stderr)


def summarize_usage():
    import csv
    with USAGE_LOG.open(newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    groups = {}
    for r in rows:
        for key in (("day", r["date"]), ("week", r["week"]), ("all time", "total")):
            g = groups.setdefault(key, {"made": 0, "failed": 0, "tokens": 0, "cost": 0.0})
            g["made" if r["status"] == "made" else "failed"] += 1
            g["tokens"] += int(r["total_tokens"] or 0)
            g["cost"] += float(r["est_cost_usd"] or 0)
    order = {"day": 0, "week": 1, "all time": 2}
    with USAGE_SUMMARY.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["period", "when", "briefs_made", "briefs_failed", "total_tokens", "est_cost_usd",
                    "est_cost_per_brief_made"])
        for (period, when), g in sorted(groups.items(), key=lambda kv: (order[kv[0][0]], kv[0][1])):
            per = g["cost"] / g["made"] if g["made"] else 0
            w.writerow([period, when, g["made"], g["failed"], g["tokens"], f"{g['cost']:.4f}", f"{per:.4f}"])


def usage_row(today, item, meter, status, episode_id="", title="", note=""):
    tokens = sum(meter.get(k, 0) for k in ("input_tokens", "output_tokens", "cache_write_tokens", "cache_read_tokens"))
    iso = today.isocalendar()
    return {
        "date": today.isoformat(), "week": f"{iso[0]}-W{iso[1]:02d}", "episode_id": episode_id,
        "subject": item["subject"], "minutes": item["minutes"], "title": title, "status": status,
        **{k: meter.get(k, 0) for k in ("input_tokens", "output_tokens", "cache_write_tokens",
                                        "cache_read_tokens", "turns", "seconds")},
        "total_tokens": tokens, "est_cost_usd": f"{meter.get('est_cost_usd', 0):.4f}",
        "note": " ".join(str(note).split())[:160],
    }


# ---------- main ----------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="fake briefs and silent audio; no paid API calls")
    ap.add_argument("--voice-test", action="store_true", help="with --dry-run, narrate the fake briefs for real (free)")
    ap.add_argument("--count", type=int, default=BRIEFS_PER_DAY)
    args = ap.parse_args()

    DOCS.mkdir(exist_ok=True)
    OUT.mkdir(exist_ok=True)
    state = load_state()
    make_cover()
    today = dt.date.today()
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)

    print(f"Voice {VOICE}, writing with Claude Code {CLAUDE_MODEL or '(plan default)'}")

    made = 0
    usage = []  # one row per brief attempted, for docs/usage.csv
    for n, item in enumerate(plan_day(state, args.count), 1):
        avoid = "; ".join(e["title"] for e in state["episodes"][:40])
        label = f"{item['subject']} / {item['era']} / {item['minutes']} min"
        meter = {}
        try:
            if args.dry_run:
                meter.update({"input_tokens": 20, "output_tokens": 1500 * item["minutes"],
                              "cache_write_tokens": 9000, "cache_read_tokens": 60000,
                              "est_cost_usd": 0.05 * item["minutes"], "turns": 6, "seconds": 90})  # fake numbers
                data = {
                    "title": f"Dry run {n}: {item['subject']}",
                    "published": today.isoformat(),
                    "sources": [{"title": "Example source", "url": "https://example.com/paper"}],
                    "summary": f"A test episode about {item['kind']}.",
                    "script": "This is a test. Nothing here was written by Claude.\n\nThe takeaway: it works.",
                }
            else:
                data = write_brief(item, avoid, today, meter)
        except Exception as e:  # one bad brief shouldn't sink the whole day
            print(f"  skipped {label}: {e}", file=sys.stderr)
            usage.append(usage_row(today, item, meter, "failed", note=f"writing: {e}"))
            continue
        ep_id = f"{now.strftime('%Y%m%d-%H%M%S')}-{n}"
        fname = f"{ep_id}.mp3"
        try:
            if args.dry_run and not args.voice_test:
                (OUT / fname).write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 4000)
            else:
                narrate(data["script"], OUT / fname)
        except Exception as e:
            print(f"  skipped {label}: {e}", file=sys.stderr)
            usage.append(usage_row(today, item, meter, "failed", title=data["title"].strip(), note=f"narration: {e}"))
            continue
        audio_bytes = (OUT / fname).stat().st_size
        state["episodes"].insert(0, {
            "id": ep_id, "file": fname, "created": now.isoformat(), "bytes": audio_bytes,
            "seconds": max(1, round(audio_bytes * 8 / BITRATE)),
            "subject": item["subject"], "era_label": "current" if item["era"] == "current" else "history",
            "title": data["title"].strip(), "published": data.get("published", ""),
            "summary": data.get("summary", "").strip(), "sources": data["sources"][:4],
            "script": strip_tags(data["script"]),
        })
        made += 1
        usage.append(usage_row(today, item, meter, "made", episode_id=ep_id, title=data["title"].strip()))
        print(f"  made {label}: {data['title']}  ({usage[-1]['total_tokens']:,} tokens, ~${meter.get('est_cost_usd', 0):.2f} at API prices)")

    save_state(state)
    build_feed(state)
    log_usage(usage)  # after the feed is built, and it can't fail the run
    print(f"Made {made} of {args.count} briefs.")
    if made == 0 and args.count > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
