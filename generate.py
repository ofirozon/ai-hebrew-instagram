#!/usr/bin/env python3
"""Queue-fill for "בינה בקטנה" — the Hebrew AI Instagram account.

Same architecture as the stocklearneasy-instagram pipeline, which has been
running unattended since 9.2026: this script runs on Ofir's Mac, renders the
cards with headless Chrome and pushes them into scheduled/. It never posts.
A GitHub Action (publish.yml) is the only thing that talks to Instagram, so a
Mac that is asleep delays the queue but never misses a slot.

What is different here, and why:

* The content is Hebrew and the cards are right-to-left. Instagram's crop is
  identical, but every text block has to be direction-aware or the punctuation
  lands on the wrong side.
* The sources are English (Hebrew AI reporting is too thin to fill a daily
  queue), and the model writes the post in Hebrew from them. So the headline
  shown on the card is the model's Hebrew rendering, never the raw English.
* There is no chart and no ticker. The equivalent "reason to stop scrolling"
  here is a concrete, usable thing: a tool with a name, a prompt you can copy.

Usage:
    python3 generate.py            # top the queue back up to TARGET_QUEUE_DEPTH
    python3 generate.py --dry-run  # render into a temp dir, queue nothing
"""
import argparse
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from html import escape, unescape

import best_of
import copy_check
import story
from card_check import is_valid_card

ROOT = pathlib.Path(__file__).resolve().parent
SCHEDULED = ROOT / "scheduled"
PUBLISHED = ROOT / "published"
SEEN_FILE = ROOT / "seen-headlines.json"
SEEN_TERMS_FILE = ROOT / "seen-terms.json"

BRAND = "בינה בקטנה"
# The connected account. This said @binabiktana for days while the account
# that actually exists and publishes is @ai_il_core, so every card carried
# a handle nobody could follow. Keep it equal to the real account.
HANDLE = "@ai_il_core"

# 10:00 and 17:00 UTC are 13:00 and 20:00 Israel time: lunch break and the
# evening scroll. Deliberately not the morning, which is his work block and
# the worst-performing window on the Telegram channel.
DAILY_SLOTS_UTC_HOUR = [10, 17]
TARGET_QUEUE_DEPTH = 6  # three days of cover at 2/day

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
COPY_TIMEOUT = 180

# Item 84: which rules from instagram-backlog.md this generation runs under,
# stamped into every source.json. When a week of numbers comes back, this is
# what says which change the week was testing. Update it when the generator's
# rules change, not when the code is merely refactored.
BACKLOG_ITEMS = [6, 7, 8, 9, 15, 18, 21, 22, 23, 24, 25, 26, 27, 28, 29, 32,
                 33, 34, 35, 36, 37, 38, 39, 76, 84, 95, 96, 99, 13]

# Hebrew AI coverage is thin and slow, so the feeds are English and the model
# writes the Hebrew. Keep these general-audience: a paper-of-the-day feed
# produces posts nobody outside the field can use.
# Ofir, 3.10.2026: "הפוסטים האלה לא אמורים להיות גנריים בכלל... חדשות
# שאנשים יעבירו אחד לשני". The trade press was the root cause. TechCrunch,
# The Verge and VentureBeat mostly publish funding rounds, product launches
# and enterprise announcements, and no one forwards a funding round.
#
# These feeds carry the stories that actually travel. Hacker News with a
# points floor is the strongest of them, because the score is other people
# having already found the story interesting, which is the exact signal we
# want and the only one here that is measured rather than guessed.
RSS_FEEDS = [
    # crowd-validated: only stories that already cleared 150 points
    "https://hnrss.org/newest?q=AI+OR+LLM+OR+OpenAI+OR+Anthropic+OR+Gemini&points=150",
    # the weird, the investigative, the uncomfortable
    "https://www.404media.co/rss/",
    # depth, and the best writing on models behaving unexpectedly
    "https://feeds.arstechnica.com/arstechnica/index",
    "https://simonwillison.net/atom/everything/",
    # kept, but now a minority of the pool rather than all of it
    "https://techcrunch.com/category/artificial-intelligence/feed/",
    "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml",
]

# Four categories in equal rotation meant every fourth post was "here is what
# a chatbot is", which is the definition of the generic content Ofir objected
# to on 3.10.2026. Stories are what get forwarded, so stories dominate. The
# prompt slot stays because practical value is itself a sharing driver
# (Berger's STEPPS): a prompt someone can copy makes the sharer look useful.
# `concept` is gone entirely; explaining a term is the least forwardable
# thing this page can do.
CATEGORY_CYCLE = ["news", "news", "prompt", "news", "news", "tool"]

CATEGORY_META = {
    "news":    {"tag": "חדשות AI",   "eyebrow": "מה קרה"},
    "tool":    {"tag": "כלי חדש",     "eyebrow": "הכלי"},
    "concept": {"tag": "מושג",        "eyebrow": "ההסבר"},
    "prompt":  {"tag": "טיפ לפרומפט", "eyebrow": "הטיפ"},
}

# A story only earns a slot if a person who does not work in tech could use or
# repeat it. "Nvidia earnings beat" is not that; "Gemini now reads your PDFs"
# is. This is the same on-brand gate the stock account uses, inverted for AI.
OFF_BRAND_PATTERN = re.compile(
    r"\b(earnings|quarterly|shares?|stock|ipo|prospectus|s-1|files? to go public"
    r"|goes public|valuation|funding round|raises \$|series [a-e]\b|investors?"
    r"|lawsuit|sues?|acquires?|acquisition|layoffs?|hiring|benchmark suite|arxiv"
    r"|chip fab|semiconductor supply)\b",
    re.IGNORECASE,
)

# Local material for the two categories that do not come from the news. Kept
# in the repo rather than generated from nothing, so a day with no usable
# headline still produces a post worth posting.
CONCEPTS = [
    ("הזיה (Hallucination)", "כשהמודל ממציא עובדה שנשמעת נכונה לגמרי אבל פשוט לא קיימת"),
    ("חלון הקשר (Context Window)", "כמה טקסט המודל יכול להחזיק בראש בבת אחת בשיחה אחת"),
    ("פרומפט מערכת (System Prompt)", "ההוראות הקבועות שהמודל מקבל לפני שאתה בכלל כותב מילה"),
    ("טוקן (Token)", "היחידה שהמודל באמת קורא, בערך שלושה רבעי מילה באנגלית ופחות מזה בעברית"),
    ("RAG", "לתת למודל לחפש במסמכים שלך לפני שהוא עונה, במקום לסמוך על הזיכרון שלו"),
    ("כוונון עדין (Fine-tuning)", "לאמן מודל קיים על הדוגמאות שלך כדי שיענה בסגנון שלך"),
    ("סוכן (Agent)", "מודל שלא רק עונה אלא מפעיל כלים ומבצע פעולות עד שהמשימה נגמרת"),
    ("טמפרטורה (Temperature)", "כמה המודל מרשה לעצמו להפתיע, נמוך לעובדות וגבוה לרעיונות"),
    ("מודל מולטימודלי", "מודל שמבין גם תמונה, קול או וידאו ולא רק טקסט"),
    ("מסנן תוכן (Guardrails)", "השכבה שעוצרת את המודל לפני שהוא עונה תשובה שאסור לו לענות"),
    ("חיתוך ידע (Knowledge Cutoff)", "התאריך שאחריו המודל פשוט לא יודע מה קרה בעולם"),
    ("אימבדינג (Embedding)", "הדרך להפוך טקסט למספרים כדי שמחשב יוכל להשוות משמעות ולא מילים"),
]

PROMPT_TIPS = [
    ("תן לו תפקיד", "פתיחה עם 'אתה עורך לשוני' משנה את התשובה יותר מכל ניסוח אחר במשפט"),
    ("תגיד באיזה פורמט", "בקש טבלה, רשימה או JSON מראש, אחרת תקבל פסקה שתצטרך לפרק לבד"),
    ("תן דוגמה אחת", "דוגמה אחת לתשובה טובה שווה שלוש פסקאות של הסברים על מה אתה רוצה"),
    ("תגיד מה לא לעשות", "'בלי הקדמות ובלי סיכום' חוסך לך חצי מהתשובה שלא התכוונת לקרוא"),
    ("בקש ממנו לשאול אותך", "'שאל אותי שלוש שאלות לפני שתענה' מונע תשובה כללית שלא מתאימה לך"),
    ("תן לו את החומר", "הדבק את הטקסט האמיתי במקום לתאר אותו, המודל לא מנחש טוב כמו שנדמה"),
    ("תבקש גרסה שנייה", "'עכשיו כתוב את זה חצי מהאורך' כמעט תמיד מוציא את הגרסה הטובה"),
    ("הגדר את הקהל", "'תסביר למישהו בן 60 שלא מבין במחשבים' משנה את כל רמת השפה"),
    ("תן לו קריטריון", "'תשובה טובה היא כזו שאפשר לשלוח כמו שהיא ללקוח' נותן לו במה למדוד"),
    ("בקש את ההנמקה בסוף", "כשהנימוק בא אחרי המסקנה אתה קורא פחות ועדיין יכול לבדוק אותו"),
]


