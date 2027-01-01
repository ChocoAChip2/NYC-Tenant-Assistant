"""HTTP routes for signup, login, chat, and logout pages.

app.py registers this blueprint, and each route uses the shared SupabaseService
stored in the Flask app config to handle authentication and chat persistence.
"""

import base64
import io
import json
import re
import time
import logging
from datetime import date
import os
from flask import Blueprint, abort, current_app, flash, jsonify, make_response, redirect, render_template, request, session, stream_with_context, url_for, send_file

import account_requirements
import area_service
import branding
import building_service
import law_service
import citation_guard
import conversation_titles
import email_codes
import i18n
import password_safety
import place_search
import profile_service
import resources as resources_data
import retrieval_service
import street_suggestions
import usage_metrics
from ai_service import AIService
from markdown_service import render_markdown
from login_lockout import format_duration, record_failure, record_success, seconds_until_unlocked
from rate_limit import limiter, rate_limit_key
from supabase_service import SupabaseService
from i18n import gettext as _
from flask_babel import force_locale, format_date
import chat_summary
import coming_soon
import feedback
import form_service
import case_context
import form_review

# The blueprint groups the page routes together so app.py can register them as
# one unit.
main_bp = Blueprint("main", __name__)


# Registered first, so a visitor to the public domain before launch never
# reaches any other handler (coming_soon.py).
_OPEN_BEFORE_LAUNCH = frozenset({"main.home", "main.join_launch_list", "main.privacy",
                                 "main.set_language", "main.favicon",
                                 "main.team_preview", "main.leave_team_preview"})


def _in_team_preview() -> bool:
    return coming_soon.in_preview(request.cookies.get(coming_soon.PREVIEW_COOKIE), current_app.secret_key)


@main_bp.before_request
def _coming_soon_gate():
    if not coming_soon.gated(request.host) or _in_team_preview():
        return None
    if request.endpoint == "main.home" and request.method == "GET":
        return _render_coming_soon()
    if request.endpoint in _OPEN_BEFORE_LAUNCH:
        return None
    return redirect(url_for("main.home"))


@main_bp.after_app_request
def _keep_team_address_unindexed(response):
    if coming_soon.hide_from_search(request.host):
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
    if coming_soon.gated(request.host):
        # The same address shows the team the site and everyone else the
        # coming-soon page, so no cache in between may keep either copy.
        response.headers["Cache-Control"] = "private, no-store"
        response.vary.add("Cookie")
    return response


@main_bp.route("/team-preview", methods=["GET", "POST"])
@limiter.limit("10 per hour", methods=["POST"])
def team_preview():
    """The team's way past the coming-soon page (coming_soon.py, TEAM PREVIEW)."""
    if coming_soon.preview_key() is None:
        return render_template("team_preview.html", available=False, error=None), 404
    if request.method == "GET":
        if _in_team_preview():
            return redirect(url_for("main.home"))
        return render_template("team_preview.html", available=True, error=None)
    if not coming_soon.key_matches(request.form.get("key")):
        return render_template("team_preview.html", available=True, error=_("That key didn't work.")), 403
    response = redirect(url_for("main.home"))
    response.set_cookie(
        coming_soon.PREVIEW_COOKIE, coming_soon.preview_cookie_value(current_app.secret_key),
        max_age=coming_soon.PREVIEW_DAYS * 24 * 3600, httponly=True, samesite="Lax",
        secure=bool(current_app.config.get("SESSION_COOKIE_SECURE")),
    )
    return response


@main_bp.route("/team-preview/leave")
def leave_team_preview():
    response = redirect(url_for("main.home"))
    response.delete_cookie(coming_soon.PREVIEW_COOKIE)
    return response


def _render_coming_soon(joined=False, error=None, email="", status=200):
    return render_template(
        "coming_soon.html",
        joined=joined,
        error=error,
        email=email,
        max_email_length=coming_soon.MAX_EMAIL_LENGTH,
    ), status


@main_bp.route("/launch-list", methods=["POST"])
@limiter.limit("5 per hour; 20 per day")
def join_launch_list():
    """The coming-soon page's email box. Answers with the same page."""
    if request.form.get("website"):
        # The hidden field only bots fill in. Look like it worked.
        return _render_coming_soon(joined=True)
    raw = (request.form.get("email") or "")[: coming_soon.MAX_EMAIL_LENGTH + 1]
    email = coming_soon.clean_email(raw)
    if email is None:
        return _render_coming_soon(error=_("Enter an email address, like name@example.com."), email=raw.strip(), status=400)
    try:
        coming_soon.join(get_supabase_service().client, email, i18n.current())
    except Exception:
        logger.warning("Could not add an address to the launch list.", exc_info=False)
        return _render_coming_soon(error=_("We couldn't save that just now. Please try again in a minute."), email=raw.strip(), status=503)
    return _render_coming_soon(joined=True)


def _safe_next(target: str | None) -> str:
    """A same-site path to continue to, or the chat page."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return url_for("main.chat")


def _token_expires_at(token: str | None) -> float | None:
    """The `exp` claim of a JWT, read without verifying it (Supabase verifies)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload))["exp"])
    except Exception:
        return None


# Refresh this long before the access token actually expires, so a
# request that starts just before expiry doesn't fail halfway through.
TOKEN_REFRESH_MARGIN_SECONDS = 120


@main_bp.before_request
def _keep_session_fresh():
    """Swap an expiring Supabase access token for a fresh one.

    Access tokens last an hour, but the browser session lasts much longer.
    Before this, every page that queried as the tenant returned a 500
    ("JWT expired") once a session was an hour old. If the refresh token
    is no good either, the session is cleared: protected pages then send
    the tenant to log in, and public pages carry on as logged out.
    """
    if not session.get("user_id"):
        return None
    expires_at = _token_expires_at(session.get("access_token"))
    if expires_at is None or expires_at - time.time() > TOKEN_REFRESH_MARGIN_SECONDS:
        return None
    tokens = None
    try:
        tokens = get_supabase_service().refresh_tokens(session.get("refresh_token"))
    except Exception:
        logger.warning("Could not refresh an expired session.", exc_info=True)
    if tokens:
        session["access_token"], session["refresh_token"] = tokens
        return None
    session.clear()
    flash(_("Your session expired. Please log in again."), "error")
    return None


# Set at sign-in when the password just typed no longer meets the rule
# (password_safety.unmet_rules). Supabase still accepts an old password, so
# the app is what makes the tenant replace it.
PASSWORD_CHANGE_KEY = "password_change_required"

# Everything a signed-in tenant can still open while a new password is
# owed: the public pages, the page that sets it, and logging out. Listed
# as what stays open, so a signed-in route added later is closed by default.
_OPEN_WITHOUT_NEW_PASSWORD = frozenset({
    "main.home", "main.area_lookup", "main.resources", "main.building_lookup", "main.law_index",
    "main.law_section", "main.learn_more", "main.favicon", "main.signup", "main.login",
    "main.sign_in_code", "main.forgot_password", "main.reset_password", "main.change_password",
    "main.logout",
    # Public too. Missing from the first list, so the Privacy link on the
    # new-password page led straight back to it (owner, 2026-11-01).
    "main.privacy", "main.set_language", "main.usage_click", "main.community", "main.community_thread",
})

_IDENTITY_KEYS = ("user_id", "user_email", "access_token", "refresh_token", "first_name")


@main_bp.app_context_processor
def _password_rule_for_templates():
    return {
        "password_rules": [(key, i18n.with_original(label)) for key, label in password_safety.RULES],
        "password_symbols": password_safety.SYMBOLS,
        "password_min_length": password_safety.MIN_LENGTH,
    }


@main_bp.app_context_processor
def _home_url_for_templates():
    return {"home_url": url_for("main.chat") if session.get("user_id") else url_for("main.home")}


@main_bp.before_request
def _require_new_password():
    """Hold a signed-in tenant on /account/password until their password meets the rule.

    No skip: only the public pages, that page and logout stay reachable.
    Runs before the account-details check below, so the password comes first.
    """
    if not session.get("user_id") or not session.get(PASSWORD_CHANGE_KEY):
        return None
    if request.endpoint is None or request.endpoint in _OPEN_WITHOUT_NEW_PASSWORD:
        return None
    if request.method != "GET" and request.is_json:
        return jsonify({"error": _("Set a new password to continue.")}), 403
    target = request.full_path.rstrip("?") if request.method == "GET" else None
    return redirect(url_for("main.change_password", next=target))


def _forget_identity() -> None:
    """Drop everything that marks this browser as signed in (not the whole session)."""
    for key in (*_IDENTITY_KEYS, PASSWORD_CHANGE_KEY, email_codes.SETTINGS_KEY,
                account_requirements.SESSION_KEY, account_requirements.SKIPPED_KEY):
        session.pop(key, None)


def _start_session(auth_response) -> None:
    """Make a Supabase sign-in response this browser's session.

    Shared by the password sign-in and the emailed-code step, so both end
    up with the same session (and the same hourly token refresh).
    """
    session.pop(email_codes.SIGN_IN_KEY, None)
    session["user_email"] = auth_response.user.email
    session["user_id"] = auth_response.user.id
    session["access_token"] = auth_response.session.access_token
    session["refresh_token"] = auth_response.session.refresh_token
    metadata = getattr(auth_response.user, "user_metadata", None)
    session.pop("first_name", None)  # kept for the chat greeting until Jan 2027
    i18n.remember_from_account(metadata)
    # A fresh login re-checks everything and forgets earlier skips.
    session.pop(account_requirements.SKIPPED_KEY, None)
    account_requirements.record(session, metadata)


def _continue_after_sign_in(weak_password: bool):
    """Where a tenant goes once signed in: new password, then missing details, then chat."""
    if weak_password:
        session[PASSWORD_CHANGE_KEY] = True
        return redirect(url_for("main.change_password"))
    session.pop(PASSWORD_CHANGE_KEY, None)
    if account_requirements.pending(session):
        return redirect(url_for("main.complete_account"))
    return redirect(url_for("main.chat"))


@main_bp.before_request
def _ask_for_missing_account_details():
    """Send a signed-in tenant to /account/complete when their account is
    missing something a feature now needs (account_requirements.py).

    Checked once per session and requirements version: at login from the
    sign-in response, and here for sessions that were already signed in
    when a requirement was added. Only the pages in GATED_ENDPOINTS wait.
    """
    if request.endpoint not in account_requirements.GATED_ENDPOINTS or not session.get("user_id"):
        return None
    if not account_requirements.is_current(session):
        try:
            metadata = get_supabase_service().get_user_metadata(session.get("access_token"))
            account_requirements.record(session, metadata)
        except Exception:
            # Never a lock-out: if the account can't be read, carry on and
            # ask at the next login.
            logger.warning("Could not check the account's details.", exc_info=True)
            account_requirements.record_unknown(session)
    if account_requirements.pending(session):
        return redirect(url_for("main.complete_account", next=request.full_path.rstrip("?")))
    return None
logger = logging.getLogger(__name__)

# Per-message cap, in characters. Gemini calls bill (and take longer)
# roughly in proportion to input size, so this bounds both the cost and the
# latency risk of one oversized message, on top of the per-minute rate
# limit below.
#
# 4000 is deliberately in the range mainstream AI chat products settled on
# for a single turn (ChatGPT's free tier enforced ~4096 characters for
# years) rather than the 1000 first suggested: 1000 characters is roughly
# 150 words, and this app's whole job is tenants describing a situation --
# pasting two paragraphs out of an eviction notice or a lease clause blows
# past 1000 without anyone abusing anything. This is a one-line change if
# a tighter cap turns out to be wanted.
#
# chat.html reads this same constant (passed into the template) for the
# textarea's maxlength and its live character counter, so the number lives
# in exactly one place; the client-side cap is only a nicer typing
# experience, and the check in chat_message() below is the one that holds.
MAX_MESSAGE_LENGTH = 4000

