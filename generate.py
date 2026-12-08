"""Gap Reader: writes today's audio briefs and rebuilds the podcast feed.

Each run:
  1. takes the next subjects in an even rotation (machine learning, game theory, US history, finance, crypto, uncommon men)
  2. has Claude Code (on your Claude subscription, no API bill) research several papers and sources and
     write a deep dive of 20 minutes or more for each one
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
import time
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
EPISODES_PER_DAY = int(os.environ.get("EPISODES_PER_DAY") or 3)  # three deep dives, over an hour of audio a day
REPO = os.environ.get("GITHUB_REPOSITORY", "you/gap-reader")
OWNER, NAME = REPO.split("/", 1)
SITE = os.environ.get("SITE_URL") or f"https://{OWNER.lower()}.github.io/{NAME}/"
AUDIO_BASE = f"https://github.com/{REPO}/releases/download/audio/"
VOICE = os.environ.get("VOICE") or "en-US-AndrewMultilingualNeural"
VOICE_RATE = os.environ.get("VOICE_RATE") or "-4%"  # a touch slower than default, easier to follow while driving
BITRATE = 48000  # edge-tts MP3 is 48 kbps, used to work out episode length

AUDIENCE = (
    "The audience is curious, intelligent people who are not specialists. They listen to build real knowledge "
    "across many subjects over time, often while driving or at the gym, so every episode must be easy to follow "
    "by ear alone. They care about how things actually work and why they matter, not hype. Speak to a general "
    "listener: never assume who they are, what job they have or what they are building."
)

# Even rotation: subjects take turns in this order, so each one comes up equally often.
# era: "current" = centered on work from the last 12 months; "history" = no date limit;
#      "foundations" = teach the basics from zero, any date.
# guide (optional) = extra instructions for that subject. Each run picks one theme at random.
SUBJECTS = {
    "Machine learning": {
        "era": "current",
        "guide": ("Anthropic's engineering blog, https://www.anthropic.com/engineering, is an excellent source for "
                  "how AI systems and agents are actually built, tested and run: read the relevant posts there, and "
                  "balance them with papers and write-ups from other labs and universities."),
        "themes": [
            "how AI agents are actually engineered, tested and run in practice, from recent lab engineering write-ups and papers",
            "a live research question in machine learning, told through several recent papers that disagree or build on each other",
            "what recent interpretability research says about how large language models work inside",
            "the current debate about scaling, reasoning models and whether they generalize, with the evidence on each side",
            "a recent shift in how models are trained or post-trained, and the papers behind it",
            "what recent benchmark and evaluation results really show, and where they mislead",
        ],
    },
    "Game theory": {
        "era": "current",
        "themes": [
            "a real strategic situation from the past year (trade, tariffs, auctions, elections, AI lab competition) analyzed with game theory, using recent papers",
            "recent mechanism design research and the real systems it shapes (auctions, matching markets, blockchains)",
            "recent research on AI agents bargaining, cooperating, colluding or playing games against each other",
            "a classic game theory idea that recent work has overturned, refined or put to a new use",
        ],
    },
    "US history": {
        "era": "history",
        "guide": "Focus on the history of the United States, from the colonial era to the recent past.",
        "themes": [
            "a turning point in American history examined through competing explanations of why it happened",
            "a decision by an American leader that changed the country, and what historians argue about it",
            "the history of American money, banking, industry or a financial panic, and what it does and doesn't teach",
            "an American war, campaign or crisis told through the people who lived it and the documents they left",
            "an episode of American history that recent scholarship or newly found sources have reinterpreted",
            "an American invention, enterprise or frontier and the people who built it against the odds",
        ],
    },
    "Finance": {
        "era": "current",
        "themes": [
            "a major market or macroeconomic development from the past year and the competing economic explanations for it",
            "a live debate in finance research from the past year, told through several papers",
            "how AI is changing a part of finance or markets, with the research and real evidence",
            "a big corporate deal, failure or regulatory change from the past year, and the economics underneath",
        ],
    },
    "Crypto": {
        "era": "foundations",
        "guide": ("Teach the technology and cryptography behind cryptocurrency from the ground up, never prices or "
                  "trading. Assume the listener knows nothing about it: build each idea step by step from everyday "
                  "analogies, and check that every step rests only on what you already explained. Depth comes from "
                  "really understanding the basics, not from advanced topics. Use the original papers and specs "
                  "(for example the Bitcoin white paper) as sources, and close with how the idea is used today."),
        "themes": [
            "what a cryptographic hash function is, how it works and why blockchains depend on it",
            "public-key cryptography and digital signatures: how you can prove you own something without revealing a secret",
            "what a blockchain actually is: blocks, chains and why the past is so hard to rewrite",
            "how a Bitcoin transaction works, from wallet to keys to confirmation",
            "mining and proof of work: what miners actually do and why it secures the network",
            "proof of stake: how it differs from proof of work, and the trade-offs",
            "what a smart contract is, how it runs and why bugs in one can cost millions",
            "the problem of trust between strangers that cryptocurrency set out to solve, and the earlier attempts that failed",
        ],
    },
    "Uncommon men": {
        "era": "history",
        "guide": ("Profile one man, from any century and any country, who achieved something very difficult and held "
                  "real power or success, but who is not widely covered: think Cesare Borgia, not Napoleon. Tell his "
                  "life as a story: where he came from, what he wanted, the obstacles, the key decisions and how he "
                  "made them, his methods, his flaws and failures, and what happened after. Be honest about his dark "
                  "side as well as his achievements. Put his name in the title."),
        "themes": [
            "a statesman, ruler or political operator",
            "a military commander or strategist",
            "a builder, industrialist or financier",
            "an explorer, adventurer or pioneer",
            "an inventor, scientist or engineer whose work changed how people live",
            "a self-made man who rose from nothing against heavy odds",
        ],
    },
}
MINUTES = (30, 40)  # each episode is at least a random length in this range
WORDS_PER_MINUTE = 145  # spoken pace at the default slightly slow voice rate


# ---------- state ----------
def load_state():
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {"episodes": [], "voice": None}


def save_state(state):
    state["episodes"] = state["episodes"][:KEEP_EPISODES]
    STATE.write_text(json.dumps(state, indent=1, ensure_ascii=False), encoding="utf-8")


# ---------- picking ----------
def plan_day(state, n):
    """Takes the next n subjects in rotation, starting after the newest episode's subject."""
    order = list(SUBJECTS)
    last = next((e["subject"] for e in state["episodes"] if e["subject"] in SUBJECTS and not e.get("extra")), None)
    start = order.index(last) + 1 if last else 0
    plan = []
    for i in range(n):
        subject = order[(start + i) % len(order)]
        cfg = SUBJECTS[subject]
        plan.append({"subject": subject, "era": cfg["era"], "kind": random.choice(cfg["themes"]),
                     "minutes": random.randint(*MINUTES)})
    return plan


