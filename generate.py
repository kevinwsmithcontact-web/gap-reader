"""Gap Reader: writes today's audio briefs and rebuilds the podcast feed.

Each run:
  1. takes the daily lineup: full deep dives on US history, game theory and great men, then one short lesson
     that alternates between two series that build from zero: machine learning and Bitcoin
  2. has Claude Code (on your Claude subscription, no API bill) research several papers and sources and
     write each one: 30 minutes or more for a deep dive, 10 to 15 for a short lesson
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
KEEP_EPISODES = 100  # about 20 days at five a day
USAGE_LOG = DOCS / "usage.csv"  # monitoring only: one row per brief, kept forever
USAGE_SUMMARY = DOCS / "usage-summary.csv"  # rebuilt each run: totals per day, per week and all time

CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL") or ""  # empty = your plan's default model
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

# The daily lineup, in order: three full deep dives, then two short, dense lessons.
# era: "current" = centered on work from the last 12 months; "history" = no date limit;
#      "foundations" = teach the basics from zero, any date.
# guide (optional) = extra instructions for that subject. Each run picks one theme at random
# (the series subjects instead follow their SERIES lessons in order).
LINEUP = [("US history", "full"), ("Game theory", "full")]
ALTERNATE = ["Machine learning", "Bitcoin"]  # plus one short series lesson a day, taking turns
# Presidents marathon: until all 45 presidents are done, each day is just the next PRESIDENTS_PER_DAY presidents
# and everything above is paused. Once the series ends, the normal lineup comes back by itself.
PRESIDENTS_PER_DAY = 3
SUBJECTS = {
    "US history": {
        "era": "history",
        "guide": ("Cover the history of the United States from 1750 to the present: any period in that span, in any "
                  "order. It can be a famous turning point or a lesser-known story, as long as it is important and "
                  "well sourced. If one remarkable man is central to the story, you may tell it through him, but only "
                  "where it fits naturally; never force it."),
        "themes": [
            "a turning point in American history examined through competing explanations of why it happened",
            "a decision by an American leader that changed the country, and what historians argue about it",
            "the history of American money, banking, industry or a financial panic, and what it does and doesn't teach",
            "an American war, campaign or crisis told through the people who lived it and the documents they left",
            "an episode of American history that recent scholarship or newly found sources have reinterpreted",
            "an American invention, enterprise or frontier and the people who built it against the odds",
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
    "Presidents": {
        "era": "history",
        "guide": ("This is a series on every American president, one per episode, in order. Tell the man's whole "
                  "story: where he came from, how he rose, what shaped him, how he won the office, the key decisions "
                  "of his presidency and how he made them, the crises he faced, what he got right and wrong, and his "
                  "life and legacy after. Use major biographies, the presidential papers and serious scholarship, "
                  "and include where historians disagree about him. For recent presidents, be strictly fair: stick "
                  "to well documented facts and give the strongest case of both supporters and critics. Briefly "
                  "connect him to the presidents before him where it helps, without retelling their stories."),
        "themes": ["an American president"],  # unused: the series follows PRESIDENT_LESSONS
    },
    "Featured paper": {  # one-off episodes built around a paper the listener picked (see docs/extra.json)
        "era": "history",
        "themes": ["a research paper"],
    },
    "Great men": {  # not in the daily lineup right now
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
    "Bitcoin": {
        "era": "foundations",
        "guide": ("This is a series that teaches how Bitcoin works from zero: the technology and cryptography, "
                  "never prices or trading. Assume the listener knows only what earlier lessons taught. Build each "
                  "idea from everyday analogies, and use the original sources (the Bitcoin white paper, the Bitcoin "
                  "Improvement Proposals, the developer documentation, serious textbooks) for facts."),
        "themes": [  # used once the lessons below run out
            "a deeper technical part of Bitcoin, explained from the basics the series has covered",
            "a famous incident in Bitcoin's history and the technical lesson it teaches",
            "a current debate among Bitcoin developers, with each side's technical case",
        ],
    },
    "Machine learning": {
        "era": "foundations",
        "guide": ("This is a series that teaches how machine learning and modern AI work from zero. Assume the "
                  "listener knows only what earlier lessons taught and no math beyond arithmetic: explain any math "
                  "with everyday pictures and small worked numbers said aloud. Use the original papers and serious "
                  "textbooks or lectures for facts. For lessons on how AI systems and agents are built, tested and "
                  "run, Anthropic's engineering blog, https://www.anthropic.com/engineering, is an excellent source: "
                  "read the relevant posts there and balance them with work from other labs and universities."),
        "themes": [  # used once the lessons run out
            "how AI agents are actually engineered, tested and run in practice, from recent lab engineering write-ups and papers",
            "a live research question in machine learning, told through several recent papers that disagree or build on each other",
            "what recent interpretability research says about how large language models work inside",
            "the current debate about scaling, reasoning models and whether they generalize, with the evidence on each side",
            "a recent shift in how models are trained or post-trained, and the papers behind it",
            "what recent benchmark and evaluation results really show, and where they mislead",
        ],
    },
    "Finance": {  # not in the daily lineup right now; add it back to LINEUP to bring it back
        "era": "current",
        "themes": [
            "a major market or macroeconomic development from the past year and the competing economic explanations for it",
            "a live debate in finance research from the past year, told through several papers",
            "how AI is changing a part of finance or markets, with the research and real evidence",
            "a big corporate deal, failure or regulatory change from the past year, and the economics underneath",
        ],
    },
}
# The Bitcoin series, one lesson a day in this order, each building on the ones before.
ML_LESSONS = [
    "what machine learning is: learning rules from examples instead of writing them by hand",
    "data, features and labels: how a real problem becomes numbers a computer can learn from",
    "the simplest model: fitting a line to points, and what learning really means",
    "loss functions: how a model measures how wrong it is",
    "gradient descent: getting better by taking small steps downhill",
    "training, validation and test sets: why you hide some data from your own model",
    "overfitting and underfitting: memorizing versus actually understanding",
    "classification: sorting things into categories, and decision boundaries",
    "decision trees and random forests: models made of yes-or-no questions",
    "the artificial neuron: weights, a bias and an activation",
    "neural networks: stacking layers of neurons to learn complex patterns",
    "backpropagation: how a network works out which weights to blame for a mistake",
    "vectors and embeddings: turning words into numbers that capture meaning",
    "convolutional networks: how computers learned to see",
    "sequences and recurrent networks, and their memory problem",
    "attention: letting a model look back at the parts that matter",
    "the transformer: the 2017 design behind modern AI",
    "tokens and tokenization: how text is chopped up before a model reads it",
    "pretraining: learning by predicting the next token across huge amounts of text",
    "scaling laws: why bigger models trained on more data kept getting better",
    "fine-tuning and instruction tuning: from text predictor to helpful assistant",
    "reinforcement learning from human feedback, and training models with written principles",
    "inference: temperature, sampling and why the same question gets different answers",
    "context windows: what a model can see at once, and why it forgets",
    "hallucination: why models state false things with confidence",
    "retrieval-augmented generation: giving a model a library to look things up in",
    "tools and agents: models that take actions, and the loop that runs them",
    "how AI agents are engineered and tested in practice, from lab engineering write-ups",
    "evaluating models: benchmarks, what they measure and how they mislead",
    "running models yourself: open weights, quantization and the hardware it takes",
    "interpretability: looking inside a model to see how it works",
    "reasoning models: why letting a model think before answering helps",
]
BITCOIN_LESSONS = [
    "what money really is, and why digital money has always needed a trusted middleman like a bank",
    "the double-spend problem: why you can't just email someone a dollar",
    "the attempts at digital cash before Bitcoin (DigiCash, Hashcash, b-money, Bit Gold) and why they fell short",
    "Satoshi Nakamoto and the 2008 white paper: what it proposed, in plain language",
    "hash functions: digital fingerprints, and the properties that make them useful",
    "public and private keys: a mailbox anyone can drop into but only you can open",
    "digital signatures: proving you approve a payment without revealing your secret",
    "wallets and addresses: why a wallet holds keys, not coins",
    "how a transaction works: inputs, outputs and change, the unspent output model",
    "the shared ledger: what nodes are and why thousands of people keep a copy",
    "blocks and the chain: how hashes link blocks so the past can't be quietly changed",
    "mining and proof of work: the lottery that secures the ledger",
    "difficulty adjustment: how Bitcoin keeps blocks about ten minutes apart",
    "consensus and the most-work chain: how strangers agree on one history",
    "the fifty-one percent attack: what cheating would take and why it is so costly",
    "block rewards, halvings and the twenty-one million coin limit",
    "transaction fees and the mempool, the waiting room for payments",
    "confirmations and finality: why people wait for six blocks",
    "seed phrases and self-custody: how keys are backed up, and how people lose coins forever",
    "exchanges and custody: owning bitcoin versus owning an IOU, and what exchange failures teach",
    "Bitcoin Script: the small programming language inside every transaction",
    "multisignature: requiring several keys to spend, and why businesses use it",
    "forks: soft forks, hard forks and how Bitcoin's rules change without a boss",
    "the block size war and SegWit: Bitcoin's biggest fight over its rules",
    "the Lightning Network: fast payments built on top of Bitcoin",
    "Taproot and Schnorr signatures: what the 2021 upgrade changed",
    "privacy on Bitcoin: why it is pseudonymous, not anonymous, and how chain analysis works",
    "mining in practice: specialized chips, mining pools and the energy debate",
    "famous failures and their lessons: Mt. Gox, the 2010 overflow bug and lost keys",
    "running your own node: what it actually checks, and why that matters",
]
PRESIDENT_LESSONS = [
    "George Washington, the 1st president (1789 to 1797)",
    "John Adams, the 2nd president (1797 to 1801)",
    "Thomas Jefferson, the 3rd president (1801 to 1809)",
    "James Madison, the 4th president (1809 to 1817)",
    "James Monroe, the 5th president (1817 to 1825)",
    "John Quincy Adams, the 6th president (1825 to 1829)",
    "Andrew Jackson, the 7th president (1829 to 1837)",
    "Martin Van Buren, the 8th president (1837 to 1841)",
    "William Henry Harrison, the 9th president (1841)",
    "John Tyler, the 10th president (1841 to 1845)",
    "James K. Polk, the 11th president (1845 to 1849)",
    "Zachary Taylor, the 12th president (1849 to 1850)",
    "Millard Fillmore, the 13th president (1850 to 1853)",
    "Franklin Pierce, the 14th president (1853 to 1857)",
    "James Buchanan, the 15th president (1857 to 1861)",
    "Abraham Lincoln, the 16th president (1861 to 1865)",
    "Andrew Johnson, the 17th president (1865 to 1869)",
    "Ulysses S. Grant, the 18th president (1869 to 1877)",
    "Rutherford B. Hayes, the 19th president (1877 to 1881)",
    "James A. Garfield, the 20th president (1881)",
    "Chester A. Arthur, the 21st president (1881 to 1885)",
    "Grover Cleveland, the 22nd and 24th president, the only one to serve two terms apart (1885 to 1889 and 1893 to 1897): cover both terms",
    "Benjamin Harrison, the 23rd president (1889 to 1893)",
    "William McKinley, the 25th president (1897 to 1901)",
    "Theodore Roosevelt, the 26th president (1901 to 1909)",
    "William Howard Taft, the 27th president (1909 to 1913)",
    "Woodrow Wilson, the 28th president (1913 to 1921)",
    "Warren G. Harding, the 29th president (1921 to 1923)",
    "Calvin Coolidge, the 30th president (1923 to 1929)",
    "Herbert Hoover, the 31st president (1929 to 1933)",
    "Franklin D. Roosevelt, the 32nd president (1933 to 1945)",
    "Harry S. Truman, the 33rd president (1945 to 1953)",
    "Dwight D. Eisenhower, the 34th president (1953 to 1961)",
    "John F. Kennedy, the 35th president (1961 to 1963)",
    "Lyndon B. Johnson, the 36th president (1963 to 1969)",
    "Richard Nixon, the 37th president (1969 to 1974)",
    "Gerald Ford, the 38th president (1974 to 1977)",
    "Jimmy Carter, the 39th president (1977 to 1981)",
    "Ronald Reagan, the 40th president (1981 to 1989)",
    "George H. W. Bush, the 41st president (1989 to 1993)",
    "Bill Clinton, the 42nd president (1993 to 2001)",
    "George W. Bush, the 43rd president (2001 to 2009)",
    "Barack Obama, the 44th president (2009 to 2017)",
    "Donald Trump, the 45th and 47th president (2017 to 2021, and from 2025): cover both terms so far",
    "Joe Biden, the 46th president (2021 to 2025)",
]
SERIES = {"Machine learning": ML_LESSONS, "Bitcoin": BITCOIN_LESSONS, "Presidents": PRESIDENT_LESSONS}
MINUTES = {"full": (30, 40), "short": (10, 15)}  # each episode is at least a random length in its range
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
def make_item(state, subject, size, extra=False):
    cfg = SUBJECTS[subject]
    item = {"subject": subject, "size": size, "era": cfg["era"], "kind": random.choice(cfg["themes"]),
            "minutes": random.randint(*MINUTES[size]), "extra": extra}
    if subject in SERIES:
        lessons = SERIES[subject]
        n = state.get("series", {}).get(subject, 0)  # how many lessons are done
        item["lesson"] = n + 1
        if n < len(lessons):
            item["kind"] = lessons[n]
        item["earlier"] = lessons[:n]
    return item


def series_title(item, title):
    """Puts the series label in front of a series episode's title, whatever the model wrote."""
    if not item.get("lesson"):
        return title
    if item["subject"] == "Presidents":
        name, _, rest = item["kind"].partition(", the ")
        number = rest.split(" president")[0]  # "1st", or "22nd and 24th"
        label = f"The {number} President, {name}"
    else:
        label = f"{item['subject']} {item['lesson']}"
    if title.lower().startswith(label.lower()):
        return title
    title = re.sub(r"^(Presidents?|Bitcoin|Machine learning)\s*\d+\s*:\s*", "", title, flags=re.I)
    return f"{label}: {title}"


