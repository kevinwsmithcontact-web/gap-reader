"""Gap Reader: writes today's audio briefs and rebuilds the podcast feed.

Each run:
  1. picks a random mix of subjects (no fixed rotation, never the same subject twice in a row)
  2. has Claude search the web and write a spoken brief for each one
     (mostly things published in the last 12 months, about 1 in 5 a history piece)
  3. has ElevenLabs narrate it as an MP3 in a male audiobook voice
  4. rewrites docs/feed.xml and docs/episodes.json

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

import requests

ROOT = Path(__file__).parent
DOCS = ROOT / "docs"
OUT = ROOT / "out"  # MP3s made this run; the workflow uploads them to the "audio" release
STATE = DOCS / "episodes.json"
KEEP_EPISODES = 60

CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL") or "claude-opus-5-5"
BRIEFS_PER_DAY = int(os.environ.get("BRIEFS_PER_DAY") or 2)  # about 7 minutes of audio a day on average
REPO = os.environ.get("GITHUB_REPOSITORY", "you/gap-reader")
OWNER, NAME = REPO.split("/", 1)
SITE = os.environ.get("SITE_URL") or f"https://{OWNER.lower()}.github.io/{NAME}/"
AUDIO_BASE = f"https://github.com/{REPO}/releases/download/audio/"
ELEVEN = "https://api.elevenlabs.io/v1"
MP3_FORMAT = "mp3_44100_128"  # 128 kbps, used to work out episode length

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
def brief_prompt(item, avoid, today, use_tags):
    since = (today - dt.timedelta(days=365)).isoformat()
    words = item["minutes"] * 150
    when = (
        f"It MUST be about something published or announced between {since} and {today.isoformat()}. "
        "Search the web first to find it, and check the date. Prefer primary sources (the paper, the lab's post, "
        "the filing) over commentary."
        if item["era"] == "current"
        else "This is a history piece: a landmark older work or event. Use search to confirm names, dates and facts."
    )
    tags = (
        "You may start a sentence with ONE ElevenLabs audio tag where a narrator would naturally react, at most one "
        "per paragraph, for example [curious], [thoughtful], [excited], [amused], [serious], [pauses]. Never use square "
        "brackets for anything else."
        if use_tags
        else "Do not use square brackets."
    )
    return f"""You write "Gap Reader", short audio briefs read by a warm male audiobook narrator.
{LISTENER}

Today is {today.isoformat()}. Write ONE brief in the subject "{item['subject']}" about {item['kind']}.
{when}
Do not repeat these recent topics: {avoid or 'none'}.

The script:
- About {words} words. Written for the ear like a great audiobook or radio essay: warm, conversational, varied rhythm,
  natural transitions ("Here's the twist.", "So what did they actually find?").
- Open with a concrete hook (a story, a puzzle, a number that surprises), then the core idea, how they know it,
  and why it matters now. Where it fits naturally, say what it means for someone building AI systems or a business.
- Define every piece of jargon in the same sentence it appears.
- No lists, markdown, parentheses, URLs, abbreviations or symbols. Write numbers and formulas the way you would say them.
- End with one sentence starting "The takeaway:" and then one open question starting "Something to think about:".
- {tags}
- Never invent a source, quote, number or date. If search can't confirm something, leave it out.

