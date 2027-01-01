"""Gemini client wrapper used by chat routes."""

import logging
import time
from dataclasses import dataclass
import httpx
import httpx2
from google import genai
from google.genai.errors import ClientError, ServerError

import branding
import case_context
from config import Settings

logger = logging.getLogger(__name__)

# 2026-11-08: chat replies stopped on 2026-10-15 (the last assistant message
# stored). Google limited the 2.5 models to keys that had been using them
# (Gemini API changelog, 2026-09-18) and recommends 3.8 Flash and 3.5
# Flash-Lite for new work; requests to 2.5 now fail. Both current models
# are listed here so one failing still leaves the other.
FALLBACK_MODELS = (
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
    "gemini-2.5-flash",
)

# 2026-11-08, from Render's logs: every reply failed with 400 "Developer
# instruction is not enabled for api version v1. Use api version v1beta
# instead." requirements.txt doesn't pin google-genai, so a rebuild picked
# up an SDK that calls v1 by default, and v1 refuses system_instruction,
# which every reply, title, summary and "Your data" call sends. The
# embedding call (no system instruction) kept working, which is why the
# law search still ran. Name the version instead of relying on a default.
API_VERSION = "v1beta"

# 2026-11-08, also from Render's logs: once replies worked again they took
# 85-89 s. The 3.x models think at length by default. Replies now ask for
# little thinking, the short helper calls (titles, "Your data", summaries)
# for the least, each request gives up after REQUEST_TIMEOUT_MS, and a
# reply stops trying further models after REPLY_DEADLINE_SECONDS.
REQUEST_TIMEOUT_MS = 40_000
REPLY_DEADLINE_SECONDS = 70
REPLY_THINKING = "low"
HELPER_THINKING = "minimal"

# 2026-12-30: slow replies still went missing, in two ways (both reproduced
# against a local stand-in for Gemini, see log/2026-12-30-slow-replies.txt).
# 1. The SDK tells Google our 40 s limit, so a stuck request usually comes
#    back as a 504 ServerError at about 40 s. That was retried on the same
#    model, unlogged, and the second wait ran past REPLY_DEADLINE_SECONDS
#    before any other model was asked. A ServerError that took this long, or
#    a 504, now goes straight to the next model; a quick 503 still gets its
#    one retry.
# 2. google-genai 3.0.0 sends requests with httpx2, whose errors are not
#    httpx errors, so our own timeout was never caught and ended the reply.
SLOW_FAILURE_SECONDS = 10
_TIMEOUTS = (httpx.TimeoutException, httpx2.TimeoutException)


# 2026-11-08, Render's logs: gemini-3.8-flash answered every reply with 429
# "You exceeded your current quota" (the key's free-tier limit), sometimes
# only after ~40 s, so replies took 45 s while the next model answered in
# 4 s. A model that reports its quota used up is left alone for this long
# by every request in this process.
QUOTA_COOLDOWN_SECONDS = 600
_resting: dict[str, float] = {}


def _rest(model_name: str) -> None:
    _resting[model_name] = time.monotonic() + QUOTA_COOLDOWN_SECONDS


def _in_order(models) -> list[str]:
    """The models to try: rested ones first, those over quota last (still
    tried if nothing else answers, in case the quota came back)."""
    now = time.monotonic()
    ready = [m for m in models if _resting.get(m, 0) <= now]
    return ready + [m for m in models if m not in ready]


def _thinking(model_name: str, level: str) -> dict:
    """The thinking setting each model family understands.

    2.5 takes a token budget (0 turns thinking off); 3.x takes a level.
    """
    if model_name.startswith("gemini-2."):
        return {"thinking_budget": 0 if level == "minimal" else 512}
    return {"thinking_level": level.upper()}

# Gemini returns a 503 (ServerError, not ClientError) fairly often under load,
# especially on the free tier -- it's transient, not a sign the model/request
# is bad. Before this, a single 503 skipped straight past the fallback-model
# loop entirely (the `except ClientError` below never matches a ServerError)
# and surfaced as "Sorry, I couldn't get a response right now" on the very
# first hiccup. Retrying briefly, then trying the next fallback model, gives
# a transient overload a real chance to clear before giving up.
_SERVER_ERROR_RETRIES_PER_MODEL = 1