def todays_series(state):
    """The series whose turn it is: the one that didn't have the most recent short episode."""
    last = next((e["subject"] for e in state["episodes"] if e["subject"] in ALTERNATE and e.get("size") == "short"), None)
    return ALTERNATE[(ALTERNATE.index(last) + 1) % len(ALTERNATE)] if last else ALTERNATE[0]


def presidents_left(state):
    return len(PRESIDENT_LESSONS) - state.get("series", {}).get("Presidents", 0)


def refresh_lesson(state, item):
    """Points a series item at the next lesson not yet made (several of one series can share a run)."""
    if item["subject"] in SERIES:
        fresh = make_item(state, item["subject"], item["size"], item.get("extra", False))
        for k in ("lesson", "kind", "earlier"):
            if k in fresh:
                item[k] = fresh[k]


def plan_day(state, n=None):
    """Today's episodes. During the presidents marathon: the next few presidents and nothing else.
    Otherwise: the full deep dives, then today's short series lesson (the first n of those)."""
    if presidents_left(state) > 0:
        lineup = [("Presidents", "full")] * min(PRESIDENTS_PER_DAY, presidents_left(state))
    else:
        lineup = LINEUP + [(todays_series(state), "short")]
    plan = [make_item(state, subject, size) for subject, size in lineup[:n]]
    pres = next((i for i in plan if i["subject"] == "Presidents"), None)
    if pres:  # don't let another episode the same day center on the same president
        name = pres["kind"].split(",")[0]
        for i in plan:
            if i["subject"] != "Presidents":
                i["also_avoid"] = name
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
    if item.get("paper"):
        guide += (f" Build the whole episode around this paper: {item['paper']}. Read it in full first (follow the "
                  "link to the publisher's page or a full-text copy), and explain its question, its evidence, its "
                  "methods and what it finds. Then read other sources for context: the history around it, earlier "
                  "work it builds on, and anyone who disagrees. Name the authors and the journal.")
    if item.get("lesson"):
        done = "; ".join(item.get("earlier", [])) or "nothing yet: this is the first lesson"
        guide += (f" This is lesson {item['lesson']} of the series. Earlier lessons covered: {done}. Open with a short "
                  "recap of only the earlier ideas this lesson needs, and don't re-teach them in full. Title it "
                  + ("with his number and name, like \"The 16th President, Abraham Lincoln: ...\"."
                     if item["subject"] == "Presidents" else f"\"{item['subject']} {item['lesson']}: ...\"."))
    short = item.get("size") == "short"
    if short:
        research = ("Research first: use WebFetch to read at least three sources in full, preferring original papers, "
                    "specifications and primary documents. Get every fact, number and date exactly right.")
        shape = f"""- This is a SHORT episode: dense with knowledge and facts, with much less story. Think of a brilliant
  professor's tight ten-minute mini-lecture: every sentence teaches something. No long scenes, no padding,
  no slow build-up; keep any story to a sentence or two.
- Structure: a one-line hook that poses the question; a quick "what you need to know first" covering the terms
  and background this episode needs; then the core ideas in a logical order where each follows from the last,
  with concrete numbers, names, dates and examples; then a short recap of the three things to remember."""
        length_rule = (f"- About {words} words. It may run a little longer if the idea truly needs it, but stay "
                       "tight: short and dense beats long and padded.")
    else:
        research = """Research first, and take your time: thorough research matters more than speed. Run many searches from different
angles, then use WebFetch to actually read at least six sources in full, including at least three research papers
(for history and biography: serious scholarship, biographies or primary documents such as letters and records; for
foundations: the original papers and specifications). Read closely: the methods, the evidence, the limitations, and
the later work that builds on it or challenges it. Understand the details, the evidence and the weaknesses before you write."""
        shape = """- Tell it as ONE continuous story, not a list of points. Every part must grow out of the one before it: end each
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
  as part of the story. Then the bigger picture. Then a short spoken recap of the three things to remember."""
        length_rule = (f"- At least {words} words, with no upper limit: take as long as the subject needs to be truly "
                       "understood. Write the whole length; never stop early, skip steps or summarize to save space.")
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
Do not repeat these recent topics or people: {avoid or 'none'}.{(" Today's presidents episode covers " + item["also_avoid"] + ", so choose a topic not centered on him.") if item.get("also_avoid") else ""}

