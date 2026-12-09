-- ═══════════════════════════════════════════════════════════
-- Журнал діагностики: коли і чому зникали сховище й підписка
-- Supabase: SQL Editor → вставити → Run. Повторний запуск безпечний.
-- ═══════════════════════════════════════════════════════════

create table if not exists public.device_events (
  id bigint generated always as identity primary key,
  created_at timestamptz not null default now(),
  kind text not null,        -- storage_reset | resubscribed | resubscribe_failed | state | sw_resubscribed | sw_resubscribe_failed
  epoch text,                -- мітка «епохи» сховища на пристрої (mm_epoch)
  details jsonb not null default '{}'::jsonb
);

create index if not exists device_events_created_at_idx
  on public.device_events (created_at desc);

alter table public.device_events enable row level security;

-- Застосунок лише додає й читає події; змінювати чи видаляти їх з anon-ключа не можна
drop policy if exists "anon insert" on public.device_events;
create policy "anon insert" on public.device_events
  for insert to anon with check (true);

drop policy if exists "anon read" on public.device_events;
create policy "anon read" on public.device_events
  for select to anon using (true);