# ---------- writing (Claude) ----------
def brief_prompt(item, avoid, today):
    since = (today - dt.timedelta(days=365)).isoformat()
    words = item["minutes"] * WORDS_PER_MINUTE
    when = {
        "current": f"Center it on work published or announced between {since} and {today.isoformat()}: at least "
        "three of the sources must be from that window, and check every date. Older foundational papers are welcome "
        "as background. Prefer primary sources (the papers themselves, the lab's post, the filing) over commentary.",
        "history": "This is a history episode. Use primary sources and serious scholarship, and include where "
        "historians disagree. If there is recent scholarship or newly found evidence on it, bring that in.",
        "foundations": "This is a foundations episode: sources can be from any date. Prefer the original papers, "
        "specifications and serious textbooks or lectures over blog posts.",
    }[item["era"]]
    guide = SUBJECTS.get(item["subject"], {}).get("guide", "")
    return f"""You write "Gap Reader", long-form audio deep dives read by a warm male audiobook narrator.
{AUDIENCE}

Write it as a lecture by a truly great professor: one who knows his purpose is for the listener to understand the
subject deeply and remember it, not to show off what he knows. He builds from the foundations up, motivates every
idea before explaining it ("why would anyone need this?"), anticipates where people get confused and clears it up,
uses vivid examples and analogies, asks the listener questions and pauses to let them think, ties each part back to
the big picture, and loves his subject so much that it shows. Rigorous, but never dry.

Today is {today.isoformat()}. Write ONE episode of at least {item['minutes']} minutes in the subject
"{item['subject']}" about {item['kind']}. Choose one specific, interesting angle within that.
{guide}
{when}
Do not repeat these recent topics or people: {avoid or 'none'}.

Research first, and take your time: thorough research matters more than speed. Run many searches from different
angles, then use WebFetch to actually read at least six sources in full, including at least three research papers
(for history and biography: serious scholarship, biographies or primary documents such as letters and records; for
foundations: the original papers and specifications). Read closely: the methods, the evidence, the limitations, and
the later work that builds on it or challenges it. Understand the details, the evidence and the weaknesses before you write.

Aim for depth a listener won't get from headlines or a typical explainer: the detail in the methods or appendix
that changes how to read the result, the lesser-known follow-up or failed replication, the surprising number, the
assumption everyone skips, the history of how the idea actually developed. Skip the widely repeated take, or
mention it only to go beyond it.

What makes it good: nuance, not a summary.
- Go into multiple papers or sources and how they relate: who built on whom, who disagrees, what the evidence
  actually shows, how strong it is and what it leaves open. Name the authors or institutions and say roughly when.
- Explain the mechanism: how the thing actually works, step by step, so a smart non-expert really gets it.
- Steelman the competing views before weighing them. Say plainly what is known, what is contested and what is unknown.
- Go up a level into the abstract: the deeper idea underneath, what it says about knowledge, incentives, power or
  human nature, and how it connects to other fields (machine learning, game theory, history, finance, cryptography, philosophy).

Human touch:
- Put people at the center: who they were, what they wanted, what they risked, what they felt when it worked or failed.
- Set scenes with concrete detail (a place, a year, a room, a moment) and use real quotes from letters, papers or
  interviews when your sources confirm them.
- Let the narrator's own curiosity and wonder show, and allow a light touch of humor where it fits naturally.
- Speak to "you" the listener only in a general way ("imagine you are..."). Never address a particular person or
  assume what the listener does for a living.

The script:
- At least {words} words, with no upper limit: take as long as the subject needs to be truly understood. Write
  the whole length; never stop early, skip steps or summarize to save space.
- Built for the ear like a great narrative podcast: warm, conversational, varied rhythm, natural transitions
  ("Here's the twist.", "So what did they actually find?"). Commas, dashes and short sentences give the narrator pauses.
- Tell it as ONE continuous story, not a list of points. Every part must grow out of the one before it: end each
  part on the question, problem or surprise it leaves open, and begin the next part by picking up exactly that
  thread ("But that fix created a new problem...", "So the obvious next question was...", "And that is exactly
  why..."). Use cause and effect, not "another point is" or "next, let's look at". Build tension toward a turning
  point or payoff, the way a great storyteller does. If you cannot say why part three has to come after part two,
  reorder or rewrite until you can.
- Structure: a concrete cold open (a story, a puzzle, a surprising number) that sets up the central question. Then a
  foundations section of several minutes, "what you need to know first": the key definitions, the key events or
  background, and the earlier ideas the episode stands on, each explained clearly with an example, in the order the
  listener needs them, so that nothing later depends on something never explained. Then tell the listener the road
  map. Then the main story, four to six parts linked as described above. Then where the experts disagree, woven in
  as part of the story. Then the bigger picture. Then a short spoken recap of the three things to remember.
- Define every piece of jargon in the same sentence it appears, and recap key terms when they come back later.
- No lists, markdown, headings, parentheses, brackets, URLs, abbreviations or symbols. Write numbers and formulas the way you would say them.
- End with one sentence starting "The takeaway:" and then one open question starting "Something to think about:".
- Never invent a source, quote, number or date. If search can't confirm something, leave it out.

Your final reply must be ONLY this JSON, nothing before or after:
{{"title": "short catchy title", "published": "YYYY-MM-DD or YYYY-MM of the newest main source",
 "sources": [{{"title": "source title", "url": "https://..."}}, "...every source you read, papers first"],
 "summary": "three plain sentences for the show notes", "script": "the full narration, paragraphs separated by blank lines"}}"""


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