{research}

Aim for depth a listener won't get from headlines or a typical explainer: the detail in the methods or appendix
that changes how to read the result, the lesser-known follow-up or failed replication, the surprising number, the
assumption everyone skips, the history of how the idea actually developed. Skip the widely repeated take, or
mention it only to go beyond it.

What makes it good: nuance, not a summary.
- Go into multiple papers or sources and how they relate: who built on whom, who disagrees, what the evidence
  actually shows, how strong it is and what it leaves open. Name the authors or institutions and say roughly when.
- Explain the mechanism: how the thing actually works, step by step, so a smart non-expert really gets it.
- Steelman the competing views before weighing them. Say plainly what is known, what is contested and what is unknown.
- Be comprehensive and strictly impartial: facts and evidence, not opinions. Cover the subject fully, including the
  parts that complicate the story. Never take a side, editorialize, moralize or tell the listener what to think;
  when something is a judgment rather than a fact, say who holds it and on what evidence, and give the strongest
  case on each side fairly. No loaded or emotive wording.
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
{length_rule}
- Built for the ear like a great narrative podcast: warm, conversational, varied rhythm, natural transitions
  ("Here's the twist.", "So what did they actually find?"). Commas, dashes and short sentences give the narrator pauses.
{shape}
- Before each main idea, give the listener a subtle pretest: a quick question to guess at before you explain it
  ("Before I tell you, take a guess: why would anyone...?"), a brief pause, then the answer. Keep it natural and
  light, never a quiz show, and never give the answer away inside the question.
