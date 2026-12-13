-- VANTEX SINGLE UPGRADE BUNDLE — EXISTING DATABASES ONLY
-- Combines the legacy repair migration and the updated v3 scanner/runtime migration.
-- Apply once in the existing VANTEX Supabase project before deploying this code.
-- DO NOT run database.sql on an existing production database; it is for empty projects only.

-- VANTEX runtime repair migration (safe to re-run).
-- Apply this in Supabase SQL Editor after the current VANTEX schema.
-- It preserves user data and custom exchange selections.

begin;

-- The prediction game's reference source is OKX Spot. Do not rewrite rounds
-- whose baseline has already been locked; only repair unpriced preopen rows.
alter table public.daily_prediction_rounds
  alter column baseline_source set default 'OKX_SPOT_BTCUSDT';

update public.daily_prediction_rounds
set baseline_source = 'OKX_SPOT_BTCUSDT',
    baseline_at = coalesce(baseline_at, opens_at)
where status = 'preopen'
  and baseline_price is null;

-- Ensure Binance and Bybit are both scanned, with OKX retained as a fallback.
-- Existing additional venues selected by the admin are preserved.
insert into public.app_settings(setting_key, setting_value, updated_at)
values ('auto_signal_exchanges', '["binance","bybit","okx"]'::jsonb, now())
on conflict (setting_key) do nothing;

update public.app_settings a
set setting_value = (
  select coalesce(jsonb_agg(to_jsonb(v) order by v), '[]'::jsonb)
  from (
    select distinct value as v
    from jsonb_array_elements_text(
      case when jsonb_typeof(a.setting_value) = 'array'
           then a.setting_value else '[]'::jsonb end
    ) as current_values(value)
    union select 'binance'
    union select 'bybit'
    union select 'okx'
  ) venues
),
updated_at = now()
where a.setting_key = 'auto_signal_exchanges';

-- Singleton lease used by the application to prevent simultaneous long-pollers
-- and duplicate background workers across Render replicas/deployments.
create table if not exists public.vantex_service_leases (
  service_name text primary key,
  owner_id uuid not null,
  expires_at timestamptz not null,
  updated_at timestamptz not null default now()
);
alter table public.vantex_service_leases enable row level security;
revoke all on public.vantex_service_leases from public, anon, authenticated;
grant select, insert, update, delete on public.vantex_service_leases to service_role;

create or replace function public.acquire_vantex_instance_lease(
  p_owner uuid, p_ttl_seconds integer default 120
) returns boolean
language plpgsql security definer set search_path=public as $$
declare acquired boolean := false;
begin
  if p_owner is null then raise exception 'Lease owner is required'; end if;
  insert into public.vantex_service_leases(service_name, owner_id, expires_at, updated_at)
  values ('telegram-bot', p_owner, now() + make_interval(secs => greatest(30, least(coalesce(p_ttl_seconds,120),300))), now())
  on conflict (service_name) do update
    set owner_id=excluded.owner_id, expires_at=excluded.expires_at, updated_at=now()
    where public.vantex_service_leases.expires_at <= now()
       or public.vantex_service_leases.owner_id = excluded.owner_id
  returning true into acquired;
  return coalesce(acquired,false);
end;
$$;

create or replace function public.renew_vantex_instance_lease(
  p_owner uuid, p_ttl_seconds integer default 120
) returns boolean
language plpgsql security definer set search_path=public as $$
declare renewed boolean := false;
begin
  update public.vantex_service_leases
     set expires_at=now() + make_interval(secs => greatest(30, least(coalesce(p_ttl_seconds,120),300))),
         updated_at=now()
   where service_name='telegram-bot' and owner_id=p_owner and expires_at>now();
  renewed := found;
  return renewed;
end;
$$;

create or replace function public.release_vantex_instance_lease(p_owner uuid)
returns boolean
language plpgsql security definer set search_path=public as $$
declare released boolean := false;
begin
  delete from public.vantex_service_leases
   where service_name='telegram-bot' and owner_id=p_owner;
  released := found;
  return released;
end;
$$;

