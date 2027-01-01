-- The Community page (community.py, community_routes.py): questions tenants
-- post for each other, and flat replies.
--
-- WHY (owner, 2026-12-31): design approved; the page is built behind
-- COMMUNITY_ENABLED, off by default.
--
-- WHO CAN DO WHAT
--   Nobody reads or writes the three tables directly: RLS is on with no
--   policies and every table grant is revoked. Everything goes through the
--   functions below.
--   anon and authenticated: community_list(), community_thread(). They
--     return the text, topic, borough, day and a number within the thread.
--     They never return an author id, only "mine" (true/false, about the
--     caller).
--   authenticated only: community_ask(), community_reply(),
--     community_delete(), community_report(). The author is always
--     auth.uid(), never an argument.
--
-- WHAT THE DATABASE CANNOT CHECK: that the author is 18 or older. The date
-- of birth is encrypted by the app, so the app's server checks it before
-- calling community_ask() or community_reply().
--
-- ACCOUNT DELETION: posts and replies reference auth.users with "on delete
-- cascade", so purge_expired_account_deletions() removes them with the
-- account. A question takes its replies with it. A report outlives the
-- account that made it, with the account id blanked.
--
-- REPORTS are only recorded. Who checks them, and whether a reported post
-- hides until then, is an open owner decision. The owner can read them from
-- the SQL editor.
--
-- VERSION: written 2027-01-01, NOT APPLIED. Rename to the live version when
-- it is. Apply before turning COMMUNITY_ENABLED on.

create table if not exists public.community_posts (
  id uuid primary key default gen_random_uuid(),
  author_id uuid not null references auth.users (id) on delete cascade,
  question text not null check (char_length(question) between 5 and 150),
  details text not null default '' check (char_length(details) <= 2000),
  topic text not null check (topic in ('repairs', 'heat', 'rent', 'deposit', 'eviction', 'other')),
  borough text not null check (borough in ('Manhattan', 'Bronx', 'Brooklyn', 'Queens', 'Staten Island')),
  -- The highest "Tenant N" given out in this thread. The asker is 1. Kept
  -- here so a deleted reply never renumbers the others.
  last_tenant integer not null default 1,
  created_at timestamptz not null default now()
);
create index if not exists community_posts_newest on public.community_posts (created_at desc, id);
create index if not exists community_posts_author on public.community_posts (author_id, created_at);

create table if not exists public.community_replies (
  id uuid primary key default gen_random_uuid(),
  post_id uuid not null references public.community_posts (id) on delete cascade,
  author_id uuid not null references auth.users (id) on delete cascade,
  tenant_number integer not null check (tenant_number >= 1),
  body text not null check (char_length(body) between 2 and 2000),
  borough text not null check (borough in ('Manhattan', 'Bronx', 'Brooklyn', 'Queens', 'Staten Island')),
  created_at timestamptz not null default now()
);
create index if not exists community_replies_thread on public.community_replies (post_id, created_at, id);
create index if not exists community_replies_author on public.community_replies (author_id, created_at);

create table if not exists public.community_reports (
  id bigint generated always as identity primary key,
  post_id uuid references public.community_posts (id) on delete cascade,
  reply_id uuid references public.community_replies (id) on delete cascade,
  reporter_id uuid references auth.users (id) on delete set null,
  created_at timestamptz not null default now(),
  check (num_nonnulls(post_id, reply_id) = 1),
  unique (post_id, reporter_id),
  unique (reply_id, reporter_id)
);
create index if not exists community_reports_reporter on public.community_reports (reporter_id, created_at);

comment on table public.community_posts is
  'Public questions on the Community page. Read only through community_list()/community_thread(), which never return author_id.';
comment on table public.community_replies is
  'Public replies on the Community page. Same access as community_posts.';
comment on table public.community_reports is
  'Reports of Community posts and replies. Recorded only; read by the owner from the SQL editor.';

alter table public.community_posts enable row level security;
alter table public.community_replies enable row level security;
alter table public.community_reports enable row level security;
revoke all on table public.community_posts, public.community_replies, public.community_reports
  from public, anon, authenticated;

-- Reading ------------------------------------------------------------------

create or replace function public.community_list(p_limit integer, p_offset integer)
returns jsonb
language sql
stable
security definer
set search_path = ''
as $$
  select jsonb_build_object(
    'total', (select count(*) from public.community_posts),
    'posts', coalesce((
      select jsonb_agg(jsonb_build_object(
               'id', p.id,
               'question', p.question,
               'topic', p.topic,
               'borough', p.borough,
               'day', (p.created_at at time zone 'America/New_York')::date,
               'replies', (select count(*) from public.community_replies r where r.post_id = p.id)
             ) order by p.created_at desc, p.id)
      from (
        select * from public.community_posts
        order by created_at desc, id
        limit least(greatest(coalesce(p_limit, 20), 1), 50)
        offset greatest(coalesce(p_offset, 0), 0)
      ) p
    ), '[]'::jsonb)
  );
$$;

create or replace function public.community_thread(p_post uuid)
returns jsonb
language sql
stable
security definer
set search_path = ''
as $$
  select jsonb_build_object(
    'id', p.id,
    'question', p.question,
    'details', p.details,
    'topic', p.topic,
    'borough', p.borough,
    'day', (p.created_at at time zone 'America/New_York')::date,
    'mine', coalesce(p.author_id = (select auth.uid()), false),
    'replies', coalesce((
      select jsonb_agg(jsonb_build_object(
               'id', r.id,
               'tenant', r.tenant_number,
               'body', r.body,
               'borough', r.borough,
               'day', (r.created_at at time zone 'America/New_York')::date,
               'mine', coalesce(r.author_id = (select auth.uid()), false)
             ) order by r.created_at, r.id)
      from public.community_replies r
      where r.post_id = p.id
    ), '[]'::jsonb)
  )
  from public.community_posts p
  where p.id = p_post;
