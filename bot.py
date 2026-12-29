#!/usr/bin/env python3
"""Telegram alerts for Ethiopian Airlines career result announcements.

    python bot.py             check one time and exit (GitHub Actions runs this)
    python bot.py --chat-id   print your chat ID (press Start in your bot first)

Needs Python 3.9+ and nothing else. Settings come from environment variables:
    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID
    CANDIDATE_NAME   the name to look for, with an optional nickname in brackets:
                     First Father Grandfather (Nick)
Keep all three in GitHub Secrets. Never write them in this file.
"""
import hashlib
import html
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from collections import Counter
from datetime import date
from difflib import SequenceMatcher
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin

URL = os.getenv("PAGE_URL", "https://corporate.ethiopianairlines.com/AboutEthiopian/careers/results")
API = os.getenv("TELEGRAM_API", "https://api.telegram.org")
TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()
STATE = Path(os.getenv("STATE_FILE", Path(__file__).with_name("state.json")))
RETRY_WAIT = float(os.getenv("RETRY_WAIT", "10"))
WARN_AFTER = 3600  # seconds the page must be unreadable before you are told
MAX_MESSAGE = 3900  # Telegram's limit is 4096 characters

_name = re.match(r"([^()]*)(?:\(([^)]*)\))?", os.getenv("CANDIDATE_NAME", "").strip())
NAME = " ".join(_name[1].split())
NICK = (_name[2] or "").strip() or NAME.split(" ")[0]


# ---------- reading the page ----------

BLOCKS = set("address article aside br button dd div dl dt footer form h1 h2 h3 h4 h5 h6 "
             "header hr li main nav ol p section ul".split())
SKIP = {"script", "style", "noscript", "template"}
FILE_LINK = re.compile(r"\.(?:pdf|docx?|xlsx?|csv)(?:[?#]|$)|/docs/", re.I)


def clean(text):
    return " ".join(text.split())


class PageText(HTMLParser):
    """Page text with line breaks. Tables and file links are set aside and
    left in the text as \\x00N\\x00 and \\x01N\\x01 marks."""

    def __init__(self):
        super().__init__()
        self.out, self.tables, self.links = [], [], []
        self.depth = self.skip = 0
        self.cell = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in SKIP:
            self.skip += 1
        elif tag == "table":
            if self.depth == 0:
                self.out.append(f"\n\x00{len(self.tables)}\x00\n")
                self.tables.append([])
                self.cell = None
            self.depth += 1
        elif self.depth == 1 and tag == "tr":
            self.tables[-1].append([])
            self.cell = None
        elif self.depth == 1 and tag in ("td", "th"):
            if not self.tables[-1]:
                self.tables[-1].append([])
            self.cell = [[], self.span(attrs, "colspan"), self.span(attrs, "rowspan")]
            self.tables[-1][-1].append(self.cell)
        elif tag == "a" and FILE_LINK.search(attrs.get("href") or ""):
            self.out.append(f"\x01{len(self.links)}\x01")
            self.links.append(attrs["href"])
        elif tag in BLOCKS:
            self.add("\n")

    def handle_endtag(self, tag):
        if tag in SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag == "table":
            self.depth = max(0, self.depth - 1)
        elif self.depth == 1 and tag in ("td", "th", "tr"):
            self.cell = None
        elif tag in BLOCKS:
            self.add("\n")

    def handle_data(self, data):
        if not self.skip:
            # Line breaks in the HTML source are only spaces on the page.
            self.add(re.sub(r"\s+", " ", data.replace("\x00", "").replace("\x01", "")))

    def add(self, text):
        if self.depth == 0:
            self.out.append(text)
        elif self.cell is not None:
            self.cell[0].append(text)

    @staticmethod
    def span(attrs, name):
        value = attrs.get(name) or ""
        return max(1, min(int(value), 1000)) if value.isdigit() else 1