revoke all on function public.acquire_vantex_instance_lease(uuid,integer) from public,anon,authenticated;
revoke all on function public.renew_vantex_instance_lease(uuid,integer) from public,anon,authenticated;
revoke all on function public.release_vantex_instance_lease(uuid) from public,anon,authenticated;
grant execute on function public.acquire_vantex_instance_lease(uuid,integer) to service_role;
grant execute on function public.renew_vantex_instance_lease(uuid,integer) to service_role;
grant execute on function public.release_vantex_instance_lease(uuid) to service_role;

notify pgrst, 'reload schema';


-- Add all requested CCXT venues to the supported exchange registry.
-- Preserve administrator selections while adding the complete default venue set.
update public.app_settings a
set setting_value=(
  select coalesce(jsonb_agg(to_jsonb(v) order by ord), '[]'::jsonb)
  from (
    select value as v, min(ord) as ord from (
      select value, ord from jsonb_array_elements_text(
        case when jsonb_typeof(a.setting_value)='array' then a.setting_value else '[]'::jsonb end
      ) with ordinality as existing(value,ord)
      union all
      select v, 100+ord from unnest(array['binance','coinbase','okx','bybit','kraken','bitget','gate','mexc','kucoin','cryptocom']) with ordinality as defaults(v,ord)
    ) all_values group by value
  ) ordered
), updated_at=now()
where setting_key='auto_signal_exchanges';
insert into public.app_settings(setting_key,setting_value,updated_at)
values('auto_signal_exchanges','["binance","coinbase","okx","bybit","kraken","bitget","gate","mexc","kucoin","cryptocom"]'::jsonb,now())
on conflict(setting_key) do nothing;

-- Update screening thresholds only when they still equal the shipped restrictive defaults.
update public.app_settings set setting_value='0.20'::jsonb,updated_at=now() where setting_key='max_spread_pct' and setting_value='0.10'::jsonb;
update public.app_settings set setting_value='100000'::jsonb,updated_at=now() where setting_key='min_quote_volume_usdt' and setting_value='250000'::jsonb;
update public.app_settings set setting_value='65'::jsonb,updated_at=now() where setting_key='min_confluence_score' and setting_value='80'::jsonb;
update public.app_settings set setting_value='2'::jsonb,updated_at=now() where setting_key='min_strategy_agreement' and setting_value='3'::jsonb;
update public.app_settings set setting_value='1.0'::jsonb,updated_at=now() where setting_key='min_relative_volume' and setting_value='1.2'::jsonb;
update public.app_settings set setting_value='30'::jsonb,updated_at=now() where setting_key='auto_signal_batch_size' and setting_value in ('8'::jsonb,'12'::jsonb);

-- The scanner diagnostics table is required by the admin diagnostics screen and scan worker.
create table if not exists public.scanner_diagnostics (
  id bigserial primary key,
  exchange_id text not null,
  market_type text not null check(market_type in ('spot','futures')),
  symbol text not null,
  timeframe text not null,
  status text not null check(status in ('started','candidate_created','rejected','error','duplicate_attempt','duplicate_candidate')),
  reason text,
  details jsonb not null default '{}'::jsonb,
  created_at timestamptz not null default now(),
  finished_at timestamptz
);
create index if not exists scanner_diagnostics_created_idx on public.scanner_diagnostics(created_at desc);
create index if not exists scanner_diagnostics_status_idx on public.scanner_diagnostics(status,created_at desc);
alter table public.scanner_diagnostics enable row level security;
revoke all on public.scanner_diagnostics from public,anon,authenticated;
grant select,insert,update,delete on public.scanner_diagnostics to service_role;
grant usage,select on sequence public.scanner_diagnostics_id_seq to service_role;

-- Expand existing exchange constraints for the requested CCXT ids.
alter table public.signals drop constraint if exists signals_exchange_id_check;
alter table public.signals add constraint signals_exchange_id_check check(exchange_id in ('binance','coinbase','okx','bybit','kraken','bitget','gate','mexc','kucoin','cryptocom'));
alter table public.price_alerts drop constraint if exists price_alerts_exchange_id_check;
alter table public.price_alerts add constraint price_alerts_exchange_id_check check(exchange_id in ('binance','coinbase','okx','bybit','kraken','bitget','gate','mexc','kucoin','cryptocom'));

