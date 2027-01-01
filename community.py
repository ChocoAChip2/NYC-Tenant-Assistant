"""The Community page: questions tenants post for each other.

WHY (owner, 2026-12-31): design approved. Anyone can read; signed-in
accounts aged 18 or over can post and reply. No AI-written answers, no
photos, no votes. Off unless COMMUNITY_ENABLED=1, and while off there is no
menu link and every Community address is a 404.

WHO SAID IT: the database functions (supabase/migrations/*_community.sql)
never return an author id. A person is "Tenant in the Bronx" in their own
question and "Tenant 2 in the Bronx" in someone else's.

THE CHECK BEFORE POSTING (find_personal) marks things that look like a
name, phone number, email or address. It is a list of patterns, not a
guarantee: it misses names written in lowercase or in most other scripts,
so the screen also asks people to read the text themselves. Nothing typed
there is stored or logged until Post is pressed.
"""

from __future__ import annotations

import os
import re
import unicodedata
from datetime import date

import branding
import resources as resources_data
from i18n import gettext, mark

MIN_POSTING_AGE = 18  # accounts can be 13+, so this is checked again here
QUESTION_MIN, QUESTION_MAX = 5, 150
DETAILS_MAX = 2000
REPLY_MIN, REPLY_MAX = 2, 2000
PAGE_SIZE = 20
CHAT_MIN_POSTS = 10
CHAT_SHOWN = 3

TOPICS = {
    "repairs": mark("Repairs"),
    "heat": mark("Heat"),
    "rent": mark("Rent"),
    "deposit": mark("Deposit"),
    "eviction": mark("Eviction"),
    "other": mark("Other"),
}

# "Ask the assistant privately". Chosen by topic, never built from what
# someone else posted: it is sent as the reader's own first message.
PROMPTS = {
    "repairs": mark("My landlord isn't fixing something in my apartment. What can I do?"),
    "heat": mark("I have a problem with heat or hot water. What are the rules, and what can I do?"),
    "rent": mark("I have a question about my rent. What should I check first?"),
    "deposit": mark("I have a question about my security deposit. What are the rules?"),
    "eviction": mark("I'm worried about eviction. What are my rights, and where can I get free help?"),
    "other": mark("I have a question about my apartment. Where should I start?"),
}

# Official places per topic, by their names in resources.py and branding.py,
# so a corrected link there is corrected here too.
_OFFICIAL = {
    "repairs": ("Report a repair or heat problem (311)", "NYC Tenant Helpline"),
    "heat": ("Report a repair or heat problem (311)", "NYC Tenant Helpline"),
    "rent": ("Rent-stabilized apartment questions (NY State)", "NY State rent office (HCR)", "NYC Tenant Helpline"),
    "deposit": ("NYC Tenant Helpline",),
    "eviction": ("NYC Right to Counsel", "NYC Tenant Helpline"),
    "other": ("NYC Tenant Helpline", "Report a repair or heat problem (311)"),
}
# The section of the law library that covers the topic.
_LAW = {"repairs": "27-2005", "heat": "27-2029", "deposit": "7-108", "eviction": "711"}