def grid(raw):
    """Table rows as lists of text, with merged cells copied into every place they cover."""
    rows, carry = [], {}
    for raw_row in raw:
        row, cells = [], iter(raw_row)
        while True:
            col = len(row)
            if col in carry:
                text, left = carry.pop(col)
                row.append(text)
                if left > 1:
                    carry[col] = (text, left - 1)
                continue
            cell = next(cells, None)
            if cell is None:
                break
            text = clean("".join(cell[0]))
            for _ in range(min(cell[1], 50)):
                if cell[2] > 1:
                    carry[len(row)] = (text, cell[2] - 1)
                row.append(text)
        if any(row):
            rows.append(row)
    return rows


# The site spells it "Postion"; accept the correct spelling too in case they fix it.
VALUE = r"((?:(?!Posi?tion\s*:)[^\x00\x01]){1,800}?)"
HEADER = re.compile(
    rf"Posi?tion\s*:\s*{VALUE}\s*Location\s*:\s*{VALUE}\s*Announcement\s*:\s*([^\n\x00\x01]+)", re.I)
FOOTER = re.compile(r"\n\s*(?:Contact Us|Download Mobile App)\s*\n", re.I)


def digest(text):
    return hashlib.sha256(clean(text).lower().encode()).hexdigest()[:20]


def parse(page):
    parser = PageText()
    parser.feed(page)
    parser.close()
    text = "".join(parser.out)
    heads = list(HEADER.finditer(text))
    entries = []
    for i, m in enumerate(heads):
        body = text[m.end():heads[i + 1].start() if i + 1 < len(heads) else len(text)]
        if i + 1 == len(heads):
            body = FOOTER.split(body)[0]
        tables = [grid(parser.tables[int(n)]) for n in re.findall(r"\x00(\d+)\x00", body)]
        files = [urljoin(URL, parser.links[int(n)]) for n in re.findall(r"\x01(\d+)\x01", body)]
        plain = re.sub(r"\x00\d+\x00|\x01\d+\x01", "\n", body)
        lines = [clean(line) for line in plain.split("\n") if line.strip()]
        position, location, kind = (clean(g) for g in m.groups())
        table_text = " ".join(cell for table in tables for row in table for cell in row)
        entries.append({
            "position": position, "location": location, "kind": kind,
            "lines": lines, "tables": tables, "files": files,
            "key": digest(f"{position}|{location}|{kind}"),
            "body": digest(f"{' '.join(lines)} {table_text} {' '.join(files)}"),
        })
    return entries


# ---------- dates and times ----------

MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
MONTH = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*"
DAY = r"(\d{1,2})(?:\s*(?:st|nd|rd|th)\b)?"
TO = r"\s*(?:-|–|—|to|and|&|up\s*to)\s*"
DATE = re.compile(
    rf"\b{MONTH}[\s.,]*{DAY}(?:{TO}{DAY})?[\s.,]*(20\d\d)(?!\d)"       # January 21, 2027 / January 21-25, 2027
    rf"|(?<!\d){DAY}(?:{TO}{DAY})?[\s.,/-]*(?:of\s+)?{MONTH}[\s.,/-]*(20\d\d)(?!\d)"  # 21 January 2027
    r"|(?<!\d)(20\d\d)-(\d\d)-(\d\d)(?!\d)"                            # 2027-01-21
    r"|(?<!\d)(\d{1,2})\s*[./-]\s*(\d{1,2})\s*[./-]\s*(20\d\d|\d\d)(?!\d)",  # 21/01/2027
    re.I)
CLOCK = re.compile(
    r"(?<![\d:.])(\d{1,2})(?:\s*([:.])\s*(\d\d))?(?!\d)\s*"
    r"(A\.?\s?M\b|P\.?\s?M\b|LT\b|LOCAL\s+TIME)?\.?"
    r"(?:\s*\(?\s*IN\s+THE\s+(MORNING|AFTERNOON|EVENING))?", re.I)


def make_date(year, month, day):
    try:
        return date(year, month, day)
    except ValueError:
        return None


