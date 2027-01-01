# The Community page (`community.py`, `community_routes.py`)

Owner, 2026-12-31: design approved. Called "Community", never "Community
Board" (that is the City's own body, shown on the street results).

## The setting

`COMMUNITY_ENABLED=1` turns it on. Off (the default) means no menu link, no
posts in the chat, no line on the privacy page, and a 404 at every address.
Apply `supabase/migrations/*_community.sql` before turning it on.

## Screens

One template, `community.html`; `view` picks the screen: `list`, `thread`,
`ask`, `check`, `blocked` (log in, under 18, unavailable) and `down`.

- **List**: newest first, 20 a page. Empty: "No questions yet" and "Ask the
  first question". No starter questions.
- **Thread**: the question, official help for its topic, "Ask the assistant
  privately", flat replies, the reply form.
- **Ask**: question, details, topic, borough on one page, then the check
  screen, then Post. A reply goes through the same check screen.
- **Chat start screen**: the 3 newest questions, only once there are 10. If
  they can't be read the chat opens without them.

## Rules worth keeping

- **Who wrote it** is never on a page or in what the database returns. The
  asker is "Tenant in the Bronx"; others are "Tenant 2 in Queens". The number
  is stored with the reply, so deleting one never renumbers the rest. The
  database sends `mine`, true or false, which decides Delete or Report.
- **18 or over to post.** Accounts can be 13+. `cannot_post()` reads the date
  of birth from the account on every step. No date of birth goes to the
  finish-your-account page; if the account can't be read, no posting.
- **The check screen marks, it doesn't block.** `find_personal()` is a list of
  patterns. It misses names in lowercase and in most non-Latin scripts, a lone
  name at the start of a sentence, and anything unusual. The screen says so.
- **Official help** is picked by name from `resources.py` and `branding.py`;
  don't type links or numbers into `community.py`.
- **The private question is fixed per topic.** Never put a post's own words in
  `data-prompt`: it is sent as the reader's message, so a post could then give
  the assistant instructions.
- **What people write is text.** Autoescaped, no Markdown, no clickable links.
- Pages are `noindex` and `no-store`. Limits are per minute and hour in the
  app, and per day in the database (5 questions, 30 replies, 50 reports).

## Open questions (owner)

Who checks reports, and whether a reported post hides until then. Reports are
only recorded, in `community_reports`, readable from the SQL editor.