# Matches the sidebar's rename <input maxlength="120"> -- the client-side
# cap is just a nicer typing experience; this is the one that actually
# holds, since the client-side value is trivial to bypass.
MAX_CONVERSATION_TITLE_LENGTH = 120

# How long a requested account deletion sits cancellable before the
# database's scheduled purge actually removes it. 30 days is the window
# Google, Discord and most consumer products settled on: long enough that
# someone who deletes in frustration, or has their account taken over, has
# a realistic chance to come back and undo it. The number is duplicated in
# exactly one other place -- the purge_after value written into
# account_deletion_requests -- and that row stores an absolute timestamp,
# so changing this never moves a deadline someone was already shown.
ACCOUNT_DELETION_GRACE_PERIOD_DAYS = 30


def get_supabase_service() -> SupabaseService:
    """Fetch the shared service object that app.py stored on the Flask app."""
    return current_app.config["SUPABASE_SERVICE"]


def get_ai_service() -> AIService:
    """Fetch the shared AI service object that app.py stored on the Flask app."""
    return current_app.config["AI_SERVICE"]


def get_user_scoped_client():
    """Build an RLS-scoped Supabase client from the session's access token.

    Returns None if there is no token or the token is no longer valid, so
    callers can send the visitor back to login instead of hitting Supabase
    with a request that RLS will just reject anyway.
    """
    access_token = session.get("access_token")
    if not access_token:
        return None

    try:
        return get_supabase_service().build_user_scoped_client(access_token)
    except Exception:
        logger.exception("Failed to build user-scoped Supabase client.")
        return None


@main_bp.route("/favicon.ico")
@limiter.exempt
def favicon():
    """The ST mark as an SVG icon. Browsers request /favicon.ico on every
    new visit; without this each one logged a 404 (2026-09-29 sweep).
    Chrome, Firefox and Safari all honor image/svg+xml here."""
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        '<rect width="32" height="32" rx="8" fill="#1c5d8c"/>'
        '<text x="16" y="21" font-family="Arial,Helvetica,sans-serif" font-size="13" font-weight="700" '
        f'fill="#ffffff" text-anchor="middle">{branding.LOGO_MONOGRAM}</text></svg>'
    )
    response = make_response(svg)
    response.headers["Content-Type"] = "image/svg+xml"
    response.headers["Cache-Control"] = "public, max-age=604800"
    return response


# One budget for the lookup at both of its URLs. Each lookup costs several
# calls to the city's APIs, so "/" and "/building" must not be two separate
# 30-a-minute allowances. HEAD counts too (Flask runs the whole view for
# it, API calls included). Only an actual lookup counts: opening the front
# page with no address calls nothing, and counting it would let a shared
# connection (a library, a tenant meeting) lock everyone out of the front
# door. Both from the 2026-09-30 review.
def _no_lookup_requested() -> bool:
    return not any((request.args.get(name) or "").strip() for name in ("address", "street", "zip", "borough"))


_building_lookup_limit = limiter.shared_limit(
    "30 per minute",
    scope="building_lookup",
    methods=["GET", "HEAD"],
    exempt_when=_no_lookup_requested,
)


@main_bp.route("/", methods=["GET", "POST"])
@_building_lookup_limit
def home():
    """The front door is the building lookup, not a signup form.

    It needs no account and it's the part of the site a general chatbot
    can't do, so a first-time visitor sees real value before being asked
    for an email address. /building keeps working (shared lookup links
    use it), and signup moved to /signup.

    A POST here can only come from a signup form rendered before the move,
    left open in a tab. 307 keeps the method and body, so it still works
    (and is still rate limited, at /signup).
    """
    if request.method == "POST":
        return redirect(url_for("main.signup"), code=307)
    if (request.args.get("address") or "").strip():
        # Shared links from before the street search became the default.
        return _render_building_lookup()
    return _render_area_lookup()


@main_bp.route("/area")
@_building_lookup_limit
def area_lookup():
    """Public: a street and borough -> representatives, community board,
    what the street is like, and its buildings (area_service.py)."""
    return _render_area_lookup()


def _find_place(street, borough, zip_code, cross):
    """("zip", code), ("borough", name), ("neighborhood", [matches]), or None
    when this is a street search (place_search.py)."""
    if request.args.get("as") == "street" or cross:
        return None
    if not street:
        if zip_code:
            return "zip", zip_code
        try:
            return ("borough", area_service.borough_from(borough)) if borough else None
        except area_service.InvalidArea:
            return None
    place = place_search.read_place(street)
    if place:
        # "Bronx" with 10457 in the ZIP box is that ZIP code.
        return ("zip", zip_code) if place[0] == "borough" and zip_code else place
    typed = street_suggestions.read_street_search(street)
    if typed.number:
        return None
    try:
        chosen = area_service.borough_from(borough) if borough else typed.borough
    except area_service.InvalidArea:
        chosen = None
    found = place_search.find_neighborhoods(street, chosen)
    return ("neighborhood", found) if found else None


def _render_area_lookup():
    street = (request.args.get("street") or "").strip()[: area_service.MAX_STREET_LENGTH]
    borough = (request.args.get("borough") or "").strip()
    zip_code = (request.args.get("zip") or "").strip()[:5]
    cross = (request.args.get("cross") or "").strip()[: area_service.MAX_STREET_LENGTH]
    report = None
    error = error_title = None
    narrow_error = False
    suggestions = []
    suggestions_title = None
    status = 200
    building_address = None
    zip_note = None
    zip_choices = []
    boards = None
    as_street = None

    place = _find_place(street, borough, zip_code, cross)
    if place:
        # Not a street: a ZIP code, a neighborhood or a whole borough.
        kind, value = place
        try:
            client = getattr(get_supabase_service(), "client", None)
            if kind == "borough":
                borough, boards = value, place_search.borough_boards(value)
            elif kind == "zip":
                report = place_search.lookup_zip(value, client=client)
            elif len(value) > 1:
                suggestions = [street_suggestions.Suggestion(n.name.upper(), n.borough) for n in value]
                suggestions_title = _("Which borough?")
            else:
                as_street = value[0].name
                try:
                    report = place_search.lookup_neighborhood(value[0], area_service.clean_zip(zip_code), client=client)
                except (area_service.InvalidArea, area_service.ZipNotOnStreet):
                    report = place_search.lookup_neighborhood(value[0], client=client)
                    zip_note = _("ZIP code %(zip)s isn't in %(place)s, so this shows the whole neighborhood.", zip=zip_code, place=value[0].name)
            if report:
                borough = report.borough
        except area_service.InvalidArea as exc:
            error_title, error, status = _("Check your search"), str(exc), 400
        except place_search.ZipNotFound:
            error_title = _("We couldn't find that ZIP code")
            error = _("Check the number, or search by street or neighborhood instead.")
            status = 404
        except building_service.LookupUnavailable:
            logger.warning("Place lookup unavailable for a request.", exc_info=True)
            error_title = _("The city's data service didn't respond")
            error = _("This is usually brief. Please try again in a minute.")
            status = 503
        except Exception:
            logger.exception("Unexpected failure in place lookup.")
            error_title = _("Something went wrong")
            error = _("We couldn't complete that lookup. Please try again.")
            status = 500
    elif not street and "street" in request.args:
        error_title, error, status = _("Check your search"), _("Enter a street, neighborhood, ZIP code or borough."), 400

    # A whole address typed into the street box ("231 Echo Pl Apt 3B,
    # Bronx, NY 10457") is read for its street, borough and ZIP
    # (street_suggestions.read_street_search). The menus win when set.
    typed = street_suggestions.read_street_search(street) if street and not place else None
    search_street = (typed.street if typed and typed.street else street)
    search_borough = borough or (typed.borough if typed else None) or ""
    typed_zip = None if zip_code else (typed.zip_code if typed else None)

    # Owner, 2026-11-01: "30 Rockefeller Plaza" with ZIP "1012" must never
    # be a dead end. A ZIP that isn't a whole NYC ZIP code, or isn't on the
    # street, no longer stops the search: the whole street is shown with a
    # note and the street's nearest ZIP codes to choose from.
    box_zip = None
    zip_problem = None
    if zip_code:
        try:
            box_zip = area_service.clean_zip(zip_code)
        except area_service.InvalidArea:
            zip_problem = "partial"
    # No borough: a ZIP's first digits name one; otherwise the boroughs
    # that have this street (street_suggestions.in_any_borough).
    if typed and not search_borough:
        zip_digits = re.sub(r"\D", "", zip_code)
        search_borough = street_suggestions._ZIP_BOROUGHS.get(zip_digits[:3], "") if len(zip_digits) >= 3 else ""
    if typed and search_street and not search_borough:
        choices = street_suggestions.in_any_borough(search_street)
        if len(choices) == 1:
            search_borough = choices[0].borough
        elif choices:
            suggestions = choices
            suggestions_title = _("Which borough?")

    if typed and not suggestions:
        try:
            client = getattr(get_supabase_service(), "client", None)
            try:
                report = area_service.lookup(
                    search_street, search_borough, box_zip or typed_zip or None, cross or None, client=client,
                )
            except area_service.ZipNotOnStreet:
                # A ZIP that doesn't narrow this street: show the whole street instead.
                if box_zip:
                    zip_problem = "elsewhere"
                report = area_service.lookup(search_street, search_borough, None, cross or None, client=client)
            if zip_problem:
                place = area_service.display_street(report.street)
                if zip_problem == "partial":
                    zip_note = _("“%(zip)s” isn't a full NYC ZIP code, so this shows all of %(street)s.", zip=zip_code, street=place)
                else:
                    zip_note = _("No buildings on %(street)s are in ZIP code %(zip)s, so this shows the whole street.", zip=zip_code, street=place)
                zip_choices = street_suggestions.closest_zips(zip_code, report.zip_codes)
            if typed and typed.number:
                building_address = f"{typed.number} {area_service.display_street(report.street)}, {report.borough}"
        except area_service.InvalidArea as exc:
            error_title, error, status = _("Check your search"), str(exc), 400
            narrow_error = bool(zip_code)
        except area_service.StreetNotFound as exc:
            error_title = _("We couldn't find that street")
            error = _("Check the spelling and the borough. Try the full name, like Echo Place.")
            status = 404
            # Links the tenant can tap, never a redirect. Computed inside
            # this (already counted) request; tapping one is a new lookup.
            suggestions = street_suggestions.for_street(search_street, area_service.borough_from(search_borough), exc.returned)
            # "Fordham" with Brooklyn still picked from the last search.
            elsewhere = [street_suggestions.Suggestion(n.name.upper(), n.borough, other_borough=True)
                         for n in ([] if request.args.get("as") == "street" else place_search.find_neighborhoods(street))]
            suggestions = elsewhere + [s for s in suggestions if s.label not in {e.label for e in elsewhere}]
            if not suggestions and not borough:
                # The borough came from the address or ZIP; it may be the slip.
                suggestions = [s for s in street_suggestions.in_any_borough(search_street)
                               if s.borough != area_service.borough_from(search_borough)]
        except area_service.CrossStreetNotFound:
            error_title = _("Those streets don't seem to meet")
            error = _("Check the cross street, or try your ZIP code instead.")
            status, narrow_error = 404, True
        except building_service.LookupUnavailable:
            logger.warning("Area lookup unavailable for a request.", exc_info=True)
            error_title = _("The city's data service didn't respond")
            error = _("This is usually brief. Please try again in a minute.")
            status = 503
        except Exception:
            logger.exception("Unexpected failure in area lookup.")
            error_title = _("Something went wrong")
            error = _("We couldn't complete that lookup. Please try again.")
            status = 500

    try:
        borough_value = area_service.borough_from(search_borough) if search_borough else ""
    except area_service.InvalidArea:
        borough_value = ""

    return render_template(
        "area.html",
        street=street,
        borough=borough_value,
        zip_code=zip_code,
        cross=cross,
        boroughs=list(area_service.BOROUGHS),
        report=report,
        error=error,
        error_title=error_title,
        narrow_error=narrow_error,
        suggestions=suggestions,
        suggestions_title=suggestions_title,
        link_zip=box_zip,
        zip_note=zip_note,
        zip_choices=zip_choices,
        building_address=building_address,
        boards=boards,
        as_street=as_street,
        office_titles=area_service.OFFICE_TITLES,
        display_street=area_service.display_street,
        max_street_length=area_service.MAX_STREET_LENGTH,
        chat_prompt=area_service.chat_prompt(report) if report else "",
        chat_title=report.label[:80] if report else "",
        logged_in=bool(session.get("user_id")),
    ), status