def find_dates(text):
    """Return [(date, start, end)] in the order they appear."""
    found = []
    for m in DATE.finditer(text):
        g = m.groups()
        if g[0]:
            days, month, year = (g[1], g[2]), MONTHS.index(g[0].lower()) + 1, int(g[3])
        elif g[6]:
            days, month, year = (g[4], g[5]), MONTHS.index(g[6].lower()) + 1, int(g[7])
        elif g[8]:
            days, month, year = (g[10],), int(g[9]), int(g[8])
        else:
            day, month, year = int(g[11]), int(g[12]), int(g[13])
            if month > 12 >= day:
                day, month = month, day
            days, year = (day,), year if year > 99 else 2000 + year
        for d in days:
            value = make_date(year, month, int(d)) if d else None
            if value:
                found.append((value, m.start(), m.end()))
    return found


def find_time(text):
    """The time as a short label. LT is Ethiopian local time (the 12-hour clock that starts at 6 AM)."""
    text = DATE.sub(" ; ", text)
    normal, local = [], []
    for m in CLOCK.finditer(text):
        hour, sep, minute, suffix, part = m.groups()
        suffix = re.sub(r"[\s.]", "", suffix or "").upper()
        if int(hour) > 23 or int(minute or 0) > 59 or not (suffix or sep == ":"):
            continue
        label = f"{int(hour)}:{minute or '00'}"
        if suffix in ("LT", "LOCALTIME"):
            label += f" in the {part.lower()}" if part else ""
            if label not in local:
                local.append(label)
        else:
            label += f" {suffix}" if suffix else ""
            if label not in normal:
                normal.append(label)
    if normal and local:
        return f"{' - '.join(normal[:2])} ({local[0]} Ethiopian time)"
    if local:
        return f"{local[0]} (Ethiopian time)"
    return " - ".join(normal[:2])


def show(d):
    return f"{d.day}-{d.month}-{d.year}"


def show_range(dates):
    if not dates:
        return ""
    first, last = min(dates), max(dates)
    return show(first) if first == last else f"{show(first)} - {show(last)}"


PAST = re.compile(r"\b(taken|took|sat|conducted|held|completed|passed|applied|announced|posted)\b", re.I)
FUTURE = re.compile(r"\b(come|report|appear|attend|requested|required|invited|scheduled|will)\b", re.I)
LABEL = re.compile(r"^\W*(?:[\w/]+\s+){0,3}(?:date|schedule)\b[^:]{0,20}:", re.I)


def last_position(pattern, text):
    return max((m.start() for m in pattern.finditer(text)), default=-1)


def described_schedule(lines):
    """Dates and time given in the text, for lists with no dates of their own.

    Only dates that are clearly the appointment count. The text can also name an
    old date ("who have taken the written exam on October 18, 2026")."""
    labelled, timed, plain = [], [], []
    for i, line in enumerate(lines):
        is_label = bool(LABEL.search(line))
        if is_label and not find_dates(line) and i + 1 < len(lines):
            line = f"{line} {lines[i + 1]}"
        for d, start, end in find_dates(line):
            before, after = line[:start], line[end:end + 45]
            past, future = last_position(PAST, before), last_position(FUTURE, before)
            clock = find_time(after)
            if is_label:
                labelled.append((d, clock))
            elif past > future:
                continue
            elif clock:
                timed.append((d, clock))
            elif future >= 0:
                plain.append((d, ""))
    chosen = labelled or timed or plain
    clocks = {c for _, c in chosen if c}
    return [d for d, _ in chosen], clocks.pop() if len(clocks) == 1 else ""


# ---------- the candidate lists ----------

WHEN = re.compile(r"\b(date|schedule|time|day)\b", re.I)
NOT_WHEN = re.compile(r"birth|\bdob\b|appl(?:y|ication|ied)|graduat|phone|mobile|regist", re.I)
WHERE = re.compile(r"\b(venue|place|location|room)\b", re.I)
HEAD = re.compile(r"\b(name|names|full\s*name|ser\.?\s*no|s\.?n|no)\b", re.I)