def run_claude(prompt, meter, resume=None):
    """Runs Claude Code in print mode. It signs in with CLAUDE_CODE_OAUTH_TOKEN (your Claude plan) and
    may only search and read the web: no shell, no file access. Adds the usage to `meter` as soon as
    the reply arrives, so a brief that fails afterwards is still counted."""
    cmd = ["claude", "-p", prompt, "--output-format", "json",
           "--allowedTools", "WebSearch,WebFetch", "--max-turns", "40"]
    if resume:
        cmd += ["--resume", resume]
    if CLAUDE_MODEL:
        cmd += ["--model", CLAUDE_MODEL]
    run = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=2400)
    try:
        out = json.loads(run.stdout)
    except ValueError:
        out = None
    if isinstance(out, dict):
        for k, v in read_usage(out).items():
            meter[k] = meter.get(k, 0) + v
    if run.returncode != 0:
        raise RuntimeError(f"Claude Code exited {run.returncode}: {(run.stderr or run.stdout)[-400:]}")
    if not isinstance(out, dict):
        raise RuntimeError("Claude Code's reply wasn't JSON")
    if out.get("is_error"):
        raise RuntimeError(f"Claude Code reported an error: {str(out.get('result'))[:300]}")
    return out


def parse_episode(out):
    m = re.search(r"\{.*\}", out.get("result") or "", re.S)
    if not m:
        raise RuntimeError("no JSON in the reply")
    data = json.loads(m.group(0), strict=False)  # strict=False: allow raw line breaks inside the script text
    if not data.get("script") or not data.get("title"):
        raise RuntimeError("the reply was missing the title or script")
    return data