$$;

-- Writing ------------------------------------------------------------------
-- Each takes a per-account lock first, so two requests at once can't both
-- slip under the daily limit or store the same text twice.

create or replace function public.community_ask(p_question text, p_details text, p_topic text, p_borough text)
returns uuid
language plpgsql
security definer
set search_path = ''
as $$
declare
  v_user uuid := auth.uid();
  v_id uuid;
begin
  if v_user is null then
    raise exception 'sign in first' using errcode = '42501';
  end if;
  perform pg_advisory_xact_lock(hashtextextended('community:' || v_user::text, 0));
  -- A double tap or a reload returns the post that is already there.
  select id into v_id from public.community_posts
   where author_id = v_user and question = p_question and details = coalesce(p_details, '')
     and created_at > now() - interval '1 day'
   limit 1;
  if v_id is not null then
    return v_id;
  end if;
  if (select count(*) from public.community_posts
       where author_id = v_user and created_at > now() - interval '1 day') >= 5 then
    raise exception 'too many today' using errcode = '54000';
  end if;
  insert into public.community_posts (author_id, question, details, topic, borough)
  values (v_user, p_question, coalesce(p_details, ''), p_topic, p_borough)
  returning id into v_id;
  return v_id;
end;
$$;

create or replace function public.community_reply(p_post uuid, p_body text, p_borough text)
returns uuid
language plpgsql
security definer
set search_path = ''
as $$
declare
  v_user uuid := auth.uid();
  v_id uuid;
  v_post public.community_posts;
  v_number integer;
begin
  if v_user is null then
    raise exception 'sign in first' using errcode = '42501';
  end if;
  perform pg_advisory_xact_lock(hashtextextended('community:' || v_user::text, 0));
  select * into v_post from public.community_posts where id = p_post for update;
  if not found then
    raise exception 'not found' using errcode = 'P0002';
  end if;
  select id into v_id from public.community_replies
   where post_id = p_post and author_id = v_user and body = p_body
     and created_at > now() - interval '1 day'
   limit 1;
  if v_id is not null then
    return v_id;
  end if;
  if (select count(*) from public.community_replies
       where author_id = v_user and created_at > now() - interval '1 day') >= 30
     or (select count(*) from public.community_replies where post_id = p_post) >= 200 then
    raise exception 'too many' using errcode = '54000';
  end if;
  if v_post.author_id = v_user then
    v_number := 1;
  else
    select min(tenant_number) into v_number from public.community_replies
     where post_id = p_post and author_id = v_user;
    if v_number is null then
      update public.community_posts set last_tenant = last_tenant + 1
       where id = p_post returning last_tenant into v_number;
    end if;
  end if;
  insert into public.community_replies (post_id, author_id, tenant_number, body, borough)
  values (p_post, v_user, v_number, p_body,
          case when v_post.author_id = v_user then v_post.borough else p_borough end)
  returning id into v_id;
  return v_id;
end;
$$;

-- True if something of the caller's was deleted. Someone else's post and a
-- post that doesn't exist both answer false.
create or replace function public.community_delete(p_kind text, p_id uuid)
returns boolean
language plpgsql
security definer
set search_path = ''
as $$
declare
  v_user uuid := auth.uid();
begin
  if v_user is null then
    raise exception 'sign in first' using errcode = '42501';
  end if;
  if p_kind = 'post' then
    delete from public.community_posts where id = p_id and author_id = v_user;
  elsif p_kind = 'reply' then
    delete from public.community_replies where id = p_id and author_id = v_user;
  else
    raise exception 'bad kind' using errcode = '22023';
  end if;
  return found;
end;
$$;

create or replace function public.community_report(p_kind text, p_id uuid)
returns void
language plpgsql
security definer
set search_path = ''
as $$
declare
  v_user uuid := auth.uid();
begin
  if v_user is null then
    raise exception 'sign in first' using errcode = '42501';
  end if;
  if p_kind is null or p_kind not in ('post', 'reply') then
    raise exception 'bad kind' using errcode = '22023';
  end if;
  perform pg_advisory_xact_lock(hashtextextended('community:' || v_user::text, 0));
  if (select count(*) from public.community_reports
       where reporter_id = v_user and created_at > now() - interval '1 day') >= 50 then
    raise exception 'too many today' using errcode = '54000';
  end if;
  insert into public.community_reports (post_id, reply_id, reporter_id)
  values (case when p_kind = 'post' then p_id end, case when p_kind = 'reply' then p_id end, v_user)
  on conflict do nothing;
exception when foreign_key_violation then
  raise exception 'not found' using errcode = 'P0002';
end;
$$;

revoke all on function public.community_list(integer, integer) from public;
revoke all on function public.community_thread(uuid) from public;
grant execute on function public.community_list(integer, integer) to anon, authenticated;
grant execute on function public.community_thread(uuid) to anon, authenticated;

revoke all on function public.community_ask(text, text, text, text) from public, anon;
revoke all on function public.community_reply(uuid, text, text) from public, anon;
revoke all on function public.community_delete(text, uuid) from public, anon;
revoke all on function public.community_report(text, uuid) from public, anon;
grant execute on function public.community_ask(text, text, text, text) to authenticated;
grant execute on function public.community_reply(uuid, text, text) to authenticated;
grant execute on function public.community_delete(text, uuid) to authenticated;
grant execute on function public.community_report(text, uuid) to authenticated;