@main_bp.route("/resources")
def resources():
    """Public, read-only: official places to get help, by borough."""
    try:
        borough = area_service.borough_from(request.args.get("borough")) if request.args.get("borough") else None
    except area_service.InvalidArea:
        borough = None
    board = None
    cd = (request.args.get("cd") or "").strip()
    if borough and re.fullmatch(r"[1-5]\d{2}", cd) and cd[0] == area_service.BOROUGHS[borough][3]:
        board = area_service.community_boards().get(cd)
    return render_template(
        "resources.html",
        boroughs=list(area_service.BOROUGHS),
        borough=borough,
        board=board,
        courts=resources_data.courts_for(borough),
        help_resources=i18n.translated(branding.HELP_RESOURCES, keys={"detail"}, original=True),
        report_links=resources_data.REPORT_LINKS,
        logged_in=bool(session.get("user_id")),
    )


@main_bp.route("/signup", methods=["GET", "POST"])
@limiter.limit("10 per minute", methods=["POST"])
def signup():
    """Show the signup page and create a new account on form submission."""
    today = date.today()
    form_limits = {
        "dob_max": profile_service.latest_allowed_birthday(today).isoformat(),
        "dob_min": f"{today.year - profile_service.MAX_AGE}-01-01",
        "min_age": profile_service.MIN_AGE,
    }
    if request.method == "POST":
        supabase_service = get_supabase_service()
        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")
        # Echoed back into the form on any error so nothing has to be
        # retyped -- except the password, which is never echoed.
        entered = {
            "email": email,
            "date_of_birth": request.form.get("date_of_birth", ""),
        }

        def retry():
            return render_template("signup.html", form=entered, **form_limits)

        if not email or not password:
            flash(_("Please provide both email and password."), "error")
            return retry()

        try:
            profile = profile_service.validate("", "", entered["date_of_birth"], today=today)
        except profile_service.ProfileError as exc:
            flash(_(str(exc)), "error")
            return retry()

        if not password_safety.meets_rules(password):
            flash(i18n.with_original(password_safety.RULE_MESSAGE), "error")
            return retry()

        # Checked against public breach corpora (see password_safety.py).
        # Fails open by design: an unreachable API must never stop someone
        # making an account.
        if password_safety.is_breached(password):
            flash(i18n.with_original(password_safety.MESSAGE), "error")
            return retry()

        try:
            # Ask Supabase to create the account. sign_up() returns False
            # instead of raising when the email is already registered, since
            # Supabase itself won't always tell us that directly (see the
            # docstring in supabase_service.py) -- either way, we must not
            # tell the visitor to "check your email" for an account that
            # already exists and never got a new confirmation email.
            # The confirmation email's link lands on /login, where the
            # confirmed tenant can sign in, rather than on Supabase's Site
            # URL (the site root, which is now the building lookup). The
            # URL must also be in Supabase's Redirect URLs allowlist.
            created = supabase_service.sign_up(
                email=email,
                password=password,
                email_redirect_to=url_for("main.login", _external=True),
                # Encrypted before it leaves this process; None (store
                # nothing) when encryption isn't configured.
                metadata=profile_service.to_metadata(profile),
            )
            if not created:
                return render_template("signup.html", existing_account_email=email, form=entered, **form_limits)

            flash(
                _("Sign-up successful. Please confirm your email, then log in."),
                "success",
            )
            return redirect(url_for("main.login"))
        except Exception as exc:
            logger.warning("Sign-up request failed (%s).", type(exc).__name__)
            flash(_("Sign-up failed. Check your details and try again shortly."), "error")
            return retry()

    return render_template("signup.html", form={}, **form_limits)


@main_bp.route("/login", methods=["GET", "POST"])
@limiter.limit("10 per minute", methods=["POST"])
def login():
    """Show the login page and create a browser session after authentication.

    Failed attempts are also tracked per-caller (see login_lockout.py): ten
    wrong passwords in a row locks that caller out of this route for an
    hour, doubling on each further lockout, on top of the per-minute rate
    limit above -- the rate limit alone resets every minute, which slows a
    scripted attack but doesn't stop one from just running slowly.
    """
    if request.method == "POST":
        supabase_service = get_supabase_service()
        lockout_key = rate_limit_key()
        wait_seconds = seconds_until_unlocked(lockout_key)
        if wait_seconds > 0:
            flash(
                _("Too many failed login attempts. Try again in %(wait)s.", wait=format_duration(wait_seconds)),
                "error",
            )
            return render_template("login.html")

        email = request.form.get("email", "").strip()
        password = request.form.get("password", "")

        if not email or not password:
            flash(_("Please provide both email and password."), "error")
            return render_template("login.html")

        try:
            auth_response = supabase_service.sign_in(email=email, password=password)
            # Supabase still accepts a password set under the old rule and
            # the client library doesn't pass on its warning, so the typed
            # password is checked here; a weak one must be replaced before
            # any signed-in page opens (_require_new_password).
            weak_password = not password_safety.meets_rules(password)
            if email_codes.is_on(getattr(auth_response.user, "user_metadata", None)):
                return _begin_code_step(supabase_service, auth_response, weak_password)
            _start_session(auth_response)
            record_success(lockout_key)
            return _continue_after_sign_in(weak_password)
        except Exception as exc:
            record_failure(lockout_key)
            logger.warning("Login request failed (%s).", type(exc).__name__)
            flash(
                _("Login failed. Check your email and password, and confirm your email if needed."),
                "error",
            )

    return render_template("login.html")


def _begin_code_step(supabase_service, auth_response, weak_password: bool):
    """A correct password on an account with emailed codes on: send the code, stay signed out.

    Nothing from the password sign-in is kept except who it was for: no
    user_id, no tokens. Its Supabase session is ended so those tokens can't
    be used either. The lockout streak is not cleared here; only a correct
    code does that.
    """
    _forget_identity()
    email = auth_response.user.email
    try:
        supabase_service.end_session(auth_response.session.access_token)
    except Exception as exc:
        logger.warning("Could not end the password session before the code step (%s).", type(exc).__name__)
    try:
        supabase_service.send_sign_in_code(email)
    except Exception as exc:
        logger.warning("Could not send a sign-in code (%s).", type(exc).__name__)
        session.pop(email_codes.SIGN_IN_KEY, None)
        flash(_("We couldn't send your sign-in code. Please try again in a minute."), "error")
        return render_template("login.html")
    now = time.time()
    session[email_codes.SIGN_IN_KEY] = {
        "email": email, "user_id": str(auth_response.user.id), "at": now, "sent_at": now, "weak": weak_password,
    }
    return redirect(url_for("main.sign_in_code"))


def _seconds(count: int) -> str:
    return _("1 second") if count == 1 else _("%(count)s seconds", count=count)


@main_bp.route("/login/code", methods=["GET", "POST"])
@limiter.limit("10 per minute", methods=["POST"])
def sign_in_code():
    """The second step of sign-in for accounts that turned emailed codes on.

    Reached only with a pending step in the session (set by login() after
    a correct password). The tenant is signed in only by the session that
    verifying the code returns. Wrong codes count toward the same lockout
    as wrong passwords, under the same key.
    """
    pending = session.get(email_codes.SIGN_IN_KEY)
    if not email_codes.is_open(pending) or not pending.get("email"):
        if pending is not None or request.method == "POST":
            flash(_("That sign-in timed out. Please log in again."), "error")
        session.pop(email_codes.SIGN_IN_KEY, None)
        return redirect(url_for("main.login"))

    def page():
        return render_template(
            "login_code.html", email=pending["email"],
            resend_wait=email_codes.seconds_until_resend(pending.get("sent_at")),
        )

    if request.method == "GET":
        return page()

    supabase_service = get_supabase_service()
    lockout_key = rate_limit_key()
    wait_seconds = seconds_until_unlocked(lockout_key)
    if wait_seconds > 0:
        flash(_("Too many failed login attempts. Try again in %(wait)s.", wait=format_duration(wait_seconds)), "error")
        return page()

    if request.form.get("action") == "resend":
        wait = email_codes.seconds_until_resend(pending.get("sent_at"))
        if wait:
            flash(_("You can send a new code in %(wait)s.", wait=_seconds(wait)), "error")
            return page()
        try:
            supabase_service.send_sign_in_code(pending["email"])
        except Exception as exc:
            logger.warning("Could not resend a sign-in code (%s).", type(exc).__name__)
            flash(_("We couldn't send a new code. Please try again in a minute."), "error")
            return page()
        pending = dict(pending, sent_at=time.time())
        session[email_codes.SIGN_IN_KEY] = pending
        flash(_("We sent a new code. The earlier one no longer works."), "success")
        return page()

    code = email_codes.clean_code(request.form.get("code"))
    if not code:
        flash(_("Enter the %(digits)s-digit code from your email.", digits=email_codes.CODE_LENGTH), "error")
        return page()

    try:
        auth_response = supabase_service.verify_sign_in_code(pending["email"], code)
        if str(auth_response.user.id) != str(pending.get("user_id")):
            raise ValueError("the code's session is for a different account")
        session.pop(email_codes.SIGN_IN_KEY, None)
        _start_session(auth_response)
    except Exception as exc:
        _forget_identity()
        session[email_codes.SIGN_IN_KEY] = pending
        record_failure(lockout_key)
        logger.warning("Sign-in code check failed (%s).", type(exc).__name__)
        wait_seconds = seconds_until_unlocked(lockout_key)
        if wait_seconds > 0:
            flash(_("Too many failed login attempts. Try again in %(wait)s.", wait=format_duration(wait_seconds)), "error")
        else:
            flash(_("That code didn't work. Check it, or send a new one."), "error")
        return page()
    record_success(lockout_key)
    return _continue_after_sign_in(bool(pending.get("weak")))


