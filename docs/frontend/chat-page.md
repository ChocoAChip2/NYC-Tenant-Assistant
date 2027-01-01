# `chat.html`

The main app page: sidebar (conversation list + account menu) on the left,
conversation or greeting on the right. Layout gotchas live in
[css-gotchas.md](css-gotchas.md); this covers behavior.

---

## Sending a message

`#chat-form` posts to `/chat/message` via `fetch()`/JSON, not a form submit,
so the page never reloads mid-conversation. Because there's no form to carry
a hidden field, the CSRF token is read from `<meta name="csrf-token">` into
an `X-CSRFToken` header.

- **Enter sends, Shift+Enter inserts a newline.** Only plain Enter is
  intercepted — Shift+Enter is a textarea's normal behavior and is left
  alone.
- **The textarea auto-grows.** `resize: none` removes the browser's native
  drag-to-resize corner handle, and an `input` handler sets
  `style.height = "auto"` then `= scrollHeight + "px"`. It grows to
  `max-height: 200px`, after which `overflow-y: auto` takes over.
- **A waiting line** (three pulsing dots and a few words) is rendered the
  instant a message is sent and removed the instant a reply or error arrives.
  It starts as "Working on your reply…". "Checking official sources…" and
  "Writing your reply…" appear only when the server says that step has just
  started (below). At 12 s and 40 s it says it can take a while; those two go
  by the clock, so they name no step. The text is a `role="status"`, so screen
  readers hear each change; the dots are hidden from them and stay still under
  reduced motion.
- **Stop** takes the send button's place while a reply is being written, and
  takes its focus if it had it. It stops the page waiting; it can't call back
  a reply already being written, which is still saved. So the note says the
  reply may show up on reload, and the message stays in the box. Sending it
  again returns that saved reply instead of asking twice.

### How a reply arrives

The page sends `Accept: application/x-ndjson` and gets lines of JSON:
`{"step": "sources"}`, `{"step": "writing"}`, then one
`{"status": 200, "body": {...}}`. Anything else gets the single JSON body as
before. The reply itself is never shown in pieces, because its sources are
checked only once it is whole. If a server in between holds the lines back,
the page just keeps its neutral wording. Before a reply is saved,
`_answer_message` checks that the tenant's message is still the last one, so a
late reply never lands under a newer message.

### Character counter

The cap is `MAX_MESSAGE_LENGTH` in `routes.py`, passed into the template and
rendered as the textarea's `maxlength`. The JS reads the number **back off
`messageInput.maxLength`** rather than having it interpolated into the
script a second time — one source of truth, and a missing template variable
can't produce a JS syntax error in the page's main script block.
`maxLength` is `-1` when the attribute is absent, which disables the counter
rather than showing nonsense.

It appears with **250 characters left** and turns amber at **100 left**, as
a fixed remaining count rather than a percentage of the cap: "250 left"
means the same thing regardless of what the cap is, whereas a percentage
silently changes how much warning people get every time the cap moves. It
counts *down*, because at the point it becomes visible, remaining is the
number that matters.

`maxlength` alone truncates an over-long paste silently, with no explanation
— the counter is what makes the ceiling visible before someone hits it. The
server check in `chat_message()` is the one that actually enforces it.

---

## Assistant replies are Markdown

Gemini writes Markdown whether or not it is asked to — `**HPD**`, numbered
steps, links. Those used to be shown to tenants literally, asterisks and
all, because every bubble was rendered with `textContent`.

`markdown_service.render_markdown()` (Python) converts a small subset —
bold, italic, inline code, links, bullet and numbered lists, headings,
paragraphs — and the result is injected with `|safe` into a
`.bubble.rich`. Rendering happens **server-side, in one place**, for both
paths: `chat()` attaches `content_html` to each stored assistant turn, and
`chat_message()` returns `reply_html` alongside `reply` so the live fetch
path never has to parse Markdown in the browser.

Only assistant turns are rendered. A tenant who types `**` means `**`, and
running their own text through a markup renderer would widen the injection
surface for no benefit.