-- Atomic admin campaign-setting update (supports clearing nullable timestamps repeatedly).
create or replace function public.update_first100_campaign_setting(p_key text,p_value jsonb,p_uid bigint)
returns jsonb language plpgsql security definer set search_path=public as $$
begin
  if p_key not in ('first100_enabled','first100_max_users','first100_reward_days','first100_starts_at','first100_ends_at') then
    raise exception 'Unsupported campaign setting key';
  end if;
  update public.first100_campaign set
    enabled = case when p_key='first100_enabled' then (p_value #>> '{}')::boolean else enabled end,
    max_users = case when p_key='first100_max_users' then (p_value #>> '{}')::integer else max_users end,
    reward_days = case when p_key='first100_reward_days' then (p_value #>> '{}')::integer else reward_days end,
    starts_at = case when p_key='first100_starts_at' then case when p_value='null'::jsonb then null else (p_value #>> '{}')::timestamptz end else starts_at end,
    ends_at = case when p_key='first100_ends_at' then case when p_value='null'::jsonb then null else (p_value #>> '{}')::timestamptz end else ends_at end
  where id=1;
  if not found then raise exception 'first100_campaign row id=1 is missing'; end if;
  insert into public.app_settings(setting_key,setting_value,updated_by,updated_at)
  values(p_key,p_value,p_uid,now())
  on conflict(setting_key) do update set setting_value=excluded.setting_value,updated_by=excluded.updated_by,updated_at=now();
  return jsonb_build_object('ok',true,'key',p_key,'value',p_value);
end;
$$;
revoke all on function public.update_first100_campaign_setting(text,jsonb,bigint) from public,anon,authenticated;
grant execute on function public.update_first100_campaign_setting(text,jsonb,bigint) to service_role;


-- Ensure the complete scanner persistence and retry primitives exist on older deployments.
create table if not exists public.signal_distribution_jobs (
  id bigserial primary key,
  signal_id bigint not null unique references public.signals(id) on delete restrict,
  status text not null default 'pending' check(status in ('pending','done','failed')),
  attempts integer not null default 0,
  last_error text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
alter table public.signal_distribution_jobs enable row level security;
create index if not exists signal_distribution_pending_idx on public.signal_distribution_jobs(status,created_at);
create table if not exists public.auto_signal_scan_keys (
  dedupe_key text primary key,
  signal_id bigint references public.signals(id) on delete restrict,
  created_at timestamptz not null default now()
);
create table if not exists public.auto_signal_scan_attempts (
  dedupe_key text primary key,
  claimed_at timestamptz not null default now(),
  completed_at timestamptz
);
alter table public.auto_signal_scan_attempts add column if not exists completed_at timestamptz;
alter table public.auto_signal_scan_keys enable row level security;
alter table public.auto_signal_scan_attempts enable row level security;

create or replace function public.claim_auto_signal_scan_attempt(p_dedupe_key text)
returns boolean language plpgsql security definer set search_path=public as $$
declare inserted_key text;
begin
  if p_dedupe_key is null or length(p_dedupe_key)<10 then raise exception 'Invalid scan attempt key'; end if;
  insert into public.auto_signal_scan_attempts(dedupe_key,claimed_at,completed_at)
    values(p_dedupe_key,now(),null)
  on conflict(dedupe_key) do update set claimed_at=now()
    where auto_signal_scan_attempts.completed_at is null
      and auto_signal_scan_attempts.claimed_at < now()-interval '10 minutes'
  returning dedupe_key into inserted_key;
  return inserted_key is not null;
end;
$$;
create or replace function public.complete_auto_signal_scan_attempt(p_dedupe_key text)
returns void language sql security definer set search_path=public as $$
  update public.auto_signal_scan_attempts set completed_at=now()
  where dedupe_key=p_dedupe_key and completed_at is null;
$$;
create or replace function public.release_auto_signal_scan_attempt(p_dedupe_key text)
returns void language sql security definer set search_path=public as $$
  delete from public.auto_signal_scan_attempts where dedupe_key=p_dedupe_key and completed_at is null;
$$;
create or replace function public.create_auto_signal_candidate(p_signal jsonb,p_dedupe_key text)
returns bigint language plpgsql security definer set search_path=public as $$
declare claimed text; sid bigint;
begin
  if p_dedupe_key is null or length(p_dedupe_key)<10 then raise exception 'Invalid scan dedupe key'; end if;
  insert into public.auto_signal_scan_keys(dedupe_key) values(p_dedupe_key)
    on conflict(dedupe_key) do nothing returning dedupe_key into claimed;
  if claimed is null then return null; end if;
  sid:=public.create_signal_candidate(p_signal,'Automated scheduled SHADOW scan candidate');
  update public.auto_signal_scan_keys set signal_id=sid where dedupe_key=p_dedupe_key;
  insert into public.signal_distribution_jobs(signal_id) values(sid) on conflict(signal_id) do nothing;
  return sid;
end;
$$;
revoke all on function public.claim_auto_signal_scan_attempt(text) from public,anon,authenticated;
revoke all on function public.complete_auto_signal_scan_attempt(text) from public,anon,authenticated;
revoke all on function public.release_auto_signal_scan_attempt(text) from public,anon,authenticated;
revoke all on function public.create_auto_signal_candidate(jsonb,text) from public,anon,authenticated;
grant execute on function public.claim_auto_signal_scan_attempt(text) to service_role;
grant execute on function public.complete_auto_signal_scan_attempt(text) to service_role;
grant execute on function public.release_auto_signal_scan_attempt(text) to service_role;
grant execute on function public.create_auto_signal_candidate(jsonb,text) to service_role;
grant select,insert,update,delete on public.auto_signal_scan_keys,public.auto_signal_scan_attempts,public.signal_distribution_jobs to service_role;
grant usage,select on sequence public.signal_distribution_jobs_id_seq to service_role;

notify pgrst,'reload schema';

commit;

-- VANTEX v3 migration: durable uptime/downtime tracking and full scanner defaults.
-- Safe to run more than once. Apply in Supabase SQL Editor before deploying v3.
begin;

create table if not exists public.vantex_runtime_sessions (
  session_id uuid primary key,
  owner_id uuid not null,
  status text not null check (status in ('running','stopped','interrupted')),
  started_at timestamptz not null,
  last_heartbeat_at timestamptz not null,
  ended_at timestamptz,
  heartbeat_interval_seconds integer not null default 30 check (heartbeat_interval_seconds between 10 and 300),
  uptime_seconds bigint not null default 0 check (uptime_seconds >= 0),
  estimated_downtime_seconds bigint check (estimated_downtime_seconds is null or estimated_downtime_seconds >= 0),
  interruption_detected_at timestamptz,
  stop_reason text,
  created_at timestamptz not null default now()
);
create index if not exists vantex_runtime_sessions_started_idx
  on public.vantex_runtime_sessions(started_at desc);
alter table public.vantex_runtime_sessions enable row level security;
revoke all on public.vantex_runtime_sessions from public, anon, authenticated;
grant select, insert, update on public.vantex_runtime_sessions to service_role;

-- All configured venues; adapters only scan market types actually listed by each venue.
insert into public.app_settings(setting_key,setting_value,updated_at) values
 ('auto_signal_exchanges','["binance","coinbase","okx","bybit","kraken","bitget","gate","mexc","kucoin","cryptocom"]'::jsonb,now()),
 ('auto_signal_markets','["spot","futures"]'::jsonb,now()),
 ('auto_signal_timeframes','["5m","15m","30m","1h","4h","1d","1w"]'::jsonb,now()),
 ('auto_signal_interval_seconds','10'::jsonb,now()),
 ('auto_signal_batch_size','240'::jsonb,now())
on conflict (setting_key) do update set setting_value=excluded.setting_value,updated_at=now();

notify pgrst, 'reload schema';
commit;