@main_bp.route("/account/password", methods=["GET", "POST"])
@limiter.limit("10 per minute", methods=["POST"])
def change_password():
    """Where a tenant whose password no longer meets the rule sets a new one.

    Reached from sign-in (see _require_new_password). There is no skip:
    the only ways off this page are a compliant password or logging out.
    """
    if not session.get("user_id"):
        return redirect(url_for("main.login"))
    next_url = _safe_next(request.values.get("next"))
    if not session.get(PASSWORD_CHANGE_KEY):
        return redirect(next_url)
    if request.method == "GET":
        return render_template("password_required.html", next_url=next_url)

    new_password = request.form.get("password", "")
    confirm_password = request.form.get("confirm_password", "")
    problem = None
    if not new_password or new_password != confirm_password:
        problem = _("Passwords do not match.")
    elif not password_safety.meets_rules(new_password):
        problem = i18n.with_original(password_safety.RULE_MESSAGE)
    elif password_safety.is_breached(new_password):
        problem = i18n.with_original(password_safety.MESSAGE)
    if problem:
        flash(problem, "error")
        return render_template("password_required.html", next_url=next_url), 400

    access_token = session.get("access_token")
    refresh_token = session.get("refresh_token")
    if not access_token or not refresh_token:
        session.clear()
        flash(_("Your session expired. Please log in again."), "error")
        return redirect(url_for("main.login"))
    try:
        get_supabase_service().update_account(
            access_token=access_token, refresh_token=refresh_token, password=new_password)
    except Exception as exc:
        logger.warning("Required password change failed (%s).", type(exc).__name__)
        flash(_("We couldn't save your new password. Please try again."), "error")
        return render_template("password_required.html", next_url=next_url), 503
    session.pop(PASSWORD_CHANGE_KEY, None)
    flash(_("Password updated."), "success")
    return redirect(next_url)


@main_bp.route("/forgot-password", methods=["GET", "POST"])
@limiter.limit("5 per minute", methods=["POST"])
def forgot_password():
    """Collect an email and ask Supabase to send it a password-reset link.

    The tight rate limit here isn't just abuse-of-this-app protection: this
    route makes Supabase send an email to whatever address is submitted, so
    with no limit at all it doubles as a free tool for spamming an
    arbitrary inbox with reset-password emails, or for brute-forcing
    Supabase's own outbound email quota.
    """

    if request.method == "POST":
        email = request.form.get("email", "").strip()

        if not email:
            flash(_("Please enter your email."), "error")
            return render_template("forgot_password.html")

        try:
            get_supabase_service().send_password_reset_email(
                email=email,
                redirect_to=url_for("main.reset_password", _external=True),
            )
        except Exception:
            # Deliberately swallowed: whether Supabase is unreachable, the
            # email doesn't exist, or anything else goes wrong, the visitor
            # sees the same message either way -- see the docstring on
            # send_password_reset_email for why this must not reveal
            # whether an account exists for this address. Real failures
            # (e.g. Supabase misconfigured) still land in the server logs.
            logger.exception("Failed to send password reset email.")

        flash(
            _("If an account exists for that email, we've sent a link to reset your password."),
            "success",
        )
        return redirect(url_for("main.login"))

    return render_template("forgot_password.html")


@main_bp.route("/reset-password", methods=["GET", "POST"])
@limiter.limit("10 per minute", methods=["POST"])
def reset_password():
    """Set a new password from the recovery link Supabase emailed the user.

    Supabase puts the recovery access/refresh tokens in the URL *fragment*
    (#access_token=...&refresh_token=...&type=recovery), which browsers
    never send to the server -- so reset_password.html reads them with
    JavaScript and copies them into hidden form fields before this route
    ever sees them. There is no logged-in session at this point (the
    visitor followed an emailed link), so this can't use session tokens
    the way settings.html's update_account does -- these tokens *are* the
    only proof of identity here, which is exactly how Supabase's recovery
    flow is designed to work.
    """

    if request.method == "POST":
        access_token = request.form.get("access_token", "")
        refresh_token = request.form.get("refresh_token", "")
        new_password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not access_token or not refresh_token:
            flash(_("This reset link is invalid or has expired. Request a new one below."), "error")
            return redirect(url_for("main.forgot_password"))

        # A typo must not cost the tenant their reset link: the tokens came
        # from the URL fragment, which the page has already cleared, so they
        # are handed back to the re-rendered form.
        def retry():
            response = make_response(render_template(
                "reset_password.html", access_token=access_token, refresh_token=refresh_token))
            response.headers["Cache-Control"] = "no-store"  # the page now carries the tokens
            return response

        if not new_password or new_password != confirm_password:
            flash(_("Passwords do not match."), "error")
            return retry()

        if not password_safety.meets_rules(new_password):
            flash(i18n.with_original(password_safety.RULE_MESSAGE), "error")
            return retry()

        # Checked against public breach corpora (see password_safety.py).
        # Fails open by design: an unreachable API must never stop someone
        # making an account.
        if password_safety.is_breached(new_password):
            flash(i18n.with_original(password_safety.MESSAGE), "error")
            return retry()

        try:
            get_supabase_service().update_account(
                access_token=access_token,
                refresh_token=refresh_token,
                password=new_password,
            )
            flash(_("Your password has been reset. Please log in."), "success")
            return redirect(url_for("main.login"))
        except Exception:
            logger.exception("Failed to reset password.")
            flash(
                _("Could not reset your password. The link may have expired -- request a new one."),
                "error",
            )
            return redirect(url_for("main.forgot_password"))

    return render_template("reset_password.html")


@main_bp.route("/chat")
def chat():
    """Render the chat page: a conversation list plus the selected conversation."""
    if not session.get("user_id"):
        return redirect(url_for("main.login"))

    user_client = get_user_scoped_client()
    if not user_client:
        session.clear()
        flash(_("Your session expired. Please log in again."), "error")
        return redirect(url_for("main.login"))

    supabase_service = get_supabase_service()
    conversations = supabase_service.list_conversations(user_client, archived=False)
    archived_conversations = supabase_service.list_conversations(user_client, archived=True)
    conversation_id = request.args.get("conversation_id")
    messages = []

    if conversation_id:
        try:
            supabase_service.ensure_conversation_for_user(user_client, conversation_id, session["user_id"])
            messages = supabase_service.fetch_messages_for_conversation(user_client, conversation_id)
            # Only the assistant's turns are Markdown. A tenant who types
            # "**" means "**", and rendering their own text as markup
            # would also widen the injection surface for no benefit.
            for message in messages:
                if message.get("role") == "assistant":
                    content = message.get("content") or ""
                    if citation_guard.has_markers(content):
                        # Replies stored before markers were resolved
                        # (2026-09-30): the passages they named are gone.
                        content = citation_guard.strip_citations(content)
                        message["content"] = content
                    message["content_html"] = render_markdown(content)
        except ValueError:
            flash(_("That conversation could not be found."), "error")
            conversation_id = None

    if conversation_id and messages and get_ai_service().is_ready():
        active = next(
            (c for c in conversations + archived_conversations if c.get("id") == conversation_id), None
        )
        _name_older_conversation(supabase_service, user_client, active, session["user_id"], messages)

    return render_template(
        "chat.html",
        user_email=session["user_email"],
        ai_ready=get_ai_service().is_ready(),
        conversations=conversations,
        archived_conversations=archived_conversations,
        active_conversation_id=conversation_id,
        messages=messages,
        community_posts=[] if conversation_id else community_routes.posts_for_chat(user_client),
        max_message_length=MAX_MESSAGE_LENGTH,
        form_ready_message=form_service.READY_MESSAGE,
        form_ready_html=render_markdown(form_service.READY_MESSAGE),
        situation_options=case_context.OPTIONS,
        situation_labels=i18n.translated(case_context.LABELS),
        situation_choice_labels=i18n.translated(case_context.CHOICE_LABELS),
        situation_limits=case_context.TEXT_LIMITS,
        situation_summary_labels=list(i18n.translated(case_context.SUMMARY_LABELS).items()),
        situation_defaults=case_context.defaults(),
        situation_language_codes=case_context.LANGUAGE_CODES,
    )


@main_bp.route("/conversations", methods=["POST"])
@limiter.limit("20 per minute")
def create_conversation():
    """Create a new named conversation and jump straight into it."""
    if not session.get("user_id"):
        return redirect(url_for("main.login"))

    user_client = get_user_scoped_client()
    if not user_client:
        session.clear()
        flash(_("Your session expired. Please log in again."), "error")
        return redirect(url_for("main.login"))

    title = request.form.get("title", "").strip()[:MAX_CONVERSATION_TITLE_LENGTH] or conversation_titles.DEFAULT_TITLE
    supabase_service = get_supabase_service()

    # An empty conversation may hold an unsent draft in another tab.
    # Only the explicit Delete action should remove a tenant's chats.

    try:
        conversation_id = supabase_service.create_conversation(user_client, session["user_id"], title)
        return redirect(url_for("main.chat", conversation_id=conversation_id))
    except Exception:
        logger.exception("Failed to create conversation.")
        flash(_("Could not start a new conversation. Please try again."), "error")
        return redirect(url_for("main.chat"))


@main_bp.route("/conversations/<conversation_id>/archive", methods=["POST"])
def archive_conversation(conversation_id):
    """Soft-hide a conversation from the main sidebar list without deleting it."""

    if not session.get("user_id"):
        return redirect(url_for("main.login"))

    user_client = get_user_scoped_client()
    if not user_client:
        session.clear()
        flash(_("Your session expired. Please log in again."), "error")
        return redirect(url_for("main.login"))

    try:
        get_supabase_service().set_conversation_archived(
            user_client, conversation_id, session["user_id"], archived=True
        )
        flash(_("Conversation archived."), "success")
    except ValueError:
        flash(_("That conversation could not be found."), "error")
    except Exception:
        logger.exception("Failed to archive conversation.")
        flash(_("Could not archive that conversation. Please try again."), "error")

    return redirect(url_for("main.chat"))


@main_bp.route("/conversations/<conversation_id>/summary.pdf", methods=["POST"])
@limiter.limit("6 per hour; 20 per day")
def conversation_summary_pdf(conversation_id):
    """A printable summary of one chat (chat_summary.py), built for this
    request and never stored. POST because each one is a model call."""
    if not session.get("user_id"):
        return redirect(url_for("main.login"))
    user_client = get_user_scoped_client()
    if not user_client:
        session.clear()
        flash(_("Your session expired. Please log in again."), "error")
        return redirect(url_for("main.login"))
    back = redirect(url_for("main.chat", conversation_id=conversation_id))
    supabase_service = get_supabase_service()
    try:
        supabase_service.ensure_conversation_for_user(user_client, conversation_id, session["user_id"])
        messages = supabase_service.fetch_messages_for_conversation(user_client, conversation_id)
        title = supabase_service.get_conversation_title(user_client, conversation_id, session["user_id"])
    except ValueError:
        flash(_("That conversation could not be found."), "error")
        return redirect(url_for("main.chat"))
    except Exception:
        logger.exception("Could not load a conversation for its summary.")
        flash(_("Could not make a summary right now. Please try again."), "error")
        return back
    if not chat_summary.has_reply(messages):
        flash(_("There's nothing to summarize yet. Ask a question first."), "error")
        return back

    code, language = chat_summary.summary_language(i18n.current())
    conversation = chat_summary.transcript(messages)
    try:
        raw = get_ai_service().summarize_chat(conversation, chat_summary.instruction(language))
    except RuntimeError:
        raw = ""
    summary = chat_summary.parse(raw, conversation)
    if summary is None:
        flash(_("Could not make a summary right now. Please try again."), "error")
        return back

    # Headings follow the summary's language; the bundled font has no
    # Chinese letters, so Chinese pages get an English summary for now.
    with force_locale(code):
        made_on = format_date(date.today(), format="long")
        pdf = chat_summary.render(
            summary,
            chat_summary.sources(messages),
            i18n.translated(branding.HELP_RESOURCES, keys={"detail"}),
            title=conversation_titles.clean(title or "") or _("Your conversation"),
            made_on=made_on,
        )
    response = make_response(pdf)
    response.headers["Content-Type"] = "application/pdf"
    response.headers["Content-Disposition"] = f'attachment; filename="sidekick-tidbit-summary-{date.today().isoformat()}.pdf"'
    response.headers["Cache-Control"] = "no-store"
    return response