def read_rows(entry):
    """Every candidate row with its own dates, time and place where the list gives them."""
    rows = []
    for table in entry["tables"]:
        head, group = [], None
        for cells in table:
            text = " ".join(cells)
            distinct = {c for c in cells if c}
            if len(distinct) == 1 and len(cells) > 1 or len(cells) == 1:
                if find_dates(text):  # a date heading above a group of names
                    group = text
                    continue
            if not find_dates(text) and any(HEAD.fullmatch(c.strip(" .:")) or
                                            re.search(r"\bname\b", c, re.I) for c in cells):
                head = cells
                continue
            titles = head + [""] * (len(cells) - len(head))
            when = [c for c, t in zip(cells, titles) if WHEN.search(t) and not NOT_WHEN.search(t)]
            if not any(find_dates(c) for c in when):
                when += [c for c, t in zip(cells, titles)
                         if c not in when and find_dates(c) and not NOT_WHEN.search(t)]
            when_text = " ; ".join(when)
            if group and not find_dates(when_text):
                when_text = f"{group} ; {when_text}"
            where = [c for c, t in zip(cells, titles) if c and WHERE.search(t)]
            rows.append({"cells": cells, "dates": [d for d, _, _ in find_dates(when_text)],
                         "time": find_time(when_text), "place": ", ".join(dict.fromkeys(where))})
    return rows


def words(text):
    text = unicodedata.normalize("NFKD", text)
    return re.findall(r"[^\W\d_]+", "".join(c for c in text if not unicodedata.combining(c)).upper())


def similar(a, b):
    return a == b or SequenceMatcher(None, a, b).ratio() >= 0.8


def match_name(cells):
    """'yes' for the full name, 'maybe' for a short or differently spelled one, else ''."""
    want = words(NAME)
    if len(want) < 2:
        return ""
    unique = [c for i, c in enumerate(cells) if i == 0 or c != cells[i - 1]]
    whole = [w for c in unique for w in words(c)]
    size = len(want)
    windows = [whole[i:i + size] for i in range(len(whole) - size + 1)]
    if want in windows:
        return "yes"
    if any(all(similar(a, b) for a, b in zip(want, w)) for w in windows):
        return "maybe"
    for cell in unique:
        got = words(cell)
        if len(got) < 2 or not (similar(want[0], got[0]) and similar(want[1], got[1])):
            continue
        if len(got) == 2 or size > 2 and len(got[2]) <= 2 and want[2].startswith(got[2]):
            return "maybe"
    return ""


def study(entry):
    """Add the schedule and any rows with the candidate's name to an entry."""
    rows = read_rows(entry)
    text_dates, text_time = described_schedule(entry["lines"])
    row_dates = [d for r in rows for d in r["dates"]]
    entry["dates"] = row_dates or text_dates
    entry["hits"] = []
    # Some lists are typed as plain lines instead of a table.
    lines = [{"cells": [line], "dates": [d for d, _, _ in find_dates(line)],
              "time": find_time(line), "place": ""} for line in entry["lines"]]
    for row in rows + lines:
        found = match_name(row["cells"])
        if not found:
            continue
        exact = bool(row["dates"]) or not row_dates
        dates = row["dates"] or entry["dates"]
        hit = {"match": found, "date": show_range(dates), "exact": exact and bool(dates),
               "time": row["time"] or (text_time if not row_dates or row["dates"] else ""),
               "place": row["place"] or entry["location"],
               "as_written": next((c for c in row["cells"] if len(words(c)) > 1), row["cells"][0])}
        if hit not in entry["hits"]:
            entry["hits"].append(hit)
    if any(h["match"] == "yes" for h in entry["hits"]):
        entry["hits"] = [h for h in entry["hits"] if h["match"] == "yes"]
    return entry


# ---------- what changed ----------

