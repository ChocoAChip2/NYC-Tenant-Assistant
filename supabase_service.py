"""Supabase client wrapper used by the Flask routes.

This file centralizes all auth/data communication with Supabase so routes.py
can focus on request handling instead of client setup details.
"""

import logging
import json

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from supabase import Client, ClientOptions, create_client

import crypto_service
import case_context
from config import Settings

logger = logging.getLogger(__name__)

READ_PAGE_SIZE = 500


class StaleCaseError(Exception):
    """Another tab saved this case after the caller loaded it."""


def _private_json(data):
    if not crypto_service.is_enabled():
        raise RuntimeError("Encrypted storage is required for case details and drafts.")
    return crypto_service.encrypt(json.dumps(data, ensure_ascii=False))


def _fetch_all(query) -> list[dict]:
    """Read beyond PostgREST's per-response cap for histories and exports."""
    rows = []
    while True:
        page = query.range(len(rows), len(rows) + READ_PAGE_SIZE - 1).execute().data or []
        rows.extend(page)
        if len(page) < READ_PAGE_SIZE:
            return rows


#: Shown in place of a row that will not decrypt. One unreadable row must
#: not cost the user the other ninety-nine: decrypt() is strict on purpose
#: (a failed authentication tag is a real signal and should not be
#: swallowed silently), but the READ paths have to survive it. Without
#: this, a single bad row raised out of list_conversations(), which every
#: /chat render calls, and the whole application returned 500 -- no
#: sidebar, no conversations, no way back through the UI.
#:
#: Realistically this happens when a key is dropped from
#: DATA_ENCRYPTION_KEYS before the rows using it were re-wrapped. The
#: placeholder makes that visible and recoverable (put the key back and
#: the rows read again) instead of fatal.
UNREADABLE_PLACEHOLDER = "[This content could not be decrypted.]"


def _readable(value) -> bool:
    """Can this row be decrypted at all? Guards the re-wrap paths, which
    must never overwrite ciphertext they could not read."""
    try:
        crypto_service.decrypt(value)
        return True
    except crypto_service.DecryptionError:
        return False


def _safe_decrypt(value, *, what: str, row_id=None):
    try:
        return crypto_service.decrypt(value)
    except crypto_service.DecryptionError:
        logger.exception("Could not decrypt %s %s; showing a placeholder.", what, row_id or "")
        return UNREADABLE_PLACEHOLDER