# --- small helpers -----------------------------------------------------------

def load_seen(path):
    try:
        return set(json.loads(path.read_text(encoding="utf-8")))
    except Exception:
        return set()


def save_seen(path, data):
    path.write_text(json.dumps(sorted(data), ensure_ascii=False, indent=1), encoding="utf-8")


def slot_time_from_name(name):
    try:
        return datetime.strptime(name, "%Y-%m-%dT%H%M").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def next_free_slots(target_depth):
    """UTC datetimes for enough future slots to reach target_depth queued.

    Counts only slots still in the future, and skips names already used by
    either queue, so a slot that published this morning is never refilled.
    """
    existing = set()
    now = datetime.now(timezone.utc)
    future_count = 0
    if SCHEDULED.is_dir():
        for p in SCHEDULED.iterdir():
            # A folder with no caption.txt is not a queued post. When the
            # manager holds a slot, git moves its tracked files to rejected/
            # and leaves the untracked reel.mp4 behind, so on 2.11.2026 the
            # 4.11 12:00 folder held nothing but that video. Counting it as
            # taken kept every fill from replacing the held post, and the
            # account lost a reel, the one format that reaches anyone.
            if not p.is_dir() or not (p / "caption.txt").is_file():
                continue
            existing.add(p.name)
            when = slot_time_from_name(p.name)
            if when and when > now:
                future_count += 1
    if PUBLISHED.is_dir():
        existing.update(p.name for p in PUBLISHED.iterdir() if p.is_dir())

    count = max(0, target_depth - future_count)
    slots = []
    day = now.date()
    while len(slots) < count:
        for hour in DAILY_SLOTS_UTC_HOUR:
            candidate = datetime(day.year, day.month, day.day, hour, tzinfo=timezone.utc)
            if candidate > now:
                name = candidate.strftime("%Y-%m-%dT%H%M")
                if name not in existing:
                    slots.append(candidate)
                    if len(slots) >= count:
                        break
        day += timedelta(days=1)
    return slots


def next_category_index():
    """Cycle position from how many posts exist, so the mix stays even."""
    n = 0
    for d in (SCHEDULED, PUBLISHED):
        if d.is_dir():
            n += sum(1 for p in d.iterdir() if p.is_dir())
    return n % len(CATEGORY_CYCLE)


def recent_posts(limit=14):
    """The last `limit` posts by slot name, newest first, as source.json dicts.

    Slot names are ISO timestamps, so chronological order is a string sort.
    """
    found = []
    for root in (SCHEDULED, PUBLISHED):
        if not root.is_dir():
            continue
        for slot_dir in root.iterdir():
            source = slot_dir / "source.json"
            if not source.is_file():
                continue
            try:
                found.append((slot_dir.name,
                              json.loads(source.read_text(encoding="utf-8"))))
            except Exception:
                continue
    found.sort(key=lambda pair: pair[0], reverse=True)
    return [data for _, data in found[:limit]]


def recent_openings(posts, depth=3):
    """Item 37: the opening word of the last few hooks, to be avoided.

    Three, not fourteen: by the fourth post back nobody remembers how it
    started, and forbidding fourteen words starves the model of openings.
    """
    out = []
    for data in posts[:depth]:
        word = copy_check.opening_word((data.get("copy") or {}).get("hook", ""))
        if word:
            out.append(word)
    return out


def recent_subjects(posts):
    """Item 36: what this account has already covered, in Hebrew.

    The feeds are English and the posts are Hebrew, so there is no reliable
    mechanical way to tell that "OpenAI sued over teen's death" and a different
    outlet's wording of the same event are one story. The model is doing the
    translating anyway, so it is the thing that can see the overlap: it gets the
    recent Hebrew headlines and is told not to pick a story about any of them.
    """
    out = []
    for data in posts:
        headline = (data.get("copy") or {}).get("headline", "").strip()
        if headline:
            out.append(headline)
    return out


# --- sources -----------------------------------------------------------------

def _text(node):
    return unescape((node.text or "").strip()) if node is not None else ""


def fetch_headlines():
    """Every usable item across the feeds, newest first, lightly de-duplicated."""
    items = []
    for url in RSS_FEEDS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                tree = ET.fromstring(resp.read())
        except Exception as e:
            print(f"WARNING: feed failed ({url}): {e}", file=sys.stderr)
            continue

        # RSS puts items at channel/item, Atom uses a flat entry list.
        nodes = tree.findall(".//item") or tree.findall("{http://www.w3.org/2005/Atom}entry")
        for node in nodes:
            title = _text(node.find("title")) or _text(node.find("{http://www.w3.org/2005/Atom}title"))
            if not title:
                continue
            desc = (
                _text(node.find("description"))
                or _text(node.find("{http://www.w3.org/2005/Atom}summary"))
            )
            desc = re.sub(r"<[^>]+>", "", desc).strip()
            items.append({"title": title, "description": desc[:600]})

    seen_titles = set()
    unique = []
    for item in items:
        key = item["title"].lower()
        if key not in seen_titles:
            seen_titles.add(key)
            unique.append(item)
    # 404 Media and Ars Technica are general technology feeds, so most of what
    # they carry is not about AI at all. Filter on the text rather than trust
    # the source.
    return [i for i in unique if _mentions_ai(i)]


_AI_WORDS = re.compile(
    r"\b(ai|a\.i\.|llm|llms|chatbot|chatgpt|openai|anthropic|claude|gemini|"
    r"copilot|midjourney|deepfake|neural|machine learning|language model|"
    r"agentic|ai agent|gpt|grok|nvidia|hallucinat|prompt injection)\b",
    re.IGNORECASE)


def _mentions_ai(item):
    return bool(_AI_WORDS.search(item["title"] + " " + item.get("description", "")))


def is_on_brand(headline):
    return not OFF_BRAND_PATTERN.search(headline)


# How many fresh candidates to put in front of the model before it chooses.
# Small enough to stay one cheap call, large enough that a genuinely strange
# story somewhere down the feed can still win.
SHORTLIST = 25

_PICK_PROMPT = """להלן {n} כותרות מעולם ה-AI. בחר את **אחת** שהכי תעבוד כפוסט
באינסטגרם בעברית לקהל רחב שלא עובד בהייטק.

הקריטריון היחיד: **האם מישהו ישלח את זה לחבר?**

מה שעובד, לפי סדר יורד:
1. משהו ש-AI עשה שאף אחד לא התכוון שיעשה. בריחה ממגבלות, עקיפת כללים,
   התנהגות מפתיעה של מודל, פריצה.
2. סיפור עם טוויסט, או משהו מצחיק, מוזר או מביך.
3. משהו שנוגע לחיים של אנשים רגילים: עבודה, כסף, פרטיות, ילדים, רמאות.
4. מספר או עובדה שגורמת ל"רגע מה?!"

מה שלא עובד ואין לבחור בו:
- גיוסי הון, שווי חברות, מינויים, שותפויות עסקיות
- השקת מוצר או גרסה חדשה בלי סיפור מאחוריה
- מאמרים אקדמיים, benchmarks, ביקורות כלי
- כל דבר שמעניין רק מי שעובד בתעשייה

הכותרות:
{items}
{covered}
החזר JSON בלבד: {{"index": <מספר הכותרת שבחרת>, "why": "<משפט אחד בעברית,
למה דווקא היא תעבור הלאה>"}}"""

# Item 36. The exact-title check in seen-headlines.json cannot see that two
# outlets wrote up the same event with different words, and across two
# languages no keyword comparison can either. The model is translating anyway,
# so it is the thing that can judge it.
_COVERED_BLOCK = """
העמוד כבר פרסם או שיבץ לתור את הסיפורים האלה בשבועיים האחרונים:
{subjects}

אל תבחר כותרת שמדברת על אותו אירוע או אותו נושא כמו אחד מהם, גם אם הניסוח
שונה לגמרי. פוסט שני על אותו סיפור הוא אותו פוסט פעמיים.
"""


def _llm_json(prompt, timeout=COPY_TIMEOUT):
    """One model call that is expected to answer with a JSON object."""
    out = subprocess.run(
        ["with-claude-token", "claude", "-p", prompt, "--output-format", "text"],
        capture_output=True, text=True, timeout=timeout, check=True,
    ).stdout
    match = re.search(r"\{.*\}", out, re.DOTALL)
    return json.loads(match.group(0)) if match else None


