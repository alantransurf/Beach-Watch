-- UC4 Availability History: one row per detected availability change, owned by the user.
-- Run once in the Supabase SQL editor (or `supabase db push`).
create table if not exists public.availability_history (
    id                bigint generated always as identity primary key,
    user_id           uuid not null references auth.users (id) on delete cascade default auth.uid(),
    course_section_id bigint references public.course_sections (id) on delete set null,
    class_nbr         text not null,
    previous_status   text not null,
    new_status        text not null,
    changed_at        timestamptz not null default now(),
    created_at        timestamptz not null default now()
);

create index if not exists availability_history_user_time
    on public.availability_history (user_id, changed_at desc);

alter table public.availability_history enable row level security;

drop policy if exists "Users read their own availability history" on public.availability_history;
create policy "Users read their own availability history"
    on public.availability_history for select
    to authenticated using (auth.uid() = user_id);

drop policy if exists "Users add their own availability history" on public.availability_history;
create policy "Users add their own availability history"
    on public.availability_history for insert
    to authenticated with check (auth.uid() = user_id);

grant select, insert on public.availability_history to authenticated;