- Define every piece of jargon in the same sentence it appears, and recap key terms when they come back later.
- No lists, markdown, headings, parentheses, brackets, URLs, abbreviations or symbols. Write numbers and formulas the way you would say them.
- End with one sentence starting "The takeaway:" and then one open question starting "Something to think about:".
- Never invent a source, quote, number or date. If search can't confirm something, leave it out.

Your final reply must be ONLY this JSON, nothing before or after:
{{"title": "short catchy title", "published": "YYYY-MM-DD or YYYY-MM of the newest main source",
 "sources": [{{"title": "source title", "url": "https://..."}}, "...every source you read, papers first"],
 "summary": "three plain sentences for the show notes",
 "quiz": ["three recall questions on the episode's most important ideas, answerable from the episode; questions only, no answers"],
 "script": "the full narration, paragraphs separated by blank lines"}}"""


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
        need = 3 if item.get("size") == "short" else 6
        if sources < need:
            todo.append(f"You list only {sources} sources; research further and read at least {need - sources} more, "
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
                whole.close()
                path.unlink(missing_ok=True)  # never leave a half-made file for the upload step
                raise RuntimeError(f"narration failed on piece {i} of {len(chunks)}: {err}")
            whole.write(part.read_bytes())
    part.unlink(missing_ok=True)


def repair_audio(state, days=21):
    """Re-narrates recent episodes whose MP3 is missing from the audio release, from the saved transcript."""
    import urllib.request
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
    for ep in state["episodes"]:
        if dt.datetime.fromisoformat(ep["created"]) < cutoff or not ep.get("script"):
            continue
        try:
            urllib.request.urlopen(urllib.request.Request(AUDIO_BASE + ep["file"], method="HEAD"), timeout=30)
            continue  # audio is there
        except urllib.error.HTTPError as e:
            if e.code != 404:
                continue
        except Exception:
            continue  # can't tell; leave it
        print(f"  audio missing for {ep['title']}; narrating it again")
        try:
            narrate(ep["script"], OUT / ep["file"])
            ep["bytes"] = (OUT / ep["file"]).stat().st_size
            ep["seconds"] = max(1, round(ep["bytes"] * 8 / BITRATE))
        except Exception as e:
            print(f"  couldn't repair {ep['title']}: {e}", file=sys.stderr)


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
            + (("<p><b>Quiz yourself (save these for after you listen):</b></p><ol>"
                + "".join(f"<li>{x(q)}</li>" for q in ep["quiz"]) + "</ol>") if ep.get("quiz") else "")
            + f"<p>{x(ep.get('era_label', ''))} · newest source from {x(ep.get('published', ''))}</p>"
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
  <description>Every US president in order, one deep dive each, three a day. After that: deep dives on US history and game theory, plus short lessons that build from zero on machine learning and Bitcoin.</description>
  <itunes:author>Gap Reader</itunes:author>
  <itunes:summary>Every US president in order, one deep dive each. After that: US history, game theory, and short lessons that build from zero on machine learning and Bitcoin.</itunes:summary>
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
    ap.add_argument("--count", type=int, default=None, help="make only the first N of today's plan")
    args = ap.parse_args()

    DOCS.mkdir(exist_ok=True)
    OUT.mkdir(exist_ok=True)
    state = load_state()
    make_cover()
    today = dt.date.today()
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)

    print(f"Voice {VOICE}, writing with Claude Code {CLAUDE_MODEL or '(plan default)'}")

    # Rebuild audio that never made it to the release (a failed upload once left episodes silent). Free: no Claude.
    if not args.dry_run:
        repair_audio(state)

    # A scheduled run shouldn't make a second batch soon after another one (it would spend plan usage twice).
    # GitHub sometimes starts scheduled runs many hours late, so look at the last 18 hours, not the date.
    recent = now - dt.timedelta(hours=18)
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and not (DOCS / "extra.json").exists() and any(
            dt.datetime.fromisoformat(e["created"]) > recent and not e.get("extra") for e in state["episodes"]):
        print("A batch was made in the last 18 hours; skipping this scheduled run.")
        save_state(state)
        build_feed(state)
        return

    made = 0
    usage = []  # one row per brief attempted, for docs/usage.csv
    # A one-off request: docs/extra.json like {"subjects": ["Machine learning"]} makes just those episodes,
    # instead of the daily lineup, then is deleted so the next run is back to normal.
    extra_file = DOCS / "extra.json"
    if extra_file.exists():
        req = json.loads(extra_file.read_text(encoding="utf-8"))
        extra_file.unlink()
        wanted = [s for s in req.get("subjects", []) if s in SUBJECTS]
        sizes = dict(LINEUP + [(s, "short") for s in ALTERNATE])
        plan = [make_item(state, s, sizes.get(s, "full"), extra=True) for s in wanted]
        if req.get("lineup"):  # also make the normal daily lineup in this run
            plan = plan_day(state, args.count) + plan
        for paper in req.get("papers", []):  # {"url": "...", "title": "...", "era": "history" or "current"}
            item = make_item(state, "Featured paper", "full", extra=True)
            item["era"] = paper.get("era", "history")
            item["kind"] = f'the paper "{paper["title"]}"'
            item["paper"] = paper["url"]
            plan.append(item)
        print(f"One-off episodes: {', '.join(i['subject'] for i in plan)}")
    else:
        plan = plan_day(state, args.count)
    for n, item in enumerate(plan, 1):
        refresh_lesson(state, item)  # e.g. the 3rd president of the day, even if the 2nd one failed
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
                    "quiz": ["Test question one?", "Test question two?", "Test question three?"],
                    "script": "This is a test. Nothing here was written by Claude.\n\nThe takeaway: it works.",
                }
            else:
                try:
                    data = write_brief(item, avoid, today, meter)
                except Exception as e:  # one more try: most failures here are a bad reply, not a lasting problem
                    print(f"  first attempt at {label} failed, retrying: {e}", file=sys.stderr)
                    data = write_brief(item, avoid, today, meter)
            data["title"] = series_title(item, data["title"].strip())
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
            "subject": item["subject"], "extra": item.get("extra", False), "size": item["size"],
            "era_label": {"current": "current", "history": "history", "foundations": "basics"}[item["era"]],
            "title": data["title"].strip(), "published": data.get("published", ""),
            "summary": data.get("summary", "").strip(), "sources": data["sources"][:8],
            "quiz": [str(q).strip() for q in data.get("quiz", []) if str(q).strip()][:3],
            "script": strip_tags(data["script"]),
        })
        made += 1
        if item.get("lesson"):
            state.setdefault("series", {})[item["subject"]] = item["lesson"]  # next time, the following lesson
        usage.append(usage_row(today, item, meter, "made", episode_id=ep_id, title=data["title"].strip()))
        print(f"  made {label}: {data['title']}  ({usage[-1]['total_tokens']:,} tokens, ~${meter.get('est_cost_usd', 0):.2f} at API prices)")

    save_state(state)
    build_feed(state)
    log_usage(usage)  # after the feed is built, and it can't fail the run
    print(f"Made {made} of {len(plan)} briefs.")
    if made == 0 and args.count > 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