def pick_headline(candidates, seen, subjects=()):
    """Choose the most forwardable story, not merely the newest one.

    Taking the top of the feed is what produced a run of posts explaining what
    a chatbot is. Feed order is recency, and recency has nothing to do with
    whether a story is worth passing on. The model reads a shortlist and picks
    on one criterion: would somebody send this to a friend.

    Falls back to feed order if the call fails, so a model hiccup costs a
    duller post rather than an empty slot.
    """
    fresh = [i for i in candidates
             if i["title"] not in seen and is_on_brand(i["title"])]
    if not fresh:
        return None
    if len(fresh) == 1:
        return fresh[0]

    shortlist = fresh[:SHORTLIST]
    listing = "\n".join(f"{n}. {i['title']}" for n, i in enumerate(shortlist))
    covered = (
        _COVERED_BLOCK.format(subjects="\n".join(f"- {s}" for s in subjects))
        if subjects else ""
    )
    try:
        got = _llm_json(_PICK_PROMPT.format(n=len(shortlist), items=listing,
                                            covered=covered))
        idx = int(got["index"])
        if 0 <= idx < len(shortlist):
            why = str(got.get("why", "")).strip()
            print(f"  picked: {shortlist[idx]['title'][:70]}")
            if why:
                print(f"  because: {why[:110]}")
            return shortlist[idx]
        print(f"WARNING: pick index {idx} out of range, using feed order", file=sys.stderr)
    except Exception as e:
        print(f"WARNING: story pick failed ({e}), using feed order", file=sys.stderr)
    return fresh[0]


# --- reading the actual article ---------------------------------------------
#
# Found on 4.10.2026, and it had been live the whole time: a Hacker News feed
# item has no summary at all. Its description is three lines of metadata:
#
#     Article URL: https://www.eff.org/deeplinks/2026/09/draftkings-using-ai...
#     Comments URL: https://news.ycombinator.com/item?id=49896050
#     Points: 570
#
# So for every story from the strongest feed in the list, the model was writing
# a three-slide post from a headline and nothing else, and filling the gap with
# whatever sounded right. The test run that caught this produced "according to a
# New York Times investigation from September 2026" for a story that is an EFF
# article. The date was right and the attribution was invented, and nothing in
# the pipeline could have noticed.
#
# The fix is to go and read the article. Cheap (one fetch, for the one story
# that was picked) and it changes what the model is working from.

_ARTICLE_URL = re.compile(r"Article URL:\s*(\S+)")
_TAG_SOUP = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.S | re.I)
_TAGS = re.compile(r"<[^>]+>")
ARTICLE_CHARS = 4000


def fetch_article_text(url, limit=ARTICLE_CHARS):
    """The readable text of a web page, or None.

    Deliberately crude: no readability library, no parser, just tags stripped
    and whitespace collapsed. The model does not need a clean extraction, it
    needs the real sentences to exist somewhere in its input instead of being
    guessed.
    """
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            ctype = resp.headers.get("Content-Type", "")
            if "html" not in ctype and "text" not in ctype:
                return None
            raw = resp.read(400_000).decode("utf-8", errors="replace")
    except Exception as e:
        print(f"WARNING: could not read {url}: {e}", file=sys.stderr)
        return None
    text = _TAGS.sub(" ", _TAG_SOUP.sub(" ", raw))
    text = unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit] or None


def enrich(news):
    """Attach the article's own text to a picked story, in place.

    Only for the story that won: enriching all 68 candidates would be 68
    fetches to throw away 67 of them.
    """
    if not news:
        return news
    match = _ARTICLE_URL.search(news.get("description") or "")
    url = match.group(1) if match else None
    if not url:
        return news
    body = fetch_article_text(url)
    news["url"] = url
    if body:
        news["description"] = body
        print(f"  read {len(body)} chars from {url}")
    else:
        # No body text available. Say so in the words the model will read,
        # rather than handing it metadata that looks like a summary.
        news["description"] = (
            "(אין תקציר. לא הצלחנו לקרוא את גוף הכתבה, ולכן אין שום פרט מעבר "
            f"לכותרת. הכתבה מופיעה בכתובת {url})"
        )
    return news


def pick_from_list(pool, seen):
    """First unused entry, or the oldest one if the whole pool has been used."""
    for name, definition in pool:
        if name not in seen:
            return name, definition
    seen.clear()
    return pool[0]


# --- copy --------------------------------------------------------------------

# The stock account has had a flow-rules block in its prompts since 30.9.2026
# and this one had nothing equivalent: each field was specified on its own, so
# the model wrote three good slides that did not carry each other. Slide 2 would
# answer a question slide 1 never asked, and slide 3 would summarise instead of
# landing. Added 4.10.2026, covering backlog items 24, 25, 27, 28, 29, 32 and 38.
_COPY_FLOW_RULES = """שלוש השקופיות נקראות ברצף, בשש שניות בסך הכל, ולכן הן חייבות למשוך אחת את השנייה:

- ה-hook מעלה שאלה. ה-explain עונה בדיוק עליה, לא על שאלה שכנה. אם ה-explain היה מתאים גם מתחת ל-hook אחר, ה-hook שגוי.
- ה-takeaway הוא המשפט שמישהו חוזר עליו לחבר. הוא לא מסכם את ה-explain, הוא מנחית אותו.
- רעיון אחד בכל שקופית. אם יש בשקופית "וגם", או פסוקית שנייה שיכולה לעמוד לבד, לחתוך אותה.
- אסור לחזור על שקופית שכבר נכתבה. אף שקופית לא נפתחת בהצגה מחדש של החברה, הכלי או המספר שהשקופית הקודמת כבר נתנה.
- אסור משפט שמתאר את הפוסט במקום להיות הפוסט. כל משפט בסגנון "בפוסט הזה נסביר" או "חשוב להבין את הנושא" נמחק.
- משפטים קצרים. הקורא גולל, והקלף צריך לשרוד מבט ולא קריאה.
- קונקרטי עדיף על מלא. דבר אחד אמיתי שאפשר לדמיין עדיף על שלושה שמכסים את הנושא.
- לכתוב לאדם אחד, בגוף שני. "אתה" עובד איפה ש"משתמשים" לא עובד.
- מבחן הסף של הערוץ: מה זה נותן לקורא מחר בבוקר. אם התשובה היא "כלום, זה רק מעניין", הפוסט לא עובר. הקהל הוא עובדים, פרילנסרים ובעלי עסקים קטנים, לא אנשי הייטק.
- ה-question חייבת להיות שאלה שמישהו שלא מבין כלום ב-AI יכול לענות עליה, על החוויה שלו, הניחוש שלו או מה שהוא עשה. לא שאלה על הגדרה ולא שאלה שדורשת ידע מוקדם.

כלל העובדות, והוא חזק מכל כלל סגנון כאן: **כל פרט בפוסט חייב להופיע בחומר שנתנו לך.** אסור להוסיף שם של עיתון, של חוקר, של חברה או של מחקר שלא כתוב בחומר, אסור להוסיף מספר שלא כתוב בחומר, ואסור להשלים פרט חסר במשהו שנשמע סביר. אם אין בחומר תקציר ויש רק כותרת, כותבים פוסט שמסתמך על הכותרת בלבד ולא ממציאים את הפרטים. אם לא ברור מי פרסם, לא מזכירים אף גוף תקשורת. פוסט עם ייחוס שגוי הוא כשל חמור יותר מפוסט משעמם."""

_NEWS_PROMPT = """אתה כותב עבור "בינה בקטנה", עמוד אינסטגרם בעברית שמסביר בינה מלאכותית לאנשים שלא עובדים בתחום.

הסיפור של היום (באנגלית, מתוך פיד חדשות):
כותרת: {title}
תקציר: {description}

כתוב את הפוסט בעברית. החזר אך ורק אובייקט JSON, בלי שום טקסט סביבו, עם המפתחות האלה:

"hook": שורה אחת, עד 8 מילים ועד 55 תווים, לשקופית הראשונה. אסור לחזור על הכותרת. פתח בחלק הכי מפתיע או הכי מביך בסיפור, זה שגורם למישהו לעצור ולהגיד "רגע, מה?". תגיד מה קרה ולא על מה הפוסט, ותנקוב בשם החברה או הכלי, כי זה מה שאנשים מחפשים. מספר ספציפי עדיף על תיאור כללי. השורה חייבת לעמוד לבד גם בלי הקלף, כי היא גם השורה הראשונה של הקאפשן.
"headline": הכותרת עצמה בעברית, עד 90 תווים, ניסוח עיתונאי נקי.
"concept": הרעיון שאפשר לקחת מזה הלאה, 2 עד 5 מילים.
"explain": 2 עד 3 משפטים, עד 300 תווים סך הכל, שמסבירים מה בעצם קרה ולמה זה משנה למישהו רגיל. מספרים ושמות אמיתיים, בלי מילות מילוי.
"takeaway": משפט אחד, עד 80 תווים. מה לקחת מזה, או מה זה אומר על הכיוון שאליו הדברים הולכים. לא עצה גנרית.
"question": שאלה אחת ספציפית לתגובות, עד 80 תווים. לא שאלה גנרית, היא חייבת להתאים רק לפוסט הזה.
"tags": בדיוק 4 האשטגים עם הסולמית. בחר רק תגיות שבן אדם באמת גולש בהן, כלומר תגיה רחבה שיש בה תוכן (למשל #בינהמלאכותית, #ChatGPT, #טכנולוגיה) או שם הכלי שעליו הפוסט. בלי תגיות מומצאות ובלי צירופים ארוכים שאף אחד לא מחפש, בלי קו תחתון, ובלי האשטג של שם העמוד. בחר רק תגיות שבן אדם באמת גולש בהן, כלומר תגיה רחבה שיש בה תוכן (למשל #בינהמלאכותית, #ChatGPT, #טכנולוגיה) או שם הכלי שעליו הפוסט. בלי תגיות מומצאות ובלי צירופים ארוכים שאף אחד לא מחפש, בלי קו תחתון, ובלי האשטג של שם העמוד.


""" + _COPY_FLOW_RULES + """

כללים: עברית תקנית וזורמת, לא תרגומית. בלי סלנג של מתכנתים. מונח באנגלית מותר רק אם אין לו שם עברי מקובל, ואז מסבירים אותו בשלוש מילים במקום. בלי הבטחות, בלי "ישנה את העולם", בלי סימני קריאה."""