def compare(old, entries):
    """Return [(label, entry)]. `old` maps each heading's key to its list of body hashes."""
    changes = []
    by_key = {}
    for e in entries:
        by_key.setdefault(e["key"], []).append(e)
    for key, group in by_key.items():
        before = Counter(old.get(key, []))
        added = []
        for e in group:
            if before[e["body"]]:
                before[e["body"]] -= 1
            else:
                added.append(e)
        # Same heading, old text gone: an edit. Same heading, old text still there: a new notice.
        edits = sum(before.values())
        for i, e in enumerate(reversed(added)):
            changes.append(("UPDATED" if i < edits else "NEW", e))
    order = {id(e): i for i, e in enumerate(entries)}
    return sorted(changes, key=lambda c: order[id(c[1])])


def snapshot(entries):
    seen = {}
    for e in entries:
        seen.setdefault(e["key"], []).append(e["body"])
    return seen


# ---------- messages ----------

ACRONYMS = {"HQ", "GSE", "GTV", "ET", "CCTV", "HR", "IT", "MRO", "CBI", "II", "III", "IV", "VIP", "B1", "B2"}


def tidy(text):
    """Turn ALL CAPS into Title Case and leave normal text alone."""
    if text != text.upper():
        return text
    small = {"AND", "OF", "FOR", "AT", "THE", "IN", "ON"}

    def fix(m):
        w = m[0]
        return w if w in ACRONYMS else w.lower() if w in small and m.start() else w.capitalize()
    return re.sub(r"[^\W_]+(?:'[^\W_]+)?", fix, text)


def shorten(text, limit):
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "…"


def safe(text, limit):
    return html.escape(shorten(text, limit))


def describe(label, e):
    kind = tidy(re.sub(r"^\s*call\s+for\s+(?=\S)", "", e["kind"], flags=re.I))
    icon = {"NEW": "🆕", "UPDATED": "✏️ Updated:"}.get(label, "📌")
    lines = [f"{icon} <b>{safe(tidy(e['position']), 300)}</b>",
             f"📋 {safe(kind, 200)}",
             f"📅 {show_range(e['dates']) or 'No clear date given, see the announcement'}"]
    for hit in e["hits"][:3]:
        lines.append("")
        when = hit["date"] or "not clear, please check the announcement"
        if hit["match"] == "yes":
            if hit["exact"] or not hit["date"]:
                lines.append(f"🎉 <b>Congratulations {safe(NICK, 40)}! Your name is on the list "
                             f"and your schedule is on {when}.</b>")
            else:
                lines.append(f"🎉 <b>Congratulations {safe(NICK, 40)}! Your name is on the list.</b> "
                             f"Your own date isn't clear (the list runs {when}), so please check it.")
        else:
            lines.append(f"⚠️ <b>Possible match, please check:</b> the list has "
                         f"“{safe(hit['as_written'], 100)}”, scheduled {when}.")
        if hit["time"]:
            lines.append(f"🕗 {html.escape(hit['time'])}")
        lines.append(f"📍 {safe(tidy(hit['place']), 200)}")
    if e["files"]:
        found = any(h["match"] == "yes" for h in e["hits"])
        lines += ["", "📎 <b>This position has a separate file.</b>" +
                  ("" if found else " I can't read it, so please check it for your name:")]
        lines += [f'<a href="{html.escape(f)}">Open the file</a>' for f in dict.fromkeys(e["files"][:5])]
    return "\n".join(lines)


def pack(blocks):
    """Join blocks into as few messages as Telegram's length limit allows."""
    messages = []
    for block in blocks:
        if messages and len(messages[-1]) + len(block) + 4 <= MAX_MESSAGE:
            messages[-1] += "\n\n\n" + block
        else:
            messages.append(block)
    return messages


