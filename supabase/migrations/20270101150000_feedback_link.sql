-- Let the chat's "Give feedback" link save an answer (feedback.py).
--
-- WHY (design choices, Dec 31 2026): the question could only be answered when
-- the page decided to ask it. The footer link opens the same question, and is
-- recorded as its own trigger so the two can be told apart.
--
-- WHAT CHANGES: 'link' joins 'closing' and 'idle' as an accepted trigger, in
-- the table's check and in submit_feedback(). Nothing else: same columns,
-- same limits, same grants (authenticated may execute, nobody reads).
--
-- APPLY BEFORE deploying the code that shows the link; until then an answer
-- given through it is refused and the page says it couldn't be saved.
--
-- VERSION: NOT APPLIED. Rename this file to the version the live database
-- records when it is (tests/test_migration_names.py).

alter table public.feedback drop constraint if exists feedback_trigger_check;
alter table public.feedback
  add constraint feedback_trigger_check check (trigger in ('closing', 'idle', 'link'));

create or replace function public.submit_feedback(p_rating integer, p_comment text, p_trigger text, p_language text)
returns void
language plpgsql
security definer
set search_path = ''
as $$
begin
  if p_rating is null or p_rating not between 1 and 3 then
    raise exception 'bad rating' using errcode = '22023';
  end if;
  if p_trigger is null or p_trigger not in ('closing', 'idle', 'link') then
    raise exception 'bad trigger' using errcode = '22023';
  end if;
  if p_comment is not null and (p_comment not like 'enc:v%' or char_length(p_comment) > 4000) then
    raise exception 'bad comment' using errcode = '22023';
  end if;
  if (select count(*) from public.feedback where day = current_date) >= 5000 then
    raise exception 'too many today' using errcode = '54000';
  end if;
  insert into public.feedback (rating, comment, trigger, language)
  values (p_rating, p_comment, p_trigger,
          coalesce(nullif(substring(p_language from '^[A-Za-z_]{2,10}$'), ''), 'en'));
end;
$$;

revoke all on function public.submit_feedback(integer, text, text, text) from public, anon;
grant execute on function public.submit_feedback(integer, text, text, text) to authenticated;