def is_enabled() -> bool:
    return os.environ.get("COMMUNITY_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}


def official_help(topic: str, borough: str) -> dict:
    """{"links": [{name, detail, contact, url}], "law": citation or None}"""
    by_name = {item["name"]: item for item in (*resources_data.REPORT_LINKS, *branding.HELP_RESOURCES)}
    links = [{"name": by_name[name]["name"], "detail": gettext(by_name[name]["detail"]),
              "contact": by_name[name].get("contact", ""), "url": by_name[name]["url"]}
             for name in _OFFICIAL.get(topic, _OFFICIAL["other"])]
    if topic == "eviction":
        links += [{"name": court["name"], "detail": "", "contact": court["address"], "url": court["url"]}
                  for court in resources_data.courts_for(borough)[:1]]
    return {"links": links, "law": _LAW.get(topic)}


def day(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


# --- What was typed ---------------------------------------------------------

# Invisible characters that can hide or reorder text (zero-width, bidi).
_INVISIBLE = re.compile("[\u200b\u200e\u200f\u202a-\u202e\u2060-\u2069\ufeff]")


def clean(text: str | None, one_line: bool = False) -> str:
    text = unicodedata.normalize("NFC", (text or "").replace("\r\n", "\n").replace("\r", "\n"))
    text = _INVISIBLE.sub("", text)
    text = "".join(c for c in text if c == "\n" or unicodedata.category(c) not in ("Cc", "Cs"))
    if one_line:
        return " ".join(text.split())
    return re.sub(r"\n{3,}", "\n\n", "\n".join(line.rstrip() for line in text.split("\n"))).strip()


def clean_question(form, boroughs) -> dict:
    """The ask form's four answers, tidied. question_problem() says what's wrong with them."""
    return {
        "question": clean(form.get("question"), one_line=True),
        "details": clean(form.get("details")),
        "topic": form.get("topic") if form.get("topic") in TOPICS else "",
        "borough": form.get("borough") if form.get("borough") in boroughs else "",
    }


def question_problem(values: dict) -> str | None:
    if len(values["question"]) < QUESTION_MIN:
        return gettext("Write your question.")
    if len(values["question"]) > QUESTION_MAX:
        return gettext("Your question can be at most %(limit)s characters.", limit=QUESTION_MAX)
    if len(values["details"]) > DETAILS_MAX:
        return gettext("Details can be at most %(limit)s characters.", limit=DETAILS_MAX)
    if not values["topic"]:
        return gettext("Choose a topic.")
    if not values["borough"]:
        return gettext("Choose a borough.")
    return None


def reply_problem(values: dict) -> str | None:
    if len(values["body"]) < REPLY_MIN:
        return gettext("Write your reply.")
    if len(values["body"]) > REPLY_MAX:
        return gettext("A reply can be at most %(limit)s characters.", limit=REPLY_MAX)
    if not values["borough"]:
        return gettext("Choose a borough.")
    return None


# --- Possible personal details ----------------------------------------------

KINDS = {
    "email": mark("Email"),
    "phone": mark("Phone number"),
    "address": mark("Address"),
    "name": mark("Name"),
}

_EMAIL = re.compile(
    r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"
    r"|(?<!\w)@\w{2,}"
    r"|[\w.+-]+\s*(?:@|[(\[]\s*at\s*[)\]]|\bat\b)\s*(?:gmail|yahoo|hotmail|outlook|icloud|aol|proton(?:mail)?)\s*(?:\.|\bdot\b)\s*com\b"
    r"|[\w.+-]+\s*@\s*(?:gmail|yahoo|hotmail|outlook|icloud|aol)\b",
    re.I,
)
_PHONE = re.compile(
    r"(?<![\d$])(?:\+?1[\s.-]{0,2})?\(?\d{3}\)?[\s.-]{0,2}\d{3}[\s.-]{0,2}\d{4}(?!\d)"
    r"|(?<![\d$-])\d{3}[.-]\d{4}(?![\d-])"
)
_NUMBER = r"(?<![\d$.,])\d{1,5}(?:-\d{1,4})?[A-Za-z]?"
_NOT_STREET = (r"(?!(?:days?|weeks?|months?|years?|hours?|minutes?|times?|people|dollars?|to|in|on|at|the|of|and|or|for|from|"
               r"my|a|an|by|since|ago|is|was|am|pm|floors?|rooms?|bedrooms?|units?|apartments?|calls?|degrees)\b)")
_STRONG = r"(?:street|str|st|avenue|ave|av|road|rd|boulevard|blvd|parkway|pkwy|terrace|concourse|expressway|broadway)"
_WEAK = r"(?:Place|Pl|Drive|Dr|Lane|Ln|Court|Ct|Way|Plaza|Square|Sq|Loop|Crescent|Alley|Row|Walk|Oval)"
_ADDRESS = re.compile(
    rf"(?i:{_NUMBER}\s+(?:{_NOT_STREET}[\w'’.]+\s+){{0,3}}?{_STRONG})\b"
    rf"|{_NUMBER}\s+(?:[A-Z0-9][\w'’.]*\s+){{1,3}}{_WEAK}\b"
    rf"|(?i:{_NUMBER}\s+(?:avenue|ave)\s+[a-z])\b"
    rf"|\b(?!(?:Housing|Civil|Supreme|Family|Small|Claims|The|In|At|My|This|That|Your|One|No|Long|Any)\b)(?:[A-Z][\w'’]+\s+){{1,2}}(?:Street|St|Avenue|Ave|Road|Rd|Boulevard|Blvd|Parkway|Pkwy|Terrace|{_WEAK[3:-1]})\b"
    r"|(?i:\b(?:apartment|apt|unit|suite)\b\.?\s*#?\s*(?:\d{1,4}-?[a-z]?|[a-z]\d{1,3}|(?-i:[B-HJ-Z]))\b)"
    r"|(?<!\w)#\s?\d{1,4}[A-Za-z]?\b"
    r"|(?<![\d$.,])1[01]\d{3}(?:-\d{4})?(?![\d,])"
)
_CAPITAL = r"[A-ZÀ-ÖØ-Þ][a-zß-öø-ÿ]*(?:['’-]?[A-ZÀ-ÖØ-Þ]?[a-zß-öø-ÿ]+)+"
_ANY_WORD = r"[^\W\d_]+(?:['’-][^\W\d_]+)*"
_NAME_CUE = re.compile(
    rf"(?i:\b(?:my name is|name is|name's|named|me llamo|mi nombre es|se llama|je m['’]appelle|jina langu ni))\s+(?P<a>{_ANY_WORD}(?:\s+(?!(?i:and|i|my|the|is|has|from|who|but|in|he|she|we|they)\b){_ANY_WORD})?)"
    rf"|\b(?:[Mm]r|[Mm]rs|[Mm]s|[Mm]iss|[Dd]r|[Ss]r|[Ss]ra)\b\.?\s+(?P<b>{_ANY_WORD}(?:\s+{_CAPITAL})?)"
)
_CAPITAL_RUN = re.compile(rf"{_CAPITAL}(?:\s+(?:[A-Z]\.\s*)?{_CAPITAL})*")
# Capitalized words that aren't people.
_PLACES_AND_THINGS = frozenset("""
i i'm i've i'll i'd a an the my is it it's in on at to if can what when where who why how do does did and or but he she they we you
monday tuesday wednesday thursday friday saturday sunday january february march april may june july august september october
november december spring summer fall winter christmas thanksgiving easter ramadan
new york city state nyc ny county manhattan bronx brooklyn queens staten island harlem east west north south upper lower side
heights washington inwood flatbush bushwick astoria flushing jamaica corona williamsburg bedford stuyvesant park slope sunset
bay ridge crown brownsville canarsie riverdale fordham tremont mott haven hunts point morrisania highbridge chinatown soho
chelsea midtown downtown uptown greenpoint ridgewood elmhurst woodside rockaway
housing court civil preservation development department buildings health building apartment office tenant tenants landlord super
section act law code maintenance rights right counsel helpline hotline board community council member legal aid society
con edison coned national grid city hall homes renewal division human resources administration social services
english spanish chinese french swahili arabic bengali russian haitian creole korean american
google zillow streeteasy craigslist facebook venmo zelle whatsapp airbnb section eight security deposit lease rent heat hot water
warranty habitability stabilized stabilization controlled preferential increase succession guidelines covid internet
god please thanks thank sorry yes no not also
""".split())


def _name_spans(text: str):
    for found in _NAME_CUE.finditer(text):
        group = "a" if found.group("a") else "b"
        yield found.span(group)
    words = re.findall(_ANY_WORD, text)
    capitals = [w for w in words if w[0].isupper()]
    if len(words) >= 6 and len(capitals) > 0.75 * len(words):
        return  # Written In Title Case: capitals say nothing here
    for found in _CAPITAL_RUN.finditer(text):
        parts = [p for p in re.split(r"\s+", found.group()) if p]
        unknown = [p for p in parts if re.sub(r"['’]s$", "", p).lower().replace("’", "'") not in _PLACES_AND_THINGS]
        before = text[:found.start()].rstrip(" \"'“‘(")
        starts_sentence = not before or before[-1] in ".!?:;-•" or text[:found.start()].endswith("\n")
        if not unknown or (starts_sentence and len(parts) == 1) or len(parts) > 4:
            continue
        start = found.start()
        if starts_sentence and parts[0] not in unknown:
            start += len(parts[0]) + 1
        yield start, found.end()


def find_personal(text: str) -> list[tuple[str, str | None]]:
    """The text in order as (piece, kind), kind None for the parts that look fine."""
    found: list[tuple[int, int, str]] = []

    def add(start, end, kind):
        if end > start and all(end <= s or start >= e for s, e, _kind in found):
            found.append((start, end, kind))

    for kind, pattern in (("email", _EMAIL), ("phone", _PHONE), ("address", _ADDRESS)):
        for match in pattern.finditer(text):
            add(*match.span(), kind)
    for start, end in _name_spans(text):
        add(start, end, "name")
    pieces: list[tuple[str, str | None]] = []
    position = 0
    for start, end, kind in sorted(found):
        if start > position:
            pieces.append((text[position:start], None))
        pieces.append((text[start:end], kind))
        position = end
    if position < len(text):
        pieces.append((text[position:], None))
    return pieces


# --- The database -----------------------------------------------------------

class CommunityUnavailable(RuntimeError):
    """Reading or saving failed."""


class NotFound(CommunityUnavailable):
    pass


class TooMany(CommunityUnavailable):
    pass


class SignInAgain(CommunityUnavailable):
    pass


_ERRORS = {"P0002": NotFound, "54000": TooMany, "42501": SignInAgain, "PGRST301": SignInAgain, "PGRST303": SignInAgain}


def _call(client, name: str, params: dict):
    if client is None:
        raise CommunityUnavailable("no database client")
    try:
        return client.rpc(name, params).execute().data
    except Exception as exc:  # noqa: BLE001 -- the code decides; never log what was typed
        raise _ERRORS.get(str(getattr(exc, "code", "")), CommunityUnavailable)(name) from None


def latest(client, limit: int = PAGE_SIZE, offset: int = 0) -> dict:
    data = _call(client, "community_list", {"p_limit": limit, "p_offset": offset})
    if not isinstance(data, dict) or not isinstance(data.get("posts"), list):
        raise CommunityUnavailable("community_list: unexpected shape")
    return data


def thread(client, post_id: str) -> dict:
    data = _call(client, "community_thread", {"p_post": post_id})
    if data is None:
        raise NotFound("community_thread")
    if not isinstance(data, dict) or not isinstance(data.get("replies"), list):
        raise CommunityUnavailable("community_thread: unexpected shape")
    return data


def ask(client, values: dict) -> str:
    return _call(client, "community_ask", {"p_question": values["question"], "p_details": values["details"],
                                           "p_topic": values["topic"], "p_borough": values["borough"]})


def reply(client, post_id: str, values: dict) -> str:
    return _call(client, "community_reply", {"p_post": post_id, "p_body": values["body"], "p_borough": values["borough"]})


def delete(client, kind: str, item_id: str) -> bool:
    return bool(_call(client, "community_delete", {"p_kind": kind, "p_id": item_id}))


def report(client, kind: str, item_id: str) -> None:
    _call(client, "community_report", {"p_kind": kind, "p_id": item_id})


def for_chat(client) -> list[dict]:
    """Two or three recent questions for the chat's start screen, once there are enough."""
    data = latest(client, CHAT_SHOWN)
    return data["posts"] if (data.get("total") or 0) >= CHAT_MIN_POSTS else []