def telegram(method, **params):
    request = urllib.request.Request(f"{API}/bot{TOKEN}/{method}", json.dumps(params).encode(),
                                     {"Content-Type": "application/json"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=30) as r:
                return json.load(r)["result"]
        except urllib.error.HTTPError as err:
            try:
                reply = json.loads(err.read())
            except ValueError:
                reply = {}
            if err.code == 429 and attempt < 3:
                time.sleep(reply.get("parameters", {}).get("retry_after", 5) + 1)
                continue
            raise RuntimeError(f"Telegram refused {method}: {reply.get('description', err.code)}") from None


def send(text):
    telegram("sendMessage", chat_id=CHAT_ID, text=text, parse_mode="HTML",
             link_preview_options={"is_disabled": True})


# ---------- one check ----------

def fetch():
    request = urllib.request.Request(URL, headers={
        "User-Agent": "Mozilla/5.0 (compatible; career-results-alert/2.0)", "Accept": "text/html"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=60) as r:
                return r.read().decode(r.headers.get_content_charset() or "utf-8", "replace")
        except OSError:
            if attempt == 2:
                raise
            time.sleep(RETRY_WAIT * (attempt + 1))


def save(state):
    temp = STATE.with_suffix(".tmp")
    temp.write_text(json.dumps(state, indent=1, sort_keys=True))
    temp.replace(STATE)


def welcome(entries, link):
    mine = [e for e in entries if e["hits"]]
    files = sum(1 for e in entries if e["files"] and not e["hits"])
    text = f"✅ <b>Bot is working.</b> Watching {len(entries)} announcements."
    if not NAME:
        text += "\n\n⚠️ I don't know which name to look for. Add the CANDIDATE_NAME secret on GitHub."
    elif mine:
        text += f"\n\n🔎 I found {safe(NAME, 100)} (or a close match) in {len(mine)} of them:"
    else:
        text += f"\n\n🔎 {safe(NAME, 100)} is not on any list I can read right now."
        if files:
            text += f" {files} position(s) have a separate file, which I can't read."
    return pack([text] + [describe("NOW", e) for e in mine] + [link])


def page_problem(state, err):
    """The page can't be read. Say so once, after an hour, instead of failing every 5 minutes."""
    print(f"::warning::Could not read the results page: {err}")
    now = int(time.time())
    if "failing_since" not in state:
        save({**state, "failing_since": now})
    elif now - state["failing_since"] >= WARN_AFTER and not state.get("warned"):
        send("⚠️ I haven't been able to read the results page for over an hour. I'll keep trying, "
             f'but please check it yourself: <a href="{html.escape(URL)}">results page</a>')
        save({**state, "warned": True})


def check():
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    if "seen" not in state:
        state = {k: state[k] for k in ("failing_since", "warned") if k in state}
    try:
        entries = parse(fetch())
        if not entries:
            # Never save an empty result: it would make every notice look new next time.
            raise ValueError("no announcements found; its layout may have changed")
    except (OSError, ValueError) as err:
        return page_problem(state, err)
    entries = [study(e) for e in entries]
    link = f'🔗 <a href="{html.escape(URL)}">Open the results page</a>'
    old = state.get("seen")
    if old is None:
        messages, changes = welcome(entries, link), []
    else:
        changes = compare(old, entries)
        messages = pack([describe(*c) for c in changes] + [link]) if changes else []
        if state.get("warned"):
            messages.insert(0, "✅ I can read the results page again.")
    for message in messages:
        send(message)
    # Saved only after sending, so a failed message is tried again at the next check.
    # Notices that vanish are remembered, so a page glitch doesn't announce them twice.
    new = {"seen": {**(old or {}), **snapshot(entries)}}
    if new != state:
        save(new)
    # This log is public: never print names or matches here.
    print(f"{len(entries)} announcements, {len(changes)} new or updated")


def show_chat_id():
    chats = {}
    for update in telegram("getUpdates"):
        chat = update.get("message", {}).get("chat")
        if chat:
            chats[chat["id"]] = chat.get("first_name") or chat.get("title", "")
    for chat_id, name in chats.items():
        print(f"{chat_id}  {name}")
    if not chats:
        print("No messages yet. Open your bot in Telegram, press Start, then run this again.")


def main():
    if not TOKEN:
        sys.exit("The TELEGRAM_BOT_TOKEN secret is missing")
    if "--chat-id" in sys.argv:
        return show_chat_id()
    if not CHAT_ID:
        sys.exit("The TELEGRAM_CHAT_ID secret is missing")
    check()


if __name__ == "__main__":
    main()