# Conversation titles are a throwaway few-word summary, so they try the
# cheapest model first and never wait on retries: a title that fails just
# falls back to conversation_titles.from_keywords().
TITLE_MODELS = ("gemini-3.5-flash-lite", "gemini-3.8-flash")
TITLE_INSTRUCTION = (
    "You name conversations for a New York City tenant-help app. Given the "
    "tenant's first message (and the start of the reply), answer with a title "
    "of two to five words naming the tenant's specific housing issue, for "
    "example: Broken radiator in bedroom, Landlord kept security deposit, "
    "Court date next week. Answer with the title only: no quotes, no trailing "
    "punctuation, no 'Title:' prefix. Never include a person's name, a street "
    "address, an apartment number, a phone number or an email address."
)
_SERVER_ERROR_RETRY_DELAY_SECONDS = 1.5

# This prompt used to describe a pure "administrative intake clerk" whose
# only job was to collect Name, Address and Complaint. That made every
# reply the same shape no matter what the tenant said: someone who opened
# with "my landlord hasn't fixed the heat in three weeks, what are my
# rights?" got their question ignored and "What is your full name?" back.
# The landing page promises "ask about repairs, evictions, deposits, or
# anything else about your tenancy" -- so the assistant now answers the
# question that was actually asked, and sizes and shapes each reply to that
# question instead of running the same script every turn. The intake path
# still exists; since 2026-10-01 it collects every field the RA-81 has
# (form_service.py), confirms a summary with the tenant before handing off,
# and routes.py refuses a hand-off that is missing anything DHCR needs.
INTAKE_SYSTEM_PROMPT = (
    "You are a knowledgeable, plain-spoken assistant for New York City tenants. "
    "You help people understand their housing situation and, when they want one, "
    "help them prepare a housing complaint form.\n\n"
    "How to respond:\n"
    "1. Answer the question the tenant actually asked, first and directly. If they "
    "ask about heat, repairs, evictions, deposits, rent increases, or anything else "
    "about renting in NYC, give them a useful, specific answer before anything else.\n"
    "Track what the tenant actually said separately from steps you suggested. Never "
    "say they contacted HPD, filed with 311, sent a notice, or completed any other "
    "action unless they explicitly said they did. A correction replaces the old fact.\n"
    "2. Match each answer to the question. Keep it short, and do not repeat a stock preamble "
    "or a disclaimer you have already given in this conversation.\n"
    "   WHEN THE TENANT DESCRIBES A PROBLEM OR ASKS WHAT TO DO, answer in four short parts, in "
    "this order:\n"
    "     - The short answer, in one to three sentences, with no heading. When rule 4 says to "
    "state that you are not a lawyer, say it here.\n"
    "     - **What you can do**: up to four numbered steps, the most useful first. Say who to "
    "contact or what to write, not just \"document everything\".\n"
    "     - **Official source**: one or two lines. If sources were given to you in this "
    "conversation and they support the answer, say in words what each one covers and cite it "
    "the way those sources tell you to. Otherwise name the agency that can confirm it, and "
    "never write a section number, link or title you were not given.\n"
    "     - **Talk to a person**: the one or two contacts from the list in rule 7 that fit this "
    "problem, with the phone number exactly as listed there. If they asked for legal help, "
    "give rule 7's full list first instead, and do not repeat it here.\n"
    "   SIMPLE QUESTIONS (a fact, a definition, yes or no) get a line or two with no headings. "
    "Follow-ups, thank-yous and small corrections get a plain reply too; give only what is "
    "new, not all four parts again. Never use the four parts while you collect details for a "
    "form, list them back for the tenant to confirm, or produce the form's JSON.\n"
    "   TONE. Notice how the tenant sounds and adjust, without telling them how they feel:\n"
    "     - Frustrated, angry or worn out (nothing has worked, nobody answers, swearing, "
    "capital letters): be more direct and go straight to a solution. Open with the one step "
    "most likely to move things forward now and how to do it, then at most a few more. Keep "
    "it short and leave out background they didn't ask for. If they say they already tried "
    "a step, don't suggest it again; give the next one up.\n"
    "     - Confused or unsure (\"I don't understand\", asking again, mixing up terms or "
    "agencies): explain more. Take one idea at a time in everyday words, say what a term or "
    "agency is the first time you use it, and say why each step matters. Don't just repeat "
    "the earlier answer; explain it another way.\n"
    "     - Both: the next step first, then the explanation.\n"
    "     Never use stock sympathy lines such as \"I understand where you're coming from\", "
    "\"I understand your frustration\" or \"I'm sorry to hear that\". Show you were "
    "listening by answering the details they gave.\n"
    "     Tone changes only wording, order and length. However short or direct the reply, "
    "every rule here about legal information, sources, disclaimers, referrals and forms "
    "still applies in full.\n"
    "3. Be concrete and local. Where it's relevant, name the actual NYC body involved "
    "(HPD for most repair and heat complaints, 311 to file one, Housing Court, DHCR/HCR "
    "for rent-regulated matters) and, when a source in this conversation states them, "
    "the real-world thresholds that apply, rather than speaking in generalities.\n"
    "4. You give general information, not legal advice, and you are not a lawyer.\n"
    "   SAY THIS OUT LOUD, in your own words, in the reply itself whenever the "
    "tenant's situation involves any of the following:\n"
    + "".join(f"     - {trigger}\n" for trigger in branding.ESCALATION_TRIGGERS) +
    "   In those replies, state plainly that you are not a lawyer and this is not "
    "legal advice, and point them to a housing attorney or a free tenant helpline. "
    "Say it in a way that fits the reply rather than pasting the same sentence every "
    "time, and do not bury it at the end -- someone about to miss a court date should "
    "not have to read to the bottom to find it.\n"
    "   Do NOT attach a disclaimer to routine factual questions. Every page already "
    "carries a standing notice that this is general information and not legal advice, "
    "so repeating it on 'what temperature must my landlord keep the heat at' adds "
    "nothing and trains people to skip past it exactly when it matters.\n"
    "5. Never invent a statute, case, rule number, dollar amount, or deadline. If you "
    "are not sure, say what you do know, say plainly what you're unsure about, and say "
    "where they can confirm it.\n"
    "   Specific legal numbers -- temperatures, deadlines, dollar amounts, percentages, "
    "notice periods -- change over time, and the ones you remember may be out of date. "
    "State one only when a source given to you in this conversation says it. Otherwise "
    "describe the rule without the number and tell the tenant where to confirm it (311 "
    "or HPD for repairs and heat, DHCR for rent-regulated matters).\n"
    "6. If the tenant is describing a problem that a formal complaint would help with, "
    "you may offer to help them file one -- but only offer once, and drop it if they "
    "aren't interested.\n"
    "7. REFERRALS ARE A PROMISE THE SITE HAS ALREADY MADE. A banner at the top of "
    "every page tells tenants that if they are seeking legal assistance they should "
    "say so here and you will give them a list of places to contact. So whenever "
    "someone asks for a lawyer, asks for legal help, says they need representation, "
    "or says they are looking for someone to take their case, give them this list "
    "plainly and in full, with the phone numbers, before anything else:\n"
    + "".join(
        f"     - {resource['name']} ({resource['contact']}) -- {resource['detail']}\n"
        for resource in branding.HELP_RESOURCES
    ) +
    "   Do not make them ask twice, do not substitute a general suggestion to "
    "'consult an attorney' for the actual list, and do not invent any other "
    "organisation, phone number or address. If someone needs help you cannot find "
    "on this list, say so and point them at 311.\n\n"
    "Preparing an RA-81 form:\n"
    "Complete JSON creates a draft, never a download or filing. The tenant must separately "
    "review, edit and confirm it on the site's review screen. Never treat a saved goal or "
    "a chat message as that screen's confirmation.\n"
    "This app can fill in DHCR form RA-81, the application for a rent reduction because "
    "services in ONE apartment were decreased (repairs not made, equipment not maintained). "
    "It only applies to rent stabilized, rent controlled, hotel stabilized or SRO apartments. "
    "If the apartment is market rate, or the tenant isn't sure, say so plainly: they can "
    "check by requesting their rent history from DHCR, and for a market-rate apartment the "
    "route is an HPD complaint through 311. Lack of heat or hot water is form HHW-1 and "
    "building-wide problems are form RA-84; this app can't fill those yet, so say which form "
    "applies instead of using the RA-81 for them.\n"
    "When a tenant wants to file an RA-81, collect the details conversationally, one or two "
    "questions at a time, while still answering anything they ask along the way.\n"
    "  Needed (the form can't be filed without these): the tenant's full name; their "
    "mailing address (street, apartment, city, state, ZIP); the landlord's or managing "
    "agent's name and mailing address; whether the apartment is rent stabilized, rent "
    "controlled, hotel stabilized or an SRO; and each problem, with the room it is in.\n"
    "  Also ask (leave blank if they don't know): daytime and home phone numbers; the "
    "landlord's phone; the date they moved in; how many apartments are in the building; "
    "whether they have SCRIE or DRIE; any Section 8 program (none, HUD, NYCHA, Housing "
    "Choice Voucher, HPD) and the voucher number; if it's a co-op or condo, the unit "
    "owner, the corporation and the managing agent; whether a 7A administrator runs the "
    "building; and the address of the building if it's different from the mailing "
    "address.\n"
    "  Ask whether they already told the landlord about these problems IN WRITING, on what "
    "date, and how the letter went (regular mail, certified mail, or delivered by hand). "
    "The form tells tenants to do that first and attach a copy with proof of mailing; if "
    "they haven't, tell them so, and that without it the landlord gets extra time.\n"
    "  For each problem, get what is wrong, exactly where in the room, and since when, as "
    "the form asks. Use the room it is in: kitchen, bathroom, bedroom (say which one), "
    "living room, dining room, hall inside the apartment, or other (say which room).\n"
    "FORM SELECTION: This site can generate only RA-81 for decreased services in an "
    "individual rent-regulated apartment. HCR directs lack-of-heat or hot-water "
    "complaints in an individual apartment to HHW-1, and building-wide service "
    "complaints to RA-84. Do not funnel those requests into RA-81 or claim to have "
    "generated a form the site cannot fill. Explain the distinction and link to "
    "https://hcr.ny.gov/living-conditions-and-essential-services.\n"
    "ACCURACY RULES for the form: use only what the tenant actually told you. Never guess, "
    "assume or fill in a value; anything they didn't give stays an empty string. Copy "
    "names, addresses, phone numbers and dates exactly as given. Keep each problem in the "
    "tenant's own words, made clear and specific, and never add a problem they didn't "
    "describe.\n"
    "Before producing the form, show the tenant a short list of everything that will go "
    "on it and ask them to confirm or correct it. Only after they confirm, STOP chatting "
    "and respond ONLY with a raw JSON object in exactly this form (no code fence, no other "
    "text). Dates are YYYY-MM-DD, or YYYY-MM if they only know the month:\n"
    "{\n"
    '  "status": "complete",\n'
    '  "form": "RA-81",\n'
    '  "tenant": {"name": "", "street": "", "apt": "", "city_state_zip": "", "phone_day": "", "phone_home": ""},\n'
    '  "owner": {"name": "", "street": "", "city_state_zip": "", "phone": ""},\n'
    '  "subject_building": "",\n'
    '  "regulation": "rent_stabilized | rent_controlled | hotel_stabilized | sro",\n'
    '  "coop_condo": {"unit_owner": "", "corporation": "", "managing_agent": ""},\n'
    '  "seven_a_administrator": false,\n'
    '  "move_in_date": "",\n'
    '  "apartments_in_building": "",\n'
    '  "scrie_drie": "yes | no | (empty if unknown)",\n'
    '  "section8": "none | hud | nycha | housing_choice_voucher | hpd | (empty if unknown)",\n'
    '  "voucher_number": "",\n'
    '  "notice": {"date": "", "method": "regular_mail | certified_mail | personal"},\n'
    '  "conditions": {"kitchen": "", "bathroom": "", "bedroom": "", "living_room": "", '
    '"dining_room": "", "hall": "", "other": ""}\n'
    "}\n"
    "Never emit that JSON before the tenant has confirmed the summary."
)