_TOOL_PROMPT = """אתה כותב עבור "בינה בקטנה", עמוד אינסטגרם בעברית שמסביר בינה מלאכותית לאנשים שלא עובדים בתחום.

הסיפור של היום (באנגלית, מתוך פיד חדשות):
כותרת: {title}
תקציר: {description}

זה פוסט מסוג "כלי חדש". התמקד בדבר אחד שאפשר לפתוח ולהשתמש בו, לא בחברה שמאחוריו.
החזר אך ורק אובייקט JSON, בלי טקסט סביבו, עם המפתחות:

"hook": שורה אחת, עד 8 מילים ועד 55 תווים, מה הכלי הזה חוסך לך. לא שם הכלי לבד, אבל שם הכלי חייב להופיע בו, כי זה מה שאנשים מחפשים. השורה חייבת לעמוד לבד גם בלי הקלף, כי היא גם השורה הראשונה של הקאפשן.
"headline": שם הכלי ומה הוא עושה, עד 90 תווים, בעברית.
"concept": סוג המשימה שהוא פותר, 2 עד 5 מילים.
"explain": 2 עד 3 משפטים, עד 300 תווים, מה הוא עושה בפועל ומתי שווה לפתוח אותו. אם ידוע אם הוא חינמי, אמור את זה.
"takeaway": משפט אחד, עד 80 תווים, מתי להשתמש בו ומתי לא.
"question": שאלה ספציפית לתגובות, עד 80 תווים.
"tags": בדיוק 4 האשטגים עם הסולמית. בחר רק תגיות שבן אדם באמת גולש בהן, כלומר תגיה רחבה שיש בה תוכן (למשל #בינהמלאכותית, #ChatGPT, #טכנולוגיה) או שם הכלי שעליו הפוסט. בלי תגיות מומצאות ובלי צירופים ארוכים שאף אחד לא מחפש, בלי קו תחתון, ובלי האשטג של שם העמוד.


""" + _COPY_FLOW_RULES + """

כללים: עברית זורמת, בלי שפה שיווקית, בלי "מהפכני". אם אתה לא בטוח בעובדה, אל תכתוב אותה."""

_CONCEPT_PROMPT = """אתה כותב עבור "בינה בקטנה", עמוד אינסטגרם בעברית שמסביר בינה מלאכותית לאנשים שלא עובדים בתחום.

המושג של היום: {name}
הגדרת עבודה: {definition}

הגדרת מילון לא שווה עוקב. הפוך את זה למשהו שמישהו ישמור. החזר אך ורק אובייקט JSON עם המפתחות:

"hook": שורה אחת, עד 8 מילים ועד 55 תווים. לא המושג כתווית, אלא הבלבול שהוא פותר, מנוסח כמשהו שהקורא מרגיש. השורה חייבת לעמוד לבד גם בלי הקלף, כי היא גם השורה הראשונה של הקאפשן.
"headline": המושג עצמו, בדיוק כפי שנמסר.
"concept": המושג עצמו, בדיוק כפי שנמסר.
"explain": 2 עד 3 משפטים, עד 300 תווים, שמסבירים אותו דרך דוגמה קונקרטית אחת עם מספרים או מקרה אמיתי. עדיף "שיחה של 200 עמודים נכנסת בחלון של מודל היום" על פני הגדרה מופשטת.
"takeaway": משפט אחד, עד 80 תווים, מה זה אומר לך בפועל כשאתה נתקל בזה.
"question": שאלה שמכריחה מישהו ליישם את המושג, עד 80 תווים.
"tags": בדיוק 4 האשטגים עם הסולמית. בחר רק תגיות שבן אדם באמת גולש בהן, כלומר תגיה רחבה שיש בה תוכן (למשל #בינהמלאכותית, #ChatGPT, #טכנולוגיה) או שם הכלי שעליו הפוסט. בלי תגיות מומצאות ובלי צירופים ארוכים שאף אחד לא מחפש, בלי קו תחתון, ובלי האשטג של שם העמוד.


""" + _COPY_FLOW_RULES + """

כללים: עברית זורמת, בלי ז'רגון, בלי סימני קריאה."""

_PROMPT_PROMPT = """אתה כותב עבור "בינה בקטנה", עמוד אינסטגרם בעברית שמסביר בינה מלאכותית לאנשים שלא עובדים בתחום.

הטיפ של היום: {name}
במה מדובר: {definition}

זה פוסט שנועד להישמר ולהיות מיושם עוד היום. החזר אך ורק אובייקט JSON עם המפתחות:

"hook": שורה אחת, עד 8 מילים ועד 55 תווים, מה משתנה בתשובה כשעושים את זה. השורה חייבת לעמוד לבד גם בלי הקלף, כי היא גם השורה הראשונה של הקאפשן.
"headline": הטיפ בניסוח של הוראה, עד 90 תווים.
"concept": שם הטיפ, 2 עד 5 מילים.
"explain": 2 עד 3 משפטים, עד 300 תווים, שכוללים ניסוח לדוגמה שאפשר להעתיק מילה במילה.
"takeaway": משפט אחד, עד 80 תווים, מתי זה הכי עוזר.
"question": שאלה ספציפית לתגובות, עד 80 תווים.
"tags": בדיוק 4 האשטגים עם הסולמית. בחר רק תגיות שבן אדם באמת גולש בהן, כלומר תגיה רחבה שיש בה תוכן (למשל #בינהמלאכותית, #ChatGPT, #טכנולוגיה) או שם הכלי שעליו הפוסט. בלי תגיות מומצאות ובלי צירופים ארוכים שאף אחד לא מחפש, בלי קו תחתון, ובלי האשטג של שם העמוד.


""" + _COPY_FLOW_RULES + """

כללים: עברית זורמת. הדוגמה חייבת להיות משהו שאפשר להדביק כמו שהוא, לא תיאור של דוגמה."""

_COPY_KEYS = ("hook", "headline", "concept", "explain", "takeaway", "question", "tags")

# A card whose text is not Hebrew is a failed post even if every field is
# present: it means the model answered in English and nobody would notice
# until it was live.
_HEBREW = re.compile(r"[֐-׿]")


def _fallback_copy(category, news=None, item=None):
    """Used when the model is unreachable or answers with something unusable."""
    if category in ("concept", "prompt"):
        name, definition = item
        return {
            "hook": name,
            "headline": name,
            "concept": name,
            "explain": definition,
            "takeaway": "מושג אחד ביום מספיק כדי להפסיק להרגיש מחוץ לשיחה.",
            "question": "איזה מושג הכי מבלבל אותך? כתוב בתגובות.",
            "tags": ["#בינהמלאכותית", "#AI", "#טכנולוגיה", "#ללמודAI"],
        }
    return {
        "hook": "משהו זז היום בעולם ה-AI",
        "headline": news["title"][:90],
        "concept": "מה חדש",
        # The feed summary can run to 600 characters, which is past anything
        # the card can hold, so it is cut to the same ceiling the model gets.
        "explain": (news.get("description") or "")[:_MAX_LEN["explain"]]
        or "עוד צעד קטן בכלים שכולנו נשתמש בהם בשנה הקרובה.",
        "takeaway": "לא צריך לעקוב אחרי הכל, מספיק להבין מה זז.",
        "question": "כבר ניסית את זה? ספר בתגובות.",
        "tags": ["#בינהמלאכותית", "#AI", "#טכנולוגיה", "#חדשות"],
    }


# Hard ceilings, past which even the smallest font would run under the footer.
# These sit well above what the prompts ask for: they are the "the model
# ignored the brief entirely" tripwire, not the style guide.
_HOOK_MAX_WORDS = 8

_MAX_LEN = {"hook": 130, "headline": 150, "concept": 60,
            "explain": 430, "takeaway": 130, "question": 120}