The safety of that `|safe` rests entirely on `render_markdown` escaping its
input *before* any formatting rule runs — see the module docstring, which
records the XSS this got wrong once already.

## Automatic chat names

A chat started with **+ New chat** is titled "New conversation" until its
first reply. The `/chat/message` JSON then carries a `title`, and
`showConversationTitle()` writes it into the active `.conversation-row`
(the link text and the hidden rename input), so the sidebar changes
without a reload. Older chats still titled "New conversation" are named
server-side the next time they are opened. Rules (what is never renamed,
the fallback, privacy) live in `conversation_titles.py`.

## Renaming a conversation

Two entry points, one flow: the **Rename** item in a row's `…` menu, and
**double-clicking the conversation name**. Both swap `.conversation-link`
for that row's `.rename-form` — a real `<form method="POST">`, like
Archive/Delete, so Enter submits it normally with no fetch/JSON involved.
Escape, or clicking/tabbing away (`focusout`, captured), cancels back to the
link without saving.

### The double-click / navigation race

`.conversation-link` is a real `<a href>`. A browser fires a click's own
default navigation **before** it ever dispatches `dblclick`, so calling
`preventDefault()` in a `dblclick` handler is too late — the first click has
already navigated away.

So every click on the link is intercepted and held for **220ms**:

- a second click inside that window → cancel the pending navigation, start the rename
- no second click → perform the navigation, just 220ms later

`event.detail > 1` identifies the second click of a double-click so it
doesn't schedule a second navigation, but `preventDefault()` still runs for
it — returning early *before* preventing the default would let the second
click navigate.

The 220ms delay on ordinary single-click navigation is the deliberate cost
of supporting double-click-to-rename on what is otherwise a plain link.

---

## The `…` row menu

Archive/Delete (Restore/Delete when archived) live behind one `…` trigger
per row rather than a row of buttons — one consistent affordance instead of
several to parse. The trigger is hidden until the row is hovered/focused or
its own menu is open.

One delegated document-level handler serves every row, since the sidebar can
hold any number of conversations. Only one menu is open at a time; a click
outside any trigger/panel closes whatever is open, as does Escape.
Opening a rename closes the `…` panel first, or the two sit on top of each
other.

Active conversations also have **Save summary (PDF)** (2026-11-01). It is a
plain form POST, so the browser downloads the file and the page stays put;
the button reads "Making your summary…" for up to 20 s while the model
works. A failure redirects back to the conversation with a flash message.
See `docs/product-pdf-summary-report.md`.

---

## Suggestion chips auto-send

The start screen's topics ("Repairs or no heat", …) each carry
a `data-prompt`. Clicking one both **starts a conversation and asks the
question**, which takes two steps because there is no conversation to send a
message into until the server creates one:

1. The click stashes `data-prompt` in `sessionStorage` under
   `pendingChatPrompt`, then lets the chip's normal
   `POST /conversations` → redirect proceed.
2. On the new page, if the chat box is empty *and* a pending prompt exists,
   the script fills the composer and calls `chatForm.requestSubmit()` — the
   same path Enter or a click takes.

The empty-chat-box check is a safety net as much as a condition: it means
this can only ever fire into a conversation with no messages, never into one
someone is partway through, even if a stale value somehow survived in
storage. Every storage access is wrapped in `try/catch` — with storage
unavailable (private browsing, blocked site data) the chip degrades to a
plain "start a new chat" button.

---

## Duplicate-submit prevention

`+ New chat` and the chips are real page POST/redirects, not AJAX, so a slow
connection leaves a window where a second click fires a second request and
creates a second conversation. Every `[data-new-chat-form]` disables its
button on submit to close that window. Creating a conversation never deletes another conversation: an empty chat may
still be open in another tab with an unsent draft. The former automatic sweep
was removed in the October 6 review because it invalidated those tabs and could
mistake populated conversations for empty ones when the message query was capped.

`+ New chat` takes no title — new conversations are created as "New
conversation" and renamed afterward via the flow above.

---

## Log out is a POST