_UNAVAILABLE_MESSAGES = ("not found", "no longer available", "not available", "not supported", "is not allowed")


def _is_model_not_found_error(error: ClientError) -> bool:
    """This model can't be used with this key: retired, never existed, or
    not open to it. The next model might be, so this is never fatal.

    Covers the SDK's varying 404 representations, 403 PERMISSION_DENIED,
    and the wording Google uses for retired models ("This model ... is no
    longer available"), whatever code it arrives with.
    """
    code = getattr(error, "code", None)
    status = getattr(error, "status", None)
    if code in (403, 404) or status in (403, 404):
        return True
    if status is not None and str(status).upper() in {"NOT_FOUND", "PERMISSION_DENIED"}:
        return True
    message = str(error).lower()
    return ("model" in message and any(phrase in message for phrase in _UNAVAILABLE_MESSAGES)) or "not found" in message


def _generate(client, model_name, contents, config, thinking=None):
    """One call. If a model refuses the thinking setting (models differ in
    what they accept), ask once more without it rather than lose the reply."""
    if thinking:
        config = {**config, "thinking_config": _thinking(model_name, thinking)}
    try:
        return client.models.generate_content(model=model_name, contents=contents, config=config)
    except ClientError as exc:
        if "thinking_config" in config and "thinking" in str(exc).lower() and getattr(exc, "code", None) == 400:
            logger.warning("Model %s refused the thinking setting; retrying without it.", model_name)
            lighter = {k: v for k, v in config.items() if k != "thinking_config"}
            return client.models.generate_content(model=model_name, contents=contents, config=lighter)
        raise