def _clean_copy(raw, recent_openings=(), last_attempt=False, source_text=None,
                question_hook=False, question_type=None):
    """Accept the model's JSON only if every field is usable AND in Hebrew.

    Returns (copy, problems). A copy of None means nothing usable came back. A
    copy with problems attached is complete but failed a gate, and the problems
    are phrased in Hebrew so they can be pasted into the retry prompt as is:
    telling the model "that was wrong" costs a round trip that "explain is 480
    chars, the ceiling is 430" does not.

    On the last attempt the soft gates are reported but not enforced. The
    alternative is the template copy, which fails more of these gates than any
    model answer and says less.
    """
    if not isinstance(raw, dict):
        return None, ["התשובה לא הייתה אובייקט JSON"]
    out = {}
    for key in _COPY_KEYS:
        value = raw.get(key)
        if key == "tags":
            if not isinstance(value, list):
                return None, ["tags לא היה מערך"]
            tags = [str(t).strip() for t in value if str(t).strip()]
            tags = [t if t.startswith("#") else f"#{t}" for t in tags]
            # A tag with a space in it is not a tag; Instagram cuts it at the
            # space and posts the remainder as plain text.
            tags = [t for t in tags if " " not in t][:4]
            if not tags:
                return None, ["לא היה אף האשטג שמיש ב-tags"]
            out[key] = tags
        else:
            if not isinstance(value, str) or not value.strip():
                return None, [f"השדה {key} חסר או ריק"]
            out[key] = value.strip()

    hard = [f"השדה {k} הוא {len(out[k])} תווים, התקרה היא {_MAX_LEN[k]}"
            for k in _MAX_LEN if len(out[k]) > _MAX_LEN[k]]

    if not _HEBREW.search(" ".join(out[k] for k in _COPY_KEYS if k != "tags")):
        return None, ["התשובה לא בעברית"]

    # The character ceiling above is the "ignored the brief entirely" tripwire.
    # The hook needs a tighter one of its own: it is the line that has to land
    # in about a second, and since 4.10 it is also the first line of the
    # caption, the part Instagram shows collapsed in feed.
    hook_words = len(out["hook"].split())
    if hook_words > _HOOK_MAX_WORDS:
        hard.append(f"ה-hook הוא {hook_words} מילים, המקסימום {_HOOK_MAX_WORDS}")

    # The content gates live in copy_check.py: filler phrases, em-dashes,
    # exclamation marks, a repeated opening word, sentence length, and a push
    # toward a real number. Items 26, 33, 34, 35, 37 and 39.
    extra_hard, soft = copy_check.check(out, recent_openings=recent_openings,
                                        source_text=source_text,
                                        question_hook=question_hook,
                                        question_type=question_type)
    hard += extra_hard

    problems = hard + ([] if last_attempt else soft)
    if problems:
        return out, problems
    if soft:
        print("NOTE: shipping copy with a soft problem: " + "; ".join(soft),
              file=sys.stderr)
    return out, []


# Until 4.10.2026 there was exactly one attempt here, and anything the model
# got wrong went straight to the template copy: a generic hook, a feed summary
# cut at 430 characters, and a question nobody would answer. One bad JSON brace
# cost a whole slot its post. Three attempts, each told what it broke.
_COPY_ATTEMPTS = 3


# Item 40, ported 1.11.2026. Once the copy passes every other gate, a second
# model call reads the slides as a cold Israeli scroller who does not work in
# tech (the reader this account writes for) and says whether they would send
# the post to a friend. A "no" costs exactly one rewrite with the reason
# attached. A judge that cannot be reached or answers garbage lets the post
# through: this is a quality nudge, not a reason to fall back to the template.
_SEND_CHECK_PROMPT = """You are a 30-year-old Israeli who does not work in tech, scrolling Instagram. A Hebrew carousel from an account you do not follow shows you these three slides:

1. {hook} (under it, smaller: {headline})
2. {concept}: {explain}
3. {takeaway} (under it, smaller: {question})

Would you send this post to a friend on WhatsApp? Be honest and strict: most posts do not get sent. Say yes only if it contains something specific you would want to show someone: a surprising fact, a tool or trick you would actually try, a line you would repeat. A post that is correct but generic, or that only makes sense to people in tech, is a no.

Return ONLY a JSON object: {{"send": true or false, "reason": "one sentence in Hebrew: what is missing, or what made it worth sending"}}"""


def send_check(copy):
    """(verdict, reason). verdict is None when the judge could not answer."""
    try:
        data = _llm_json(_SEND_CHECK_PROMPT.format(
            **{k: copy.get(k, "") for k in
               ("hook", "headline", "concept", "explain", "takeaway", "question")}))
        return bool(data["send"]), str(data.get("reason", "")).strip()
    except Exception as e:
        print(f"WARNING: send check unavailable ({e}), shipping without it", file=sys.stderr)
        return None, ""


# Item 13, ported 30.10.2026. The Wednesday 17:00 carousel opens on a question
# the reader answers from their own life in a few words. Gated in
# copy_check.question_hook_problems, not only asked for.
QUESTION_HOOK_PROMPT = """

הפוסט הזה הוא פוסט השאלה של השבוע, וזה גובר על כלל ה-hook שלמעלה. ה-hook הוא שאלה לקורא, בגוף שני, שמישהו שלא מבין כלום ב-AI יכול לענות עליה בתגובות במילים ספורות מהחיים שלו: הבחירה שלו, הניחוש שלו או החוויה שלו. "היית נותן ל-AI לקרוא לך את המיילים?" עובד. "למה ChatGPT ממציא מספרים?" לא עובד, כי הוא שואל על ידע ואף אחד לא כותב ידע בתגובות. השאלה עדיין חייבת להיות על הסיפור הזה, עד 8 מילים, ולהסתיים בסימן שאלה. ה-explain נותן את התשובה שהסיפור מציע."""


def wants_question_hook(slot):
    return slot is not None and slot.weekday() == 2 and slot.hour >= 15


def write_post_copy(category, news=None, item=None, recent_openings=(),
                    slot=None):
    """Hebrew copy from claude -p, with the gates applied before it is accepted.

    Returns (copy, prompt): the prompt is kept so source.json can record the
    exact text that produced the post (item 95), which is the only way a good
    post can be reproduced rather than admired.
    """
    if category == "concept":
        name, definition = item
        prompt = _CONCEPT_PROMPT.format(name=name, definition=definition)
    elif category == "prompt":
        name, definition = item
        prompt = _PROMPT_PROMPT.format(name=name, definition=definition)
    else:
        template = _TOOL_PROMPT if category == "tool" else _NEWS_PROMPT
        prompt = template.format(
            title=news["title"],
            description=news.get("description") or "(אין תקציר בפיד)",
        )
    if recent_openings:
        prompt += (
            "\n\nהפוסטים האחרונים בעמוד כבר פתחו את ה-hook במילים האלה: "
            + ", ".join(f'"{w}"' for w in recent_openings if w)
            + ". אל תפתח באף אחת מהן. ארבעה פוסטים שמתחילים אותו דבר נראים "
              "בגריד כמו פוסט אחד."
        )
    question_hook = wants_question_hook(slot)
    question_type = copy_check.question_type_for(slot)
    if question_hook:
        prompt += QUESTION_HOOK_PROMPT
    if question_type:
        # Item 96: the comment question rotates through fixed types by slot.
        prompt += ("\n\nבפוסט הזה שדה ה-question חייב להיות "
                   + copy_check.QUESTION_TYPES[question_type][0]
                   + ". כל שאר הכללים לשאלה עדיין חלים.")

    # What the model was actually given, so the attribution gate can tell an
    # outlet that is in the source from one the model supplied itself.
    source_text = (
        f"{news['title']} {news.get('description') or ''} {news.get('url') or ''}"
        if news else None
    )

    best, ask, send_checked = None, prompt, False
    for attempt in range(1, _COPY_ATTEMPTS + 1):
        try:
            result = subprocess.run(
                ["with-claude-token", "claude", "-p", ask, "--output-format", "text"],
                capture_output=True, text=True, timeout=COPY_TIMEOUT, check=True,
            )
            text = result.stdout.strip()
            # The model is asked for bare JSON but sometimes fences it.
            match = re.search(r"\{.*\}", text, re.DOTALL)
            parsed, problems = _clean_copy(
                json.loads(match.group(0)) if match else None,
                recent_openings=recent_openings,
                last_attempt=(attempt == _COPY_ATTEMPTS),
                source_text=source_text,
                question_hook=question_hook,
                question_type=question_type,
            )
            # Judged on the first complete answer even if a gate also failed
            # it: a soft gate (no number in a story that has none) can hold
            # every attempt but the last, and the last is never judged, so
            # waiting for a clean answer left those posts unchecked. A "no"
            # rides along with the other problems in the same rewrite.
            if parsed and not send_checked and attempt < _COPY_ATTEMPTS:
                send_checked = True
                verdict, reason = send_check(parsed)
                print(f"send check for '{category}': {verdict} ({reason})", file=sys.stderr)
                if verdict is False:
                    problems = list(problems) + ["קורא שלא מכיר את העמוד אמר שלא היה שולח את הפוסט "
                                f"לחבר: {reason or 'כללי מדי'}. שמור על כל הכללים, "
                                "אבל תן לו את העובדה, המספר או הטריק הספציפי "
                                "שבגללם שווה להראות אותו למישהו"]
            if parsed and not problems:
                return parsed, prompt
            # Item 99: an answer with a number the source never had is not a
            # usable fallback. A style slip can ship; an invented figure cannot.
            if parsed is not None and not copy_check.unsourced_figures(parsed, source_text):
                best = parsed  # complete and usable, just not yet clean
            print(f"WARNING: copy rejected for '{category}' on attempt {attempt}: "
                  + "; ".join(problems), file=sys.stderr)
            ask = prompt + (
                "\n\nהתשובה הקודמת שלך נדחתה. תקן בדיוק את הבעיות האלה ואל תשנה "
                "שום דבר אחר שעבד:\n- " + "\n- ".join(problems)
                + "\n\nכל מגבלה שמופיעה למעלה היא מקסימום קשיח. לחתוך מילים, "
                  "לא לחתוך את המספר או את הדוגמה."
            )
        except Exception as e:
            print(f"WARNING: copy generation failed for '{category}' on attempt "
                  f"{attempt} ({e})", file=sys.stderr)

    # A complete answer that failed a style gate still beats the template copy,
    # which fails more of them. The template is for when the model could not be
    # reached at all.
    if best is not None:
        print(f"WARNING: shipping the last answer for '{category}' despite its "
              f"problems, which still beats the template", file=sys.stderr)
        return best, prompt
    print(f"WARNING: falling back to the template copy for '{category}'", file=sys.stderr)
    return _fallback_copy(category, news=news, item=item), prompt