The account menu's "Log out" is a `<form method="POST">` with a CSRF token,
not an `<a href>`. A GET logout route can be triggered by any page that
embeds `<img src="/logout">`, with no interaction at all. See the docstring
on the `/logout` route. `display: contents` on that form keeps it laid out
like the Settings link beside it.

---

## The start screen (design choices, Dec 31 2026)

Everyone sees the same start, new or returning: **"What can I help you
with?"**, four topics (repairs or no heat, eviction or court papers, rent or
lease, security deposit), the message box, then **"Locked out, or have a court
date? See free help now"**, which opens Resources at Free help. No name, date
or time of day; the page no longer needs the tenant's name at all.

It shows with no chat open (`/chat`) and in a chat with nothing in it yet. The
topics are listed once, at the top of `chat.html`. On `/chat` a topic starts a
chat (`data-prompt`, below); in an empty chat it asks there (`data-ask`).
"Rent or lease" isn't counted in the usage numbers: the database's list of
counted names has no entry for it, and adding one needs a migration. On
phones under 640px tall the small line is dropped so the message box stays on
screen.

### The message box on the welcome screen

`/chat` has a box (`#welcome-form`) between the topics and the
free-help link. There is no chat to send into yet, so it works like a topic: the text waits in
`sessionStorage`, the form creates the chat, and the new page sends it. If the
chat can't be created, the text (`pendingChatTyped`) is put back in the box.
It is dropped after two minutes, so it doesn't greet the next person to sign
in on a shared computer.
It has no `maxlength`, so a long paste is never cut silently: the chat page
says it is too long and keeps the text.

### Trying again