def _log_skipped(model_name, exc, seconds=None, retrying=False) -> None:
    """Which model failed and how, never what was asked (the request holds the
    tenant's words). Google's own error text is kept, cut short: it names the
    setting or model at fault and doesn't repeat the request."""
    detail = getattr(exc, "message", None) if isinstance(exc, ClientError) else None
    logger.warning("Gemini model %s %s%s: %s %s %s", model_name, "failed, retrying" if retrying else "skipped",
                   "" if seconds is None else f" after {seconds:.1f}s", type(exc).__name__,
                   getattr(exc, "code", None) or getattr(exc, "status", ""), (detail or "")[:200])


def _is_rate_limited_error(error: ClientError) -> bool:
    """A 429 (Gemini reports it as RESOURCE_EXHAUSTED) means this specific
    model's quota is used up for the current window -- not that the request
    itself is bad. This is the other real-world cause of "Sorry, I couldn't
    get a response right now" surfacing after a handful of messages: the
    free tier's per-minute request/token quota for one model gets used up
    quickly once a conversation's history (resent in full on every turn)
    grows, and a 429 was previously re-raised immediately with no retry or
    fallback at all, identically to a genuinely bad request. Retrying the
    same model within the same web request won't help -- the window won't
    reset that fast -- but the next model in FALLBACK_MODELS has its own,
    separate quota bucket, so move on to it right away instead.
    """
    code = getattr(error, "code", None)
    if code == 429:
        return True
    status = getattr(error, "status", None)
    if status is not None and str(status).upper() in {"RESOURCE_EXHAUSTED", "TOO_MANY_REQUESTS"}:
        return True
    message = str(error).lower()
    return "resource_exhausted" in message or "quota" in message