Reply with ONLY this JSON, nothing before or after:
{{"title": "short catchy title", "published": "YYYY-MM-DD or YYYY-MM of the main source",
 "sources": [{{"title": "source title", "url": "https://..."}}],
 "summary": "two plain sentences for the show notes", "script": "the full narration, paragraphs separated by blank lines"}}"""


def write_brief(client, item, avoid, today, use_tags):
    import anthropic

    tools = [{"type": "web_search_20260209", "name": "web_search", "max_uses": 6}]
    messages = [{"role": "user", "content": brief_prompt(item, avoid, today, use_tags)}]
    for _ in range(6):  # resume a long search turn the server paused
        with client.beta.messages.stream(
            model=CLAUDE_MODEL,
            max_tokens=32000,
            output_config={"effort": "medium"},
            tools=tools,
            messages=messages,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        ) as stream:
            resp = stream.get_final_message()
        if resp.stop_reason != "pause_turn":
            break
        messages = [messages[0], {"role": "assistant", "content": resp.content}]
    if resp.stop_reason == "refusal":
        raise RuntimeError("Claude declined this topic")
    if resp.stop_reason == "max_tokens":
        raise RuntimeError("the reply was cut off")
    text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise RuntimeError("no JSON in the reply")
    data = json.loads(m.group(0))
    if not data.get("script") or not data.get("title"):
        raise RuntimeError("the reply was missing the title or script")
    data["sources"] = [s for s in data.get("sources", []) if str(s.get("url", "")).startswith("https://")]
    return data


# ---------- narration (ElevenLabs) ----------
def eleven_headers():
    return {"xi-api-key": os.environ["ELEVENLABS_API_KEY"], "Content-Type": "application/json"}


def pick_model():
    """Most expressive model this account offers: Eleven v3 (reacts with audio tags), then v4, then Multilingual v2."""
    if os.environ.get("ELEVEN_MODEL"):
        return os.environ["ELEVEN_MODEL"]
    r = requests.get(f"{ELEVEN}/models", headers=eleven_headers(), timeout=30)
    r.raise_for_status()
    ids = [m.get("model_id", "") for m in r.json() if m.get("can_do_text_to_speech", True)]
    for want in (r"^eleven_v3$", r"^eleven_v4$", r"^eleven_v4(?!.*turbo)", r"^eleven_multilingual_v2$"):
        for i in ids:
            if re.search(want, i):
                return i
    return "eleven_multilingual_v2"


def pick_voice(state):
    """A warm male narrator from the premade voices: Brian, then George, then any male narration voice."""
    if os.environ.get("ELEVEN_VOICE_ID"):
        return os.environ["ELEVEN_VOICE_ID"]
    if state.get("voice"):
        return state["voice"]
    r = requests.get(f"{ELEVEN}/voices", headers=eleven_headers(), timeout=30)
    r.raise_for_status()
    voices = r.json().get("voices", [])
    def male(v):
        return (v.get("labels") or {}).get("gender") == "male"
    for name in ("Brian", "George", "Daniel", "Bill", "Chris"):
        for v in voices:
            if v.get("name", "").split(" ")[0] == name:
                state["voice"] = v["voice_id"]
                return v["voice_id"]
    for v in voices:
        labels = v.get("labels") or {}
        if male(v) and re.search(r"narrat|audiobook|storytell", json.dumps(labels).lower() + v.get("description", "").lower()):
            state["voice"] = v["voice_id"]
            return v["voice_id"]
    for v in voices:
        if male(v):
            state["voice"] = v["voice_id"]
            return v["voice_id"]
    raise RuntimeError("no male voice found in this ElevenLabs account; set ELEVEN_VOICE_ID")


def chunks(script, limit=4000):
    out, cur = [], ""
    for para in [p.strip() for p in script.split("\n\n") if p.strip()]:
        if cur and len(cur) + len(para) + 2 > limit:
            out.append(cur)
            cur = ""
        cur = f"{cur}\n\n{para}" if cur else para
    if cur:
        out.append(cur)
    return out


def narrate(script, voice, model):
    settings = (
        {"stability": 0.5, "similarity_boost": 0.75}  # v3 takes 0 / 0.5 / 1; 0.5 is "natural"
        if "v3" in model
        else {"stability": 0.4, "similarity_boost": 0.75, "style": 0.3, "use_speaker_boost": True, "speed": 1.0}
    )
    parts, pieces = [], chunks(script)
    for i, text in enumerate(pieces):
        body = {"text": text, "model_id": model, "voice_settings": settings}
        if i > 0:
            body["previous_text"] = pieces[i - 1][-800:]
        if i < len(pieces) - 1:
            body["next_text"] = pieces[i + 1][:800]
        url = f"{ELEVEN}/text-to-speech/{voice}?output_format={MP3_FORMAT}"
        r = requests.post(url, headers=eleven_headers(), json=body, timeout=300)
        if r.status_code in (400, 422) and ("previous_text" in body or "next_text" in body):
            body.pop("previous_text", None)
            body.pop("next_text", None)
            r = requests.post(url, headers=eleven_headers(), json=body, timeout=300)
        if r.status_code >= 400:
            raise RuntimeError(f"ElevenLabs error {r.status_code}: {r.text[:300]}")
        parts.append(r.content)
    return b"".join(parts)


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


# ---------- main ----------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="fake briefs and silent audio; no paid API calls")
    ap.add_argument("--count", type=int, default=BRIEFS_PER_DAY)
    args = ap.parse_args()

    DOCS.mkdir(exist_ok=True)
    OUT.mkdir(exist_ok=True)
    state = load_state()
    make_cover()
    today = dt.date.today()
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)

    if args.dry_run:
        client = None
        model, voice = "eleven_v3", "dry-run"
    else:
        import anthropic

        client = anthropic.Anthropic()
        model = pick_model()
        voice = pick_voice(state)
    use_tags = "v3" in model
    print(f"Narration model {model}, voice {voice}, writing model {CLAUDE_MODEL}")

    made = 0
    for n, item in enumerate(plan_day(state, args.count), 1):
        avoid = "; ".join(e["title"] for e in state["episodes"][:40])
        label = f"{item['subject']} / {item['era']} / {item['minutes']} min"
        try:
            if args.dry_run:
                data = {
                    "title": f"Dry run {n}: {item['subject']}",
                    "published": today.isoformat(),
                    "sources": [{"title": "Example source", "url": "https://example.com/paper"}],
                    "summary": f"A test episode about {item['kind']}.",
                    "script": "[curious] This is a test. Nothing here was written by Claude.\n\nThe takeaway: it works.",
                }
                audio = b"\xff\xfb\x90\x00" + b"\x00" * 4000
            else:
                data = write_brief(client, item, avoid, today, use_tags)
                audio = narrate(data["script"], voice, model)
        except Exception as e:  # one bad brief shouldn't sink the whole day
            print(f"  skipped {label}: {e}", file=sys.stderr)
            continue
        ep_id = f"{now.strftime('%Y%m%d-%H%M%S')}-{n}"
        fname = f"{ep_id}.mp3"
        (OUT / fname).write_bytes(audio)
        state["episodes"].insert(0, {
            "id": ep_id, "file": fname, "created": now.isoformat(), "bytes": len(audio),
            "seconds": max(1, round(len(audio) * 8 / 128000)),
            "subject": item["subject"], "era_label": "current" if item["era"] == "current" else "history",
            "title": data["title"].strip(), "published": data.get("published", ""),
            "summary": data.get("summary", "").strip(), "sources": data["sources"][:4],
            "script": strip_tags(data["script"]),
        })
        made += 1
        print(f"  made {label}: {data['title']}")

    save_state(state)
    build_feed(state)
    print(f"Made {made} of {args.count} briefs.")
    if made == 0 and args.count > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