@main_bp.route("/conversations/<conversation_id>/unarchive", methods=["POST"])
def unarchive_conversation(conversation_id):
    """Move a conversation back into the main sidebar list."""

    if not session.get("user_id"):
        return redirect(url_for("main.login"))

    user_client = get_user_scoped_client()
    if not user_client:
        session.clear()
        flash(_("Your session expired. Please log in again."), "error")
        return redirect(url_for("main.login"))

    try:
        get_supabase_service().set_conversation_archived(
            user_client, conversation_id, session["user_id"], archived=False
        )
        flash(_("Conversation restored."), "success")
    except ValueError:
        flash(_("That conversation could not be found."), "error")
    except Exception:
        logger.exception("Failed to unarchive conversation.")
        flash(_("Could not restore that conversation. Please try again."), "error")

    return redirect(url_for("main.chat"))


@main_bp.route("/conversations/<conversation_id>/rename", methods=["POST"])
@limiter.limit("20 per minute")
def rename_conversation(conversation_id):
    """Rename a conversation. Otherwise a chat started as "New conversation"
    is named from its first message (_name_new_conversation)."""

    if not session.get("user_id"):
        return redirect(url_for("main.login"))

    user_client = get_user_scoped_client()
    if not user_client:
        session.clear()
        flash(_("Your session expired. Please log in again."), "error")
        return redirect(url_for("main.login"))

    title = request.form.get("title", "").strip()[:MAX_CONVERSATION_TITLE_LENGTH]

    if not title:
        # The conversation being renamed is presumably still right there in
        # the sidebar, so send the visitor back into it to retry rather
        # than dropping them out to the plain chat list.
        flash(_("Conversation name cannot be empty."), "error")
        return redirect(url_for("main.chat", conversation_id=conversation_id))

    try:
        get_supabase_service().rename_conversation(user_client, conversation_id, session["user_id"], title)
        return redirect(url_for("main.chat", conversation_id=conversation_id))
    except ValueError:
        # Unlike the blank-title case above, the conversation itself is
        # what's missing here -- redirecting back into conversation_id
        # would just make /chat's own lookup immediately repeat this same
        # flash. Land on the plain chat list instead, matching
        # archive/unarchive/delete's error handling.
        flash(_("That conversation could not be found."), "error")
    except Exception:
        logger.exception("Failed to rename conversation.")
        flash(_("Could not rename that conversation. Please try again."), "error")

    return redirect(url_for("main.chat"))


@main_bp.route("/conversations/<conversation_id>/delete", methods=["POST"])
def delete_conversation(conversation_id):
    """Permanently delete a conversation and its messages. Cannot be undone."""

    if not session.get("user_id"):
        return redirect(url_for("main.login"))

    user_client = get_user_scoped_client()
    if not user_client:
        session.clear()
        flash(_("Your session expired. Please log in again."), "error")
        return redirect(url_for("main.login"))

    try:
        get_supabase_service().delete_conversation(user_client, conversation_id, session["user_id"])
        flash(_("Conversation deleted."), "success")
    except ValueError:
        flash(_("That conversation could not be found."), "error")
    except Exception:
        logger.exception("Failed to delete conversation.")
        flash(_("Could not delete that conversation. Please try again."), "error")

    # If the conversation that was just deleted was the active one, this
    # redirect (with no conversation_id) naturally lands back on the
    # greeting/empty state instead of a dead link.
    return redirect(url_for("main.chat"))


def _ground_reply(user_client, question, history, context=None):
    """Retrieve law, ask for a grounded answer, and check what comes back.

    A generator: it yields the name of each step as that step starts
    ("sources" only when a search really runs, then "writing") and returns
    (reply, source_chips). Every step except the model call itself
    is wrapped, because this whole subsystem is optional and a tenant
    asking about heat should never see an error because a vector index was
    not built. The model call is deliberately NOT wrapped: chat_message()
    already maps its ValueError/RuntimeError to the right status codes, and
    swallowing them here would only spend a second API call to fail again.

    The guard runs in REPORT mode by default: it records every violation
    and changes nothing. A guard that silently rejects good replies makes
    the assistant say less than it knows and nobody notices, so the
    false-rejection rate gets measured from these logs BEFORE
    LEGAL_GUARD_MODE is set to "enforce".
    """
    ai_service_instance = get_ai_service()
    if context is not None:
        history = [{"role": "system", "content": case_context.instructions(context)}, *history]

    passages = []
    try:
        if retrieval_service.is_enabled():
            yield "sources"
            retriever = retrieval_service.RetrievalService(
                supabase_client=user_client,
                gemini_client=getattr(ai_service_instance, "client", None),
            )
            passages = retriever.search(case_context.retrieval_query(question, context or {}))
    except Exception:
        logger.exception("Legal retrieval failed; answering without sources.")
        passages = []

    yield "writing"
    if not passages:
        # Either grounding is off, or nothing cleared the relevance floor.
        # An uncited answer is the honest outcome, not a failure. Markers
        # the history taught the model to write would point at nothing.
        return citation_guard.strip_citations(ai_service_instance.generate_reply(history)), []

    try:
        sources_block = retrieval_service.format_for_prompt(passages)
    except Exception:
        logger.exception("Could not format retrieved sources; answering without them.")
        return citation_guard.strip_citations(ai_service_instance.generate_reply(history)), []

    reply = ai_service_instance.generate_reply(
        [{"role": "system", "content": sources_block}, *history]
    )

    try:
        result = citation_guard.check(reply, passages, user_message=question)
    except Exception:
        # A guard CRASH is not a guard violation: it means nothing was
        # verified, so nothing has earned a citation. Strip them in both
        # modes. Report mode's promise is not to act on violations, and
        # this is not one.
        logger.exception("Citation guard crashed; sending the reply without citations.")
        return citation_guard.strip_citations(reply), []

    if not result.ok:
        logger.warning(
            "citation_guard: %d violation(s) [%s] mode=%s",
            len(result.violations),
            ", ".join(sorted(result.kinds)),
            _guard_mode().value,
        )
        for violation in result.violations:
            # Kind and marker only. violation.detail quotes the reply (a
            # quote, a number, a statute name), and a reply can repeat what
            # the tenant wrote; it must not reach the server logs.
            logger.warning("citation_guard: %s at %s", violation.kind, violation.marker or "-")
            usage_metrics.record("guard_violation", violation.kind)

        if _guard_mode() == citation_guard.GuardMode.ENFORCE:
            # The prose may still be useful; the authority it claimed is
            # what it has not earned.
            return citation_guard.strip_citations(reply), []

    try:
        sources = citation_guard.render_sources(passages, result)
    except Exception:
        logger.exception("Could not render citation chips; sending the reply without them.")
        sources = []
    try:
        return citation_guard.resolve_markers(reply, passages), sources
    except Exception:
        logger.exception("Could not resolve citation markers; sending the reply without them.")
        return citation_guard.strip_citations(reply), sources


def _guard_mode():
    raw = os.environ.get("LEGAL_GUARD_MODE", "").strip().lower()
    return (
        citation_guard.GuardMode.ENFORCE
        if raw == citation_guard.GuardMode.ENFORCE.value
        else citation_guard.GuardMode.REPORT
    )


def _title_for(first_message, reply):
    """A title for an opening exchange, or "" (conversation_titles.py has the rules)."""
    title = ""
    try:
        title = conversation_titles.clean(get_ai_service().generate_title(first_message, reply or ""))
    except Exception:  # noqa: BLE001 -- fall back to the keyword title
        logger.warning("Title model unavailable; using a keyword title.")
    return title or conversation_titles.from_keywords(first_message)


def _name_new_conversation(supabase_service, user_client, conversation_id, user_id, history, reply):
    """Rename a conversation still called "New conversation" after its first reply.

    Returns the new title, or None when nothing changed. Best-effort by
    design: any failure here is logged and the chat reply goes out
    untouched.
    """
    try:
        user_messages = [m for m in history if m.get("role") == "user"]
        if len(user_messages) != 1:
            return None
        current = supabase_service.get_conversation_title(user_client, conversation_id, user_id)
        if not conversation_titles.is_default(current):
            return None
        title = _title_for(user_messages[0].get("content") or "", reply)
        if not title:
            return None
        supabase_service.rename_conversation(user_client, conversation_id, user_id, title)
        return title
    except Exception:  # noqa: BLE001 -- naming must never fail the chat
        logger.warning("Could not name a new conversation.", exc_info=True)
        return None


def _name_older_conversation(supabase_service, user_client, conversation, user_id, messages):
    """Chats started before auto-naming existed are named when next opened.

    Only the open conversation, only if it still has the default title and
    has a message from the tenant. Updates `conversation` in place so the
    sidebar shows the new title on this same page load.
    """
    try:
        if not conversation or not conversation_titles.is_default(conversation.get("title")):
            return
        first = next((m for m in messages if m.get("role") == "user"), None)
        if not first:
            return
        reply = next((m.get("content") or "" for m in messages if m.get("role") == "assistant"), "")
        title = _title_for(first.get("content") or "", reply)
        if title:
            supabase_service.rename_conversation(user_client, conversation["id"], user_id, title)
            conversation["title"] = title
    except Exception:  # noqa: BLE001 -- naming must never break the page
        logger.warning("Could not name an older conversation.", exc_info=True)