def write_brief(item, avoid, today, meter):
    """Two passes: Claude researches and drafts, then (same session, sources still in mind) re-checks
    every claim against the sources, digs further where the draft is thin, and fixes length."""
    out = run_claude(brief_prompt(item, avoid, today), meter)
    data = parse_episode(out)
    target = item["minutes"] * WORDS_PER_MINUTE
    words = len(data["script"].split())
    sources = len([x for x in data.get("sources", []) if isinstance(x, dict)])
    if out.get("session_id"):
        todo = []
        if words < 0.85 * target:
            todo.append(f"The script is {words} words but needs about {target}; rewrite it at full length.")
        if sources < 6:
            todo.append(f"You list only {sources} sources; research further and read at least {6 - sources} more, "
                        "including research papers, and use what you learn.")
        print(f"  draft: {words} of {target} words, {sources} sources; running the review pass")
        review = ("Now review your draft as a demanding expert editor and fact-checker. "
                  + " ".join(todo) + " Re-open your sources and check every name, number, date, quote and claim; "
                  "fix or cut anything you can't confirm. Find the two thinnest or most generic parts and replace "
                  "them with deeper, less commonly known detail from the papers: methods, limitations, follow-ups, "
                  "disagreements. Then read it as one story: wherever it jumps from point to point, write the bridge so each part "
                  "grows out of the last, and make sure the foundations section really covers every term and event the "
                  "rest depends on. Keep every rule from before. Reply with ONLY the same JSON format, with the "
                  "complete final script and the full source list.")
        try:
            final = parse_episode(run_claude(review, meter, resume=out["session_id"]))
            if len(final["script"].split()) >= 0.8 * words:  # guard against a review that truncates the script
                data = final
        except Exception as e:  # keep the draft rather than lose the episode
            print(f"  review pass failed, keeping the draft: {e}", file=sys.stderr)
    data["sources"] = [x for x in data.get("sources", [])
                       if isinstance(x, dict) and str(x.get("url", "")).startswith("https://")]
    return data


# ---------- narration (free Microsoft neural voice) ----------
def narrate(script, path):
    import edge_tts

    text = re.sub(r"\[[^\]]{1,30}\]\s*", "", script)
    # Narrate in pieces of a few paragraphs: a dropped connection then costs one piece, not the whole episode.
    chunks, cur = [], ""
    for para in [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]:
        if cur and len(cur) + len(para) > 4000:
            chunks.append(cur)
            cur = ""
        cur = f"{cur}\n\n{para}" if cur else para
    if cur:
        chunks.append(cur)

    part = path.with_suffix(".part.mp3")
    async def go(chunk):
        await edge_tts.Communicate(chunk, VOICE, rate=VOICE_RATE).save(str(part))
    with open(path, "wb") as whole:
        for i, chunk in enumerate(chunks, 1):
            for attempt, wait in enumerate([0, 10, 30, 60, 120, 240]):  # the free service drops connections now and then
                time.sleep(wait)
                try:
                    asyncio.run(go(chunk))
                    if part.exists() and part.stat().st_size > 1000:
                        break
                    err = "empty audio"
                except Exception as e:
                    err = e
            else:
                part.unlink(missing_ok=True)
                raise RuntimeError(f"narration failed on piece {i} of {len(chunks)}: {err}")
            whole.write(part.read_bytes())
    part.unlink(missing_ok=True)


