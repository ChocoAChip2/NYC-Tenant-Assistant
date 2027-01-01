-- Checks for the Community page's tables and functions (*_community.sql).
--
-- Run after the migration. Everything is inside one transaction that ROLLS
-- BACK, including the three throwaway accounts. The reports table has an
-- identity column, whose counter a rollback does not wind back. Each check
-- raises if it fails; "all community checks passed" means none did.

begin;

insert into auth.users (id) values
  ('00000000-0000-4000-8000-00000000000a'),
  ('00000000-0000-4000-8000-00000000000b'),
  ('00000000-0000-4000-8000-00000000000c');

do $checks$
declare
  a constant uuid := '00000000-0000-4000-8000-00000000000a';
  b constant uuid := '00000000-0000-4000-8000-00000000000b';
  c constant uuid := '00000000-0000-4000-8000-00000000000c';
  v_post uuid;
  v_reply uuid;
  v_reply_c uuid;
  v_json jsonb;
  v_before integer;
  v_role text;
  v_sql text;
  v_code text;
begin
  select count(*) into v_before from public.community_posts;

  -- As A: ask. A repeat returns the same post.
  perform set_config('role', 'authenticated', true);
  perform set_config('request.jwt.claims', jsonb_build_object('sub', a, 'role', 'authenticated')::text, true);
  v_post := public.community_ask('Is heat required at night?', 'Since Monday.', 'heat', 'Bronx');
  assert v_post = public.community_ask('Is heat required at night?', 'Since Monday.', 'heat', 'Bronx'), 'a double post must be one post';

  -- As B and C: reply. Numbers go 2, 3 and stay with the account.
  perform set_config('request.jwt.claims', jsonb_build_object('sub', b, 'role', 'authenticated')::text, true);
  v_reply := public.community_reply(v_post, 'Call 311.', 'Queens');
  perform set_config('request.jwt.claims', jsonb_build_object('sub', c, 'role', 'authenticated')::text, true);
  v_reply_c := public.community_reply(v_post, 'Keep a log.', 'Brooklyn');
  perform set_config('request.jwt.claims', jsonb_build_object('sub', b, 'role', 'authenticated')::text, true);
  perform public.community_reply(v_post, 'Take photos too.', 'Queens');
  perform set_config('request.jwt.claims', jsonb_build_object('sub', a, 'role', 'authenticated')::text, true);
  perform public.community_reply(v_post, 'Thank you.', 'Queens');
  v_json := public.community_thread(v_post);
  assert (select array_agg((r ->> 'tenant')::int order by (r ->> 'tenant')::int) from jsonb_array_elements(v_json -> 'replies') r) = array[1, 2, 2, 3],
    'tenant numbers: ' || v_json::text;
  assert (select r ->> 'borough' from jsonb_array_elements(v_json -> 'replies') r where r ->> 'tenant' = '1') = 'Bronx',
    'the asker keeps the borough of the question';
  assert (v_json ->> 'mine')::boolean, 'the author sees mine';

  -- What a reader gets back, signed in as someone else and signed out.
  foreach v_role in array array['authenticated', 'anon'] loop
    perform set_config('role', v_role, true);
    perform set_config('request.jwt.claims', case when v_role = 'anon' then '{"role":"anon"}'
      else jsonb_build_object('sub', b, 'role', 'authenticated')::text end, true);
    v_json := public.community_thread(v_post);
    assert not (v_json ->> 'mine')::boolean, 'not mine for ' || v_role;
    v_json := jsonb_build_array(v_json, public.community_list(50, 0));
    assert v_json::text !~ '00000000-0000-4000-8000-00000000000[abc]', 'an account id leaked to ' || v_role;
    assert v_json::text !~* 'author|user|email|reporter', 'an identifying field leaked to ' || v_role;
    -- The tables can't be read, written or deleted from directly.
    foreach v_sql in array array[
      'select author_id from public.community_posts', 'select author_id from public.community_replies',
      'select reporter_id from public.community_reports', 'delete from public.community_posts',
      'delete from public.community_replies', 'update public.community_posts set question = ''changed''',
      format('insert into public.community_posts (author_id, question, topic, borough) values (%L, ''As someone else'', ''heat'', ''Bronx'')', a)]
    loop
      v_code := null;
      begin
        execute v_sql;
      exception when others then
        v_code := sqlstate;
      end;
      assert v_code = '42501', format('%s could run: %s', v_role, v_sql);
    end loop;
  end loop;

  -- Signed out: no writing function runs.
  foreach v_sql in array array[
    'select public.community_ask(''A question'', '''', ''heat'', ''Bronx'')',
    format('select public.community_reply(%L, ''A reply'', ''Bronx'')', v_post),
    format('select public.community_delete(''post'', %L)', v_post),
    format('select public.community_report(''post'', %L)', v_post)]
  loop
    v_code := null;
    begin
      execute v_sql;
    exception when others then
      v_code := sqlstate;
    end;
    assert v_code = '42501', 'anon could run: ' || v_sql;
  end loop;

  -- B can't delete A's question or C's reply, and can delete their own.
  perform set_config('role', 'authenticated', true);
  perform set_config('request.jwt.claims', jsonb_build_object('sub', b, 'role', 'authenticated')::text, true);
  assert not public.community_delete('post', v_post), 'B deleted A''s question';
  assert not public.community_delete('reply', v_reply_c), 'B deleted C''s reply';
  v_json := public.community_thread(v_post);
  assert jsonb_array_length(v_json -> 'replies') = 4, 'nothing may be gone after a refused delete';
  assert public.community_delete('reply', v_reply), 'B could not delete their own reply';
  assert jsonb_array_length(public.community_thread(v_post) -> 'replies') = 3, 'one reply gone';

  -- Reports: one per account and item; a missing item is refused.
  perform public.community_report('post', v_post);
  perform public.community_report('post', v_post);
  perform public.community_report('reply', v_reply_c);
  v_code := null;
  begin
    perform public.community_report('post', gen_random_uuid());
  exception when others then
    v_code := sqlstate;
  end;
  assert v_code = 'P0002', 'a report on nothing was accepted';
  perform set_config('role', 'postgres', true);
  assert (select count(*) from public.community_reports where post_id = v_post) = 1, 'one report per account';
  assert (select count(*) from public.community_reports where reply_id = v_reply_c) = 1, 'the reply report is kept';

  -- Limits and bad input.
  perform set_config('role', 'authenticated', true);
  for i in 1..5 loop
    perform public.community_ask('Question number ' || i, '', 'other', 'Bronx');
  end loop;
  v_code := null;
  begin
    perform public.community_ask('Question number 6', '', 'other', 'Bronx');
  exception when others then
    v_code := sqlstate;
  end;
  assert v_code = '54000', 'the sixth question of the day was accepted';
  perform set_config('request.jwt.claims', jsonb_build_object('sub', c, 'role', 'authenticated')::text, true);
  foreach v_sql in array array[
    'select public.community_ask(''A question'', '''', ''politics'', ''Bronx'')',
    'select public.community_ask(''A question'', '''', ''heat'', ''Albany'')',
    'select public.community_ask(repeat(''x'', 151), '''', ''heat'', ''Bronx'')',
    'select public.community_ask(''A question'', repeat(''x'', 2001), ''heat'', ''Bronx'')']
  loop
    v_code := null;
    begin
      execute v_sql;
    exception when others then
      v_code := sqlstate;
    end;
    assert v_code = '23514', 'accepted: ' || v_sql;
  end loop;

  -- Deleting an account removes its replies, then its questions and their threads.
  perform set_config('role', 'postgres', true);
  delete from auth.users where id = c;
  assert not exists (select 1 from public.community_replies where id = v_reply_c), 'the reply outlived its account';
  delete from auth.users where id = b;
  assert (select count(*) from public.community_reports where post_id = v_post and reporter_id is null) = 1, 'the report lost its account id, not itself';
  delete from auth.users where id = a;
  assert (select count(*) from public.community_posts) = v_before, 'questions outlived their accounts';
  assert not exists (select 1 from public.community_replies where post_id = v_post), 'replies outlived the question';

  raise notice 'all community checks passed';
end;
$checks$;

rollback;