A failed reply shows **Try again**, which resends the text still in the box
(not for errors that sending again can't fix, such as an expired session).
A late one (gateway timeout, dropped connection) shows **Check for the
reply**, which reloads: resending then could ask twice. After any reload, a
chat whose last message has no answer says so and offers **Try again**; the
server reuses that message instead of adding a second.

---

## An empty chat

**How the new-conversation layout works.** `.chat-area` gets the class
`is-fresh` when the conversation has no messages. Nothing is duplicated:
the one `#chat-form` stays where it always is in the markup. The class only
changes spacing: `main` stops stretching, and the greeting and the legal
note each take an `auto` top margin, which splits the free space so the
greeting and composer sit in the middle and the note stays at the bottom.

`renderMessage()` calls `leaveFreshChat()` first, which removes the class
and the greeting element. So the normal layout returns the moment the first
message appears, whether it was typed or sent by a suggestion chip's
queued prompt. The character counter is untouched: it is a sibling of the
composer in both layouts.

---

## Motion

Deliberately small and always tied to something the person just did:

- New messages fade and rise in. **Only messages added during the session**
  animate — `is-new` is applied in `renderMessage()` and never rendered
  server-side, so opening a long conversation doesn't make the whole history
  flutter into place.
- New messages scroll into view smoothly; the initial page-load scroll stays
  an instant jump.

  **The element that scrolls is `main`, not `#chat-box`.** `#chat-box` is
  the flex column holding the messages and has no `overflow` of its own, so
  calling `scrollTo` on it silently does nothing — which is exactly what
  the code did for a long time, meaning the chat never followed a reply and
  never opened at the bottom. `findScrollContainer()` walks up from
  `#chat-box` to the nearest ancestor with `overflow-y: auto | scroll`
  rather than hardcoding `main`, so this cannot rot if the layout changes
  again.

  `scrollChatToBottom()` schedules the scroll inside `requestAnimationFrame`
  rather than calling `scrollTo` in the same frame the message was appended.
  At append time the browser has not laid the new node out yet, so
  `chatBox.scrollHeight` is still the *previous* height — scrolling to it
  stops short, which is why a long assistant reply used to leave its last
  lines below the fold. A second pass on the following frame catches text
  that reflows after first layout (wrapping, a late font swap). Both passes
  are needed: the first handles the common case, the second the long ones.
  The initial page-load jump does the same double-pass and also re-runs on
  `window.load`, because assistant turns are rendered as HTML (lists,
  headings) whose final height is not known when the script first runs —
  without it, opening a conversation landed a dozen pixels short of the
  bottom.
- Rows, chips, the `…` trigger and the account button transition their
  colors; the send button scales down while pressed, chips shift a pixel. A
  click with no feedback until the network answers feels broken.

All of it is off under `prefers-reduced-motion: reduce`, including the
smooth scroll, which the JS checks via `matchMedia` because a CSS media
query can't reach `scrollTo`'s `behavior` option.

---

## Mobile (below 700px)

At the existing `max-width: 700px` breakpoint, the conversation list is a
left drawer over a dimmed backdrop. It uses `100dvh` and `min(320px, 85vw)`;
the list scrolls within the remaining height, with no stacked list or viewport
height cap. The account menu stays in flow so it cannot cover conversations.

The header's left **Open chats** button controls `#chats-sidebar` and keeps
`aria-expanded` in sync. Opening exposes a labelled modal dialog, focuses the active conversation (opening
its Archived group if needed) or the first focusable control, makes the background
inert, locks page scrolling, and traps
Tab/Shift+Tab within visible drawer controls. Closing restores focus to
**Open chats** and makes the drawer inert and hidden from screen readers.
The backdrop, Close chats, a selected conversation (after the existing 220ms
double-click window), or Escape dismisses it. The existing Your data
Escape handlers still consume Escape within that popover. Within the drawer,
Escape first closes an open account/row menu or cancels a rename; a consumed
Escape never also closes the drawer. Row menus return focus to their trigger;
cancelling rename returns focus to the conversation link.

The header's right **New chat** icon is a real CSRF-protected POST form with
both `.new-chat-form` and `[data-new-chat-form]`, preserving pending-prompt
cleanup and duplicate-submit prevention. The drawer's **+ New chat** is hidden
only on phones. Row-menu triggers and actions retain 44px touch targets, with
menus expanding inside the row. Rename, Archive, Restore, Delete and the
Archived section remain available.

Crossing above 700px resets the drawer, backdrop, modal state, inert background
and scroll lock. Desktop retains its original sidebar and New chat button;
the mobile header controls, drawer heading and backdrop are hidden. Drawer
slide and backdrop fade transitions are disabled for reduced motion.


## Failed requests and retries (October 6 review)

The composer keeps the submitted text until a successful response and is read-only
while that request is pending. Errors appear as alerts, using the server's actionable
message when available; they are not presented as assistant replies. A second submit
while pending is ignored, and IME composition does not trigger Enter-to-send.

Retrying the same last unanswered tenant message reuses it on the server and in the
browser, including after a reload. This is a sequential retry safeguard, not full
cross-tab idempotency: simultaneous requests and a lost response after the assistant
reply was committed still need request IDs and a database-backed turn record.

A completed PDF has a visible download link for the current page in addition to the
automatic download. Object URLs are released when leaving the page, except when the
browser preserves the page in its back/forward cache. The PDF is not yet a persisted
artifact and cannot be re-downloaded from a fresh page load without regeneration.

## What streaming replies would need (not built)

Decided Dec 30 2026: not yet, because citations are checked on the full reply.

- **Checking.** `citation_guard.check` needs the whole reply to resolve
  `[S1]` markers and compare numbers with the sources. Either hold text back
  until each sentence passes a per-sentence check, or show it marked as a
  draft and replace it with the checked version. The second briefly shows a
  number that may then be removed; that is an owner decision.
- **RA-81 hand-off.** That reply is raw JSON and must never be shown: hold the
  start of every reply until it is clearly not JSON.
- **Fallback.** Another model can only take over before the first words are
  shown; after that a failure needs "reply interrupted" and a retry.
- **Transport.** `/chat/message` would send events instead of one JSON body
  (read with `fetch`, to keep the CSRF header), with errors, title, sources
  and the feedback offer as a last event. Each open stream holds a server
  worker, so the Gunicorn worker type and count on Render need checking, and
  that nothing in front of the app buffers the response.
- **Saving.** Store the checked reply once, at the end, even if the tenant
  has left the page.
- **Display.** Markdown is rendered and escaped on the server; show plain text
  while streaming and swap in `reply_html` at the end. Announce the finished
  reply once to screen readers, not every piece.