# ---------- feed ----------
def strip_tags(s):
    return re.sub(r"\[[^\]]{1,30}\]\s*", "", s)


def ask_link(ep):
    prompt = (
        f'I just listened to an audio deep dive called "{ep["title"]}" ({ep["subject"]}). '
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
            f"<p><b>Subject: {x(ep['subject'])}</b></p>"
            f"<p>{x(ep['summary'])}</p>"
            f"<p>{x(ep.get('era_label', ''))} · newest source from {x(ep.get('published', ''))}</p>"
            + (f"<p>Sources:</p><ul>{sources}</ul>" if sources else "")
            + f'<p><a href="{x(ask_link(ep))}">Ask Claude about this episode</a> (opens the Claude app; tap the voice button to talk)</p>'
        )
        paragraphs = [para.strip() for para in re.split(r"\n\s*\n", ep.get("script", "")) if para.strip()]
        transcript = ("<h3>Full transcript</h3>" + "".join(f"<p>{x(para)}</p>" for para in paragraphs)
                      if paragraphs else "")
        secs = ep["seconds"]
        items.append(f"""  <item>
   <title>{x(ep['title'])}</title>
   <guid isPermaLink="false">{x(ep['id'])}</guid>
   <pubDate>{rfc822(ep['created'])}</pubDate>
   <enclosure url="{x(AUDIO_BASE + ep['file'])}" length="{ep['bytes']}" type="audio/mpeg"/>
   <itunes:duration>{secs // 60}:{secs % 60:02d}</itunes:duration>
   <itunes:summary>Subject: {x(ep['subject'])}. {x(ep['summary'])}</itunes:summary>
   <description><![CDATA[{notes}]]></description>
   <content:encoded><![CDATA[{notes}{transcript}]]></content:encoded>
  </item>""")
    feed = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" xmlns:content="http://purl.org/rss/1.0/modules/content/">
 <channel>
  <title>Gap Reader</title>
  <link>{x(SITE)}</link>
  <language>en-us</language>
  <description>Deep dives on machine learning, game theory, US history, finance, how crypto works, and uncommon men who did hard things. Three new episodes every morning.</description>
  <itunes:author>Gap Reader</itunes:author>
  <itunes:summary>Deep dives on machine learning, game theory, US history, finance, how crypto works, and uncommon men who did hard things.</itunes:summary>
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
    ap.add_argument("--count", type=int, default=EPISODES_PER_DAY)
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
    # A one-off request: docs/extra.json like {"subjects": ["Machine learning"]} makes just those episodes,
    # outside the rotation, then is deleted so the next run is back to normal.
    extra_file = DOCS / "extra.json"
    if extra_file.exists():
        wanted = [s for s in json.loads(extra_file.read_text(encoding="utf-8")).get("subjects", []) if s in SUBJECTS]
        extra_file.unlink()
        plan = [{"subject": s, "era": SUBJECTS[s]["era"], "kind": random.choice(SUBJECTS[s]["themes"]),
                 "minutes": random.randint(*MINUTES), "extra": True} for s in wanted]
        print(f"One-off episodes: {', '.join(wanted)}")
    else:
        plan = plan_day(state, args.count)
    for n, item in enumerate(plan, 1):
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
                try:
                    data = write_brief(item, avoid, today, meter)
                except Exception as e:  # one more try: most failures here are a bad reply, not a lasting problem
                    print(f"  first attempt at {label} failed, retrying: {e}", file=sys.stderr)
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
            "subject": item["subject"], "extra": item.get("extra", False), "era_label": "current" if item["era"] == "current" else "history",
            "title": data["title"].strip(), "published": data.get("published", ""),
            "summary": data.get("summary", "").strip(), "sources": data["sources"][:8],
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