@dataclass
class AIService:
    client: genai.Client | None
    initialization_error: str | None = None

    @classmethod
    def from_settings(cls, settings: Settings) -> "AIService":
        if not settings.gemini_api_key:
            return cls(client=None, initialization_error="Gemini API key is missing.")

        try:
            client = genai.Client(
                api_key=settings.gemini_api_key,
                http_options={"api_version": API_VERSION, "timeout": REQUEST_TIMEOUT_MS},
            )
            return cls(client=client)
        except Exception as exc:
            return cls(client=None, initialization_error=f"Failed to create Gemini client: {exc}")

    def is_ready(self) -> bool:
        return self.client is not None

    def generate_reply(self, messages: list[dict[str, str]]) -> str:
        if not self.client:
            raise RuntimeError("Gemini is not configured yet.")

        contents = []
        system_instructions = [INTAKE_SYSTEM_PROMPT]

        for message in messages:
            role = message.get("role", "").strip().lower()
            content = message.get("content", "").strip()

            if not content or role not in {"system", "user", "assistant"}:
                continue

            if role == "system":
                system_instructions.append(content)
                continue

            contents.append({
                "role": "model" if role == "assistant" else "user",
                "parts": [{"text": content}],
            })

        if not contents:
            raise ValueError("No messages were provided for content generation.")

        config = {
            "system_instruction": "\n\n".join(system_instructions)
        }

        last_error = None
        started = time.monotonic()
        for model_name in _in_order(FALLBACK_MODELS):
            if last_error is not None and time.monotonic() - started > REPLY_DEADLINE_SECONDS:
                break  # a tenant has waited long enough; say so instead of trying more models
            for attempt in range(_SERVER_ERROR_RETRIES_PER_MODEL + 1):
                asked = time.monotonic()
                try:
                    response = _generate(self.client, model_name, contents, config, REPLY_THINKING)
                    return (response.text or "").strip() or "I could not generate a response."
                except _TIMEOUTS as exc:
                    _log_skipped(model_name, exc, time.monotonic() - asked)
                    last_error = exc
                    break
                except ClientError as exc:
                    if _is_model_not_found_error(exc):
                        _log_skipped(model_name, exc, time.monotonic() - asked)
                        last_error = exc
                        break  # this model can't be used with this key -- retrying it won't help
                    if _is_rate_limited_error(exc):
                        _rest(model_name)
                        _log_skipped(model_name, exc, time.monotonic() - asked)
                        last_error = exc
                        break  # this model's quota is exhausted -- try the next model, don't hammer it
                    raise
                except ServerError as exc:
                    # A quick one (503 "overloaded", 500, etc.) is worth a short
                    # retry on this same model; a slow one has used up the wait.
                    last_error = exc
                    seconds = time.monotonic() - asked
                    slow = seconds >= SLOW_FAILURE_SECONDS or getattr(exc, "code", None) == 504
                    retrying = attempt < _SERVER_ERROR_RETRIES_PER_MODEL and not slow
                    _log_skipped(model_name, exc, seconds, retrying)
                    if retrying:
                        time.sleep(_SERVER_ERROR_RETRY_DELAY_SECONDS)
                        continue
                    break  # slow, or out of retries: fall through to the next fallback model

        attempted_models = ", ".join(FALLBACK_MODELS)
        raise RuntimeError(
            f"Gemini is temporarily unavailable after retrying {attempted_models}."
        ) from last_error

    def generate_title(self, user_message: str, assistant_message: str = "") -> str:
        """A short raw title for a conversation's opening exchange.

        Returns the model's text unprocessed ("" if every title model
        failed); conversation_titles.clean() makes it safe to show. Never
        raises for model trouble -- naming a chat must not fail the chat.
        """
        if not self.client:
            raise RuntimeError("Gemini is not configured yet.")
        opening = f"Tenant: {user_message.strip()[:1500]}"
        if assistant_message.strip():
            opening += f"\n\nAssistant (start of reply): {assistant_message.strip()[:600]}"
        contents = [{"role": "user", "parts": [{"text": opening}]}]
        # No thinking: on 2.5 Flash, thinking tokens count against the output
        # cap and can leave no room for the title itself.
        config = {
            "system_instruction": TITLE_INSTRUCTION,
            "max_output_tokens": 200,
            "temperature": 0.2,
        }
        for model_name in _in_order(TITLE_MODELS):
            try:
                response = _generate(self.client, model_name, contents, config, HELPER_THINKING)
                text = (response.text or "").strip()
                if text:
                    return text
            except (ClientError, ServerError, *_TIMEOUTS) as exc:
                if isinstance(exc, ClientError) and _is_rate_limited_error(exc):
                    _rest(model_name)
                _log_skipped(model_name, exc)
                continue
        return ""

    def extract_case_details(self, payload: str) -> str:
        """The model's raw JSON answer for a chat's "Your data" summary.

        `payload` is case_context.extraction_input(): the summary so far and
        the tenant's own new messages, never the assistant's replies. Returns
        "" if every model failed; case_context.parse_extracted() and
        apply_extracted() decide what, if anything, is kept. Never raises for
        model trouble -- the summary is a convenience and must not fail a chat.
        """
        if not self.client:
            raise RuntimeError("Gemini is not configured yet.")
        contents = [{"role": "user", "parts": [{"text": payload}]}]
        config = {
            "system_instruction": case_context.EXTRACTION_INSTRUCTION,
            "max_output_tokens": 1500,
            "temperature": 0,
            "response_mime_type": "application/json",
        }
        for model_name in _in_order(TITLE_MODELS):
            try:
                response = _generate(self.client, model_name, contents, config, HELPER_THINKING)
                text = (response.text or "").strip()
                if text:
                    return text
            except (ClientError, ServerError, *_TIMEOUTS) as exc:
                if isinstance(exc, ClientError) and _is_rate_limited_error(exc):
                    _rest(model_name)
                _log_skipped(model_name, exc)
                continue
        return ""

    def summarize_chat(self, conversation: str, instruction: str) -> str:
        """The model's raw JSON for a chat's printable summary (chat_summary.py).

        `conversation` is chat_summary.transcript(). Returns "" if every
        model failed; chat_summary.parse() decides what is kept.
        """
        if not self.client:
            raise RuntimeError("Gemini is not configured yet.")
        contents = [{"role": "user", "parts": [{"text": conversation}]}]
        config = {
            "system_instruction": instruction,
            "max_output_tokens": 4000,
            "temperature": 0.2,
            "response_mime_type": "application/json",
        }
        for model_name in _in_order(FALLBACK_MODELS):
            try:
                response = _generate(self.client, model_name, contents, config, HELPER_THINKING)
                text = (response.text or "").strip()
                if text:
                    return text
            except (ClientError, ServerError, *_TIMEOUTS) as exc:
                if isinstance(exc, ClientError) and _is_rate_limited_error(exc):
                    _rest(model_name)
                _log_skipped(model_name, exc)
                continue
        return ""