@dataclass
class SupabaseService:
    """Small service layer that owns the Supabase client and auth actions."""

    client: Client | None
    initialization_error: str | None = None

    @classmethod
    def from_settings(cls, settings: Settings) -> "SupabaseService":
        """Create the shared Supabase client from values loaded in config.py."""

        # Return a readable startup error when app.py has not been given the
        # environment variables needed to talk to Supabase.
        if not settings.supabase_url or not settings.supabase_key:
            return cls(client=None, initialization_error="Supabase keys are missing.")

        try:
            # Build the SDK client once and reuse it for every request.
            client = create_client(settings.supabase_url, settings.supabase_key)
            return cls(client=client)
        except Exception as exc:
            return cls(client=None, initialization_error=f"Failed to create Supabase client: {exc}")

    def is_ready(self) -> bool:
        """Tell app.py whether auth routes can safely use the Supabase client."""

        return self.client is not None

    def _auth_client(self) -> Client:
        """Auth mutates SDK session/Authorization state; never share it across tenants."""
        if not self.client:
            raise RuntimeError("Supabase is not configured yet.")
        return create_client(
            str(self.client.supabase_url), self.client.supabase_key,
            options=ClientOptions(auto_refresh_token=False, persist_session=False),
        )

    def sign_up(self, email: str, password: str, email_redirect_to: str | None = None,
                metadata: dict | None = None) -> bool:
        """Create a new Supabase account for the signup route.

        Returns False instead of raising when the email already has an
        account, so routes.py can send the visitor to login instead of a
        false "check your email" success message. Supabase deliberately does
        not make this easy to detect: to avoid leaking which emails are
        registered, sign_up() for an existing *confirmed* email returns a
        look-alike success response with an empty `identities` list rather
        than an error, when email confirmation is required. If email
        confirmation is turned off in the dashboard, it instead raises with
        "already registered" in the message. Both are handled here so this
        works regardless of that project setting.

        email_redirect_to is where the confirmation link sends the tenant.
        Supabase only honours it if it's in the project's Redirect URLs
        allowlist; otherwise it falls back to the Site URL.

        metadata is attached to the new account (user_metadata). The only
        caller passes the ENCRYPTED sign-up profile (profile_service).
        """

        if not self.client:
            raise RuntimeError("Supabase is not configured yet.")

        try:
            credentials = {"email": email, "password": password}
            options = {}
            if email_redirect_to:
                options["email_redirect_to"] = email_redirect_to
            if metadata:
                options["data"] = metadata
            if options:
                credentials["options"] = options
            response = self._auth_client().auth.sign_up(credentials)
        except Exception as exc:
            if "already registered" in str(exc).lower() or "already exists" in str(exc).lower():
                return False
            raise

        identities = getattr(response.user, "identities", None) if response.user else None
        if identities is not None and len(identities) == 0:
            return False

        return True

    def sign_in(self, email: str, password: str):
        """Authenticate an existing Supabase user for the login route."""

        if not self.client:
            raise RuntimeError("Supabase is not configured yet.")
        return self._auth_client().auth.sign_in_with_password({"email": email, "password": password})

    def send_sign_in_code(self, email: str) -> None:
        """Email a one-time sign-in code to an existing account (email_codes.py).

        Never creates an account. Supabase sends a code rather than a link
        only while the project's "Magic Link" email template contains
        {{ .Token }}, and refuses a second code to the same address inside
        60 seconds.
        """
        self._auth_client().auth.sign_in_with_otp({"email": email, "options": {"should_create_user": False}})

    def verify_sign_in_code(self, email: str, code: str):
        """Exchange an emailed code for a session. Raises if the code is wrong or expired."""
        return self._auth_client().auth.verify_otp({"email": email, "token": code, "type": "email"})

    def end_session(self, access_token: str) -> None:
        """Revoke one session (not the account's others), so its tokens can't be reused."""
        if not self.client or not access_token:
            return
        self._auth_client().auth.admin.sign_out(access_token, "local")

    def verify_user_jwt(self, access_token: str):
        """Validate an incoming Supabase JWT and return the authenticated user."""

        if not self.client:
            raise RuntimeError("Supabase is not configured yet.")
        return self.client.auth.get_user(access_token)

    def build_user_scoped_client(self, access_token: str) -> Client:
        """Create a request-scoped Supabase client that carries the user's JWT.

        Using the user's JWT (instead of a service-role key) ensures RLS policies
        are enforced for every select/insert/update call.
        """

        if not self.client:
            raise RuntimeError("Supabase is not configured yet.")

        auth_client = create_client(str(self.client.supabase_url), self.client.supabase_key)
        auth_client.postgrest.auth(access_token)
        return auth_client

    def create_conversation(self, user_client: Client, user_id: str, title: str) -> str:
        """Create a new conversation row for the authenticated user and return its id."""

        response = (
            user_client
            .table("conversations")
            .insert({"user_id": user_id, "title": crypto_service.encrypt(title)})
            .execute()
        )
        return response.data[0]["id"]

    def ensure_conversation_for_user(self, user_client: Client, conversation_id: str, user_id: str) -> None:
        """Ensure the target conversation exists and belongs to the authenticated user."""

        response = (
            user_client
            .table("conversations")
            .select("id")
            .eq("id", conversation_id)
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )

        if not response.data:
            raise ValueError("Conversation not found for this user.")

    def get_conversation_title(self, user_client: Client, conversation_id: str, user_id: str) -> str | None:
        """The decrypted title of one of the user's conversations, or None if not found."""

        response = (
            user_client
            .table("conversations")
            .select("id,title")
            .eq("id", conversation_id)
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
        if not response.data:
            return None
        return _safe_decrypt(response.data[0].get("title"), what="conversation title", row_id=conversation_id)

    def fetch_messages_for_conversation(self, user_client: Client, conversation_id: str) -> list[dict]:
        """Fetch full message history for a conversation, ordered oldest->newest.

        Also opportunistically re-encrypts bodies that are behind the
        current scheme (plaintext from before encryption was enabled, or
        sealed under a retired key/older algorithm), capped per call --
        see _rewrap_messages.
        """

        query = (
            user_client
            .table("messages")
            .select("id,role,content,created_at")
            .eq("conversation_id", conversation_id)
            .order("created_at", desc=False)
            .order("id", desc=False)
        )
        rows = _fetch_all(query)

        stale_ids = [
            row["id"] for row in rows
            if "id" in row
            and crypto_service.needs_rewrap(row.get("content"))
            and _readable(row.get("content"))
        ]
        for message in rows:
            message["content"] = _safe_decrypt(
                message.get("content"), what="message", row_id=message.get("id")
            )
        if stale_ids:
            self._rewrap_messages(user_client, stale_ids, rows)

        for message in rows:
            message.pop("id", None)
        return rows

    #: Most message bodies re-encrypted during a single read. A long
    #: conversation opened for the first time after encryption is switched
    #: on would otherwise fire one UPDATE per message inside a page
    #: render. Capping it means the upgrade converges over a few visits
    #: instead of making any one of them slow.
    REWRAP_BATCH_LIMIT = 25

    def latest_messages(self, user_client: Client, conversation_id: str, count: int) -> list[dict]:
        """The last few messages (role and content), oldest first."""
        rows = (
            user_client
            .table("messages")
            .select("id,role,content")
            .eq("conversation_id", conversation_id)
            .order("created_at", desc=True)
            .order("id", desc=True)
            .limit(count)
            .execute()
        ).data or []
        return [{"role": row["role"], "content": _safe_decrypt(row.get("content"), what="message", row_id=row.get("id"))}
                for row in reversed(rows)]

    def _rewrap_messages(self, user_client: Client, stale_ids: list[str], rows: list[dict]) -> None:
        """Re-encrypt message bodies under the current scheme, best-effort.

        `rows` already hold decrypted content by this point, so this
        re-seals from plaintext rather than decrypting a second time. A
        failure is logged and dropped: the rows are still perfectly
        readable as they are, and the next read retries.
        """
        by_id = {row["id"]: row for row in rows if "id" in row}
        for message_id in stale_ids[: self.REWRAP_BATCH_LIMIT]:
            row = by_id.get(message_id)
            if row is None:
                continue
            try:
                user_client.table("messages").update(
                    {"content": crypto_service.encrypt(row["content"])}
                ).eq("id", message_id).execute()
            except Exception:
                logger.exception("Failed to re-encrypt a message body; leaving it as-is.")
                return

    def insert_message(self, user_client: Client, message: dict) -> None:
        """Insert a single message row under RLS.

        The message body is wrapped by crypto_service on the way in (a
        no-op when no key is configured). Copied rather than mutated in
        place so the caller's dict -- which routes.py also uses to build
        the reply it sends back to the browser -- still holds plaintext.
        """

        row = dict(message)
        row["content"] = crypto_service.encrypt(row.get("content"))
        user_client.table("messages").insert(row).execute()

    def fetch_all_conversations_with_messages(self, user_client: Client) -> list[dict]:
        """Fetch every conversation for the authenticated user with its full history.

        Used by the "download my chat history" settings feature -- one extra
        query per conversation, which is fine at the scale a single tenant's
        chat history runs at and keeps this on the same RLS-scoped client as
        every other read in this file. Includes archived conversations too
        (list_conversations defaults to active-only, so both are fetched
        explicitly) -- a user archiving something shouldn't make it silently
        disappear from their own downloadable record of it.
        """

        conversations = self.list_conversations(user_client, archived=False) + self.list_conversations(
            user_client, archived=True
        )
        for conversation in conversations:
            conversation["messages"] = self.fetch_messages_for_conversation(user_client, conversation["id"])
            conversation["situation"] = self.get_case_context(user_client, conversation["id"])["context"]
            conversation["form_drafts"] = self.list_form_drafts(user_client, conversation["id"], include_payload=True)
        return conversations

    def get_case_context(self, user_client, conversation_id):
        rows = user_client.table("conversations").select("case_context,case_revision").eq("id", conversation_id).execute().data
        if not rows:
            raise ValueError("Conversation not found")
        row = rows[0]
        saved = json.loads(crypto_service.decrypt(row["case_context"])) if row.get("case_context") else {}
        context = case_context.validate(saved) if saved else case_context.defaults()
        return {"context": context, "revision": row.get("case_revision", 0), **case_context.meta(saved)}

    def save_case_context(self, user_client, conversation_id, user_id, context, revision, tenant_set=(), seen=0):
        saved = case_context.stored(context, tenant_set, seen)
        rows = (user_client.table("conversations").update({
            "case_context": _private_json(saved), "case_revision": revision + 1,
        }).eq("id", conversation_id).eq("user_id", user_id).eq("case_revision", revision).execute().data)
        if not rows:
            raise StaleCaseError()
        return {"context": case_context.validate(saved), "revision": revision + 1, **case_context.meta(saved)}

    def create_form_draft(self, user_client, conversation_id, user_id, intake):
        row = user_client.table("form_drafts").insert({
            "conversation_id": conversation_id, "user_id": user_id, "payload": _private_json(intake),
        }).execute().data[0]
        return row["id"]

    def get_form_draft(self, user_client, conversation_id, draft_id):
        rows = (user_client.table("form_drafts").select("payload,created_at")
                .eq("id", draft_id).eq("conversation_id", conversation_id).execute().data)
        if not rows:
            raise ValueError("Draft not found")
        return {"intake": json.loads(crypto_service.decrypt(rows[0]["payload"])), "created_at": rows[0]["created_at"]}

    def list_form_drafts(self, user_client, conversation_id, include_payload=False):
        columns = "id,created_at,payload" if include_payload else "id,created_at"
        rows = _fetch_all(user_client.table("form_drafts").select(columns)
                          .eq("conversation_id", conversation_id).order("created_at").order("id"))
        if include_payload:
            for row in rows:
                row["intake"] = json.loads(crypto_service.decrypt(row.pop("payload")))
        return rows

    def send_password_reset_email(self, email: str, redirect_to: str | None = None) -> None:
        """Ask Supabase to email a password-reset link to this address.

        Supabase's underlying `recover` endpoint returns success regardless
        of whether an account exists for this email (this is deliberate on
        Supabase's part, to avoid letting an attacker use this endpoint to
        discover which emails are registered) -- so routes.py's
        forgot_password always shows the same generic confirmation message
        no matter what happens here, and never reports back whether an
        account actually existed.

        redirect_to should point at this app's /reset-password route (with
        _external=True so it's a full URL) -- Supabase appends the recovery
        access/refresh tokens to that URL as a fragment when the visitor
        clicks the emailed link. It must also be added to this Supabase
        project's Auth -> URL Configuration -> Redirect URLs allowlist, or
        Supabase will silently fall back to the project's default Site URL
        instead of sending the visitor back to this app.
        """

        if not self.client:
            raise RuntimeError("Supabase is not configured yet.")

        options: dict[str, str] = {}
        if redirect_to:
            options["redirect_to"] = redirect_to
        self.client.auth.reset_password_email(email, options)

    def update_account(
        self,
        access_token: str,
        refresh_token: str,
        email: str | None = None,
        password: str | None = None,
    ):
        """Change the authenticated user's email and/or password.

        This goes through the Supabase auth (GoTrue) client rather than
        postgrest, so it needs a real auth session established via
        set_session(access_token, refresh_token) -- build_user_scoped_client's
        postgrest-only auth wiring doesn't give the auth client that session.
        A change to email is not applied until the user confirms it from a
        link Supabase emails to the new address (standard Supabase behavior);
        a password change takes effect immediately.
        """

        if not self.client:
            raise RuntimeError("Supabase is not configured yet.")

        attributes = {}
        if email:
            attributes["email"] = email
        if password:
            attributes["password"] = password
        if not attributes:
            raise ValueError("Provide a new email and/or password.")

        account_client = create_client(str(self.client.supabase_url), self.client.supabase_key)
        account_client.auth.set_session(access_token, refresh_token)
        return account_client.auth.update_user(attributes)

    def refresh_tokens(self, refresh_token: str) -> tuple[str, str] | None:
        """Exchange a refresh token for a new (access, refresh) pair, or None.

        Uses a throwaway client so the shared one never holds anyone's
        session. Supabase access tokens last an hour; without this, any
        page that queries as the tenant failed with "JWT expired" once a
        session was older than that.
        """
        if not self.client or not refresh_token:
            return None
        account_client = create_client(str(self.client.supabase_url), self.client.supabase_key)
        response = account_client.auth.refresh_session(refresh_token)
        current = getattr(response, "session", None)
        if current and current.access_token and current.refresh_token:
            return current.access_token, current.refresh_token
        return None

    def get_user_metadata(self, access_token: str) -> dict | None:
        """The signed-in user's user_metadata, read fresh from Supabase auth."""
        if not self.client:
            raise RuntimeError("Supabase is not configured yet.")
        response = self.client.auth.get_user(access_token)
        user = getattr(response, "user", None)
        return getattr(user, "user_metadata", None) if user else None

    def update_user_metadata(self, access_token: str, refresh_token: str, metadata: dict) -> tuple[str, str] | None:
        """Merge metadata into the signed-in user's user_metadata.

        Runs as the user (their own session), the same way update_account
        does, so no service-role key is involved. GoTrue merges `data` into
        the existing metadata rather than replacing it.

        set_session refreshes an expired access token, which rotates the
        refresh token, so the caller gets the session's current tokens back
        to store; None if the client didn't report a session.
        """
        if not self.client:
            raise RuntimeError("Supabase is not configured yet.")
        account_client = create_client(str(self.client.supabase_url), self.client.supabase_key)
        account_client.auth.set_session(access_token, refresh_token)
        account_client.auth.update_user({"data": metadata})
        current = account_client.auth.get_session()
        if current and current.access_token and current.refresh_token:
            return current.access_token, current.refresh_token
        return None

    # The first caller (Settings -> Your name) used this name.
    update_profile = update_user_metadata

    def list_conversations(self, user_client: Client, archived: bool = False) -> list[dict]:
        """Return the user's conversations sorted by most recent activity.

        archived=False (the default) returns active conversations -- what
        the sidebar shows. archived=True returns only archived ones, for
        the collapsible "Archived" section. A conversation is one or the
        other, never both, so callers never need to de-duplicate.
        """

        query = (
            user_client
            .table("conversations")
            .select("id,title,created_at,updated_at,archived_at")
            .order("updated_at", desc=True)
            .order("id", desc=True)
        )
        query = query.not_.is_("archived_at", "null") if archived else query.is_("archived_at", "null")
        conversations = _fetch_all(query)
        for conversation in conversations:
            stored_title = conversation.get("title")
            conversation["title"] = _safe_decrypt(
                stored_title, what="conversation title", row_id=conversation.get("id")
            )
            # Opportunistic upgrade: a title still in plaintext, or sealed
            # under a retired key or an older algorithm, gets rewritten
            # under the current scheme as it is read. That is what makes a
            # rotation or an algorithm change migrate itself over normal
            # use rather than needing one big re-encryption pass.
            # Never re-wrap a row we could not read: sealing the placeholder
            # would overwrite the original ciphertext and destroy any chance
            # of recovering it once the missing key comes back.
            if (
                conversation["title"] != UNREADABLE_PLACEHOLDER
                and crypto_service.needs_rewrap(stored_title)
            ):
                self._rewrap_conversation_title(user_client, conversation["id"], conversation["title"])
        return conversations

    def _rewrap_conversation_title(self, user_client: Client, conversation_id: str, title: str) -> None:
        """Re-encrypt one conversation title under the current scheme.

        Strictly best-effort. This runs inside a plain page render, so a
        failure here must never break showing the sidebar -- the row stays
        readable exactly as it was and will simply be retried next time.
        """
        try:
            user_client.table("conversations").update(
                {"title": crypto_service.encrypt(title)}
            ).eq("id", conversation_id).execute()
        except Exception:
            logger.exception("Failed to re-encrypt a conversation title; leaving it as-is.")

    def set_conversation_archived(
        self, user_client: Client, conversation_id: str, user_id: str, archived: bool
    ) -> None:
        """Archive (soft-hide) or unarchive a conversation.

        This never touches messages -- archiving just sets archived_at so
        list_conversations stops surfacing it in the main sidebar list,
        while the conversation and its history stay fully intact and
        reachable (e.g. from the Archived section, or a direct link).
        """

        archived_at = datetime.now(timezone.utc).isoformat() if archived else None
        response = (
            user_client
            .table("conversations")
            .update({"archived_at": archived_at})
            .eq("id", conversation_id)
            .eq("user_id", user_id)
            .execute()
        )
        if not response.data:
            raise ValueError("Conversation not found for this user.")

    def rename_conversation(
        self, user_client: Client, conversation_id: str, user_id: str, title: str
    ) -> None:
        """Set a conversation's display title.

        routes.py does the trimming/length/emptiness validation before this
        is ever called (same division of labor as create_conversation's
        title default) -- this just writes whatever title it's given,
        scoped to the owning user the same way archive/delete are.
        """

        response = (
            user_client
            .table("conversations")
            .update({"title": crypto_service.encrypt(title)})
            .eq("id", conversation_id)
            .eq("user_id", user_id)
            .execute()
        )
        if not response.data:
            raise ValueError("Conversation not found for this user.")

    def request_account_deletion(
        self, user_client: Client, user_id: str, grace_period_days: int
    ) -> str:
        """Schedule this account for deletion after a grace period.

        Writes one row into account_deletion_requests and returns the
        purge_after timestamp (ISO 8601) so the caller can tell the user the
        exact date. Nothing is deleted here and the account keeps working
        normally -- see supabase/migrations/20260907033439_account_deletion_requests.sql
        for the pg_cron job that does the actual deleting once the deadline
        passes, and why it lives in the database rather than in this app.

        Upserts rather than inserts: user_id is the table's primary key, so
        asking twice moves the deadline instead of erroring on a duplicate
        key. That's also the behavior you'd want -- the second request is
        the one the user just saw a date for.
        """

        purge_after = datetime.now(timezone.utc) + timedelta(days=grace_period_days)
        purge_after_iso = purge_after.isoformat()

        user_client.table("account_deletion_requests").upsert(
            {
                "user_id": user_id,
                "requested_at": datetime.now(timezone.utc).isoformat(),
                "purge_after": purge_after_iso,
            }
        ).execute()

        return purge_after_iso

    def cancel_account_deletion(self, user_client: Client, user_id: str) -> bool:
        """Cancel a pending deletion. Returns whether there was one to cancel.

        Deleting the row is the entire undo -- the purge function only ever
        looks at rows in this table, so once it's gone the account is simply
        a normal account again.
        """

        response = (
            user_client
            .table("account_deletion_requests")
            .delete()
            .eq("user_id", user_id)
            .execute()
        )
        return bool(response.data)

    def get_pending_account_deletion(self, user_client: Client, user_id: str) -> dict | None:
        """Return this user's pending deletion request, or None.

        Used by the settings page to swap the "Delete account" control for a
        "your account is scheduled for deletion on <date>" banner with a
        cancel button.
        """

        response = (
            user_client
            .table("account_deletion_requests")
            .select("requested_at,purge_after")
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
        rows = response.data or []
        return rows[0] if rows else None

    def delete_conversation(self, user_client: Client, conversation_id: str, user_id: str) -> None:
        """Permanently delete a conversation and all of its messages.

        messages.conversation_id has ON DELETE CASCADE, so deleting the
        conversation row is enough -- no separate messages delete needed.
        This cannot be undone (unlike archiving), which is why routes.py
        asks the user to confirm before calling it.
        """

        response = (
            user_client
            .table("conversations")
            .delete()
            .eq("id", conversation_id)
            .eq("user_id", user_id)
            .execute()
        )
        if not response.data:
            raise ValueError("Conversation not found for this user.")
