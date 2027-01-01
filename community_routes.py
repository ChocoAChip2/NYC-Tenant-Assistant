"""The Community page's addresses (community.py has the rules and the why).

Everything here is a 404 unless COMMUNITY_ENABLED is on. Posting goes
type -> check screen -> Post; the age is checked on each step, from the
account itself, never from the browser or the session.
"""

import functools
import logging
import uuid
from datetime import date

from flask import abort, flash, make_response, redirect, render_template, request, session, url_for

import account_requirements
import area_service
import community
import i18n
import profile_service
from i18n import gettext as _
from rate_limit import limiter

logger = logging.getLogger(__name__)


def register(bp) -> None:
    from routes import get_supabase_service, get_user_scoped_client

    @bp.app_context_processor
    def _community_for_templates():
        return {"community_enabled": community.is_enabled()}

    def page(view):
        """404 while the setting is off; never indexed or kept by a shared cache."""
        @functools.wraps(view)
        def wrapped(*args, **kwargs):
            if not community.is_enabled():
                abort(404)
            response = make_response(view(*args, **kwargs))
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
            response.headers["Cache-Control"] = "private, no-store"
            return response
        return wrapped

    def public_client():
        return getattr(get_supabase_service(), "client", None)

    def read(call):
        """Signed in, read as the account (that is how "mine" is known). An
        expired sign-in still reads, as anyone can."""
        client = get_user_scoped_client() if session.get("user_id") else None
        if client is not None:
            try:
                return call(client)
            except community.NotFound:
                raise
            except community.CommunityUnavailable:
                logger.info("Community: signed-in read failed; reading as a visitor.")
        return call(public_client())

    def show(view, status=200, **values):
        return render_template(
            "community.html", view=view, logged_in=bool(session.get("user_id")),
            boroughs=list(area_service.BOROUGHS), topics=i18n.translated(community.TOPICS),
            kinds=i18n.translated(community.KINDS), limits=community, day=community.day, **values,
        ), status

    def cannot_post():
        """Why this visitor can't post: "login", "age", "unavailable", a
        redirect to finish the account, or None when they can."""
        if not session.get("user_id"):
            return "login"
        try:
            metadata = get_supabase_service().get_user_metadata(session.get("access_token"))
        except Exception:  # noqa: BLE001 -- no age, no posting
            logger.warning("Community: couldn't read the account's age.")
            return "unavailable"
        profile = profile_service.read_metadata(metadata)
        try:
            born = date.fromisoformat((profile or {}).get("date_of_birth") or "")
        except ValueError:
            account_requirements.record(session, metadata)
            if account_requirements.pending(session):
                return redirect(url_for("main.complete_account", next=url_for("main.community")))
            return "unavailable"
        return None if profile_service.age_on(born, date.today()) >= community.MIN_POSTING_AGE else "age"

    def refusal(reason):
        """The page (or redirect) for a visitor who can't post."""
        if not isinstance(reason, str):
            return reason
        return show("blocked", {"login": 401, "age": 403}.get(reason, 503), reason=reason)

    def save(call):
        """(result, None) or (None, (message, status)) for anything that writes."""
        client = get_user_scoped_client()
        if client is None:
            return None, (_("Please log in again."), 401)
        try:
            return call(client), None
        except community.NotFound:
            return None, (_("That post is no longer here."), 404)
        except community.TooMany:
            return None, (_("You've reached today's limit. Try again tomorrow."), 429)
        except community.SignInAgain:
            return None, (_("Please log in again."), 401)
        except community.CommunityUnavailable:
            logger.warning("Community: a save failed.")
            return None, (_("That didn't save. Please try again."), 503)

    def page_number():
        try:
            return min(max(int(request.args.get("page", 1)), 1), 500)
        except ValueError:
            return 1

    @bp.route("/community", endpoint="community")
    @limiter.limit("60 per minute")
    @page
    def listing():
        number = page_number()
        try:
            data = read(lambda client: community.latest(client, offset=(number - 1) * community.PAGE_SIZE))
        except community.CommunityUnavailable:
            return show("down", 503)
        return show("list", posts=data["posts"], total=data.get("total") or 0, page=number,
                    more=number * community.PAGE_SIZE < (data.get("total") or 0))

    @bp.route("/community/ask", methods=["GET", "POST"], endpoint="community_ask")
    @limiter.limit("60 per minute")
    @limiter.limit("60 per hour", methods=["POST"])
    @page
    def ask():
        """One page to write the question, then the check screen, then Post."""
        reason = cannot_post()
        if reason:
            return refusal(reason)
        if request.method == "GET":
            return show("ask", values={}, problem=None)
        values = community.clean_question(request.form, area_service.BOROUGHS)
        problem = community.question_problem(values)
        action = request.form.get("action")
        if problem or action == "edit":
            return show("ask", 400 if problem and action != "edit" else 200,
                        values=values, problem=None if action == "edit" else problem)
        if action != "post":
            return show("check", values=values, reply_to=None, problem=None, pieces={
                "question": community.find_personal(values["question"]),
                "details": community.find_personal(values["details"]),
            })
        post_id, failed = save(lambda client: community.ask(client, values))
        if failed:
            return show("ask", failed[1], values=values, problem=failed[0])
        flash(_("Your question is posted."), "success")
        return redirect(url_for("main.community_thread", post_id=post_id), code=303)

    def thread_page(post_id, status=200, values=None, problem=None):
        try:
            post = read(lambda client: community.thread(client, post_id))
        except community.NotFound:
            abort(404)
        except community.CommunityUnavailable:
            return show("down", 503)
        return show("thread", status, post=post, help=community.official_help(post["topic"], post["borough"]),
                    prompt=_(community.PROMPTS.get(post["topic"], community.PROMPTS["other"])),
                    values=values or {}, problem=problem)

    @bp.route("/community/<uuid:post_id>", endpoint="community_thread")
    @limiter.limit("60 per minute")
    @page
    def thread(post_id):
        return thread_page(str(post_id))

    @bp.route("/community/<uuid:post_id>/reply", methods=["POST"], endpoint="community_reply")
    @limiter.limit("30 per minute; 120 per hour")
    @page
    def reply(post_id):
        post_id = str(post_id)
        reason = cannot_post()
        if reason:
            return refusal(reason)
        try:
            post = read(lambda client: community.thread(client, post_id))
        except community.NotFound:
            abort(404)
        except community.CommunityUnavailable:
            return thread_page(post_id, 503)
        borough = post["borough"] if post["mine"] else request.form.get("borough")
        values = {"body": community.clean(request.form.get("body")),
                  "borough": borough if borough in area_service.BOROUGHS else ""}
        problem = community.reply_problem(values)
        action = request.form.get("action")
        if problem or action == "edit":
            return thread_page(post_id, 400 if problem and action != "edit" else 200, values,
                               None if action == "edit" else problem)
        if action != "post":
            return show("check", values=values, reply_to=post, problem=None,
                        pieces={"body": community.find_personal(values["body"])})
        _saved, failed = save(lambda client: community.reply(client, post_id, values))
        if failed and failed[1] == 404:
            abort(404)
        if failed:
            return thread_page(post_id, failed[1], values, failed[0])
        flash(_("Your reply is posted."), "success")
        return redirect(url_for("main.community_thread", post_id=post_id, _anchor="replies"), code=303)

    def target(post_id):
        """("post", id) or ("reply", id) from the form; the page it belongs to is post_id."""
        reply_id = request.form.get("reply", "")
        if not reply_id:
            return "post", str(post_id)
        try:
            return "reply", str(uuid.UUID(reply_id))
        except ValueError:
            abort(400)

    @bp.route("/community/<uuid:post_id>/delete", methods=["POST"], endpoint="community_delete")
    @limiter.limit("20 per minute")
    @page
    def delete(post_id):
        """The database deletes only what the signed-in account wrote."""
        if not session.get("user_id"):
            return refusal("login")
        kind, item_id = target(post_id)
        deleted, failed = save(lambda client: community.delete(client, kind, item_id))
        if failed:
            flash(failed[0], "error")
        elif not deleted:
            abort(404)
        else:
            flash(_("Deleted."), "success")
        if deleted and kind == "post":
            return redirect(url_for("main.community"), code=303)
        return redirect(url_for("main.community_thread", post_id=post_id), code=303)

    @bp.route("/community/<uuid:post_id>/report", methods=["POST"], endpoint="community_report")
    @limiter.limit("20 per minute")
    @page
    def report(post_id):
        """Recorded only: who checks reports is an open owner decision."""
        if not session.get("user_id"):
            return refusal("login")
        kind, item_id = target(post_id)
        _saved, failed = save(lambda client: community.report(client, kind, item_id))
        flash(failed[0] if failed else _("Your report is saved."), "error" if failed else "success")
        if failed and failed[1] == 404:
            return redirect(url_for("main.community"), code=303)
        return redirect(url_for("main.community_thread", post_id=post_id), code=303)


def posts_for_chat(client) -> list[dict]:
    """For the chat's start screen. Never in the way of the chat itself."""
    if not community.is_enabled():
        return []
    try:
        return community.for_chat(client)
    except Exception:  # noqa: BLE001
        logger.info("Community: no posts for the start screen.")
        return []