@main_bp.route("/chat/message", methods=["POST"])
@limiter.limit("20 per minute; 300 per day")
def chat_message():
    """Persist a user message, generate an AI reply from the stored history, and persist that too.

    Answers with one JSON body, or, for a page that asks for it, with the
    steps as they happen (_step_lines)."""
    if not session.get("user_id"):
        return jsonify({"error": _("Please log in first.")}), 401

    user_client = get_user_scoped_client()
    if not user_client:
        session.clear()
        return jsonify({"error": _("Your session expired. Please log in again.")}), 401

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        payload = {}
    conversation_id = payload.get("conversation_id")
    content = payload.get("content")
    content = content.strip() if isinstance(content, str) else ""

    if not isinstance(conversation_id, str) or not conversation_id or not content:
        return jsonify({"error": _("A conversation and message are required.")}), 400

    if len(content) > MAX_MESSAGE_LENGTH:
        return jsonify(
            {"error": _("Message is too long (max %(limit)s characters).", limit=MAX_MESSAGE_LENGTH)}
        ), 400

    supabase_service = get_supabase_service()
    user_id = session["user_id"]

    try:
        supabase_service.ensure_conversation_for_user(user_client, conversation_id, user_id)
    except ValueError:
        return jsonify({"error": _("Conversation not found.")}), 404
    except Exception:
        logger.exception("Could not check the conversation before sending.")
        return jsonify({"error": _("Could not open this conversation right now. Please try again.")}), 503

    steps = _answer_message(supabase_service, user_client, conversation_id, user_id, content,
                            resend=payload.get("resend") is True)
    if request.accept_mimetypes.best != STEPS_MIMETYPE:
        while True:
            try:
                next(steps)
            except StopIteration as finished:
                body, status = finished.value
                return jsonify(body), status
    return current_app.response_class(
        stream_with_context(_step_lines(steps)), mimetype=STEPS_MIMETYPE,
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


STEPS_MIMETYPE = "application/x-ndjson"


def _step_lines(steps):
    """The reply as lines of JSON: {"step": ...} as each step starts, then one
    {"status": ..., "body": ...}. The reply is never sent in pieces: it is
    only true once it has been checked and saved.

    If the tenant presses Stop or leaves, the lines go nowhere but the work
    carries on, so a reply that was already being written is still saved."""
    import usage_routes

    listening = True
    while True:
        try:
            step = next(steps)
        except StopIteration as finished:
            body, status = finished.value
            break
        if listening:
            try:
                yield json.dumps({"step": step}) + "\n"
            except GeneratorExit:
                listening = False
    usage_routes.count_reply(status, body)
    if listening:
        yield json.dumps({"status": status, "body": body}) + "\n"


def _reply_body(reply, sources=()):
    return {"reply": reply, "reply_html": render_markdown(reply), "sources": list(sources)}


def _is_answered(messages, content):
    """Whether these messages end with a reply to this very message."""
    return [m.get("role") for m in messages[-2:]] == ["user", "assistant"] and messages[-2].get("content") == content


def _latest_messages(supabase_service, user_client, conversation_id):
    """The last two messages as stored now, oldest first; [] when that can't be read."""
    try:
        return supabase_service.latest_messages(user_client, conversation_id, 2)
    except Exception:  # noqa: BLE001 -- a check that can't run must not cost the tenant the reply
        logger.warning("Could not re-read the conversation before saving a reply.", exc_info=False)
        return []


def _answer_message(supabase_service, user_client, conversation_id, user_id, content, resend=False):
    """Save the message, write the reply, check it and save it. A generator of
    step names (see _ground_reply) that returns (body, HTTP status)."""
    try:
        context = supabase_service.get_case_context(user_client, conversation_id)["context"]
        history = supabase_service.fetch_messages_for_conversation(user_client, conversation_id)
        if resend and _is_answered(history[-2:], content):
            # Stopped or timed out, but the reply was saved after all.
            return _reply_body(history[-1]["content"]), 200
        # A failed model call leaves a saved, unanswered tenant turn. Reuse
        # it on retry, including after a page reload, rather than repeating
        # it in the transcript and in the model's input.
        retrying = bool(history and history[-1].get("role") == "user"
                        and history[-1].get("content") == content)
        if not retrying:
            supabase_service.insert_message(user_client, {
                "conversation_id": conversation_id,
                "user_id": user_id,
                "role": "user",
                "content": content,
            })
            history.append({"role": "user", "content": content})
        reply, sources = yield from _ground_reply(
            user_client,
            content,
            [{"role": message["role"], "content": message["content"]} for message in history],
            context=context,
        )

        # The tenant may have pressed Stop, or sent again, while this was
        # being written. Never answer a message twice or out of turn.
        latest = _latest_messages(supabase_service, user_client, conversation_id)
        if _is_answered(latest, content):
            return _reply_body(latest[-1]["content"]), 200
        if latest and (latest[-1].get("role"), latest[-1].get("content")) != ("user", content):
            return {"error": _("You sent another message while this reply was being written.")}, 409

        # The intake hand-off: the assistant answers with the RA-81 JSON
        # once the tenant has confirmed everything (ai_service.py). It is
        # checked here, not trusted: a form missing something DHCR needs is
        # never produced -- the tenant is asked for it instead.
        intake_data = form_service.parse_intake(reply)
        if intake_data is not None and intake_data.get("form", "RA-81") != "RA-81":
            # A different requested form must never silently become RA-81.
            reply = (
                "I can fill in RA-81 here, but I can't generate that other form. "
                "Let's confirm which form fits your situation first. "
                "You can find the official forms on [HCR's forms page]"
                "(https://hcr.ny.gov/tenant-owner-forms)."
            )
            sources = []
            intake_data = None
        if intake_data is not None:
            intake = form_service.normalize_intake(intake_data)
            missing = form_service.missing_fields(intake)
            if missing:
                reply = form_service.missing_message(missing)
                sources = []
            else:
                draft_id = supabase_service.create_form_draft(user_client, conversation_id, user_id, form_review.canonical(intake_data))
                usage_metrics.record("ra81", "draft_started")
                review_url = url_for("main.review_form", conversation_id=conversation_id, draft_id=draft_id)
                reply = _("Your RA-81 draft is ready to review. [Review and confirm your form](%(url)s). Check every field before downloading. Nothing has been filed.", url=review_url)
                sources = []

        try:
            supabase_service.insert_message(user_client, {
                "conversation_id": conversation_id,
                "user_id": user_id,
                "role": "assistant",
                "content": reply,
            })
        except Exception:
            # Seen 2026-11-08: the conversation was deleted in another tab
            # while the reply was being written, and the insert was refused.
            # That's "not found", not an AI outage.
            try:
                supabase_service.ensure_conversation_for_user(user_client, conversation_id, user_id)
            except ValueError:
                return {"error": _("This conversation was deleted.")}, 404
            raise

        body = _reply_body(reply, sources)
        if intake_data is None:
            body["feedback"] = feedback.offer(
                sum(1 for m in history if m.get("role") == "user"),
                content,
                asked_recently=bool(request.cookies.get(feedback.COOKIE)),
            )
        title = _name_new_conversation(supabase_service, user_client, conversation_id, user_id, history, reply)
        if title:
            body["title"] = title
        return body, 200

    except ValueError:
        return {"error": _("No valid messages were provided.")}, 400
    except RuntimeError:
        return {"error": _("The assistant is unavailable right now. Please try again later.")}, 503
    except Exception:
        logger.exception("Failed to generate AI response.")
        return {"error": _("The AI service is currently unavailable. Please try again shortly.")}, 500


@main_bp.route("/feedback", methods=["POST"])
@limiter.limit("10 per day")
def submit_feedback():
    """The chat's feedback question (feedback.py): an answer, "not now" or "don't ask again"."""
    if not session.get("user_id"):
        return jsonify({"error": _("Please log in first.")}), 401
    payload = request.get_json(silent=True)
    try:
        args = feedback.submission(payload if isinstance(payload, dict) else {})
    except feedback.Invalid:
        return jsonify({"error": _("Choose an answer first.")}), 400
    if args is not None:
        user_client = get_user_scoped_client()
        if not user_client:
            return jsonify({"error": _("Your session expired. Please log in again.")}), 401
        try:
            user_client.rpc("submit_feedback", {**args, "p_language": i18n.current()[:10]}).execute()
        except Exception:
            logger.warning("Could not save feedback.", exc_info=False)
            return jsonify({"error": _("We couldn't save that just now. Please try again later.")}), 503
    response = jsonify({"ok": True})
    response.set_cookie(
        feedback.COOKIE, "1", max_age=feedback.SNOOZE_DAYS[payload["action"]] * 24 * 3600,
        httponly=True, samesite="Lax", secure=bool(current_app.config.get("SESSION_COOKIE_SECURE")),
    )
    return response


@main_bp.route("/building")
@_building_lookup_limit
def building_lookup():
    """Public: what the City of New York already knows about a building.

    Deliberately reachable without logging in. This is the first thing on
    the site that a general chatbot cannot do, so it is the front door --
    a tenant should see real value before being asked for an email address.

    GET with the address in the query string on purpose: the result is a
    shareable link ("look up our building"), and the lookup changes no
    state. The address is a building, not a person; the optional apartment
    is the most personal thing here, and it is never stored.

    Every failure renders this same page with a plain-language message.
    The city's API having a bad afternoon must not look like this site
    being broken -- but the status code still tells the truth (503 when
    the city's service is down), so monitoring can.
    """
    return _render_building_lookup()


def _shown_instead(report):
    """For a result on the right street but a different number: what was
    asked for, what is shown, and where the street's other buildings are."""
    match = report.match if report else None
    if not match or not match.requested:
        return None
    street = area_service.display_street(match.street)
    return {
        "requested": match.requested,
        "shown": f"{match.house_number} {street}",
        "street": street,
        "borough": match.borough if match.borough in area_service.BOROUGHS else None,
    }


def _render_building_lookup():
    address = (request.args.get("address") or "").strip()
    apt = (request.args.get("apt") or "").strip()
    report = None
    error = error_title = None
    suggestions = []
    status = 200

    if address:
        try:
            report = building_service.lookup(address, apt)
        except building_service.InvalidAddress as exc:
            error_title, error = _("Check the address"), str(exc)
            status = 400
        except building_service.AddressNotFound as exc:
            # Also where a result on a different street ends up: that
            # building is not shown; a corrected address is offered instead.
            suggestions = street_suggestions.for_address(exc.typed, exc.returned)
            error_title = _("We couldn't find that building")
            error = (
                _("No NYC building matched that address. Check the house number, "
                "and try adding the borough or ZIP code.")
            )
            status = 404
        except building_service.LookupUnavailable:
            logger.warning("Building lookup unavailable for a request.", exc_info=True)
            error_title = _("The city's data service didn't respond")
            error = _("This is usually brief. Please try again in a minute.")
            status = 503
        except Exception:
            logger.exception("Unexpected failure in building lookup.")
            error_title = _("Something went wrong")
            error = _("We couldn't complete that lookup. Please try again.")
            status = 500

    chip_links = _law_chip_links(report) if report else {}
    chat_prompt = building_service.chat_prompt(report) if report else ""
    chat_title = (report.match.label.split(",")[0].title() if report else "")[:80]

    return render_template(
        "building.html",
        address=address,
        apt=apt,
        report=report,
        suggestions=suggestions,
        shown_instead=_shown_instead(report),
        error=error,
        error_title=error_title,
        chat_prompt=chat_prompt,
        chat_title=chat_title,
        logged_in=bool(session.get("user_id")),
        max_address_length=building_service.MAX_ADDRESS_LENGTH,
        max_apartment_length=building_service.MAX_APARTMENT_LENGTH,
        max_per_class=60,
        hpd_clear_violations_url=building_service.HPD_CLEAR_VIOLATIONS_URL,
        dataset_url=building_service.HPD_VIOLATIONS_DATASET_URL,
        chip_links=chip_links,
    ), status


def _law_chip_links(report) -> dict[str, str]:
    """Chip label -> /law URL, for Admin Code sections the library holds.

    One batched query for the page (law_service.linkable_citations), and
    only unambiguous numbers are linked. Any failure means plain chips.
    """
    try:
        violations = list(report.apartment_violations or [])
        for _cls, _info, items in report.open_by_class():
            violations.extend(items)
        numbers = {}
        for v in violations:
            for label in v.citations or []:
                number = law_service.admin_code_number(label)
                if number:
                    numbers[label] = number
        if not numbers:
            return {}
        client = getattr(get_supabase_service(), "client", None)
        linkable = law_service.linkable_citations(client, numbers.values())
        return {
            label: url_for("main.law_section", citation=number)
            for label, number in numbers.items()
            if number in linkable
        }
    except Exception:
        # Links are a bonus on this page; the violations are the point.
        logger.exception("Could not build law links for a building page.")
        return {}


@main_bp.route("/law", strict_slashes=False)
@limiter.limit("60 per minute")
def law_index():
    """Public: every section the legal library holds, grouped by law.

    The way in to /law/<citation> for someone who doesn't have a link.
    "Go to a section" is a plain GET form (?section=27-2005), so it works
    without JavaScript; a number that isn't shaped like one comes back to
    this page with a message. Whether the library holds the number is the
    section page's answer to give.
    """
    wanted = (request.args.get("section") or "").strip()
    bad_section = False
    if wanted:
        tidy = wanted.lower()
        if not law_service.is_valid_citation(tidy):
            tidy = law_service.normalize_citation(tidy)
        if tidy:
            return redirect(url_for("main.law_section", citation=tidy))
        bad_section = True
    status = 400 if bad_section else 200
    groups: list = []
    error = None
    try:
        groups = law_service.get_index(getattr(get_supabase_service(), "client", None))
    except law_service.LawUnavailable:
        logger.warning("Legal library unavailable for /law.", exc_info=True)
        error = _("unavailable")
        status = 503
    jurisdictions = [
        (label, [g for g in groups if g.jurisdiction == code])
        for code, label in law_service.JURISDICTION_NAMES.items()
    ]
    return render_template(
        "law_index.html",
        jurisdictions=[(label, laws) for label, laws in jurisdictions if laws],
        total=sum(len(g.entries) for g in groups),
        error=error,
        bad_section=bad_section,
        wanted=wanted[:40],
        is_valid_citation=law_service.is_valid_citation,
        logged_in=bool(session.get("user_id")),
        alp_url=law_service.ALP_CODE_LIBRARY_URL,
        nys_laws_url=law_service.NYS_LAWS_URL,
    ), status


@main_bp.route("/law/<citation>")
@limiter.limit("60 per minute")
def law_section(citation):
    """Public: one section of NYC or NY State law, verbatim, from the official publisher.

    Reachable without logging in, like /building: a citation has to open
    for anyone it is shown to. The text is exactly what American Legal
    Publishing publishes (loaded by tools/corpus), with its amendment
    history, the date we last checked it against the official code, and a
    link to the official page. A section that has left the code is still
    shown, with a notice, because old citations point at it.
    """
    if not law_service.is_valid_citation(citation):
        tidy = law_service.normalize_citation(citation)
        if tidy:
            return redirect(url_for("main.law_section", citation=tidy), code=301)
        abort(404)
    status = 200
    sections: list = []
    error = None
    try:
        sections = law_service.get_sections(getattr(get_supabase_service(), "client", None), citation)
    except law_service.LawUnavailable:
        logger.warning("Legal library unavailable for /law/%s.", citation, exc_info=True)
        error = _("unavailable")
        status = 503
    if not sections and not error:
        error = _("not_found")
        status = 404
    return render_template(
        "law.html",
        citation=citation,
        sections=sections,
        error=error,
        logged_in=bool(session.get("user_id")),
        alp_url=law_service.ALP_CODE_LIBRARY_URL,
        nys_laws_url=law_service.NYS_LAWS_URL,
    ), status


@main_bp.route("/learn-more")
def learn_more():
    """Public support/info page: what this is, what it is not, where to get
    real help.

    Deliberately reachable without logging in. Someone deciding whether to
    trust this thing with their housing situation should be able to read
    what it does and does not claim to be *before* handing over an email
    address, and someone who has already been given bad news by it should
    be able to find a real lawyer without authenticating first.
    """

    return render_template(
        "learn_more.html",
        full_disclaimer_points=i18n.translated(branding.FULL_DISCLAIMER_POINTS, original=True),
        help_resources=i18n.translated(branding.HELP_RESOURCES, keys={"detail"}, original=True),
        logged_in=bool(session.get("user_id")),
    )


@main_bp.route("/account/complete", methods=["GET", "POST"])
@limiter.limit("10 per minute", methods=["POST"])
def complete_account():
    """Ask a signed-in tenant for what their account is missing.

    Shows every pending requirement (account_requirements.py) on one page
    and saves them in one metadata update, through the tenant's own
    session. Never a dead end: a failed save lets them continue and asks
    again next login, and optional requirements have "Remind me next time".
    """
    if not session.get("user_id"):
        return redirect(url_for("main.login"))
    next_url = _safe_next(request.values.get("next"))
    pending = account_requirements.pending(session)
    if not pending:
        return redirect(next_url)

    today = date.today()
    page = dict(
        requirements=pending,
        next_url=next_url,
        can_skip=not any(r.required for r in pending),
        dob_max=profile_service.latest_allowed_birthday(today).isoformat(),
        dob_min=f"{today.year - profile_service.MAX_AGE}-01-01",
        min_age=profile_service.MIN_AGE,
        form={},
    )
    if request.method == "GET":
        return render_template("account_complete.html", **page)

    if request.form.get("action") == "skip":
        optional = [r.key for r in pending if not r.required]
        account_requirements.skip(session, optional)
        return redirect(next_url if not account_requirements.pending(session) else url_for("main.complete_account", next=next_url))

    entered = {key: value for key, value in request.form.items() if key not in ("csrf_token", "action", "next")}
    metadata, updates, errors = {}, {}, []
    for requirement in pending:
        try:
            collected = requirement.collect(entered, today)
        except account_requirements.RequirementError as exc:
            errors.append(str(exc))
            continue
        metadata.update(collected.metadata)
        updates.update(collected.session_updates)
    if errors:
        for message in errors:
            flash(_(message), "error")
        page["form"] = entered
        return render_template("account_complete.html", **page), 400

    access_token = session.get("access_token")
    refresh_token = session.get("refresh_token")
    try:
        # The list was made at sign-in. Anything filled in since (Settings in
        # another tab) is left alone: saving over it would drop a saved name.
        current = get_supabase_service().get_user_metadata(access_token)
        if all(r.is_met(current) for r in pending):
            account_requirements.mark_met(session, [r.key for r in pending])
            return redirect(next_url)
        tokens = get_supabase_service().update_user_metadata(access_token, refresh_token, metadata)
    except Exception:
        logger.exception("Failed to save missing account details.")
        account_requirements.skip(session, [r.key for r in pending])
        flash(_("We couldn't save that just now. You can carry on, and we'll ask again next time you log in."), "error")
        return redirect(next_url)

    if tokens:
        session["access_token"], session["refresh_token"] = tokens
    session.update(updates)
    account_requirements.mark_met(session, [r.key for r in pending])
    flash(_("Thanks, you're all set."), "success")
    return redirect(next_url)


@main_bp.route("/settings")
def settings():
    """Show the settings page: appearance, account, data export, deletion."""

    if not session.get("user_id"):
        return redirect(url_for("main.login"))

    # A pending deletion swaps the "Delete account" control for a banner
    # with the exact date and a cancel button. Best-effort: if this lookup
    # fails the rest of Settings still renders, since every other section
    # on the page works fine without it.
    pending_deletion = None
    user_client = get_user_scoped_client()
    if user_client:
        try:
            pending_deletion = get_supabase_service().get_pending_account_deletion(
                user_client, session["user_id"]
            )
        except Exception:
            logger.exception("Failed to look up a pending account deletion.")

    # The saved name and date of birth, to pre-fill "Your details". Also
    # best-effort: an older account has none, and a failed read just
    # shows the empty form.
    profile = None
    profile_known = True
    # None means "couldn't tell": the section then offers no switch rather
    # than the wrong one.
    sign_in_codes_on = None
    try:
        metadata = get_supabase_service().get_user_metadata(session.get("access_token"))
        profile = profile_service.read_metadata(metadata)
        sign_in_codes_on = email_codes.is_on(metadata)
    except Exception:
        profile_known = False
        logger.warning("Could not read the account profile for Settings.", exc_info=True)

    code_change = session.get(email_codes.SETTINGS_KEY)
    if not email_codes.is_open(code_change):
        session.pop(email_codes.SETTINGS_KEY, None)
        code_change = None

    today = date.today()
    return render_template(
        "settings.html",
        user_email=session["user_email"],
        pending_deletion=pending_deletion,
        deletion_grace_period_days=ACCOUNT_DELETION_GRACE_PERIOD_DAYS,
        profile=profile or {},
        has_profile=bool(profile) or not profile_known,
        dob_max=profile_service.latest_allowed_birthday(today).isoformat(),
        dob_min=f"{today.year - profile_service.MAX_AGE}-01-01",
        sign_in_codes_on=sign_in_codes_on,
        sign_in_codes_available=email_codes.available(),
        sign_in_code_change=code_change,
        sign_in_code_resend_wait=email_codes.seconds_until_resend(code_change.get("sent_at")) if code_change else 0,
    )


def _settings_codes():
    return redirect(url_for("main.settings", _anchor="sign-in-codes"))


@main_bp.route("/settings/sign-in-codes", methods=["POST"])
@limiter.limit("10 per minute")
def request_sign_in_code_change():
    """Start turning emailed sign-in codes on or off: email a code to confirm it.

    Both directions need a code from the account's inbox, so someone at an
    unlocked screen can't quietly switch it off, and nobody switches it on
    for an inbox they can't read (which would lock them out).
    """
    if not session.get("user_id"):
        return redirect(url_for("main.login"))
    turn = request.form.get("turn")
    if turn not in ("on", "off"):
        return _settings_codes()
    if turn == "on" and not email_codes.available():
        # Not offered yet (email_codes.available); nothing is sent.
        return _settings_codes()
    current = session.get(email_codes.SETTINGS_KEY)
    wait = email_codes.seconds_until_resend(current.get("sent_at")) if email_codes.is_open(current) else 0
    if wait:
        flash(_("You can send a new code in %(wait)s.", wait=_seconds(wait)), "error")
        return _settings_codes()
    try:
        get_supabase_service().send_sign_in_code(session["user_email"])
    except Exception as exc:
        logger.warning("Could not send a code for a sign-in codes change (%s).", type(exc).__name__)
        flash(_("We couldn't send a code. Please try again in a minute."), "error")
        return _settings_codes()
    now = time.time()
    session[email_codes.SETTINGS_KEY] = {"enable": turn == "on", "at": now, "sent_at": now, "tries": 0}
    flash(_("We emailed a code to %(email)s. Enter it below to finish.", email=session["user_email"]), "success")
    return _settings_codes()


@main_bp.route("/settings/sign-in-codes/confirm", methods=["POST"])
@limiter.limit("10 per minute")
def confirm_sign_in_code_change():
    """Finish turning emailed sign-in codes on or off with the emailed code."""
    if not session.get("user_id"):
        return redirect(url_for("main.login"))
    change = session.get(email_codes.SETTINGS_KEY)
    if request.form.get("action") == "cancel":
        session.pop(email_codes.SETTINGS_KEY, None)
        return _settings_codes()
    if not email_codes.is_open(change):
        session.pop(email_codes.SETTINGS_KEY, None)
        flash(_("That code timed out. Please start again."), "error")
        return _settings_codes()
    code = email_codes.clean_code(request.form.get("code"))
    if not code:
        flash(_("Enter the %(digits)s-digit code from your email.", digits=email_codes.CODE_LENGTH), "error")
        return _settings_codes()

    supabase_service = get_supabase_service()
    try:
        auth_response = supabase_service.verify_sign_in_code(session["user_email"], code)
        if str(auth_response.user.id) != str(session["user_id"]):
            raise ValueError("the code's session is for a different account")
        access_token = auth_response.session.access_token
        refresh_token = auth_response.session.refresh_token
    except Exception as exc:
        logger.warning("Code check for a sign-in codes change failed (%s).", type(exc).__name__)
        tries = int(change.get("tries") or 0) + 1
        if tries >= email_codes.MAX_SETTINGS_ATTEMPTS:
            session.pop(email_codes.SETTINGS_KEY, None)
            flash(_("Too many wrong codes. Please start again."), "error")
        else:
            session[email_codes.SETTINGS_KEY] = dict(change, tries=tries)
            flash(_("That code didn't work. Check it, or send a new one."), "error")
        return _settings_codes()

    # The code's own session is this same tenant, freshly proven: keep it.
    session["access_token"], session["refresh_token"] = access_token, refresh_token
    session.pop(email_codes.SETTINGS_KEY, None)
    enable = bool(change.get("enable"))
    try:
        tokens = supabase_service.update_user_metadata(access_token, refresh_token, {email_codes.METADATA_KEY: enable})
    except Exception as exc:
        logger.warning("Could not save a sign-in codes change (%s).", type(exc).__name__)
        flash(_("We couldn't save that just now. Please try again."), "error")
        return _settings_codes()
    if tokens:
        session["access_token"], session["refresh_token"] = tokens
    flash(
        _("Sign-in codes are on. We'll email you a code each time you log in." if enable
        else "Sign-in codes are off."),
        "success",
    )
    return _settings_codes()


@main_bp.route("/settings/profile", methods=["POST"])
@limiter.limit("10 per minute")
def update_profile():
    """Save the signed-in user's name and date of birth (encrypted).

    The name is optional; the date of birth isn't. Same rules and same
    encrypted envelope as sign-up (profile_service); with no
    encryption key configured nothing is saved.
    """
    if not session.get("user_id"):
        return redirect(url_for("main.login"))

    access_token = session.get("access_token")
    refresh_token = session.get("refresh_token")
    if not access_token or not refresh_token:
        session.clear()
        flash(_("Your session expired. Please log in again."), "error")
        return redirect(url_for("main.login"))

    try:
        profile = profile_service.validate(
            request.form.get("first_name", ""),
            request.form.get("last_name", ""),
            request.form.get("date_of_birth", ""),
        )
    except profile_service.ProfileError as exc:
        flash(_(str(exc)), "error")
        return redirect(url_for("main.settings") + "#profile")

    if not (profile.first_name or profile.last_name) and request.form.get("name_shown") != "1":
        # The form had no name to show: either there is none, or it couldn't
        # be read. Blank boxes only remove a name the tenant could see.
        try:
            saved = profile_service.read_metadata(get_supabase_service().get_user_metadata(access_token)) or {}
        except Exception:
            logger.warning("Could not check for a saved name before saving the profile.", exc_info=True)
            flash(_("Your details couldn't be saved. Please try again."), "error")
            return redirect(url_for("main.settings") + "#profile")
        profile = profile_service.Profile(saved.get("first_name", ""), saved.get("last_name", ""), profile.date_of_birth)

    metadata = profile_service.to_metadata(profile)
    if metadata is None:
        flash(_("Your details can't be saved right now. Please try again later."), "error")
        return redirect(url_for("main.settings") + "#profile")

    try:
        tokens = get_supabase_service().update_user_metadata(access_token, refresh_token, metadata)
        if tokens:
            session["access_token"], session["refresh_token"] = tokens
        account_requirements.mark_met(session, [account_requirements.PROFILE.key])
        flash(_("Saved."), "success")
    except Exception:
        logger.exception("Failed to save the account profile.")
        flash(_("Your details couldn't be saved. Please try again."), "error")
    return redirect(url_for("main.settings") + "#profile")


@main_bp.route("/settings/account/delete", methods=["POST"])
@limiter.limit("5 per minute")
def request_account_deletion():
    """Schedule the signed-in account for deletion after a grace period.

    Deliberately gated behind two separate confirmations, both re-checked
    here rather than trusted from the page: an acknowledgement checkbox,
    and the user typing their own email address. Client-side confirmation
    is a UX nicety that a crafted POST skips entirely -- and "your account
    and every conversation in it are gone" is not a thing to do on a single
    unverified request.

    Nothing is deleted at this point. The account stays fully usable for
    the whole grace period, which is what makes the cancel route below a
    real undo rather than a formality.
    """

    if not session.get("user_id"):
        return redirect(url_for("main.login"))

    user_client = get_user_scoped_client()
    if not user_client:
        session.clear()
        flash(_("Your session expired. Please log in again."), "error")
        return redirect(url_for("main.login"))

    acknowledged = request.form.get("confirm_understood") == "yes"
    typed_email = request.form.get("confirm_email", "").strip().lower()
    account_email = (session.get("user_email") or "").strip().lower()

    if not acknowledged:
        flash(_("Tick the confirmation box to schedule your account for deletion."), "error")
        return redirect(url_for("main.settings"))

    if not typed_email or typed_email != account_email:
        flash(_("The email you typed does not match this account. Nothing was deleted."), "error")
        return redirect(url_for("main.settings"))

    try:
        get_supabase_service().request_account_deletion(
            user_client, session["user_id"], ACCOUNT_DELETION_GRACE_PERIOD_DAYS
        )
        flash(
            _("Your account is scheduled for deletion in %(days)s days. "
              "You can cancel any time before then from this page.", days=ACCOUNT_DELETION_GRACE_PERIOD_DAYS),
            "success",
        )
    except Exception:
        logger.exception("Failed to schedule an account deletion.")
        flash(_("Could not schedule your account for deletion. Please try again."), "error")

    return redirect(url_for("main.settings"))


@main_bp.route("/settings/account/delete/cancel", methods=["POST"])
@limiter.limit("10 per minute")
def cancel_account_deletion():
    """Cancel a pending account deletion.

    No confirmation gate on this one on purpose -- the risky direction is
    scheduling a deletion, not stopping one, so cancelling should be a
    single click.
    """

    if not session.get("user_id"):
        return redirect(url_for("main.login"))

    user_client = get_user_scoped_client()
    if not user_client:
        session.clear()
        flash(_("Your session expired. Please log in again."), "error")
        return redirect(url_for("main.login"))

    try:
        cancelled = get_supabase_service().cancel_account_deletion(
            user_client, session["user_id"]
        )
        if cancelled:
            flash(_("Your account is no longer scheduled for deletion."), "success")
        else:
            flash(_("There was no pending deletion to cancel."), "error")
    except Exception:
        logger.exception("Failed to cancel an account deletion.")
        flash(_("Could not cancel the deletion. Please try again."), "error")

    return redirect(url_for("main.settings"))


@main_bp.route("/settings/account", methods=["POST"])
@limiter.limit("10 per minute")
def update_account():
    """Update the signed-in user's email and/or password via Supabase auth."""

    if not session.get("user_id"):
        return redirect(url_for("main.login"))

    access_token = session.get("access_token")
    refresh_token = session.get("refresh_token")
    if not access_token or not refresh_token:
        session.clear()
        flash(_("Your session expired. Please log in again."), "error")
        return redirect(url_for("main.login"))

    new_email = request.form.get("email", "").strip()
    new_password = request.form.get("password", "")
    confirm_password = request.form.get("confirm_password", "")

    if not new_email and not new_password:
        flash(_("Enter a new email and/or password to update your account."), "error")
        return redirect(url_for("main.settings"))

    if new_password and new_password != confirm_password:
        flash(_("New password and confirmation do not match."), "error")
        return redirect(url_for("main.settings"))

    if new_password and not password_safety.meets_rules(new_password):
        flash(i18n.with_original(password_safety.RULE_MESSAGE), "error")
        return redirect(url_for("main.settings"))

    # Checked against public breach corpora (see password_safety.py).
    # Fails open by design: an unreachable API must never stop someone
    # changing their password.
    if new_password and password_safety.is_breached(new_password):
        flash(i18n.with_original(password_safety.MESSAGE), "error")
        return redirect(url_for("main.settings"))

    try:
        get_supabase_service().update_account(
            access_token=access_token,
            refresh_token=refresh_token,
            email=new_email or None,
            password=new_password or None,
        )
        if new_email:
            flash(_("Check %(email)s for a confirmation link before the new email takes effect.", email=new_email), "success")
        if new_password:
            flash(_("Password updated."), "success")
    except Exception as exc:
        logger.warning("Account update failed (%s).", type(exc).__name__)
        flash(_("Could not update account. Check your details and try again shortly."), "error")

    return redirect(url_for("main.settings"))


@main_bp.route("/settings/download-logs")
def download_chat_history():
    """Export every conversation the signed-in user has as a Markdown file."""

    if not session.get("user_id"):
        return redirect(url_for("main.login"))

    user_client = get_user_scoped_client()
    if not user_client:
        session.clear()
        flash(_("Your session expired. Please log in again."), "error")
        return redirect(url_for("main.login"))

    conversations = get_supabase_service().fetch_all_conversations_with_messages(user_client)
    content = _render_conversations_as_markdown(conversations)

    response = current_app.response_class(content, mimetype="text/markdown")
    slug = "-".join(branding.PRODUCT_NAME.lower().split())
    response.headers["Content-Disposition"] = f"attachment; filename={slug}-chat-history.md"
    return response


def _render_conversations_as_markdown(conversations: list[dict]) -> str:
    """Turn a list of conversations (each with a "messages" list) into one Markdown document."""

    lines = [f"# {branding.PRODUCT_NAME} -- Chat History Export", ""]

    if not conversations:
        lines.append("_No conversations yet._")

    for conversation in conversations:
        lines.append(f"## {conversation.get('title') or 'Untitled conversation'}")
        lines.append(f"_Conversation ID: {conversation['id']} -- created {conversation.get('created_at', 'unknown')}_")
        lines.append("")
        if conversation.get("situation"):
            lines.extend(["### Your data for this chat", json.dumps(conversation["situation"], ensure_ascii=False, indent=2), ""])
        if conversation.get("form_drafts"):
            lines.extend(["### Form drafts", json.dumps(conversation["form_drafts"], ensure_ascii=False, indent=2), ""])
        for message in conversation.get("messages", []):
            speaker = "You" if message.get("role") == "user" else "Assistant"
            content = message.get("content", "") or ""
            if speaker == "Assistant" and citation_guard.has_markers(content):
                # Same as the chat page: replies stored before markers were
                # resolved carry "[S5]"s that point at nothing any more.
                content = citation_guard.strip_citations(content)
            lines.append(f"**{speaker}:** {content}")
            lines.append("")
        lines.append("---")
        lines.append("")

    return "\n".join(lines)


@main_bp.route("/logout", methods=["POST"])
def logout():
    """Clear the browser session and return the user to the login page.

    POST-only (and so CSRF-protected, like every other state-changing
    route) rather than a plain GET link -- a GET version could be forced
    on a signed-in visitor by any page that embeds e.g. <img
    src="/logout">, since browsers send GET requests for those without
    asking. Logging someone out uninvited doesn't expose or change any
    data, but there's no reason to leave a request forgery hole open once
    the fix is just a <form> instead of an <a>.
    """
    session.clear()
    return redirect(url_for("main.login"))


import case_routes
case_routes.register(main_bp)

import usage_routes
usage_routes.register(main_bp)

import community_routes
community_routes.register(main_bp)

i18n.register(main_bp)