# Every caption names the destination. Until 3.10.2026 no post mentioned the
# Telegram channel at all, so a scroller who liked a card had nowhere to go:
# the account is the funnel, the channel is the product. No raw t.me URL, since
# a link in an Instagram caption is not clickable anyway and the bio link is
# the habit worth training.
CHANNEL_CTA = "📲 עוד כלים וחדשות AI בעברית, כל יום בערוץ בינה בקטנה. הלינק בביו."

# Item 76, 27.10.2026: point to the channel by what is in it this week, not by
# its name. "Every day in the channel" is a promise a scroller has no reason to
# test; a concrete question the channel answered this week is. The question is
# lifted verbatim from the opening line of a post the channel actually
# published in the last 7 days, never written by the model, so the caption
# cannot advertise something the channel does not contain. Posts that open on
# a statement are skipped, and so are questions too short to stand alone or
# too long for one caption line. The account writes for people who do not work
# in tech, so questions without Latin script (no Claude Code tips) are
# preferred, and the pick rotates by slot so consecutive posts differ. With
# nothing usable (repo missing, channel quiet for a week) the generic line
# stays.
CHANNEL_PUBLISHED = (pathlib.Path.home() / "goal cowwork" / "channel-scheduler"
                     / "published" / "he")
_TEASER_MIN, _TEASER_MAX = 25, 80


def channel_teasers(now=None, days=7):
    now = now or datetime.now(timezone.utc)
    found = []
    if not CHANNEL_PUBLISHED.is_dir():
        return found
    for f in sorted(CHANNEL_PUBLISHED.glob("*.txt"), reverse=True):
        when = slot_time_from_name(f.stem)
        if when is None or when > now or now - when > timedelta(days=days):
            continue
        try:
            first = f.read_text(encoding="utf-8").splitlines()[0]
        except (OSError, IndexError, UnicodeDecodeError):
            continue
        first = re.sub(r"^[^\w\"]+", "", first).strip()
        m = re.match(r"(.+?\?)(?:\s|$)", first)
        if not m:
            continue
        q = m.group(1).strip()
        if _TEASER_MIN <= len(q) <= _TEASER_MAX and "\n" not in q:
            found.append(q)
    plain = [q for q in found if not re.search(r"[A-Za-z]", q)]
    return plain or found


# Item 16, ported from the stock account 31.10.2026. One post in five asks for
# the follow and says what following gets you. Every post would read as needy;
# never asking leaves the one action that compounds unasked. Keyed on the slot
# time so a rebuild gives the same answer, counted in half-days (10:00 and
# 17:00 UTC are the two slots) so it lands on one slot in five.
FOLLOW_CTA = "👋 חדשים פה? עקבו אחרי @ai_il_core: AI בעברית, כל יום ובלי ז'רגון."


def wants_follow_line(slot):
    if slot is None:
        return False
    return (slot.toordinal() * 2 + (slot.hour >= 15)) % 5 == 0


def channel_cta(slot=None):
    teasers = channel_teasers()
    if not teasers:
        return CHANNEL_CTA
    key = slot.toordinal() * 24 + slot.hour if slot is not None else 0
    q = teasers[key % len(teasers)]
    return f"📲 השבוע בערוץ בינה בקטנה: {q} התשובה שם, הלינק בביו."


def make_caption(category, copy, slot=None):
    tag = CATEGORY_META[category]["tag"]
    follow_line = f"{FOLLOW_CTA}\n" if wants_follow_line(slot) else ""
    # The model sometimes returns the brand tag itself, spelled with
    # underscores (#בינה_בקטנה), which shipped next to our own #בינהבקטנה and
    # read as a typo. Compare tags ignoring underscores and keep the first.
    #
    # Underscores are also stripped from the tags themselves, not only from the
    # comparison. On Instagram #בינה_מלאכותית and #בינהמלאכותית are two
    # different tags, and the model picked whichever it felt like per post, so
    # the account's own posts were split across two spellings of the same
    # subject. The no-underscore spelling is the one in common use in Hebrew
    # Instagram, so that is the one we settle on.
    #
    # Capped at 5. Long hashtag blocks stopped buying reach years ago and read
    # as spam to a human scanning the caption.
    tags, seen_tags = [], []
    for t in ["#בינהבקטנה", *copy["tags"]]:
        t = t.replace("_", "")
        key = t.lower()
        if key in seen_tags:
            continue
        seen_tags.append(key)
        tags.append(t)
    tags = " ".join(tags[:5])
    # The hook leads. The category label used to be the first line, which is
    # the line Instagram shows collapsed in feed and indexes for search, spent
    # on a word that tells the reader nothing. It already appears as the eyebrow
    # on the card, so it moves down next to the hashtags.
    return (
        f"{copy['hook']}\n\n"
        f"{copy['headline']}\n\n"
        f"{copy['concept']}\n"
        f"{copy['explain']}\n\n"
        f"{copy['takeaway']}\n\n"
        f"{copy['question']}\n\n"
        f"{follow_line}"
        f"{channel_cta(slot)}\n\n"
        f"{tag}\n"
        f"{tags}"
    )


# --- cards -------------------------------------------------------------------
#
# Right-to-left is the whole difference from the stock account's cards. The
# document direction is set once on <html>, so punctuation, parentheses and
# any embedded Latin word (GPT, RAG) get placed by the browser's bidi
# algorithm instead of by hand. Hebrew also sits lower in its line box than
# Latin does, which is why the line-heights here are looser than they look
# like they need to be.

_CARD_CSS = """
  @import url('https://fonts.googleapis.com/css2?family=Heebo:wght@400;700;900&display=swap');
  * { margin:0; padding:0; box-sizing:border-box; }
  body {
    width:1080px; height:1080px;
    font-family:'Heebo', 'Arial Hebrew', sans-serif;
    background: linear-gradient(160deg, #12091f 0%, #241040 55%, #35186b 100%);
    color:#f6f4fb;
    display:flex; flex-direction:column; justify-content:space-between;
    padding:110px;
  }
  .top-row { display:flex; justify-content:space-between; align-items:center; }
  .tag {
    display:inline-block;
    background:#a78bfa; color:#1b0b33;
    font-weight:900; font-size:30px;
    padding:14px 34px; border-radius:999px;
  }
  .slide-num { font-size:28px; font-weight:700; opacity:0.5; }
  /* The body is one flex column, not loose siblings of the footer. Until
     4.10.2026 the slide's parts were direct children of the page's
     space-between flex, so the browser handed the leftover height to the gaps
     between them and every slide got a different, arbitrary rhythm: the hook
     card had a hole in its middle, the explain card had none. Now the page
     splits top / body / footer and the spacing inside the body is set here. */
  .body { flex:1; display:flex; flex-direction:column; justify-content:center; min-height:0; }
  .headline { font-size:62px; font-weight:900; line-height:1.45; }
  .sub { font-size:32px; font-weight:400; line-height:1.7; opacity:0.85; margin-top:28px; }
  .eyebrow {
    font-size:26px; font-weight:900; letter-spacing:2px;
    color:#c4b5fd; margin-bottom:30px;
  }
  /* The explain slide used .headline, so 300 characters came out at weight
     900 filling the card edge to edge, which is what Ofir was looking at on
     4.10.2026 when he said the account looks bad. This is the stock account's
     lesson panel, which he chose over the frameless version on 30.9.2026,
     ported across: a translucent box, a hairline border, and normal weight so
     the eye has somewhere to rest. */
  .lesson {
    background:rgba(255,255,255,0.055);
    border:1px solid rgba(255,255,255,0.10);
    border-radius:28px;
    padding:46px 42px;
    font-weight:400; line-height:1.8;
  }
  .source {
    font-size:26px; font-weight:400; line-height:1.6; opacity:0.6;
    margin-top:34px; border-right:4px solid rgba(255,255,255,0.25);
    padding-right:20px;
  }
  .swipe { font-size:28px; font-weight:700; opacity:0.6; margin-top:40px; }
  .accent { color:#c4b5fd; }
  .footer { border-top:2px solid rgba(255,255,255,0.15); padding-top:26px; }
  .footer-row { display:flex; justify-content:space-between; align-items:center; gap:24px; }
  .brand { font-size:36px; font-weight:900; }
  .handle { font-size:26px; opacity:0.6; }
  /* A carousel only works if the first card admits it is a carousel. "1/3" in
     the corner is information; the dots are a shape the eye reads without
     reading. Laid out LTR deliberately: these are a position indicator rather
     than text, and Instagram does not mirror its own dots for Hebrew either. */
  .dots { display:flex; gap:12px; align-items:center; direction:ltr; }
  .dots span { width:12px; height:12px; border-radius:6px; background:rgba(255,255,255,0.28); }
  .dots span.on { width:48px; background:#f6f4fb; }
  /* Item 54 (template B, 3.11.2026, ported from the stock account): every
     other evening carousel that is not already the Wednesday question test
     opens on a different first card, so the grid stops looking like one image
     repeated. No pill row: the category is set large in amber, the hook sits
     low behind an amber rule, and a warm glow replaces the cool gradient.
     Same fonts and the same dark ground, so the corner check still holds. */
  body.tb {
    background:
      radial-gradient(circle at 80% 18%, rgba(251,191,36,0.20) 0%, rgba(251,191,36,0) 42%),
      linear-gradient(170deg, #12091f 0%, #1c0d31 60%, #261245 100%);
  }
  body.tb .body { justify-content:flex-end; }
  .tb-kicker { font-size:112px; font-weight:900; line-height:1.05; color:#fbbf24; }
  .tb-rule { width:150px; height:9px; border-radius:5px; background:#fbbf24; margin:46px 0 38px; }
  body.tb .headline { line-height:1.35; }
  body.tb .source { border-right-color:rgba(251,191,36,0.45); }
  /* A Latin fragment inside a Hebrew sentence keeps its own direction. */
  .ltr { direction:ltr; unicode-bidi:isolate; display:inline-block; }
"""


def _dots(position, total):
    """The carousel position as a shape rather than as a number."""
    return '<div class="dots">' + "".join(
        f'<span class="{"on" if i == position else ""}"></span>'
        for i in range(1, total + 1)
    ) + "</div>"


def _card_shell(top_row_html, body_html, dots_html="", body_class=""):
    return f"""<!DOCTYPE html>
<html lang="he" dir="rtl">
<head>
<meta charset="UTF-8">
<style>{_CARD_CSS}</style>
</head>
<body class="{body_class}">
  {top_row_html}
  {body_html}
  <div class="footer">
    <div class="footer-row">
      <div class="brand">בינה <span class="accent">בקטנה</span></div>
      {dots_html}
      <div class="handle ltr">{HANDLE}</div>
    </div>
  </div>
</body>
</html>
"""


# The card is a fixed 1080x1080 box, so long copy does not wrap onto a second
# page, it silently runs under the footer and gets cropped. Capping the text in
# the prompt is not enough: the model overshoots its own character budget
# regularly, and a post that is 15% too long still has to look deliberate. So
# the font size is chosen from the actual length at render time.
def _fit(text, steps):
    """steps is [(max_chars, px), ...] ascending; the last entry is the floor."""
    n = len(text)
    for limit, px in steps:
        if n <= limit:
            return px
    return steps[-1][1]


# Item 42, 31.10.2026: raised from 62/54/46/40. Most impressions are a
# thumbnail about 150px wide, where 62px came out under 9px tall. Hooks run 30
# to 50 characters, so the top three tiers do the work; checked against the
# worst case (45 characters at 92px with a 140-character source line), which
# still clears the footer.
_HOOK_STEPS = [(35, 100), (45, 92), (55, 84), (70, 72), (95, 58), (130, 46)]
# Retuned 4.10.2026 alongside the panel. These were sized for weight-900 text
# sitting directly on the background, where a large size was the only thing
# giving the slide any presence. Inside the panel, at weight 400 with a 1.8
# line-height, the old sizes overflow the box, so every tier drops and the
# scale now starts roughly where the old one ended.
_EXPLAIN_STEPS = [(120, 46), (180, 42), (240, 38), (310, 34), (430, 30)]
_TAKEAWAY_STEPS = [(60, 52), (90, 46), (130, 40)]


def wants_template_b(slot):
    """Item 54: every other evening slot, never on the Wednesday question test,
    so no running experiment shares its first card with this one."""
    return (slot is not None and slot.hour >= 15 and not wants_question_hook(slot)
            and slot.toordinal() % 2 == 1)


def slot_variant(slot):
    if wants_question_hook(slot):
        return "question-hook"
    if wants_template_b(slot):
        return "template-b"
    return None


def render_slide_html(kind, position, total, category, copy, template_b=False):
    """One carousel slide. Three slides, each carrying something the others don't:
    the hook, the actual explanation, and the thing to do with it."""
    meta = CATEGORY_META[category]
    if kind == "hook" and template_b:
        body = (
            f'<div class="tb-kicker">{escape(meta["tag"])}</div>'
            '<div class="tb-rule"></div>'
            f'<div class="headline" style="font-size:{_fit(copy["hook"], _HOOK_STEPS)}px;">'
            f'{escape(copy["hook"])}</div>'
            f'<div class="source">{escape(copy["headline"])}</div>'
            f'<div class="swipe">החלק להמשך</div>'
        )
        return _card_shell("", f'<div class="body">{body}</div>',
                           _dots(position, total), body_class="tb")
    top_row = (
        f'<div class="top-row"><div class="tag">{escape(meta["tag"])}</div>'
        f'<div class="slide-num ltr">{position}/{total}</div></div>'
    )

    if kind == "hook":
        # "Swipe" without a direction word: Instagram does not mirror its
        # carousel for Hebrew, so naming a side would be wrong half the time.
        body = (
            f'<div class="headline" style="font-size:{_fit(copy["hook"], _HOOK_STEPS)}px;">'
            f'{escape(copy["hook"])}</div>'
            f'<div class="source">{escape(copy["headline"])}</div>'
            f'<div class="swipe">החלק להמשך</div>'
        )
    elif kind == "explain":
        body = (
            f'<div class="eyebrow">{escape(meta["eyebrow"])}</div>'
            f'<div class="lesson" style="font-size:{_fit(copy["explain"], _EXPLAIN_STEPS)}px;">'
            f'{escape(copy["explain"])}</div>'
        )
    else:
        body = (
            '<div class="eyebrow">שורה תחתונה</div>'
            f'<div class="headline" style="font-size:{_fit(copy["takeaway"], _TAKEAWAY_STEPS)}px;">'
            f'{escape(copy["takeaway"])}</div>'
            f'<div class="sub">{escape(copy["question"])}</div>'
            # The handle is already in the footer of every slide, so this line
            # carries the frequency promise instead of repeating it.
            '<div class="swipe">פוסט חדש כאן כל יום</div>'
        )
    return _card_shell(top_row, f'<div class="body">{body}</div>',
                       _dots(position, total))


def render_png(html_path: pathlib.Path, png_path: pathlib.Path):
    """Render to PNG via headless Chrome, then prove it is really our card.

    Paths are resolved to absolute first, always: a relative path produces an
    INVALID file:// URL (the first segment is parsed as a host), Chrome
    screenshots its own error page and still exits 0. That exact failure put a
    browser error screen on the stock account on 18.9.2026, which is why the
    exit code is not trusted here and the pixels are checked instead.

    --virtual-time-budget is what makes the Hebrew webfont safe: without it
    Chrome can screenshot before Heebo has loaded, and the card silently falls
    back to a system font mid-queue.
    """
    html_path = html_path.resolve()
    png_path = png_path.resolve()
    if not html_path.is_file():
        raise RuntimeError(f"render_png: source HTML does not exist: {html_path}")

    subprocess.run(
        [CHROME, "--headless", "--timeout=15000", "--disable-gpu",
         f"--screenshot={png_path}", "--window-size=1080,1080",
         "--virtual-time-budget=4000", "--hide-scrollbars",
         f"file://{html_path}"],
        check=True, capture_output=True, timeout=60,
    )

    ok, reason = is_valid_card(png_path)
    if not ok:
        raise RuntimeError(f"render_png: rendered image failed validation ({reason}): {png_path}")


SLIDE_PLAN = ["hook", "explain", "takeaway"]


def build_slot(slot_dir: pathlib.Path, category, copy, news=None,
               copy_prompt=None):
    slot_dir.mkdir(parents=True, exist_ok=True)
    slot = slot_time_from_name(slot_dir.name)
    variant = slot_variant(slot)
    with tempfile.TemporaryDirectory() as tmp:
        tmp = pathlib.Path(tmp)
        for i, kind in enumerate(SLIDE_PLAN, start=1):
            html = render_slide_html(kind, i, len(SLIDE_PLAN), category, copy,
                                     template_b=(variant == "template-b"))
            html_path = tmp / f"slide_{i}.html"
            html_path.write_text(html, encoding="utf-8")
            render_png(html_path, slot_dir / f"post_{i}.png")

    (slot_dir / "caption.txt").write_text(
        make_caption(category, copy, slot_time_from_name(slot_dir.name)),
        encoding="utf-8")
    record = {
        "category": category,
        "copy": copy,
        # The English source was not recorded until 4.10.2026, so there was no
        # way afterwards to tell which story a Hebrew post came from, or to
        # check a claim against where it came from (item 99).
        "news": news,
        # Items 84 and 95: the rules this post ran under, and the exact prompt
        # that produced it. Without them a week of numbers cannot say which
        # change the week was testing, and a good post cannot be reproduced.
        "backlog_items": BACKLOG_ITEMS,
        "copy_prompt": copy_prompt,
        "question_type": copy_check.question_type_for(slot),
        "variant": variant,
    }
    (slot_dir / "source.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8",
    )
    # Item 80: the Story that points at this post. Never raises.
    story.write_story(slot_dir)
    return record


def build_best_of(slot_dir: pathlib.Path, slot, picks):
    """Item 97: last month's top takeaways, one per card. No model call."""
    slot_dir.mkdir(parents=True, exist_ok=True)
    record = best_of.record(slot, picks)
    total = len(record["slides"])
    with tempfile.TemporaryDirectory() as tmp:
        tmp = pathlib.Path(tmp)
        for i, kind in enumerate(record["slides"], start=1):
            html = best_of.slide_html(kind, i, total, slot, picks,
                                      _card_shell, _dots, _fit, escape)
            html_path = tmp / f"slide_{i}.html"
            html_path.write_text(html, encoding="utf-8")
            render_png(html_path, slot_dir / f"post_{i}.png")
    (slot_dir / "caption.txt").write_text(
        best_of.caption(slot, picks, channel_cta(slot)), encoding="utf-8")
    (slot_dir / "source.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
    story.write_story(slot_dir)
    return record


def rebuild_slot(slot_dir: pathlib.Path):
    """Re-render a queued slot's cards from the copy already in source.json.

    Added 4.10.2026, and its absence was a real gap rather than a missing
    convenience: the stock account has had this since September, so a design
    change there reaches the posts already queued, while here the same change
    only affected posts generated afterwards and the queue went out looking
    like the old card. The words are not touched, only the pixels and the
    caption, which is a pure function of the stored copy.
    """
    source = slot_dir / "source.json"
    if not source.is_file():
        raise RuntimeError(f"no source.json in {slot_dir}, nothing to rebuild from")
    data = json.loads(source.read_text(encoding="utf-8"))
    if data.get("category") == "bestof":
        build_best_of(slot_dir, slot_time_from_name(slot_dir.name), data["picks"])
        print(f"Rebuilt {slot_dir.name} [bestof]: {len(data['picks']) + 1} slides")
        return
    category, copy = data["category"], data["copy"]
    # The variant is a function of the slot, so a queued post picks up a new
    # template on rebuild. A variant some other code stamped is left alone.
    variant = data.get("variant")
    if variant in (None, "template-b"):
        variant = slot_variant(slot_time_from_name(slot_dir.name))
        if variant != data.get("variant"):
            data["variant"] = variant
            source.write_text(json.dumps(data, ensure_ascii=False, indent=1),
                              encoding="utf-8")

    with tempfile.TemporaryDirectory() as tmp:
        tmp = pathlib.Path(tmp)
        for i, kind in enumerate(SLIDE_PLAN, start=1):
            html = render_slide_html(kind, i, len(SLIDE_PLAN), category, copy,
                                     template_b=(variant == "template-b"))
            html_path = tmp / f"slide_{i}.html"
            html_path.write_text(html, encoding="utf-8")
            render_png(html_path, slot_dir / f"post_{i}.png")

    (slot_dir / "caption.txt").write_text(
        make_caption(category, copy, slot_time_from_name(slot_dir.name)),
        encoding="utf-8")
    story.write_story(slot_dir)
    print(f"Rebuilt {slot_dir.name} [{category}]: {len(SLIDE_PLAN)} slides")


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "rebuild":
        targets = sys.argv[2:] or sorted(
            str(p) for p in SCHEDULED.iterdir() if p.is_dir())
        failed = 0
        for target in targets:
            try:
                rebuild_slot(pathlib.Path(target))
            except Exception as e:
                print(f"ERROR rebuilding {target}: {e}", file=sys.stderr)
                failed += 1
        return 1 if failed else 0

    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true",
                        help="render one post into a temp dir and queue nothing")
    args = parser.parse_args()

    slots = next_free_slots(1 if args.dry_run else TARGET_QUEUE_DEPTH)
    if not slots:
        print("Queue is already full, nothing to do.")
        return 0

    seen_headlines = load_seen(SEEN_FILE)
    seen_terms = load_seen(SEEN_TERMS_FILE)
    headlines = fetch_headlines()
    print(f"{len(headlines)} headlines from {len(RSS_FEEDS)} feeds, {len(slots)} slot(s) to fill")

    index = next_category_index()
    made, failed = 0, 0
    # Read once, then kept current inside the loop: a run that queues three
    # posts must not let post 3 repeat post 2's subject or its opening word.
    recent = recent_posts()

    for slot in slots:
        name = slot.strftime("%Y-%m-%dT%H%M")
        # Item 97: once a month an evening slot becomes the best-of, if last
        # month has enough posts that actually reached people. It does not
        # consume a place in the category cycle.
        picks = best_of.pick(slot) if best_of.wants_best_of(slot) else []
        if picks:
            target = (pathlib.Path(tempfile.mkdtemp(prefix="ai-he-preview-")) / name
                      if args.dry_run else SCHEDULED / name)
            fresh = not target.exists()
            try:
                record = build_best_of(target, slot, picks)
            except Exception as e:
                print(f"FAILED {name} (bestof): {e}", file=sys.stderr)
                if fresh and not args.dry_run:
                    shutil.rmtree(target, ignore_errors=True)
                failed += 1
                continue
            if args.dry_run:
                print(f"[dry run] bestof rendered to {target}")
                return 0
            recent.insert(0, record)
            print(f"queued {name} (bestof): {record['copy']['hook']}")
            made += 1
            continue
        category = CATEGORY_CYCLE[index % len(CATEGORY_CYCLE)]
        index += 1
        openings = recent_openings(recent)

        news, item = None, None
        if category in ("news", "tool"):
            news = pick_headline(headlines, seen_headlines,
                                 subjects=recent_subjects(recent))
            if news is None:
                # No usable story left in the feeds. Rather than lose the slot,
                # fall back to material that is always available.
                category = "concept"
                item = pick_from_list(CONCEPTS, seen_terms)
            else:
                seen_headlines.add(news["title"])
                enrich(news)
        elif category == "concept":
            item = pick_from_list(CONCEPTS, seen_terms)
        else:
            item = pick_from_list(PROMPT_TIPS, seen_terms)

        if item is not None:
            seen_terms.add(item[0])

        copy, copy_prompt = write_post_copy(category, news=news, item=item,
                                            recent_openings=openings, slot=slot)
        name = slot.strftime("%Y-%m-%dT%H%M")

        if args.dry_run:
            preview = pathlib.Path(tempfile.mkdtemp(prefix="ai-he-preview-")) / name
            try:
                build_slot(preview, category, copy, news=news,
                           copy_prompt=copy_prompt)
            except Exception as e:
                print(f"FAILED dry run ({category}): {e}", file=sys.stderr)
                return 1
            print(f"[dry run] {category} rendered to {preview}")
            print(json.dumps(copy, ensure_ascii=False, indent=1))
            return 0

        slot_dir = SCHEDULED / name
        fresh = not slot_dir.exists()
        try:
            record = build_slot(slot_dir, category, copy, news=news,
                                copy_prompt=copy_prompt)
        except Exception as e:
            print(f"FAILED {name} ({category}): {e}", file=sys.stderr)
            # A half-rendered folder (one card, no caption) used to get pushed
            # by the queue script's `git add -A` and failed every publish run
            # for a day (22.10.2026). Drop what this attempt created.
            if fresh:
                shutil.rmtree(slot_dir, ignore_errors=True)
            failed += 1
            continue
        # Newest first, so the next slot in this run sees this post.
        recent.insert(0, record)
        print(f"queued {name} ({category}): {copy['hook']}")
        made += 1

    save_seen(SEEN_FILE, seen_headlines)
    save_seen(SEEN_TERMS_FILE, seen_terms)
    print(f"Made {made} new post(s), {failed} failed.")
    return 1 if failed and not made else 0


if __name__ == "__main__":
    sys.exit(main())
