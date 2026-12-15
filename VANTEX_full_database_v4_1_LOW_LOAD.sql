-- ============================================================================
-- VANTEX ADAPTIVE ENGINE V4 — COMPLETE SUPABASE DATABASE INSTALLER
-- For a NEW / EMPTY Supabase project only.
-- Includes the complete base schema, V3 runtime/scanner schema, and V4 upgrades.
-- Run this entire file once in Supabase SQL Editor on an empty project.
-- DO NOT run this full installer over an existing production database.
-- Existing installations should use the separate vantex_upgrade.sql file.
-- Keep the Supabase service-role key server-side only; never expose it to clients.
-- ============================================================================

-- >>> PART 1: CONSOLIDATED VANTEX BASE SCHEMA <<<

-- VANTEX complete MVP schema bundle. Run this file once in Supabase SQL Editor.

-- VANTEX Trading Bot schema v0.3
-- Run once in Supabase SQL Editor. The bot uses the service-role key server-side only.

create table if not exists public.users (
 id bigserial primary key,
 telegram_id bigint not null unique,
 username text,
 first_name text,
 language text not null default 'ar' check(language in ('ar','en','hi')),
 created_at timestamptz not null default now(),
 updated_at timestamptz not null default now()
);

create table if not exists public.app_settings (
 id bigserial primary key,
 setting_key text not null unique,
 setting_value jsonb not null,
 updated_by bigint,
 updated_at timestamptz not null default now()
);

create table if not exists public.signals (
 id bigserial primary key,
 exchange_id text not null check(exchange_id in ('binance','coinbase','okx','bybit','kraken','bitget','gate','mexc','kucoin','cryptocom')),
 market_type text not null check(market_type in ('spot','futures')),
 symbol text not null,
 direction text not null check(direction in ('LONG','SHORT')),
 lifecycle_state text not null default 'CANDIDATE' check(lifecycle_state in
  ('CANDIDATE','VALIDATING','APPROVED','ACTIVE','ENTRY_TRIGGERED','PARTIALLY_COMPLETED',
   'TP_REACHED','SL_REACHED','TIME_EXIT','CANCELLED','EXPIRED_WITHOUT_ENTRY','DATA_GAP')),
 quality_score numeric check(quality_score between 0 and 100),
 success_probability numeric check(success_probability between 0 and 1),
 execution_quality numeric check(execution_quality between 0 and 100),
 strategy_id text,
 model_version text,
 payload jsonb not null default '{}'::jsonb,
 issued_at timestamptz,
 created_at timestamptz not null default now(),
 constraint spot_has_no_short check (market_type <> 'spot' or direction = 'LONG')
);

-- Make the critical Spot-only direction rule effective on existing installations too.
alter table public.signals drop constraint if exists spot_has_no_short;
alter table public.signals add constraint spot_has_no_short
 check (market_type <> 'spot' or direction = 'LONG');

create table if not exists public.signal_events (
 id bigserial primary key,
 signal_id bigint not null references public.signals(id) on delete restrict,
 previous_state text,
 new_state text not null,
 reason text not null,
 event_payload jsonb not null default '{}'::jsonb,
 created_at timestamptz not null default now()
);

create table if not exists public.signal_calibration_observations (
  id bigserial primary key,
  signal_id bigint not null unique references public.signals(id) on delete restrict,
  raw_probability numeric not null check (raw_probability > 0 and raw_probability < 1),
  outcome smallint not null check (outcome in (0,1)),
  prediction_at timestamptz not null,
  outcome_at timestamptz not null,
  created_at timestamptz not null default now(),
  constraint forecast_precedes_outcome check (prediction_at < outcome_at)
);
create index if not exists idx_signal_calibration_prediction_at
  on public.signal_calibration_observations(prediction_at asc);
alter table public.signal_calibration_observations enable row level security;

create or replace function public.capture_signal_calibration_on_resolution()
returns trigger language plpgsql security invoker set search_path=public as $$
begin
  if new.lifecycle_state in ('TP_REACHED','SL_REACHED','TIME_EXIT')
     and new.outcome_label in ('WIN','LOSS')
     and new.success_probability is not null
     and new.success_probability>0 and new.success_probability<1
     and coalesce(new.issued_at,new.created_at)<coalesce(new.resolved_at,now()) then
    insert into public.signal_calibration_observations(
      signal_id,raw_probability,outcome,prediction_at,outcome_at
    ) values (
      new.id,new.success_probability,
      case when new.outcome_label='WIN' then 1 else 0 end,
      coalesce(new.issued_at,new.created_at),coalesce(new.resolved_at,now())
    ) on conflict(signal_id) do nothing;
  end if;
  return new;
end; $$;

create table if not exists public.audit_logs (
 id bigserial primary key,
 actor_telegram_id bigint,
 action text not null,
 details jsonb not null default '{}'::jsonb,
 created_at timestamptz not null default now()
);

create index if not exists idx_users_telegram_id on public.users(telegram_id);
create index if not exists idx_signals_created_at on public.signals(created_at desc);
create index if not exists idx_signals_state_market on public.signals(lifecycle_state, market_type);
create index if not exists idx_signal_events_signal_id on public.signal_events(signal_id, created_at);
create index if not exists idx_audit_logs_created_at on public.audit_logs(created_at desc);

-- Candidate creation and initial event are atomic.
create or replace function public.create_signal_candidate(p_signal jsonb, p_reason text)
returns bigint
language plpgsql
security invoker
set search_path = public
as $$
declare new_id bigint;
begin
  if p_signal->>'market_type' not in ('spot','futures') then
    raise exception 'Unsupported market type';
  end if;
  if p_signal->>'market_type' = 'spot' and p_signal->>'direction' <> 'LONG' then
    raise exception 'Spot candidates must be LONG-only';
  end if;
  insert into public.signals (
    exchange_id, market_type, symbol, direction, lifecycle_state,
    quality_score, success_probability, execution_quality,
    strategy_id, model_version, payload, issued_at
  ) values (
    p_signal->>'exchange_id', p_signal->>'market_type', p_signal->>'symbol',
    p_signal->>'direction', 'CANDIDATE', null, null, null,
    p_signal->>'strategy_id', p_signal->>'model_version',
    coalesce(p_signal->'payload','{}'::jsonb),
    nullif(p_signal->>'issued_at','')::timestamptz
  ) returning id into new_id;

  insert into public.signal_events(signal_id, previous_state, new_state, reason, event_payload)
  values (new_id, null, 'CANDIDATE', coalesce(p_reason,'Candidate created'), '{}'::jsonb);
  return new_id;
end;
$$;

-- Strict lifecycle transition function. Terminal states cannot be reopened.
create or replace function public.transition_signal(
  p_signal_id bigint, p_new_state text, p_reason text, p_event_payload jsonb default '{}'::jsonb
)
returns bigint
language plpgsql
security invoker
set search_path = public
as $$
declare old_state text; allowed boolean := false;
begin
  select lifecycle_state into old_state
  from public.signals where id = p_signal_id for update;
  if old_state is null then raise exception 'Signal not found'; end if;

  allowed := case old_state
    when 'CANDIDATE' then p_new_state in ('VALIDATING','CANCELLED')
    when 'VALIDATING' then p_new_state in ('APPROVED','CANCELLED')
    when 'APPROVED' then p_new_state in ('ACTIVE','CANCELLED','EXPIRED_WITHOUT_ENTRY')
    when 'ACTIVE' then p_new_state in ('ENTRY_TRIGGERED','CANCELLED','EXPIRED_WITHOUT_ENTRY')
    when 'ENTRY_TRIGGERED' then p_new_state in ('PARTIALLY_COMPLETED','TP_REACHED','SL_REACHED','TIME_EXIT')
    when 'PARTIALLY_COMPLETED' then p_new_state in ('TP_REACHED','SL_REACHED','TIME_EXIT')
    else false
  end;
  if not allowed then raise exception 'Invalid signal transition: % -> %', old_state, p_new_state; end if;

  update public.signals set lifecycle_state = p_new_state where id = p_signal_id;
  insert into public.signal_events(signal_id, previous_state, new_state, reason, event_payload)
  values (p_signal_id, old_state, p_new_state, coalesce(p_reason,'State transition'),
          coalesce(p_event_payload,'{}'::jsonb));
  return p_signal_id;
end;
$$;

-- Restrict direct public access. Server-side service_role requests bypass RLS.
alter table public.users enable row level security;
alter table public.app_settings enable row level security;
alter table public.signals enable row level security;
alter table public.signal_events enable row level security;
alter table public.audit_logs enable row level security;


-- VANTEX MVP services schema v0.4. Run after schema.sql.
alter table public.users add column if not exists referred_by bigint references public.users(telegram_id);
alter table public.users add column if not exists onboarding_complete boolean not null default false;

create table if not exists public.subscriptions (
 id bigserial primary key, telegram_id bigint not null references public.users(telegram_id),
 tier text not null check(tier in ('free','vip','vip_pro')),
 starts_at timestamptz not null default now(), expires_at timestamptz,
 status text not null default 'active' check(status in ('active','expired','cancelled')),
 source text not null default 'system', created_at timestamptz not null default now()
);
alter table public.subscriptions add column if not exists payment_payload text unique;
create index if not exists subscriptions_user_expiry_idx on public.subscriptions(telegram_id,expires_at desc);

create table if not exists public.payment_orders (
 payload text primary key, telegram_id bigint not null references public.users(telegram_id),
 tier text not null check(tier in ('vip','vip_pro')), amount_stars integer not null check(amount_stars>0),
 duration_days integer not null check(duration_days>0), status text not null default 'pending'
  check(status in ('pending','paid','expired','refunded')),
 telegram_payment_charge_id text unique, provider_payment_charge_id text,
 created_at timestamptz not null default now(), expires_at timestamptz not null default (now()+interval '15 minutes'), paid_at timestamptz
);
create table if not exists public.points_ledger (
 id bigserial primary key, telegram_id bigint not null references public.users(telegram_id),
 points integer not null check(points<>0), task_key text not null, reference_id text,
 details jsonb not null default '{}'::jsonb, created_at timestamptz not null default now(),
 unique(telegram_id,task_key,reference_id)
);
create table if not exists public.referral_events (
 id bigserial primary key, referrer_id bigint not null references public.users(telegram_id),
 referred_id bigint not null unique references public.users(telegram_id),
 created_at timestamptz not null default now()
);
create table if not exists public.first100_campaign (
 id integer primary key default 1 check(id=1), enabled boolean not null default true,
 max_users integer not null default 100 check(max_users>0), reward_days integer not null default 30 check(reward_days>0),
 tier text not null default 'vip' check(tier='vip'), starts_at timestamptz, ends_at timestamptz
);
insert into public.first100_campaign(id) values(1) on conflict do nothing;
create table if not exists public.first100_awards (
 id bigserial primary key, telegram_id bigint not null unique references public.users(telegram_id),
 awarded_at timestamptz not null default now(), expires_at timestamptz not null, campaign_slot integer not null unique
);
create table if not exists public.notification_preferences (
 telegram_id bigint primary key references public.users(telegram_id),
 signals boolean not null default true, price_alerts boolean not null default true,
 market_updates boolean not null default false, marketing boolean not null default false,
 quiet_start time, quiet_end time, updated_at timestamptz not null default now()
);
create table if not exists public.price_alerts (
 id bigserial primary key, telegram_id bigint not null references public.users(telegram_id),
 exchange_id text not null check(exchange_id in ('binance','coinbase','okx','bybit','kraken','bitget','gate','mexc','kucoin','cryptocom')),
 market_type text not null check(market_type in ('spot','futures')), symbol text not null,
 target_price numeric not null check(target_price>0), condition text not null check(condition in ('above','below')),
 active boolean not null default true, triggered_at timestamptz, created_at timestamptz not null default now()
);
create table if not exists public.portfolio_holdings (
 id bigserial primary key, telegram_id bigint not null references public.users(telegram_id),
 asset text not null, quantity numeric not null check(quantity>0), average_entry numeric not null check(average_entry>0),
 updated_at timestamptz not null default now(), unique(telegram_id,asset)
);
create table if not exists public.affiliate_links (
 id bigserial primary key, exchange_name text not null unique, url text not null,
 description text not null default '', enabled boolean not null default true, sort_order integer not null default 100,
 disclosure text not null default 'قد نحصل على عمولة عند التسجيل عبر هذا الرابط.', created_at timestamptz not null default now()
);
create table if not exists public.affiliate_clicks (
 id bigserial primary key, link_id bigint not null references public.affiliate_links(id),
 telegram_id bigint references public.users(telegram_id), clicked_at timestamptz not null default now()
);
create table if not exists public.notification_outbox (
 id bigserial primary key, telegram_id bigint not null references public.users(telegram_id),
 category text not null, dedupe_key text not null unique, message text not null,
 status text not null default 'pending' check(status in ('pending','sent','failed')),
 attempts integer not null default 0, next_attempt_at timestamptz not null default now(),
 created_at timestamptz not null default now(), sent_at timestamptz
);

-- Default commercial settings. Every value can be changed from the admin commands.
insert into public.app_settings(setting_key,setting_value) values
 ('vip_price_stars','399'::jsonb),('vip_pro_price_stars','999'::jsonb),
 ('vip_duration_days','30'::jsonb),('vip_pro_duration_days','30'::jsonb),
 ('free_daily_signal_limit','2'::jsonb),('referral_points','2'::jsonb),
 ('registration_points','10'::jsonb),('channel_points','20'::jsonb),
 ('profile_points','15'::jsonb),('activity_3d_points','20'::jsonb),
 ('activity_7d_points','40'::jsonb),('activity_30d_points','100'::jsonb),
 ('points_per_vip_day','100'::jsonb),('mandatory_channels','["https://t.me/VANTEX_Trading1","https://t.me/VANTEX_Trading2"]'::jsonb),
 ('first100_enabled','true'::jsonb),('signal_mode','"SHADOW"'::jsonb),
 ('free_benefits','["Market overview","Up to 2 qualifying signals/day","Basic alerts and portfolio"]'::jsonb),
 ('vip_benefits','["Higher signal and alert limits","Detailed technical analysis","Extended history and statistics"]'::jsonb),
 ('vip_pro_benefits','["Advanced liquidity and strategy analysis","Advanced risk tools","Extended market data when available"]'::jsonb),
 ('vip_annual_price_stars','4788'::jsonb),('vip_pro_annual_price_stars','11988'::jsonb),('free_price_alert_limit','3'::jsonb),('vip_price_alert_limit','15'::jsonb),('vip_pro_price_alert_limit','50'::jsonb),('max_spread_pct','0.20'::jsonb),('min_quote_volume_usdt','100000'::jsonb),('min_confluence_score','65'::jsonb),('min_strategy_agreement','2'::jsonb),('min_relative_volume','1.0'::jsonb)
 on conflict(setting_key) do nothing;

create or replace function public.claim_first100(p_telegram_id bigint)
returns jsonb language plpgsql security definer set search_path=public as $$
declare c public.first100_campaign%rowtype; n integer; expiry timestamptz; slot integer;
begin
 select * into c from public.first100_campaign where id=1 for update;
 if not found or not c.enabled then return jsonb_build_object('awarded',false,'reason','disabled'); end if;
 if c.starts_at is not null and now()<c.starts_at then return jsonb_build_object('awarded',false,'reason','not_started'); end if;
 if c.ends_at is not null and now()>c.ends_at then return jsonb_build_object('awarded',false,'reason','ended'); end if;
 if exists(select 1 from public.first100_awards where telegram_id=p_telegram_id) then
  return jsonb_build_object('awarded',false,'reason','already_awarded'); end if;
 select count(*) into n from public.first100_awards;
 if n>=c.max_users then return jsonb_build_object('awarded',false,'reason','full'); end if;
 slot:=n+1; expiry:=now()+make_interval(days=>c.reward_days);
 insert into public.first100_awards(telegram_id,expires_at,campaign_slot) values(p_telegram_id,expiry,slot);
 insert into public.subscriptions(telegram_id,tier,starts_at,expires_at,source)
 values(p_telegram_id,'vip',now(),expiry,'first100');
 return jsonb_build_object('awarded',true,'slot',slot,'expires_at',expiry);
end $$;

create or replace function public.award_points(p_telegram_id bigint,p_points integer,p_task_key text,p_reference_id text,p_details jsonb default '{}'::jsonb)
returns boolean language plpgsql security definer set search_path=public as $$
begin
 if p_points=0 then return false; end if;
 insert into public.points_ledger(telegram_id,points,task_key,reference_id,details)
 values(p_telegram_id,p_points,p_task_key,coalesce(p_reference_id,''),coalesce(p_details,'{}'::jsonb))
 on conflict(telegram_id,task_key,reference_id) do nothing;
 return found;
end $$;

create or replace function public.complete_stars_payment(p_payload text,p_telegram_id bigint,p_total_amount integer,p_currency text,p_charge_id text,p_provider_charge_id text)
returns jsonb language plpgsql security definer set search_path=public as $$
declare o public.payment_orders%rowtype; new_expiry timestamptz; current_expiry timestamptz;
begin
 select * into o from public.payment_orders where payload=p_payload for update;
 if not found then raise exception 'Unknown payment payload'; end if;
 if o.telegram_id<>p_telegram_id or o.amount_stars<>p_total_amount or p_currency<>'XTR' then raise exception 'Payment identity, amount or currency mismatch'; end if;
 if o.status='paid' then
  if o.telegram_payment_charge_id<>p_charge_id then raise exception 'Order already fulfilled with a different charge'; end if;
  return jsonb_build_object('ok',true,'duplicate',true);
 end if;
 if o.status<>'pending' then raise exception 'Payment order is not pending'; end if;
 if o.expires_at<now() then update public.payment_orders set status='expired' where payload=p_payload; raise exception 'Payment order expired'; end if;
 if exists(select 1 from public.payment_orders where telegram_payment_charge_id=p_charge_id) then
  raise exception 'Charge already used'; end if;
 update public.payment_orders set status='paid',telegram_payment_charge_id=p_charge_id,
  provider_payment_charge_id=p_provider_charge_id,paid_at=now() where payload=p_payload;
 select max(expires_at) into current_expiry from public.subscriptions
  where telegram_id=o.telegram_id and tier=o.tier and status='active' and expires_at>now();
 new_expiry:=greatest(coalesce(current_expiry,now()),now())+make_interval(days=>o.duration_days);
 insert into public.subscriptions(telegram_id,tier,starts_at,expires_at,source,payment_payload)
 values(o.telegram_id,o.tier,now(),new_expiry,'telegram_stars',p_payload);
 insert into public.audit_logs(actor_telegram_id,action,details)
 values(o.telegram_id,'stars_payment_completed',jsonb_build_object('payload',p_payload,'stars',o.amount_stars,'tier',o.tier));
 return jsonb_build_object('ok',true,'tier',o.tier,'expires_at',new_expiry);
end $$;

create or replace function public.redeem_points(p_telegram_id bigint,p_points integer,p_days integer)
returns jsonb language plpgsql security definer set search_path=public as $$
declare balance integer; expiry timestamptz;
begin
 if p_points<=0 or p_days<=0 then raise exception 'Invalid redemption'; end if;
 perform pg_advisory_xact_lock(p_telegram_id);
 select coalesce(sum(points),0) into balance from public.points_ledger where telegram_id=p_telegram_id;
 if balance<p_points then raise exception 'Insufficient points'; end if;
 insert into public.points_ledger(telegram_id,points,task_key,reference_id)
 values(p_telegram_id,-p_points,'vip_redemption',gen_random_uuid()::text);
 select max(expires_at) into expiry from public.subscriptions where telegram_id=p_telegram_id and tier='vip' and status='active' and expires_at>now();
 expiry:=greatest(coalesce(expiry,now()),now())+make_interval(days=>p_days);
 insert into public.subscriptions(telegram_id,tier,starts_at,expires_at,source)
 values(p_telegram_id,'vip',now(),expiry,'points_redemption');
 return jsonb_build_object('ok',true,'remaining_points',balance-p_points,'expires_at',expiry);
end $$;

alter table public.subscriptions enable row level security;
alter table public.payment_orders enable row level security;
alter table public.points_ledger enable row level security;
alter table public.referral_events enable row level security;
alter table public.first100_campaign enable row level security;
alter table public.first100_awards enable row level security;
alter table public.notification_preferences enable row level security;
alter table public.price_alerts enable row level security;
alter table public.portfolio_holdings enable row level security;
alter table public.affiliate_links enable row level security;
alter table public.affiliate_clicks enable row level security;
alter table public.notification_outbox enable row level security;

create table if not exists public.adsgram_sessions (
 id bigserial primary key, telegram_id bigint not null references public.users(telegram_id),
 status text not null default 'pending' check(status in ('pending','rewarded','expired')),
 points_awarded integer not null default 0, created_at timestamptz not null default now(),
 rewarded_at timestamptz
);
create unique index if not exists adsgram_one_pending_per_user_idx on public.adsgram_sessions(telegram_id) where status='pending';
create index if not exists adsgram_sessions_pending_idx on public.adsgram_sessions(telegram_id,created_at desc) where status='pending';
alter table public.adsgram_sessions enable row level security;

create or replace function public.claim_adsgram_reward(p_telegram_id bigint,p_points integer,p_daily_limit integer)
returns jsonb language plpgsql security definer set search_path=public as $$
declare s public.adsgram_sessions%rowtype; n integer;
begin
 if p_points<=0 or p_daily_limit<=0 then return jsonb_build_object('ok',false,'reason','reward_disabled'); end if;
 perform pg_advisory_xact_lock(p_telegram_id);
 select count(*) into n from public.adsgram_sessions where telegram_id=p_telegram_id and status='rewarded' and rewarded_at>now()-interval '24 hours';
 if n>=p_daily_limit then return jsonb_build_object('ok',false,'reason','daily_limit'); end if;
 select * into s from public.adsgram_sessions where telegram_id=p_telegram_id and status='pending' and created_at>now()-interval '1 hour' order by created_at desc limit 1 for update;
 if not found then return jsonb_build_object('ok',false,'reason','no_pending_ad'); end if;
 update public.adsgram_sessions set status='rewarded',points_awarded=p_points,rewarded_at=now() where id=s.id;
 insert into public.points_ledger(telegram_id,points,task_key,reference_id,details)
 values(p_telegram_id,p_points,'adsgram_verified_view',s.id::text,jsonb_build_object('provider','AdsGram'))
 on conflict(telegram_id,task_key,reference_id) do nothing;
 return jsonb_build_object('ok',true,'points',p_points,'session_id',s.id);
end $$;

revoke all on function public.claim_first100(bigint) from public,anon,authenticated;
revoke all on function public.award_points(bigint,integer,text,text,jsonb) from public,anon,authenticated;
revoke all on function public.complete_stars_payment(text,bigint,integer,text,text,text) from public,anon,authenticated;
revoke all on function public.redeem_points(bigint,integer,integer) from public,anon,authenticated;
revoke all on function public.claim_adsgram_reward(bigint,integer,integer) from public,anon,authenticated;
grant execute on function public.claim_first100(bigint) to service_role;
grant execute on function public.award_points(bigint,integer,text,text,jsonb) to service_role;
grant execute on function public.complete_stars_payment(text,bigint,integer,text,text,text) to service_role;
grant execute on function public.redeem_points(bigint,integer,integer) to service_role;
grant execute on function public.claim_adsgram_reward(bigint,integer,integer) to service_role;

insert into public.app_settings(setting_key,setting_value) values
 ('vip_annual_price_stars','4788'::jsonb),('vip_pro_annual_price_stars','11988'::jsonb)
 on conflict(setting_key) do nothing;

create or replace function public.mark_stars_refund(p_payload text)
returns jsonb language plpgsql security definer set search_path=public as $$
declare o public.payment_orders%rowtype;
begin
 select * into o from public.payment_orders where payload=p_payload for update;
 if not found then raise exception 'Payment order not found'; end if;
 if o.status='refunded' then return jsonb_build_object('ok',true,'duplicate',true); end if;
 if o.status<>'paid' then raise exception 'Only paid orders can be refunded'; end if;
 update public.payment_orders set status='refunded' where payload=p_payload;
 update public.subscriptions set status='cancelled' where payment_payload=p_payload and status='active';
 insert into public.audit_logs(actor_telegram_id,action,details)
 values(o.telegram_id,'stars_payment_refunded',jsonb_build_object('payload',p_payload,'charge_id',o.telegram_payment_charge_id));
 return jsonb_build_object('ok',true);
end $$;
revoke all on function public.mark_stars_refund(text) from public,anon,authenticated;
grant execute on function public.mark_stars_refund(text) to service_role;

create table if not exists public.activity_checkins (
 id bigserial primary key, telegram_id bigint not null references public.users(telegram_id),
 checkin_date date not null default current_date, created_at timestamptz not null default now(),
 unique(telegram_id,checkin_date)
);
alter table public.activity_checkins enable row level security;

create or replace function public.record_daily_checkin(p_telegram_id bigint,p_points_3d integer,p_points_7d integer,p_points_30d integer)
returns jsonb language plpgsql security definer set search_path=public as $$
declare inserted integer; n3 integer; n7 integer; n30 integer; awarded integer:=0;
begin
 insert into public.activity_checkins(telegram_id,checkin_date) values(p_telegram_id,current_date)
 on conflict(telegram_id,checkin_date) do nothing;
 get diagnostics inserted=row_count;
 if inserted=0 then return jsonb_build_object('ok',true,'already_checked_in',true); end if;
 select count(*) into n3 from public.activity_checkins where telegram_id=p_telegram_id and checkin_date>=current_date-2;
 select count(*) into n7 from public.activity_checkins where telegram_id=p_telegram_id and checkin_date>=current_date-6;
 select count(*) into n30 from public.activity_checkins where telegram_id=p_telegram_id and checkin_date>=current_date-29;
 if n3>=3 then
  insert into public.points_ledger(telegram_id,points,task_key,reference_id) values(p_telegram_id,p_points_3d,'activity_3d','milestone') on conflict do nothing;
  if found then awarded:=awarded+p_points_3d; end if;
 end if;
 if n7>=7 then
  insert into public.points_ledger(telegram_id,points,task_key,reference_id) values(p_telegram_id,p_points_7d,'activity_7d','milestone') on conflict do nothing;
  if found then awarded:=awarded+p_points_7d; end if;
 end if;
 if n30>=30 then
  insert into public.points_ledger(telegram_id,points,task_key,reference_id) values(p_telegram_id,p_points_30d,'activity_30d','milestone') on conflict do nothing;
  if found then awarded:=awarded+p_points_30d; end if;
 end if;
 return jsonb_build_object('ok',true,'checkins_3d',n3,'checkins_7d',n7,'checkins_30d',n30,'points_awarded',awarded);
end $$;
revoke all on function public.record_daily_checkin(bigint,integer,integer,integer) from public,anon,authenticated;
grant execute on function public.record_daily_checkin(bigint,integer,integer,integer) to service_role;

create table if not exists public.market_registry (
 symbol text primary key, enabled boolean not null default true,
 spot_enabled boolean not null default true, futures_enabled boolean not null default true,
 min_quote_volume_usdt numeric not null default 100000,
 updated_at timestamptz not null default now()
);
insert into public.market_registry(symbol) values
 ('BTC'),('ETH'),('BNB'),('SOL'),('XRP'),('DOGE'),('TRX'),('ADA'),('LINK'),('LTC'),
 ('BCH'),('DOT'),('AVAX'),('SUI'),('NEAR'),('AAVE'),('UNI'),('HYPE'),('PEPE'),('SHIB'),
 ('WIF'),('ETC'),('FIL'),('ZEC'),('TON') on conflict(symbol) do nothing;
alter table public.market_registry enable row level security;

create table if not exists public.backtest_runs (
 id bigserial primary key, telegram_id bigint not null references public.users(telegram_id),
 exchange_id text not null, market_type text not null, symbol text not null, timeframe text not null,
 candles integer not null, result jsonb not null, created_at timestamptz not null default now()
);
alter table public.backtest_runs enable row level security;

insert into public.affiliate_links(exchange_name,url,description,enabled,sort_order,disclosure) values
 ('Binance','https://www.binance.com/','Official exchange website. Availability and products vary by jurisdiction.',true,10,'Official link; no affiliate tracking configured.'),
 ('Bybit','https://www.bybit.com/','Official exchange website. Availability and products vary by jurisdiction.',true,20,'Official link; no affiliate tracking configured.'),
 ('OKX','https://www.okx.com/','Official exchange website. Availability and products vary by jurisdiction.',true,30,'Official link; no affiliate tracking configured.'),
 ('MEXC','https://www.mexc.com/','Official exchange website. Availability and products vary by jurisdiction.',true,40,'Official link; no affiliate tracking configured.')
on conflict(exchange_name) do nothing;

create index if not exists points_ledger_user_time_idx on public.points_ledger(telegram_id,created_at desc);
create index if not exists price_alerts_active_idx on public.price_alerts(active,exchange_id,market_type);
create index if not exists notification_outbox_pending_idx on public.notification_outbox(status,next_attempt_at);
create index if not exists payment_orders_user_time_idx on public.payment_orders(telegram_id,created_at desc);
create index if not exists backtest_runs_user_time_idx on public.backtest_runs(telegram_id,created_at desc);

create or replace function public.reject_ledger_mutation()
returns trigger language plpgsql as $$
begin raise exception 'Ledger records are append-only'; end $$;
drop trigger if exists points_ledger_immutable on public.points_ledger;
create trigger points_ledger_immutable before update or delete on public.points_ledger
for each row execute function public.reject_ledger_mutation();
drop trigger if exists signal_events_immutable on public.signal_events;
create trigger signal_events_immutable before update or delete on public.signal_events
for each row execute function public.reject_ledger_mutation();
drop trigger if exists signal_calibration_observations_immutable on public.signal_calibration_observations;
create trigger signal_calibration_observations_immutable before update or delete on public.signal_calibration_observations
for each row execute function public.reject_ledger_mutation();
insert into public.app_settings(setting_key,setting_value) values ('price_alert_limit','10'::jsonb)
on conflict(setting_key) do nothing;
-- Upgrade only untouched legacy defaults; preserve any admin-customized values.
update public.app_settings set setting_value='0.20'::jsonb
 where setting_key='max_spread_pct' and setting_value='0.15'::jsonb;
update public.app_settings set setting_value='100000'::jsonb
 where setting_key='min_quote_volume_usdt' and setting_value='100000'::jsonb;
update public.app_settings set setting_value='65'::jsonb
 where setting_key='min_confluence_score' and setting_value='70'::jsonb;


-- v0.5 notification delivery queue: atomic claims, retry/backoff and timezone-aware preferences.
alter table public.notification_preferences
  add column if not exists timezone_name text not null default 'UTC',
  add column if not exists category_preferences jsonb not null default '{}'::jsonb;
alter table public.notification_outbox
  add column if not exists claimed_at timestamptz,
  add column if not exists last_error text;
alter table public.notification_outbox drop constraint if exists notification_outbox_status_check;
alter table public.notification_outbox add constraint notification_outbox_status_check
  check(status in ('pending','sending','sent','failed'));

create or replace function public.enqueue_notification(
  p_telegram_id bigint, p_category text, p_dedupe_key text, p_message text
) returns bigint language plpgsql security definer set search_path=public as $$
declare new_id bigint;
begin
  if p_category is null or p_category='' or p_dedupe_key is null or p_dedupe_key='' or p_message is null or p_message='' then
    raise exception 'Notification fields are required';
  end if;
  insert into public.notification_outbox(telegram_id,category,dedupe_key,message)
  values(p_telegram_id,p_category,p_dedupe_key,p_message)
  on conflict(dedupe_key) do nothing returning id into new_id;
  return new_id;
end $$;

create or replace function public.claim_notification_batch(p_limit integer default 20)
returns setof public.notification_outbox language plpgsql security definer set search_path=public as $$
begin
  if p_limit<1 or p_limit>100 then raise exception 'Invalid batch size'; end if;
  -- Recover leases left behind by a container restart.
  update public.notification_outbox set status='pending',claimed_at=null
    where status='sending' and claimed_at < now()-interval '10 minutes';
  return query
  with picked as (
    select id from public.notification_outbox
    where status='pending' and next_attempt_at<=now()
    order by next_attempt_at,created_at
    limit p_limit for update skip locked
  )
  update public.notification_outbox n
  set status='sending',claimed_at=now(),attempts=attempts+1
  from picked where n.id=picked.id
  returning n.*;
end $$;

create or replace function public.finish_notification(
  p_id bigint,p_success boolean,p_error text default null
) returns void language plpgsql security definer set search_path=public as $$
declare a integer;
begin
  select attempts into a from public.notification_outbox where id=p_id and status='sending' for update;
  if not found then return; end if;
  if p_success then
    update public.notification_outbox set status='sent',sent_at=now(),claimed_at=null,last_error=null where id=p_id;
  elsif a>=5 then
    update public.notification_outbox set status='failed',claimed_at=null,last_error=left(coalesce(p_error,'delivery failed'),1000) where id=p_id;
  else
    update public.notification_outbox set status='pending',claimed_at=null,
      next_attempt_at=now()+make_interval(secs=>least(3600,30*(2^least(a,7))::integer)),
      last_error=left(coalesce(p_error,'delivery failed'),1000) where id=p_id;
  end if;
end $$;

create or replace function public.defer_notification(p_id bigint,p_seconds integer default 300)
returns void language plpgsql security definer set search_path=public as $$
begin
  if p_seconds<30 or p_seconds>86400 then raise exception 'Invalid defer interval'; end if;
  update public.notification_outbox set status='pending',claimed_at=null,
    next_attempt_at=now()+make_interval(secs=>p_seconds)
  where id=p_id and status='sending';
end $$;

revoke all on function public.enqueue_notification(bigint,text,text,text) from public,anon,authenticated;
revoke all on function public.claim_notification_batch(integer) from public,anon,authenticated;
revoke all on function public.finish_notification(bigint,boolean,text) from public,anon,authenticated;
revoke all on function public.defer_notification(bigint,integer) from public,anon,authenticated;
grant execute on function public.enqueue_notification(bigint,text,text,text) to service_role;
grant execute on function public.claim_notification_batch(integer) to service_role;
grant execute on function public.finish_notification(bigint,boolean,text) to service_role;
grant execute on function public.defer_notification(bigint,integer) to service_role;

-- Exact points balance avoids PostgREST's default row cap on ledger scans.
create or replace function public.points_balance(p_telegram_id bigint)
returns bigint language sql stable security definer set search_path=public as $$
  select coalesce(sum(points),0)::bigint from public.points_ledger where telegram_id=p_telegram_id;
$$;
revoke all on function public.points_balance(bigint) from public,anon,authenticated;
grant execute on function public.points_balance(bigint) to service_role;


-- v0.6.3 SHADOW outcome tracking. These are observed research outcomes, not executed trades.
alter table public.signals add column if not exists entry_price numeric;
alter table public.signals add column if not exists exit_price numeric;
alter table public.signals add column if not exists last_evaluated_candle_at timestamptz;
alter table public.signals add column if not exists bars_elapsed integer not null default 0;
alter table public.signals add column if not exists outcome_label text check (outcome_label in ('WIN','LOSS'));
alter table public.signals add column if not exists gross_return_pct numeric;
alter table public.signals add column if not exists net_return_pct numeric;
alter table public.signals add column if not exists resolved_at timestamptz;
alter table public.signals drop constraint if exists signals_lifecycle_state_check;
alter table public.signals add constraint signals_lifecycle_state_check check (lifecycle_state in ('CANDIDATE','VALIDATING','APPROVED','ACTIVE','ENTRY_TRIGGERED','PARTIALLY_COMPLETED','TP_REACHED','SL_REACHED','TIME_EXIT','CANCELLED','EXPIRED_WITHOUT_ENTRY','DATA_GAP'));

insert into public.app_settings(setting_key,setting_value) values
 ('shadow_fee_rate','0.0004'::jsonb),
 ('shadow_slippage_rate','0.0005'::jsonb),
 ('shadow_max_holding_bars','24'::jsonb),
 ('shadow_tracking_enabled','true'::jsonb)
on conflict(setting_key) do nothing;

-- Atomic, idempotent candle processor. Candidate entry is assumed at the close
-- of the first fully post-issue candle; this is a SHADOW model, not a real fill.
alter table public.signals add column if not exists funding_cost_fraction numeric not null default 0;
alter table public.signals add column if not exists funding_coverage_complete boolean not null default false;
alter table public.signals add column if not exists funding_event_count integer not null default 0;

drop trigger if exists capture_signal_calibration_after_resolution on public.signals;
create trigger capture_signal_calibration_after_resolution
after update of lifecycle_state,outcome_label,resolved_at on public.signals
for each row execute function public.capture_signal_calibration_on_resolution();

create or replace function public.record_shadow_signal_candle(
 p_signal_id bigint, p_candle jsonb, p_fee_rate numeric default 0.0004,
 p_slippage_rate numeric default 0.0005, p_max_holding_bars integer default 24
) returns jsonb language plpgsql security invoker set search_path=public as $$
declare s public.signals%rowtype; ts timestamptz; close_ts timestamptz; op numeric; hi numeric; lo numeric; cl numeric;
 entry numeric; stopv numeric; targetv numeric; raw_exit numeric; exitv numeric;
 gross numeric; netv numeric; newstate text; bars integer; prev text;
begin
 select * into s from public.signals where id=p_signal_id for update;
 if not found then raise exception 'Signal not found'; end if;
 if s.lifecycle_state not in ('CANDIDATE','ENTRY_TRIGGERED') then
   return jsonb_build_object('ok',false,'reason','not_trackable','state',s.lifecycle_state);
 end if;
 ts:=to_timestamp((p_candle->>'timestamp')::numeric/1000.0);
 close_ts:=to_timestamp((p_candle->>'close_timestamp')::numeric/1000.0);
 op:=(p_candle->>'open')::numeric; hi:=(p_candle->>'high')::numeric;
 lo:=(p_candle->>'low')::numeric; cl:=(p_candle->>'close')::numeric;
 if ts is null or close_ts is null or close_ts<=ts or op is null or hi is null or lo is null or cl is null
    or op<=0 or hi<=0 or lo<=0 or cl<=0 or hi<greatest(op,cl,lo) or lo>least(op,cl,hi) then
   raise exception 'Invalid OHLC candle';
 end if;
 if s.issued_at is not null and close_ts<=s.issued_at then
   return jsonb_build_object('ok',false,'reason','candle_not_after_issue');
 end if;
 if s.last_evaluated_candle_at is not null and ts<=s.last_evaluated_candle_at then
   return jsonb_build_object('ok',false,'reason','duplicate_or_old_candle');
 end if;
 if p_fee_rate is null or p_slippage_rate is null or p_max_holding_bars is null
    or p_fee_rate<0 or p_fee_rate>=0.05 or p_slippage_rate<0 or p_slippage_rate>=0.05
    or p_max_holding_bars<1 or p_max_holding_bars>10000 then
   raise exception 'Invalid shadow execution assumptions';
 end if;
 stopv:=(s.payload->>'reference_stop_loss')::numeric;
 targetv:=(s.payload->>'reference_take_profit_1')::numeric;
 if stopv is null or targetv is null then raise exception 'Signal risk levels missing'; end if;
 bars:=s.bars_elapsed+1;
 if s.lifecycle_state='CANDIDATE' then
   -- Conservative no-lookahead assumption: enter at the first fully post-issue
   -- candle close, and begin TP/SL observation on the following candle.
   entry:=cl*(case when s.direction='LONG' then 1+p_slippage_rate else 1-p_slippage_rate end);
   if (s.direction='LONG' and not (stopv<entry and entry<targetv)) or
      (s.direction='SHORT' and not (targetv<entry and entry<stopv)) then
     update public.signals set lifecycle_state='EXPIRED_WITHOUT_ENTRY',last_evaluated_candle_at=ts,resolved_at=now() where id=p_signal_id;
     insert into public.signal_events(signal_id,previous_state,new_state,reason,event_payload)
       values(p_signal_id,'CANDIDATE','EXPIRED_WITHOUT_ENTRY','Price moved outside the original entry/target/stop structure before simulated entry',
         jsonb_build_object('candidate_close',cl,'assumed_entry',entry,'stop_loss',stopv,'take_profit_1',targetv,'candle_at',ts));
     return jsonb_build_object('ok',true,'terminal',true,'state','EXPIRED_WITHOUT_ENTRY','outcome_counted',false);
   end if;
   prev:='CANDIDATE';
   update public.signals set lifecycle_state='VALIDATING',entry_price=entry,bars_elapsed=0,
     last_evaluated_candle_at=ts where id=p_signal_id;
   insert into public.signal_events(signal_id,previous_state,new_state,reason,event_payload)
     values(p_signal_id,prev,'VALIDATING','SHADOW candidate passed to outcome tracker',jsonb_build_object('candle_at',ts));
   insert into public.signal_events(signal_id,previous_state,new_state,reason,event_payload)
     values(p_signal_id,'VALIDATING','APPROVED','Existing experimental gates passed; SHADOW only','{}'::jsonb);
   insert into public.signal_events(signal_id,previous_state,new_state,reason,event_payload)
     values(p_signal_id,'APPROVED','ACTIVE','SHADOW observation window started','{}'::jsonb);
   insert into public.signal_events(signal_id,previous_state,new_state,reason,event_payload)
     values(p_signal_id,'ACTIVE','ENTRY_TRIGGERED','Assumed entry at first fully post-issue candle close',jsonb_build_object('entry_price',entry));
   update public.signals set lifecycle_state='ENTRY_TRIGGERED' where id=p_signal_id;
   return jsonb_build_object('ok',true,'terminal',false,'state','ENTRY_TRIGGERED','entry_price',entry,'bars_elapsed',0);
 else
   entry:=s.entry_price;
   update public.signals set bars_elapsed=bars,last_evaluated_candle_at=ts where id=p_signal_id;
 end if;
 newstate:=null; raw_exit:=null;
 if s.direction='LONG' then
   if op<=stopv then newstate:='SL_REACHED'; raw_exit:=op;
   elsif op>=targetv then newstate:='TP_REACHED'; raw_exit:=targetv;
   elsif lo<=stopv then newstate:='SL_REACHED'; raw_exit:=stopv;
   elsif hi>=targetv then newstate:='TP_REACHED'; raw_exit:=targetv;
   end if;
 else
   if op>=stopv then newstate:='SL_REACHED'; raw_exit:=op;
   elsif op<=targetv then newstate:='TP_REACHED'; raw_exit:=targetv;
   elsif hi>=stopv then newstate:='SL_REACHED'; raw_exit:=stopv;
   elsif lo<=targetv then newstate:='TP_REACHED'; raw_exit:=targetv;
   end if;
 end if;
 if newstate is null and bars>=p_max_holding_bars then newstate:='TIME_EXIT'; raw_exit:=cl; end if;
 if newstate is null then
   return jsonb_build_object('ok',true,'terminal',false,'state','ENTRY_TRIGGERED','bars_elapsed',bars);
 end if;
 exitv:=raw_exit*(case when s.direction='LONG' then 1-p_slippage_rate else 1+p_slippage_rate end);
 if s.direction='LONG' then gross:=exitv/entry-1; else gross:=entry/exitv-1; end if;
 netv:=gross-2*p_fee_rate-coalesce(s.funding_cost_fraction,0);
 update public.signals set lifecycle_state=newstate,exit_price=exitv,
   gross_return_pct=gross*100,net_return_pct=netv*100,
   outcome_label=case when netv>0 then 'WIN' else 'LOSS' end,
   resolved_at=now(),bars_elapsed=bars,last_evaluated_candle_at=ts where id=p_signal_id;
 if s.success_probability is not null and s.success_probability>0 and s.success_probability<1 then
   insert into public.signal_calibration_observations(signal_id,raw_probability,outcome,prediction_at,outcome_at)
   values(s.id,s.success_probability,case when netv>0 then 1 else 0 end,
          coalesce(s.issued_at,s.created_at),now()) on conflict(signal_id) do nothing;
 end if;
 insert into public.signal_events(signal_id,previous_state,new_state,reason,event_payload)
 values(p_signal_id,'ENTRY_TRIGGERED',newstate,'SHADOW outcome resolved',
   jsonb_build_object('candle_at',ts,'entry_price',entry,'exit_price',exitv,
    'gross_return_pct',gross*100,'net_return_pct',netv*100,'fee_rate_per_side',p_fee_rate,
    'slippage_rate_per_side',p_slippage_rate,'funding_cost_fraction',coalesce(s.funding_cost_fraction,0),
    'funding_event_count',coalesce(s.funding_event_count,0),'funding_included',(s.market_type='futures' and s.funding_coverage_complete),
    'same_candle_stop_and_target','stop_first'));
 return jsonb_build_object('ok',true,'terminal',true,'state',newstate,
   'outcome_label',case when netv>0 then 'WIN' else 'LOSS' end,
   'net_return_pct',round((netv*100)::numeric,5),'entry_price',entry,'exit_price',exitv,
   'funding_cost_fraction',coalesce(s.funding_cost_fraction,0),'funding_event_count',coalesce(s.funding_event_count,0));
end; $$;

create or replace view public.signal_performance_summary as
select exchange_id,market_type,symbol,payload->>'timeframe' as timeframe,count(*) as resolved_signals,
 count(*) filter(where outcome_label='WIN') as wins,
 count(*) filter(where outcome_label='LOSS') as losses,
 round(100.0*count(*) filter(where outcome_label='WIN')/nullif(count(*),0),2) as net_win_rate_pct,
 round(avg(net_return_pct),4) as mean_net_return_pct,
 round(sum(net_return_pct) filter(where net_return_pct>0)/nullif(abs(sum(net_return_pct) filter(where net_return_pct<0)),0),3) as profit_factor,
 min(resolved_at) as first_resolved_at,max(resolved_at) as last_resolved_at,
 round(sum(net_return_pct),5) as cumulative_net_return_pct
from public.signals where lifecycle_state in ('TP_REACHED','SL_REACHED','TIME_EXIT')
group by exchange_id,market_type,symbol,payload->>'timeframe';


-- Extend lifecycle safely: data gaps terminate observation without counting a win/loss.
create or replace function public.transition_signal(
  p_signal_id bigint, p_new_state text, p_reason text, p_event_payload jsonb default '{}'::jsonb
) returns bigint language plpgsql security invoker set search_path=public as $$
declare old_state text; allowed boolean := false;
begin
  select lifecycle_state into old_state from public.signals where id=p_signal_id for update;
  if old_state is null then raise exception 'Signal not found'; end if;
  allowed := case old_state
    when 'CANDIDATE' then p_new_state in ('VALIDATING','CANCELLED','DATA_GAP','EXPIRED_WITHOUT_ENTRY')
    when 'VALIDATING' then p_new_state in ('APPROVED','CANCELLED','DATA_GAP')
    when 'APPROVED' then p_new_state in ('ACTIVE','CANCELLED','EXPIRED_WITHOUT_ENTRY','DATA_GAP')
    when 'ACTIVE' then p_new_state in ('ENTRY_TRIGGERED','CANCELLED','EXPIRED_WITHOUT_ENTRY','DATA_GAP')
    when 'ENTRY_TRIGGERED' then p_new_state in ('PARTIALLY_COMPLETED','TP_REACHED','SL_REACHED','TIME_EXIT','DATA_GAP')
    when 'PARTIALLY_COMPLETED' then p_new_state in ('TP_REACHED','SL_REACHED','TIME_EXIT','DATA_GAP')
    else false end;
  if not allowed then raise exception 'Invalid signal transition: % -> %',old_state,p_new_state; end if;
  update public.signals set lifecycle_state=p_new_state where id=p_signal_id;
  insert into public.signal_events(signal_id,previous_state,new_state,reason,event_payload)
    values(p_signal_id,old_state,p_new_state,coalesce(p_reason,'State transition'),coalesce(p_event_payload,'{}'::jsonb));
  return p_signal_id;
end; $$;


create or replace view public.signal_performance_global as
select count(*) as resolved_signals,
 count(*) filter(where outcome_label='WIN') as wins,
 count(*) filter(where outcome_label='LOSS') as losses,
 round(100.0*count(*) filter(where outcome_label='WIN')/nullif(count(*),0),2) as net_win_rate_pct,
 round(avg(net_return_pct),4) as mean_net_return_pct,
 round(sum(net_return_pct) filter(where net_return_pct>0)/nullif(abs(sum(net_return_pct) filter(where net_return_pct<0)),0),3) as profit_factor,
 min(resolved_at) as first_resolved_at,max(resolved_at) as last_resolved_at,
 round(sum(net_return_pct),5) as cumulative_net_return_pct
from public.signals where lifecycle_state in ('TP_REACHED','SL_REACHED','TIME_EXIT')
 and (market_type='spot' or (market_type='futures' and funding_coverage_complete));

create index if not exists idx_signals_tracker_state_created
  on public.signals(lifecycle_state,created_at) where lifecycle_state in ('CANDIDATE','ENTRY_TRIGGERED');
create index if not exists idx_signals_resolved_at
  on public.signals(resolved_at desc) where lifecycle_state in ('TP_REACHED','SL_REACHED','TIME_EXIT');

revoke all on function public.record_shadow_signal_candle(bigint,jsonb,numeric,numeric,integer) from public,anon,authenticated;
grant execute on function public.record_shadow_signal_candle(bigint,jsonb,numeric,numeric,integer) to service_role;
revoke all on function public.transition_signal(bigint,text,text,jsonb) from public,anon,authenticated;
grant execute on function public.transition_signal(bigint,text,text,jsonb) to service_role;
revoke all on public.signal_performance_summary from public,anon,authenticated;
revoke all on public.signal_performance_global from public,anon,authenticated;
grant select on public.signal_performance_summary to service_role;
grant select on public.signal_performance_global to service_role;


notify pgrst, 'reload schema';


-- VANTEX v0.6.5: idempotent Futures funding accumulation for SHADOW outcomes.
-- Applies only to linear USDT-M Futures; no Spot borrowing or Spot Margin.

create table if not exists public.signal_funding_events (
  signal_id bigint not null references public.signals(id) on delete cascade,
  funding_timestamp timestamptz not null,
  funding_rate numeric not null,
  cost_fraction numeric not null,
  created_at timestamptz not null default now(),
  primary key(signal_id,funding_timestamp),
  check(abs(funding_rate)<0.1),
  check(abs(cost_fraction)<0.1)
);
create index if not exists idx_signal_funding_events_signal on public.signal_funding_events(signal_id,funding_timestamp);
revoke all on public.signal_funding_events from public,anon,authenticated;
grant select,insert on public.signal_funding_events to service_role;

create or replace function public.record_shadow_funding_event(
 p_signal_id bigint, p_funding_timestamp_ms bigint, p_funding_rate numeric
) returns jsonb language plpgsql security invoker set search_path=public as $$
declare s public.signals%rowtype; costv numeric; inserted_count integer;
begin
 if p_funding_timestamp_ms is null or p_funding_rate is null or abs(p_funding_rate)>=0.1 then
   raise exception 'Invalid funding event';
 end if;
 select * into s from public.signals where id=p_signal_id for update;
 if not found then raise exception 'Signal not found'; end if;
 if s.market_type<>'futures' then raise exception 'Funding is valid only for Futures'; end if;
 if s.lifecycle_state<>'ENTRY_TRIGGERED' then
   return jsonb_build_object('ok',false,'reason','signal_not_active','state',s.lifecycle_state);
 end if;
 if s.entry_price is null then raise exception 'Futures signal has no assumed entry'; end if;
 costv:=case when s.direction='LONG' then p_funding_rate else -p_funding_rate end;
 insert into public.signal_funding_events(signal_id,funding_timestamp,funding_rate,cost_fraction)
 values(p_signal_id,to_timestamp(p_funding_timestamp_ms/1000.0),p_funding_rate,costv)
 on conflict(signal_id,funding_timestamp) do nothing;
 get diagnostics inserted_count = row_count;
 if inserted_count=1 then
   update public.signals set funding_cost_fraction=funding_cost_fraction+costv,
     funding_event_count=funding_event_count+1 where id=p_signal_id;
 end if;
 return jsonb_build_object('ok',true,'inserted',inserted_count=1,
   'funding_cost_fraction',coalesce((select funding_cost_fraction from public.signals where id=p_signal_id),0));
end; $$;
revoke all on function public.record_shadow_funding_event(bigint,bigint,numeric) from public,anon,authenticated;
grant execute on function public.record_shadow_funding_event(bigint,bigint,numeric) to service_role;

-- Ensure terminal outcomes subtract the accumulated verified funding fraction.
-- The existing record_shadow_signal_candle function is replaced in schema_full.sql and feature_schema.sql.


create or replace function public.mark_shadow_funding_coverage(p_signal_id bigint)
returns boolean language plpgsql security invoker set search_path=public as $$
declare s public.signals%rowtype;
begin
 select * into s from public.signals where id=p_signal_id for update;
 if not found then raise exception 'Signal not found'; end if;
 if s.market_type<>'futures' or s.lifecycle_state<>'ENTRY_TRIGGERED' then
   raise exception 'Funding coverage can only be marked for active Futures observations';
 end if;
 update public.signals set funding_coverage_complete=true where id=p_signal_id;
 return true;
end; $$;
revoke all on function public.mark_shadow_funding_coverage(bigint) from public,anon,authenticated;
grant execute on function public.mark_shadow_funding_coverage(bigint) to service_role;

create or replace view public.signal_performance_summary as
select exchange_id,market_type,symbol,payload->>'timeframe' as timeframe,count(*) as resolved_signals,
 count(*) filter(where outcome_label='WIN') as wins,
 count(*) filter(where outcome_label='LOSS') as losses,
 round(100.0*count(*) filter(where outcome_label='WIN')/nullif(count(*),0),2) as net_win_rate_pct,
 round(avg(net_return_pct),4) as mean_net_return_pct,
 round(sum(net_return_pct) filter(where net_return_pct>0)/nullif(abs(sum(net_return_pct) filter(where net_return_pct<0)),0),3) as profit_factor,
 min(resolved_at) as first_resolved_at,max(resolved_at) as last_resolved_at,
 round(sum(net_return_pct),5) as cumulative_net_return_pct
from public.signals where lifecycle_state in ('TP_REACHED','SL_REACHED','TIME_EXIT')
 and (market_type='spot' or (market_type='futures' and funding_coverage_complete))
group by exchange_id,market_type,symbol,payload->>'timeframe';

create or replace view public.signal_performance_global as
select count(*) as resolved_signals,
 count(*) filter(where outcome_label='WIN') as wins,
 count(*) filter(where outcome_label='LOSS') as losses,
 round(100.0*count(*) filter(where outcome_label='WIN')/nullif(count(*),0),2) as net_win_rate_pct,
 round(avg(net_return_pct),4) as mean_net_return_pct,
 round(sum(net_return_pct) filter(where net_return_pct>0)/nullif(abs(sum(net_return_pct) filter(where net_return_pct<0)),0),3) as profit_factor,
 min(resolved_at) as first_resolved_at,max(resolved_at) as last_resolved_at,
 round(sum(net_return_pct),5) as cumulative_net_return_pct
from public.signals where lifecycle_state in ('TP_REACHED','SL_REACHED','TIME_EXIT')
 and (market_type='spot' or (market_type='futures' and funding_coverage_complete));

notify pgrst, 'reload schema';


-- VANTEX v0.6.9 private historical archive bucket migration (fresh install).
-- VANTEX 0.6.9: private object bucket for validated market-history snapshots.
-- Run once in the Supabase SQL editor as a project database administrator.
-- The application accesses it with the server-side service-role key only.
insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values (
  'vantex-market-history',
  'vantex-market-history',
  false,
  2000000,
  array['application/gzip', 'application/json']
)
on conflict (id) do update set
  name = excluded.name,
  public = false,
  file_size_limit = excluded.file_size_limit,
  allowed_mime_types = excluded.allowed_mime_types;

-- No anon/authenticated policies are created. Keep this bucket private.
-- Service-role credentials must never be shipped to clients or Telegram users.


-- VANTEX interactive signal preferences.
-- This stores one JSONB preference document per Telegram user.
create table if not exists public.user_signal_preferences (
  telegram_id bigint primary key references public.users(telegram_id) on delete cascade,
  preferences jsonb not null default
    '{"market_types":["spot","futures"],"signal_styles":["day","swing","long_term"],"coin_mode":"all","selected_coins":[],"muted_coins":[],"min_quality":70}'::jsonb,
  updated_at timestamptz not null default now(),
  constraint user_signal_preferences_shape check (
    jsonb_typeof(preferences)='object'
    and jsonb_typeof(preferences->'market_types')='array'
    and jsonb_typeof(preferences->'signal_styles')='array'
    and preferences->>'coin_mode' in ('all','selected','mute')
  )
);
alter table public.user_signal_preferences enable row level security;
revoke all on public.user_signal_preferences from public, anon, authenticated;
grant select, insert, update, delete on public.user_signal_preferences to service_role;

create index if not exists idx_user_signal_preferences_updated
  on public.user_signal_preferences(updated_at desc);

notify pgrst, 'reload schema';
-- VANTEX Phase 3 migration
-- Apply ONCE in Supabase SQL Editor after the existing VANTEX schema.
-- Daily game uses America/New_York time (US Eastern, DST-aware).

alter table public.notification_preferences
  add column if not exists game boolean not null default true;

create table if not exists public.daily_prediction_rounds (
  id bigserial primary key,
  round_date date not null unique,
  opens_at timestamptz not null,
  closes_at timestamptz not null,
  settles_at timestamptz not null,
  baseline_price numeric(30,10) not null check (baseline_price > 0),
  settle_price numeric(30,10),
  baseline_source text not null default 'BINANCE_SPOT_BTCUSDT',
  baseline_price_at timestamptz not null,
  settle_price_at timestamptz,
  outcome text check (outcome in ('UP','DOWN','UNCHANGED')),
  status text not null default 'open' check (status in ('open','settled')),
  created_at timestamptz not null default now(),
  settled_at timestamptz,
  check (opens_at < closes_at and closes_at < settles_at)
);

create table if not exists public.daily_predictions (
  id bigserial primary key,
  round_id bigint not null references public.daily_prediction_rounds(id) on delete restrict,
  telegram_id bigint not null references public.users(telegram_id) on delete restrict,
  direction text check (direction in ('UP','DOWN')),
  exact_price numeric(30,10) check (exact_price is null or exact_price > 0),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique(round_id, telegram_id),
  check (direction is not null or exact_price is not null)
);
create index if not exists daily_predictions_round_idx on public.daily_predictions(round_id);
create index if not exists daily_rounds_due_idx on public.daily_prediction_rounds(status,settles_at);

create table if not exists public.user_game_profiles (
  telegram_id bigint primary key references public.users(telegram_id) on delete restrict,
  title text,
  title_awarded_at timestamptz,
  updated_at timestamptz not null default now()
);

create table if not exists public.game_referral_rewards (
  referred_id bigint primary key references public.users(telegram_id) on delete restrict,
  referrer_id bigint not null references public.users(telegram_id) on delete restrict,
  rewarded_at timestamptz not null default now()
);

create table if not exists public.weekly_prize_awards (
  id bigserial primary key,
  week_start date not null,
  telegram_id bigint not null references public.users(telegram_id) on delete restrict,
  rank integer not null check (rank between 1 and 10),
  points integer not null check (points > 0),
  awarded_at timestamptz not null default now(),
  unique(week_start, telegram_id),
  unique(week_start, rank)
);

create table if not exists public.auto_signal_scan_keys (
  dedupe_key text primary key,
  signal_id bigint references public.signals(id) on delete restrict,
  created_at timestamptz not null default now()
);

create table if not exists public.signal_delivery_log (
  id bigserial primary key,
  signal_id bigint not null references public.signals(id) on delete restrict,
  telegram_id bigint not null references public.users(telegram_id) on delete restrict,
  created_at timestamptz not null default now(),
  unique(signal_id,telegram_id)
);
create index if not exists signal_delivery_user_time_idx
  on public.signal_delivery_log(telegram_id,created_at desc);

alter table public.daily_prediction_rounds enable row level security;
alter table public.daily_predictions enable row level security;
alter table public.user_game_profiles enable row level security;
alter table public.game_referral_rewards enable row level security;
alter table public.weekly_prize_awards enable row level security;
alter table public.auto_signal_scan_keys enable row level security;
alter table public.signal_delivery_log enable row level security;

-- Defaults intentionally start at zero for all reward amounts until the admin
-- configures them. The automated features themselves are enabled by default.
insert into public.app_settings(setting_key,setting_value) values
 ('auto_signal_enabled','true'::jsonb),
 ('auto_signal_interval_seconds','180'::jsonb),
 ('auto_signal_batch_size','30'::jsonb),
 ('auto_signal_exchanges','["binance","coinbase","okx","bybit","kraken","bitget","gate","mexc","kucoin","cryptocom"]'::jsonb),
 ('auto_signal_markets','["spot","futures"]'::jsonb),
 ('auto_signal_timeframes','["1h","4h"]'::jsonb),
 ('vip_daily_signal_limit','20'::jsonb),
 ('vip_pro_daily_signal_limit','50'::jsonb),
 ('game_points_correct','0'::jsonb),
 ('game_points_participation','0'::jsonb),
 ('game_points_invite','0'::jsonb),
 ('game_reward_exact','0'::jsonb),
 ('game_reward_very_close','0'::jsonb),
 ('game_reward_close','0'::jsonb),
 ('game_reward_encouragement','0'::jsonb),
 ('game_weekly_prize_1','0'::jsonb),
 ('game_weekly_prize_2_3','0'::jsonb),
 ('game_weekly_prize_4_10','0'::jsonb),
 ('adsgram_reward_points','0'::jsonb),
 ('adsgram_daily_limit','3'::jsonb)
on conflict(setting_key) do nothing;

-- Upsert one prediction per Telegram user per round. A later direction replaces
-- the earlier direction; /predict_price updates only the exact-price field.
create or replace function public.submit_daily_prediction(
  p_round_id bigint, p_telegram_id bigint, p_direction text default null,
  p_exact_price numeric default null
) returns jsonb language plpgsql security definer set search_path=public as $$
declare r public.daily_prediction_rounds%rowtype; was_existing boolean;
begin
  if p_direction is not null and p_direction not in ('UP','DOWN') then
    raise exception 'Direction must be UP or DOWN';
  end if;
  if p_exact_price is not null and p_exact_price <= 0 then
    raise exception 'Exact price must be positive';
  end if;
  if p_direction is null and p_exact_price is null then raise exception 'A prediction is required'; end if;
  select * into r from public.daily_prediction_rounds where id=p_round_id for update;
  if not found or r.status<>'open' or now()>=r.closes_at then
    return jsonb_build_object('ok',false,'reason','round_closed');
  end if;
  if not exists(select 1 from public.users where telegram_id=p_telegram_id) then
    raise exception 'User must start the bot before predicting';
  end if;
  select exists(select 1 from public.daily_predictions where round_id=p_round_id and telegram_id=p_telegram_id)
    into was_existing;
  insert into public.daily_predictions(round_id,telegram_id,direction,exact_price)
  values(p_round_id,p_telegram_id,p_direction,p_exact_price)
  on conflict(round_id,telegram_id) do update set
    direction=coalesce(excluded.direction,daily_predictions.direction),
    exact_price=coalesce(excluded.exact_price,daily_predictions.exact_price),
    updated_at=now();
  return jsonb_build_object('ok',true,'updated',was_existing);
end $$;

-- Atomically create one automatic candidate per market/symbol/timeframe/closed candle.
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
  return sid;
end $$;

-- Daily delivery caps are enforced transactionally per Telegram ID.
create or replace function public.claim_signal_delivery(
  p_telegram_id bigint,p_signal_id bigint,p_daily_limit integer
) returns jsonb language plpgsql security definer set search_path=public as $$
declare n integer;
begin
  if p_daily_limit<=0 then return jsonb_build_object('ok',false,'reason','daily_limit'); end if;
  perform pg_advisory_xact_lock(p_telegram_id);
  if exists(select 1 from public.signal_delivery_log where signal_id=p_signal_id and telegram_id=p_telegram_id) then
    return jsonb_build_object('ok',false,'reason','duplicate');
  end if;
  select count(*) into n from public.signal_delivery_log
    where telegram_id=p_telegram_id and created_at>=date_trunc('day',now());
  if n>=p_daily_limit then return jsonb_build_object('ok',false,'reason','daily_limit'); end if;
  insert into public.signal_delivery_log(signal_id,telegram_id) values(p_signal_id,p_telegram_id)
    on conflict(signal_id,telegram_id) do nothing;
  return jsonb_build_object('ok',true,'used_today',n+1);
end $$;

-- Settle a round exactly once and award all direction/exact-price/referral points
-- in the same database transaction. Point amounts are read from app_settings.
create or replace function public.settle_daily_prediction_round(
  p_round_id bigint,p_settle_price numeric,p_settle_price_at timestamptz
) returns jsonb language plpgsql security definer set search_path=public as $$
declare r public.daily_prediction_rounds%rowtype; p record; outcome_value text;
  points_value integer; diff_pct numeric; reward_value integer; referrer bigint;
  exact_count integer:=0; participant_count integer:=0;
begin
  if p_settle_price is null or p_settle_price<=0 then raise exception 'Invalid settlement price'; end if;
  select * into r from public.daily_prediction_rounds where id=p_round_id for update;
  if not found then raise exception 'Round not found'; end if;
  if r.status='settled' then return jsonb_build_object('settled',false,'duplicate',true); end if;
  if r.status<>'open' or r.baseline_price is null then raise exception 'Round reference price is not locked'; end if;
  if now()<r.settles_at then raise exception 'Round is not due for settlement'; end if;
  outcome_value:=case when p_settle_price>r.baseline_price then 'UP'
    when p_settle_price<r.baseline_price then 'DOWN' else 'UNCHANGED' end;
  update public.daily_prediction_rounds set status='settled',settle_price=p_settle_price,
    settle_price_at=p_settle_price_at,outcome=outcome_value,settled_at=now() where id=p_round_id;
  for p in select * from public.daily_predictions where round_id=p_round_id loop
    participant_count:=participant_count+1;
    if p.direction is not null then
      if p.direction=outcome_value then
        select coalesce((setting_value #>> '{}')::integer,0) into points_value
          from public.app_settings where setting_key='game_points_correct';
        points_value:=coalesce(points_value,0);
        if points_value>0 then insert into public.points_ledger(telegram_id,points,task_key,reference_id,details)
          values(p.telegram_id,points_value,'game_direction_correct',p_round_id::text,jsonb_build_object('round_id',p_round_id,'outcome',outcome_value)) on conflict do nothing; end if;
      else
        select coalesce((setting_value #>> '{}')::integer,0) into points_value
          from public.app_settings where setting_key='game_points_participation';
        points_value:=coalesce(points_value,0);
        if points_value>0 then insert into public.points_ledger(telegram_id,points,task_key,reference_id,details)
          values(p.telegram_id,points_value,'game_direction_participation',p_round_id::text,jsonb_build_object('round_id',p_round_id,'outcome',outcome_value)) on conflict do nothing; end if;
      end if;
    end if;
    if p.exact_price is not null then
      diff_pct:=abs(p.exact_price-p_settle_price)/p_settle_price*100;
      reward_value:=0;
      if diff_pct=0 then
        select coalesce((setting_value #>> '{}')::integer,0) into reward_value from public.app_settings where setting_key='game_reward_exact';
        insert into public.user_game_profiles(telegram_id,title,title_awarded_at) values(p.telegram_id,'ملك التوقع',now())
          on conflict(telegram_id) do update set title='ملك التوقع',title_awarded_at=now(),updated_at=now();
        exact_count:=exact_count+1;
      elsif diff_pct<0.1 then
        select coalesce((setting_value #>> '{}')::integer,0) into reward_value from public.app_settings where setting_key='game_reward_very_close';
      elsif diff_pct<0.5 then
        select coalesce((setting_value #>> '{}')::integer,0) into reward_value from public.app_settings where setting_key='game_reward_close';
      elsif diff_pct<1 then
        select coalesce((setting_value #>> '{}')::integer,0) into reward_value from public.app_settings where setting_key='game_reward_encouragement';
      end if;
      reward_value:=coalesce(reward_value,0);
      if reward_value>0 then insert into public.points_ledger(telegram_id,points,task_key,reference_id,details)
        values(p.telegram_id,reward_value,'game_exact_price_reward',p_round_id::text,
          jsonb_build_object('round_id',p_round_id,'predicted_price',p.exact_price,'actual_price',p_settle_price,'difference_pct',diff_pct))
        on conflict do nothing; end if;
    end if;
    -- Reward the inviter only when this referred account makes its first-ever game prediction.
    select referrer_id into referrer from public.referral_events where referred_id=p.telegram_id;
    if referrer is not null then
      insert into public.game_referral_rewards(referred_id,referrer_id) values(p.telegram_id,referrer)
        on conflict(referred_id) do nothing;
      if found then
        select coalesce((setting_value #>> '{}')::integer,0) into points_value from public.app_settings where setting_key='game_points_invite';
        points_value:=coalesce(points_value,0);
        if points_value>0 then insert into public.points_ledger(telegram_id,points,task_key,reference_id,details)
          values(referrer,points_value,'game_invite_first_prediction',p.telegram_id::text,
            jsonb_build_object('referred_user',p.telegram_id,'round_id',p_round_id)) on conflict do nothing; end if;
      end if;
    end if;
  end loop;
  return jsonb_build_object('settled',true,'outcome',outcome_value,'participants',participant_count,'exact_matches',exact_count);
end $$;

-- Award weekly prizes idempotently. p_entries: [{telegram_id,rank,points}, ...].
create or replace function public.award_weekly_prediction_prizes(p_week_start date,p_entries jsonb)
returns jsonb language plpgsql security definer set search_path=public as $$
declare e jsonb; inserted_count integer:=0; uid bigint; rank_value integer; prize integer;
begin
  if jsonb_typeof(p_entries)<>'array' then raise exception 'Entries must be a JSON array'; end if;
  for e in select value from jsonb_array_elements(p_entries) as t(value) loop
    uid:=(e->>'telegram_id')::bigint; rank_value:=(e->>'rank')::integer; prize:=(e->>'points')::integer;
    if rank_value<1 or rank_value>10 or prize<=0 then continue; end if;
    insert into public.weekly_prize_awards(week_start,telegram_id,rank,points)
      values(p_week_start,uid,rank_value,prize) on conflict do nothing;
    if found then
      insert into public.points_ledger(telegram_id,points,task_key,reference_id,details)
        values(uid,prize,'weekly_prize_'||rank_value,p_week_start::text,
          jsonb_build_object('week_start',p_week_start,'rank',rank_value)) on conflict do nothing;
      inserted_count:=inserted_count+1;
    end if;
  end loop;
  return jsonb_build_object('awarded',inserted_count);
end $$;

revoke all on function public.submit_daily_prediction(bigint,bigint,text,numeric) from public,anon,authenticated;
revoke all on function public.create_auto_signal_candidate(jsonb,text) from public,anon,authenticated;
revoke all on function public.claim_signal_delivery(bigint,bigint,integer) from public,anon,authenticated;
revoke all on function public.settle_daily_prediction_round(bigint,numeric,timestamptz) from public,anon,authenticated;
revoke all on function public.award_weekly_prediction_prizes(date,jsonb) from public,anon,authenticated;
grant execute on function public.submit_daily_prediction(bigint,bigint,text,numeric) to service_role;
grant execute on function public.create_auto_signal_candidate(jsonb,text) to service_role;
grant execute on function public.claim_signal_delivery(bigint,bigint,integer) to service_role;
grant execute on function public.settle_daily_prediction_round(bigint,numeric,timestamptz) to service_role;
grant execute on function public.award_weekly_prediction_prizes(date,jsonb) to service_role;

-- VIP Pro point redemption is prepared separately from the current VIP-only UI.
create or replace function public.redeem_points_for_tier(p_telegram_id bigint,p_points integer,p_days integer,p_tier text)
returns jsonb language plpgsql security definer set search_path=public as $$
declare balance bigint; expiry timestamptz;
begin
  if p_points<=0 or p_days<=0 or p_tier not in ('vip','vip_pro') then raise exception 'Invalid redemption'; end if;
  perform pg_advisory_xact_lock(p_telegram_id);
  select coalesce(sum(points),0) into balance from public.points_ledger where telegram_id=p_telegram_id;
  if balance<p_points then raise exception 'Insufficient points'; end if;
  insert into public.points_ledger(telegram_id,points,task_key,reference_id)
    values(p_telegram_id,-p_points,'vip_tier_redemption',gen_random_uuid()::text);
  select max(expires_at) into expiry from public.subscriptions where telegram_id=p_telegram_id
    and tier=p_tier and status='active' and expires_at>now();
  expiry:=greatest(coalesce(expiry,now()),now())+make_interval(days=>p_days);
  insert into public.subscriptions(telegram_id,tier,starts_at,expires_at,source)
    values(p_telegram_id,p_tier,now(),expiry,'points_redemption');
  return jsonb_build_object('ok',true,'tier',p_tier,'remaining_points',balance-p_points,'expires_at',expiry);
end $$;
revoke all on function public.redeem_points_for_tier(bigint,integer,integer,text) from public,anon,authenticated;
grant execute on function public.redeem_points_for_tier(bigint,integer,integer,text) to service_role;


-- Allow admins to adjust VIP signal daily quotas through /set.
insert into public.app_settings(setting_key,setting_value) values
 ('free_daily_signal_limit','2'::jsonb),
 ('vip_daily_signal_limit','20'::jsonb),
 ('vip_pro_daily_signal_limit','50'::jsonb)
on conflict(setting_key) do nothing;

-- Release a quota claim if the outbox insert fails, so a transient database
-- error cannot consume a user's daily signal allowance.
create or replace function public.release_signal_delivery(p_signal_id bigint,p_telegram_id bigint)
returns void language sql security definer set search_path=public as $$
  delete from public.signal_delivery_log where signal_id=p_signal_id and telegram_id=p_telegram_id;
$$;
revoke all on function public.release_signal_delivery(bigint,bigint) from public,anon,authenticated;
grant execute on function public.release_signal_delivery(bigint,bigint) to service_role;

-- Deduplicate every scan attempt (including rejected/no-signal outcomes) per
-- closed candle so a weak setup is not re-fetched every few minutes.
create table if not exists public.auto_signal_scan_attempts (
  dedupe_key text primary key,
  claimed_at timestamptz not null default now()
);
alter table public.auto_signal_scan_attempts enable row level security;
create or replace function public.claim_auto_signal_scan_attempt(p_dedupe_key text)
returns boolean language plpgsql security definer set search_path=public as $$
declare inserted_key text;
begin
  if p_dedupe_key is null or length(p_dedupe_key)<10 then raise exception 'Invalid scan attempt key'; end if;
  insert into public.auto_signal_scan_attempts(dedupe_key) values(p_dedupe_key)
    on conflict(dedupe_key) do nothing returning dedupe_key into inserted_key;
  return inserted_key is not null;
end $$;
revoke all on function public.claim_auto_signal_scan_attempt(text) from public,anon,authenticated;
grant execute on function public.claim_auto_signal_scan_attempt(text) to service_role;

alter table public.auto_signal_scan_attempts
  add column if not exists completed_at timestamptz;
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
end $$;
create or replace function public.complete_auto_signal_scan_attempt(p_dedupe_key text)
returns void language sql security definer set search_path=public as $$
  update public.auto_signal_scan_attempts set completed_at=now()
  where dedupe_key=p_dedupe_key and completed_at is null;
$$;
create or replace function public.release_auto_signal_scan_attempt(p_dedupe_key text)
returns void language sql security definer set search_path=public as $$
  delete from public.auto_signal_scan_attempts where dedupe_key=p_dedupe_key and completed_at is null;
$$;
revoke all on function public.complete_auto_signal_scan_attempt(text) from public,anon,authenticated;
revoke all on function public.release_auto_signal_scan_attempt(text) from public,anon,authenticated;
grant execute on function public.complete_auto_signal_scan_attempt(text) to service_role;
grant execute on function public.release_auto_signal_scan_attempt(text) to service_role;

-- Durable retry queue for signal distribution. A candidate is never lost merely
-- because Telegram/Supabase delivery failed during its first distribution pass.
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
create index if not exists signal_distribution_pending_idx
  on public.signal_distribution_jobs(status,created_at);

-- Replace candidate function so creation and distribution-queue insertion are atomic.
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
end $$;


grant select,insert,update,delete on public.daily_prediction_rounds,
  public.daily_predictions,public.user_game_profiles,public.game_referral_rewards,
  public.weekly_prize_awards,public.auto_signal_scan_keys,public.auto_signal_scan_attempts,
  public.signal_delivery_log,public.signal_distribution_jobs to service_role;
grant usage,select on sequence public.daily_prediction_rounds_id_seq,
  public.daily_predictions_id_seq,public.weekly_prize_awards_id_seq,
  public.signal_delivery_log_id_seq,public.signal_distribution_jobs_id_seq to service_role;
notify pgrst, 'reload schema';
-- VANTEX Signal Performance Center + private scheduled reports
-- Run once in Supabase SQL Editor after the Phase 3 migration.

create or replace view public.signal_performance_dimensions as
select
  exchange_id,
  market_type,
  symbol,
  strategy_id,
  coalesce(payload->>'timeframe','unknown') as timeframe,
  count(*) as resolved_signals,
  count(*) filter (where outcome_label='WIN') as wins,
  count(*) filter (where outcome_label='LOSS') as losses,
  round(100.0 * count(*) filter (where outcome_label='WIN') / nullif(count(*),0), 2) as net_win_rate_pct,
  round(avg(net_return_pct),4) as mean_net_return_pct,
  round(sum(net_return_pct),5) as cumulative_net_return_pct,
  round(sum(net_return_pct) filter (where net_return_pct>0) /
        nullif(abs(sum(net_return_pct) filter (where net_return_pct<0)),0),3) as profit_factor,
  min(resolved_at) as first_resolved_at,
  max(resolved_at) as last_resolved_at
from public.signals
where lifecycle_state in ('TP_REACHED','SL_REACHED','TIME_EXIT')
  and (market_type='spot' or (market_type='futures' and funding_coverage_complete is true))
group by exchange_id,market_type,symbol,strategy_id,coalesce(payload->>'timeframe','unknown');

revoke all on public.signal_performance_dimensions from public,anon,authenticated;
grant select on public.signal_performance_dimensions to service_role;

create table if not exists public.admin_signal_report_runs (
  report_key text primary key,
  report_type text not null check (report_type in ('day','week','month')),
  report_date date not null,
  status text not null default 'sending' check (status in ('sending','sent','failed')),
  claimed_at timestamptz not null default now(),
  sent_at timestamptz,
  last_error text
);

create or replace function public.claim_admin_signal_report(
  p_report_key text,
  p_report_type text,
  p_report_date date
) returns boolean
language plpgsql
security definer
set search_path=public
as $$
declare affected integer;
begin
  insert into public.admin_signal_report_runs(report_key,report_type,report_date,status,claimed_at)
  values(p_report_key,p_report_type,p_report_date,'sending',now())
  on conflict(report_key) do update
    set status='sending', claimed_at=now(), last_error=null
    where public.admin_signal_report_runs.status='failed'
       or (public.admin_signal_report_runs.status='sending'
           and public.admin_signal_report_runs.claimed_at < now()-interval '15 minutes');
  get diagnostics affected = row_count;
  return affected > 0;
end;
$$;

revoke all on function public.claim_admin_signal_report(text,text,date) from public,anon,authenticated;
grant execute on function public.claim_admin_signal_report(text,text,date) to service_role;
revoke all on public.admin_signal_report_runs from public,anon,authenticated;
grant select,insert,update,delete on public.admin_signal_report_runs to service_role;

insert into public.app_settings(setting_key,setting_value)
values ('admin_signal_reports_enabled','true'::jsonb)
on conflict(setting_key) do nothing;

notify pgrst,'reload schema';

-- Add an exact cumulative net-return metric to the existing global view.
create or replace view public.signal_performance_global as
select count(*) as resolved_signals,
 count(*) filter(where outcome_label='WIN') as wins,
 count(*) filter(where outcome_label='LOSS') as losses,
 round(100.0*count(*) filter(where outcome_label='WIN')/nullif(count(*),0),2) as net_win_rate_pct,
 round(avg(net_return_pct),4) as mean_net_return_pct,
 round(sum(net_return_pct) filter(where net_return_pct>0)/nullif(abs(sum(net_return_pct) filter(where net_return_pct<0)),0),3) as profit_factor,
 min(resolved_at) as first_resolved_at,
 max(resolved_at) as last_resolved_at,
 round(sum(net_return_pct),5) as cumulative_net_return_pct
from public.signals
where lifecycle_state in ('TP_REACHED','SL_REACHED','TIME_EXIT')
 and (market_type='spot' or (market_type='futures' and funding_coverage_complete is true));
revoke all on public.signal_performance_global from public,anon,authenticated;
grant select on public.signal_performance_global to service_role;
notify pgrst,'reload schema';


-- Add an exact cumulative net-return metric to the existing global view.
create or replace view public.signal_performance_global as
select count(*) as resolved_signals,
 count(*) filter(where outcome_label='WIN') as wins,
 count(*) filter(where outcome_label='LOSS') as losses,
 round(100.0*count(*) filter(where outcome_label='WIN')/nullif(count(*),0),2) as net_win_rate_pct,
 round(avg(net_return_pct),4) as mean_net_return_pct,
 round(sum(net_return_pct) filter(where net_return_pct>0)/nullif(abs(sum(net_return_pct) filter(where net_return_pct<0)),0),3) as profit_factor,
 min(resolved_at) as first_resolved_at,
 max(resolved_at) as last_resolved_at,
 round(sum(net_return_pct),5) as cumulative_net_return_pct
from public.signals
where lifecycle_state in ('TP_REACHED','SL_REACHED','TIME_EXIT')
 and (market_type='spot' or (market_type='futures' and funding_coverage_complete is true));
revoke all on public.signal_performance_global from public,anon,authenticated;
grant select on public.signal_performance_global to service_role;
notify pgrst,'reload schema';



-- ============================================================================
-- VANTEX FINAL / PHASE 5 CONSOLIDATED UPGRADE
-- Adds early-open prediction rounds, inline notification keyboards, configurable
-- point-redemption plans, and persistent scanner diagnostics.
-- Safe to re-run: DDL uses IF NOT EXISTS / CREATE OR REPLACE where applicable.
-- ============================================================================

-- Early prediction voting: open at 07:55 ET; lock the reference price at 08:00 ET.
alter table public.daily_prediction_rounds
  alter column baseline_price drop not null,
  alter column baseline_price_at drop not null;
alter table public.daily_prediction_rounds
  add column if not exists baseline_at timestamptz;
alter table public.daily_prediction_rounds
  drop constraint if exists daily_prediction_rounds_status_check;
alter table public.daily_prediction_rounds
  add constraint daily_prediction_rounds_status_check
  check (status in ('preopen','open','settled'));

create or replace function public.activate_daily_prediction_round(
  p_round_id bigint,
  p_baseline_price numeric,
  p_baseline_price_at timestamptz
) returns jsonb
language plpgsql security definer set search_path=public as $$
declare r public.daily_prediction_rounds%rowtype;
begin
  if p_baseline_price is null or p_baseline_price<=0 or p_baseline_price_at is null then
    raise exception 'Invalid Binance Spot reference price';
  end if;
  select * into r from public.daily_prediction_rounds where id=p_round_id for update;
  if not found then raise exception 'Prediction round not found'; end if;
  if r.status='open' and r.baseline_price is not null then
    return jsonb_build_object('ok',true,'duplicate',true,'baseline_price',r.baseline_price);
  end if;
  if r.status<>'preopen' then
    return jsonb_build_object('ok',false,'reason','round_not_preopen');
  end if;
  if r.baseline_at is not null and now()<r.baseline_at then
    return jsonb_build_object('ok',false,'reason','baseline_not_due');
  end if;
  update public.daily_prediction_rounds
    set baseline_price=p_baseline_price,
        baseline_price_at=p_baseline_price_at,
        status='open'
    where id=p_round_id;
  return jsonb_build_object('ok',true,'baseline_price',p_baseline_price);
end;
$$;

create or replace function public.submit_daily_prediction(
  p_round_id bigint,
  p_telegram_id bigint,
  p_direction text default null,
  p_exact_price numeric default null
) returns jsonb
language plpgsql security definer set search_path=public as $$
declare r public.daily_prediction_rounds%rowtype; was_existing boolean;
begin
  if p_direction is not null and p_direction not in ('UP','DOWN') then
    raise exception 'Direction must be UP or DOWN';
  end if;
  if p_exact_price is not null and p_exact_price<=0 then
    raise exception 'Exact price must be positive';
  end if;
  if p_direction is null and p_exact_price is null then
    raise exception 'A prediction is required';
  end if;
  select * into r from public.daily_prediction_rounds where id=p_round_id for update;
  if not found or r.status not in ('preopen','open') or now()<r.opens_at or now()>=r.closes_at then
    return jsonb_build_object('ok',false,'reason','round_closed');
  end if;
  if not exists(select 1 from public.users where telegram_id=p_telegram_id) then
    raise exception 'User must start the bot before predicting';
  end if;
  select exists(select 1 from public.daily_predictions where round_id=p_round_id and telegram_id=p_telegram_id)
    into was_existing;
  insert into public.daily_predictions(round_id,telegram_id,direction,exact_price)
  values(p_round_id,p_telegram_id,p_direction,p_exact_price)
  on conflict(round_id,telegram_id) do update set
    direction=coalesce(excluded.direction,daily_predictions.direction),
    exact_price=coalesce(excluded.exact_price,daily_predictions.exact_price),
    updated_at=now();
  return jsonb_build_object('ok',true,'updated',was_existing,'round_status',r.status);
end;
$$;

-- The queue now stores optional Telegram inline keyboards (used by game rounds).
alter table public.notification_outbox
  add column if not exists reply_markup jsonb;

create or replace function public.enqueue_notification_with_markup(
  p_telegram_id bigint,
  p_category text,
  p_dedupe_key text,
  p_message text,
  p_reply_markup jsonb default null
) returns bigint
language plpgsql security definer set search_path=public as $$
declare new_id bigint;
begin
  if p_category is null or p_category='' or p_dedupe_key is null or p_dedupe_key='' or p_message is null or p_message='' then
    raise exception 'Notification fields are required';
  end if;
  if p_reply_markup is not null and jsonb_typeof(p_reply_markup)<>'object' then
    raise exception 'Reply markup must be a JSON object';
  end if;
  insert into public.notification_outbox(telegram_id,category,dedupe_key,message,reply_markup)
  values(p_telegram_id,p_category,p_dedupe_key,p_message,p_reply_markup)
  on conflict(dedupe_key) do nothing returning id into new_id;
  return new_id;
end;
$$;

-- Configurable daily/weekly/monthly point prices for VIP and VIP Pro.
create table if not exists public.subscription_redemptions (
  request_id text primary key,
  telegram_id bigint not null references public.users(telegram_id) on delete restrict,
  tier text not null check(tier in ('vip','vip_pro')),
  plan_key text not null,
  points_spent integer not null check(points_spent>0),
  duration_days integer not null check(duration_days>0),
  expires_at timestamptz,
  created_at timestamptz not null default now()
);
create index if not exists subscription_redemptions_user_time_idx
  on public.subscription_redemptions(telegram_id,created_at desc);
alter table public.subscription_redemptions enable row level security;

create or replace function public.redeem_points_for_plan(
  p_telegram_id bigint,
  p_tier text,
  p_days integer,
  p_points integer,
  p_plan_key text,
  p_request_id text
) returns jsonb
language plpgsql security definer set search_path=public as $$
declare balance bigint; expiry timestamptz; prior public.subscription_redemptions%rowtype;
begin
  if p_tier not in ('vip','vip_pro') or p_days<1 or p_days>365 or p_points<=0
     or p_plan_key not in ('vip_daily','vip_weekly','vip_monthly','vip_pro_daily','vip_pro_weekly','vip_pro_monthly')
     or p_request_id is null or length(p_request_id)<8 then
    raise exception 'Invalid point redemption request';
  end if;
  perform pg_advisory_xact_lock(p_telegram_id);
  select * into prior from public.subscription_redemptions where request_id=p_request_id;
  if found then
    if prior.telegram_id<>p_telegram_id then raise exception 'Redemption request belongs to another user'; end if;
    return jsonb_build_object('ok',true,'duplicate',true,'tier',prior.tier,
      'remaining_points',public.points_balance(p_telegram_id),'expires_at',prior.expires_at);
  end if;
  select coalesce(sum(points),0) into balance from public.points_ledger where telegram_id=p_telegram_id;
  if balance<p_points then raise exception 'Insufficient points'; end if;
  select max(expires_at) into expiry from public.subscriptions
    where telegram_id=p_telegram_id and tier=p_tier and status='active' and expires_at>now();
  expiry:=greatest(coalesce(expiry,now()),now())+make_interval(days=>p_days);
  insert into public.subscription_redemptions(request_id,telegram_id,tier,plan_key,points_spent,duration_days,expires_at)
    values(p_request_id,p_telegram_id,p_tier,p_plan_key,p_points,p_days,expiry);
  insert into public.points_ledger(telegram_id,points,task_key,reference_id,details)
    values(p_telegram_id,-p_points,'subscription_redemption',p_request_id,
      jsonb_build_object('tier',p_tier,'plan_key',p_plan_key,'duration_days',p_days));
  insert into public.subscriptions(telegram_id,tier,starts_at,expires_at,source)
    values(p_telegram_id,p_tier,now(),expiry,'points_redemption');
  return jsonb_build_object('ok',true,'tier',p_tier,'remaining_points',balance-p_points,'expires_at',expiry);
end;
$$;

-- Persist every scanner attempt, including rejections and provider/database errors.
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
create index if not exists scanner_diagnostics_created_idx
  on public.scanner_diagnostics(created_at desc);
create index if not exists scanner_diagnostics_status_idx
  on public.scanner_diagnostics(status,created_at desc);
alter table public.scanner_diagnostics enable row level security;

-- Additional plan prices/durations and reward redemption costs. Zero means disabled.
insert into public.app_settings(setting_key,setting_value) values
 ('vip_daily_price_stars','0'::jsonb),('vip_weekly_price_stars','0'::jsonb),
 ('vip_daily_duration_days','1'::jsonb),('vip_weekly_duration_days','7'::jsonb),
 ('vip_pro_daily_price_stars','0'::jsonb),('vip_pro_weekly_price_stars','0'::jsonb),
 ('vip_pro_daily_duration_days','1'::jsonb),('vip_pro_weekly_duration_days','7'::jsonb),
 ('points_cost_vip_daily','0'::jsonb),('points_cost_vip_weekly','0'::jsonb),('points_cost_vip_monthly','0'::jsonb),
 ('points_cost_vip_pro_daily','0'::jsonb),('points_cost_vip_pro_weekly','0'::jsonb),('points_cost_vip_pro_monthly','0'::jsonb),
 ('subscription_message_ar','""'::jsonb),('subscription_message_en','""'::jsonb),('subscription_message_hi','""'::jsonb)
on conflict(setting_key) do nothing;

-- Service-role-only access for the new operational objects and RPCs.
revoke all on public.subscription_redemptions from public,anon,authenticated;
revoke all on public.scanner_diagnostics from public,anon,authenticated;
grant select,insert,update,delete on public.subscription_redemptions,public.scanner_diagnostics to service_role;
grant usage,select on sequence public.scanner_diagnostics_id_seq to service_role;
revoke all on function public.activate_daily_prediction_round(bigint,numeric,timestamptz) from public,anon,authenticated;
revoke all on function public.submit_daily_prediction(bigint,bigint,text,numeric) from public,anon,authenticated;
revoke all on function public.enqueue_notification_with_markup(bigint,text,text,text,jsonb) from public,anon,authenticated;
revoke all on function public.redeem_points_for_plan(bigint,text,integer,integer,text,text) from public,anon,authenticated;
grant execute on function public.activate_daily_prediction_round(bigint,numeric,timestamptz) to service_role;
grant execute on function public.submit_daily_prediction(bigint,bigint,text,numeric) to service_role;
grant execute on function public.enqueue_notification_with_markup(bigint,text,text,text,jsonb) to service_role;
grant execute on function public.redeem_points_for_plan(bigint,text,integer,integer,text,text) to service_role;

-- Update only the untouched default exchange universe; preserve admin customizations.
update public.app_settings
  set setting_value='["binance","coinbase","okx","bybit","kraken","bitget","gate","mexc","kucoin","cryptocom"]'::jsonb, updated_at=now()
  where setting_key='auto_signal_exchanges' and setting_value in ('["binance"]'::jsonb,'["binance","bybit"]'::jsonb);

notify pgrst,'reload schema';

-- Idempotent fan-out markers let the scheduler recover if the container restarts
-- after a round is created/settled but before all user notifications are queued.
alter table public.daily_prediction_rounds
  add column if not exists preopen_broadcasted_at timestamptz,
  add column if not exists baseline_broadcasted_at timestamptz,
  add column if not exists results_enqueued_at timestamptz;

notify pgrst,'reload schema';


-- Final VANTEX defaults: bounded scanner throughput and editable Telegram profile.
update public.app_settings set setting_value='60'::jsonb,updated_at=now()
 where setting_key='auto_signal_interval_seconds' and setting_value='180'::jsonb;
update public.app_settings set setting_value='12'::jsonb,updated_at=now()
 where setting_key='auto_signal_batch_size' and setting_value='8'::jsonb;
insert into public.app_settings(setting_key,setting_value) values
 ('bot_display_name','"VANTEX Trading Bot"'::jsonb),
 ('bot_description','"Automated crypto market intelligence and research signals."'::jsonb),
 ('bot_short_description','"Crypto market intelligence and research signals."'::jsonb)
on conflict(setting_key) do nothing;

notify pgrst,'reload schema';
-- Exact all-time research-score buckets for the admin performance center.
create or replace view public.signal_score_bucket_performance as
with scored as (
  select s.outcome_label,s.net_return_pct,
    coalesce(s.quality_score,case when s.payload->>'experimental_confluence_score' ~ '^[0-9]+([.][0-9]+)?$' then (s.payload->>'experimental_confluence_score')::numeric end) as screening_score
  from public.signals s
  where s.lifecycle_state in ('TP_REACHED','SL_REACHED','TIME_EXIT')
    and (s.market_type='spot' or (s.market_type='futures' and s.funding_coverage_complete is true))
), bucketed as (
  select case when screening_score>=90 then '90+'
              when screening_score>=80 then '80-89'
              when screening_score>=70 then '70-79'
              when screening_score is null then 'unknown' else '<70' end as score_bucket,
         outcome_label,net_return_pct
  from scored
)
select score_bucket,count(*)::bigint as total,
       count(*) filter (where outcome_label='WIN')::bigint as wins,
       count(*) filter (where outcome_label='LOSS')::bigint as losses,
       case when count(*) filter (where outcome_label in ('WIN','LOSS'))=0 then null
            else 100.0*count(*) filter (where outcome_label='WIN')/count(*) filter (where outcome_label in ('WIN','LOSS')) end as win_rate_pct,
       avg(net_return_pct) as avg_net_return_pct
from bucketed group by score_bucket;
grant select on public.signal_score_bucket_performance to service_role;

notify pgrst,'reload schema';


-- VANTEX final exchange configuration patch (non-destructive, idempotent).
-- Enable all ten requested CCXT venues for automated discovery by default.
insert into public.app_settings(setting_key, setting_value, updated_at)
values ('auto_signal_exchanges', '["binance","coinbase","okx","bybit","kraken","bitget","gate","mexc","kucoin","cryptocom"]'::jsonb, now())
on conflict (setting_key) do nothing;

-- Replace only known shipped defaults from older deployments; preserve any
-- custom exchange list configured by the administrator.
update public.app_settings
set setting_value='["binance","coinbase","okx","bybit","kraken","bitget","gate","mexc","kucoin","cryptocom"]'::jsonb, updated_at=now()
where setting_key='auto_signal_exchanges'
  and setting_value in ('["okx"]'::jsonb, '["binance"]'::jsonb);

notify pgrst, 'reload schema';


-- Singleton deployment lease: prevents Telegram getUpdates conflicts and
-- duplicate background workers when an old host and a new host run together.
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


-- Reliable admin writes: update the campaign row and its setting value atomically.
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

-- >>> PART 2: PROFESSIONAL SIGNAL LIFECYCLE / FOUR TARGETS <<<

-- VANTEX Professional Signal Lifecycle / Multi-Target Migration
-- Apply once in Supabase SQL Editor AFTER the existing VANTEX database schema.
-- This migration does not place orders. All tracking remains SHADOW-only.

create table if not exists public.signal_target_events (
  id bigserial primary key,
  signal_id bigint not null references public.signals(id) on delete restrict,
  target_no integer not null check (target_no between 1 and 4),
  target_price numeric not null check (target_price > 0),
  partial_close_pct numeric not null check (partial_close_pct between 0 and 100),
  gross_return_pct numeric not null,
  candle_timestamp timestamptz not null,
  achieved_at timestamptz not null default now(),
  unique(signal_id,target_no)
);
create index if not exists idx_signal_target_events_signal on public.signal_target_events(signal_id,target_no);

alter table public.signals add column if not exists max_favorable_excursion_pct numeric;
alter table public.signals add column if not exists max_adverse_excursion_pct numeric;
alter table public.signals add column if not exists actual_trade_duration_seconds bigint;
alter table public.signals add column if not exists estimated_fees_pct numeric;
alter table public.signals add column if not exists estimated_slippage_pct numeric;
alter table public.signals add column if not exists entry_at timestamptz;
alter table public.signals add column if not exists exit_at timestamptz;
alter table public.signals add column if not exists outcome_verification_source text;
alter table public.signals add column if not exists data_source_snapshot jsonb not null default '{}'::jsonb;
alter table public.signal_target_events enable row level security;
grant select,insert,update,delete on public.signal_target_events to service_role;
grant usage,select on sequence public.signal_target_events_id_seq to service_role;

-- Replaces the single-TP1 observer with a conservative four-target partial-close observer.
-- Stop loss wins if stop and one or more targets are touched in the same OHLC candle.
create or replace function public.record_shadow_signal_candle(
 p_signal_id bigint, p_candle jsonb, p_fee_rate numeric default 0.0004,
 p_slippage_rate numeric default 0.0005, p_max_holding_bars integer default 24
) returns jsonb language plpgsql security invoker set search_path=public as $$
declare
 s public.signals%rowtype;
 ts timestamptz; close_ts timestamptz; op numeric; hi numeric; lo numeric; cl numeric;
 entry numeric; stopv numeric; raw_exit numeric; exitv numeric; gross numeric; netv numeric;
 newstate text; bars integer; remaining_pct numeric; realized_gross_pct numeric;
 target jsonb; target_no integer; target_price numeric; target_fill numeric; partial_pct numeric; target_hit boolean; targets_json jsonb;
 tp4_hit boolean := false; tp4_price numeric; mfe numeric; mae numeric; old_mfe numeric; old_mae numeric;
 weighted numeric; funding_fraction numeric; deadline timestamptz; zone_min numeric; zone_max numeric;
begin
 select * into s from public.signals where id=p_signal_id for update;
 if not found then raise exception 'Signal not found'; end if;
 if s.lifecycle_state not in ('CANDIDATE','ENTRY_TRIGGERED','PARTIALLY_COMPLETED') then
   return jsonb_build_object('ok',false,'reason','not_trackable','state',s.lifecycle_state);
 end if;
 ts:=to_timestamp((p_candle->>'timestamp')::numeric/1000.0);
 close_ts:=to_timestamp((p_candle->>'close_timestamp')::numeric/1000.0);
 op:=(p_candle->>'open')::numeric; hi:=(p_candle->>'high')::numeric;
 lo:=(p_candle->>'low')::numeric; cl:=(p_candle->>'close')::numeric;
 if ts is null or close_ts is null or close_ts<=ts or op is null or hi is null or lo is null or cl is null
    or op<=0 or hi<=0 or lo<=0 or cl<=0 or hi<greatest(op,cl,lo) or lo>least(op,cl,hi) then
   raise exception 'Invalid OHLC candle';
 end if;
 if s.issued_at is not null and close_ts<=s.issued_at then return jsonb_build_object('ok',false,'reason','candle_not_after_issue'); end if;
 if s.last_evaluated_candle_at is not null and ts<=s.last_evaluated_candle_at then
   return jsonb_build_object('ok',false,'reason','duplicate_or_old_candle');
 end if;
 if p_fee_rate is null or p_slippage_rate is null or p_max_holding_bars is null
    or p_fee_rate<0 or p_fee_rate>=0.05 or p_slippage_rate<0 or p_slippage_rate>=0.05
    or p_max_holding_bars<1 or p_max_holding_bars>10000 then
   raise exception 'Invalid shadow execution assumptions';
 end if;
 stopv:=(s.payload->>'reference_stop_loss')::numeric;
 if stopv is null then raise exception 'Signal stop loss missing'; end if;
 targets_json:=coalesce(s.payload->'take_profit_targets','[]'::jsonb);
 if jsonb_typeof(targets_json)<>'array' then targets_json:='[]'::jsonb; end if;
 -- Compatibility for pre-1.0.7 candidates: preserve their existing TP1 as a full close.
 if jsonb_array_length(targets_json)=0 and nullif(s.payload->>'reference_take_profit_1','') is not null then
   targets_json:=jsonb_build_array(jsonb_build_object('price',s.payload->>'reference_take_profit_1','partial_close_pct',100));
 end if;

 if s.lifecycle_state='CANDIDATE' then
   deadline:=nullif(s.payload->>'entry_deadline','')::timestamptz;
   zone_min:=nullif(s.payload#>>'{entry_zone,min}','')::numeric;
   zone_max:=nullif(s.payload#>>'{entry_zone,max}','')::numeric;
   entry:=cl*(case when s.direction='LONG' then 1+p_slippage_rate else 1-p_slippage_rate end);
   if (deadline is not null and close_ts>deadline)
      or (zone_min is not null and cl<zone_min) or (zone_max is not null and cl>zone_max)
      or (s.direction='LONG' and not (stopv<entry))
      or (s.direction='SHORT' and not (entry<stopv)) then
     update public.signals set lifecycle_state='EXPIRED_WITHOUT_ENTRY',last_evaluated_candle_at=ts,
       resolved_at=now(),actual_trade_duration_seconds=0 where id=p_signal_id;
     insert into public.signal_events(signal_id,previous_state,new_state,reason,event_payload)
       values(p_signal_id,'CANDIDATE','EXPIRED_WITHOUT_ENTRY','Entry deadline expired or price left the allowed entry zone',
         jsonb_build_object('candle_at',ts,'candidate_close',cl,'entry_deadline',deadline,'entry_zone_min',zone_min,'entry_zone_max',zone_max));
     return jsonb_build_object('ok',true,'terminal',true,'state','EXPIRED_WITHOUT_ENTRY','outcome_counted',false);
   end if;
   update public.signals set lifecycle_state='ENTRY_TRIGGERED',entry_price=entry,bars_elapsed=0,
     last_evaluated_candle_at=ts,entry_at=close_ts,data_source_snapshot=coalesce(s.payload->'data_source','{}'::jsonb),
     estimated_fees_pct=2*p_fee_rate*100,estimated_slippage_pct=2*p_slippage_rate*100 where id=p_signal_id;
   insert into public.signal_events(signal_id,previous_state,new_state,reason,event_payload) values
     (p_signal_id,'CANDIDATE','VALIDATING','Entry conditions checked',jsonb_build_object('candle_at',ts)),
     (p_signal_id,'VALIDATING','APPROVED','Existing experimental screening gates passed; SHADOW only','{}'::jsonb),
     (p_signal_id,'APPROVED','ACTIVE','SHADOW observation window started','{}'::jsonb),
     (p_signal_id,'ACTIVE','ENTRY_TRIGGERED','Assumed entry at first eligible post-publication candle close',jsonb_build_object('entry_price',entry,'candle_at',ts));
   return jsonb_build_object('ok',true,'terminal',false,'state','ENTRY_TRIGGERED','entry_price',entry,'bars_elapsed',0);
 end if;

 entry:=s.entry_price;
 if entry is null or entry<=0 then raise exception 'Tracked signal entry price missing'; end if;
 bars:=s.bars_elapsed+1;
 if s.direction='LONG' then
   mfe:=(hi/entry-1)*100; mae:=(lo/entry-1)*100;
 else
   mfe:=(entry/lo-1)*100; mae:=(entry/hi-1)*100;
 end if;
 old_mfe:=coalesce(s.max_favorable_excursion_pct,mfe);
 old_mae:=coalesce(s.max_adverse_excursion_pct,mae);
 mfe:=greatest(old_mfe,mfe); mae:=least(old_mae,mae);

 -- Conservative stop-first treatment for an ambiguous OHLC candle.
 if (s.direction='LONG' and op<=stopv) or (s.direction='SHORT' and op>=stopv) then
   raw_exit:=op;
 elsif (s.direction='LONG' and lo<=stopv) or (s.direction='SHORT' and hi>=stopv) then
   raw_exit:=stopv;
 else raw_exit:=null;
 end if;

 if raw_exit is not null then
   select coalesce(sum(partial_close_pct),0),coalesce(sum(partial_close_pct*gross_return_pct),0)
     into remaining_pct,weighted from public.signal_target_events where signal_id=p_signal_id;
   remaining_pct:=greatest(0,100-remaining_pct);
   if s.direction='LONG' then gross:=(raw_exit/entry-1)*100; else gross:=(entry/raw_exit-1)*100; end if;
   realized_gross_pct:=(weighted+remaining_pct*gross)/100;
   exitv:=raw_exit*(case when s.direction='LONG' then 1-p_slippage_rate else 1+p_slippage_rate end);
   -- Apply adverse slippage to the remaining close, and include all prior partial exits.
   if s.direction='LONG' then gross:=(exitv/entry-1)*100; else gross:=(entry/exitv-1)*100; end if;
   realized_gross_pct:=(weighted+remaining_pct*gross)/100;
   funding_fraction:=coalesce(s.funding_cost_fraction,0);
   netv:=realized_gross_pct/100-2*p_fee_rate-funding_fraction;
   update public.signals set lifecycle_state='SL_REACHED',exit_price=exitv,
     gross_return_pct=realized_gross_pct,net_return_pct=netv*100,
     outcome_label=case when netv>0 then 'WIN' else 'LOSS' end,resolved_at=now(),bars_elapsed=bars,
     last_evaluated_candle_at=ts,max_favorable_excursion_pct=mfe,max_adverse_excursion_pct=mae,
     actual_trade_duration_seconds=greatest(0,extract(epoch from (close_ts-coalesce(s.entry_at,s.issued_at,s.created_at)))::bigint),
     exit_at=close_ts,outcome_verification_source='exchange_ohlcv'
     where id=p_signal_id;
   insert into public.signal_events(signal_id,previous_state,new_state,reason,event_payload)
     values(p_signal_id,s.lifecycle_state,'SL_REACHED','Stop loss reached; remaining position closed after prior target reductions',
       jsonb_build_object('price',exitv,'candle_at',ts,'realized_gross_return_pct',realized_gross_pct,'net_return_pct',netv*100,'mfe_pct',mfe,'mae_pct',mae));
   return jsonb_build_object('ok',true,'terminal',true,'state','SL_REACHED','net_return_pct',round((netv*100)::numeric,5));
 end if;

 -- Record every newly reached TP target. The target table is immutable per target number.
 for target,target_no in
   select value,ordinality::integer from jsonb_array_elements(targets_json) with ordinality
   order by ordinality
 loop
   target_price:=nullif(target->>'price','')::numeric;
   partial_pct:=coalesce(nullif(target->>'partial_close_pct','')::numeric,25);
   if target_no between 1 and 4 and target_price is not null and target_price>0 then
     target_hit:=case when s.direction='LONG' then hi>=target_price else lo<=target_price end;
     if target_hit and not exists(select 1 from public.signal_target_events e where e.signal_id=p_signal_id and e.target_no=target_no) then
       target_fill:=target_price*(case when s.direction='LONG' then 1-p_slippage_rate else 1+p_slippage_rate end);
       if s.direction='LONG' then gross:=(target_fill/entry-1)*100; else gross:=(entry/target_fill-1)*100; end if;
       insert into public.signal_target_events(signal_id,target_no,target_price,partial_close_pct,gross_return_pct,candle_timestamp)
         values(p_signal_id,target_no,target_price,partial_pct,gross,ts) on conflict(signal_id,target_no) do nothing;
       insert into public.signal_events(signal_id,previous_state,new_state,reason,event_payload)
         values(p_signal_id,s.lifecycle_state,'TP'||target_no||'_HIT','Take-profit target reached',
           jsonb_build_object('target_no',target_no,'price',target_price,'partial_close_pct',partial_pct,'candle_at',ts));
       if target_no=4 then tp4_hit:=true; tp4_price:=target_price; end if;
     end if;
   end if;
 end loop;

 select coalesce(sum(partial_close_pct),0),coalesce(sum(partial_close_pct*gross_return_pct),0)
   into remaining_pct,weighted from public.signal_target_events where signal_id=p_signal_id;
 remaining_pct:=greatest(0,100-remaining_pct);
 if remaining_pct<=0 and exists(select 1 from public.signal_target_events where signal_id=p_signal_id) then
   tp4_hit:=true;
   select target_price into tp4_price from public.signal_target_events where signal_id=p_signal_id order by target_no desc limit 1;
 end if;
 if tp4_hit then
   exitv:=tp4_price*(case when s.direction='LONG' then 1-p_slippage_rate else 1+p_slippage_rate end);
   if remaining_pct>0 then
     if s.direction='LONG' then gross:=(exitv/entry-1)*100; else gross:=(entry/exitv-1)*100; end if;
     weighted:=weighted+remaining_pct*gross;
   end if;
   realized_gross_pct:=weighted/100;
   funding_fraction:=coalesce(s.funding_cost_fraction,0);
   netv:=realized_gross_pct/100-2*p_fee_rate-funding_fraction;
   update public.signals set lifecycle_state='TP_REACHED',exit_price=exitv,gross_return_pct=realized_gross_pct,
     net_return_pct=netv*100,outcome_label=case when netv>0 then 'WIN' else 'LOSS' end,resolved_at=now(),
     bars_elapsed=bars,last_evaluated_candle_at=ts,max_favorable_excursion_pct=mfe,max_adverse_excursion_pct=mae,
     actual_trade_duration_seconds=greatest(0,extract(epoch from (close_ts-coalesce(s.entry_at,s.issued_at,s.created_at)))::bigint),
     exit_at=close_ts,outcome_verification_source='exchange_ohlcv'
     where id=p_signal_id;
   insert into public.signal_events(signal_id,previous_state,new_state,reason,event_payload)
     values(p_signal_id,s.lifecycle_state,'TP_REACHED','All configured take-profit targets completed',
       jsonb_build_object('exit_price',exitv,'gross_return_pct',realized_gross_pct,'net_return_pct',netv*100,'mfe_pct',mfe,'mae_pct',mae));
   return jsonb_build_object('ok',true,'terminal',true,'state','TP_REACHED','net_return_pct',round((netv*100)::numeric,5));
 end if;

 if bars>=p_max_holding_bars then
   if s.direction='LONG' then gross:=(cl/entry-1)*100; else gross:=(entry/cl-1)*100; end if;
   realized_gross_pct:=(weighted+remaining_pct*gross)/100;
   exitv:=cl*(case when s.direction='LONG' then 1-p_slippage_rate else 1+p_slippage_rate end);
   if s.direction='LONG' then gross:=(exitv/entry-1)*100; else gross:=(entry/exitv-1)*100; end if;
   realized_gross_pct:=(weighted+remaining_pct*gross)/100;
   netv:=realized_gross_pct/100-2*p_fee_rate-coalesce(s.funding_cost_fraction,0);
   update public.signals set lifecycle_state='TIME_EXIT',exit_price=exitv,gross_return_pct=realized_gross_pct,
     net_return_pct=netv*100,outcome_label=case when netv>0 then 'WIN' else 'LOSS' end,resolved_at=now(),
     bars_elapsed=bars,last_evaluated_candle_at=ts,max_favorable_excursion_pct=mfe,max_adverse_excursion_pct=mae,
     actual_trade_duration_seconds=greatest(0,extract(epoch from (close_ts-coalesce(s.entry_at,s.issued_at,s.created_at)))::bigint),
     exit_at=close_ts,outcome_verification_source='exchange_ohlcv'
     where id=p_signal_id;
   insert into public.signal_events(signal_id,previous_state,new_state,reason,event_payload)
     values(p_signal_id,s.lifecycle_state,'TIME_EXIT','Maximum observation duration reached',
       jsonb_build_object('exit_price',exitv,'gross_return_pct',realized_gross_pct,'net_return_pct',netv*100,'mfe_pct',mfe,'mae_pct',mae));
   return jsonb_build_object('ok',true,'terminal',true,'state','TIME_EXIT','net_return_pct',round((netv*100)::numeric,5));
 end if;

 newstate:=case when exists(select 1 from public.signal_target_events where signal_id=p_signal_id) then 'PARTIALLY_COMPLETED' else 'ENTRY_TRIGGERED' end;
 update public.signals set lifecycle_state=newstate,bars_elapsed=bars,last_evaluated_candle_at=ts,
   max_favorable_excursion_pct=mfe,max_adverse_excursion_pct=mae where id=p_signal_id;
 if newstate<>s.lifecycle_state then
   insert into public.signal_events(signal_id,previous_state,new_state,reason,event_payload)
     values(p_signal_id,s.lifecycle_state,newstate,'Partial take-profit progress recorded',
       jsonb_build_object('candle_at',ts,'mfe_pct',mfe,'mae_pct',mae));
 end if;
 return jsonb_build_object('ok',true,'terminal',false,'state',newstate,'bars_elapsed',bars,'targets_hit',
   (select coalesce(jsonb_agg(target_no order by target_no),'[]'::jsonb) from public.signal_target_events where signal_id=p_signal_id));
end; $$;

notify pgrst, 'reload schema';

-- Allow the tracker to quarantine an active signal when candle history becomes unverifiable.
create or replace function public.transition_signal(
  p_signal_id bigint, p_new_state text, p_reason text, p_event_payload jsonb default '{}'::jsonb
) returns bigint language plpgsql security invoker set search_path=public as $$
declare old_state text; allowed boolean := false;
begin
  select lifecycle_state into old_state from public.signals where id=p_signal_id for update;
  if old_state is null then raise exception 'Signal not found'; end if;
  allowed := case old_state
    when 'CANDIDATE' then p_new_state in ('VALIDATING','CANCELLED','DATA_GAP','EXPIRED_WITHOUT_ENTRY')
    when 'VALIDATING' then p_new_state in ('APPROVED','CANCELLED','DATA_GAP')
    when 'APPROVED' then p_new_state in ('ACTIVE','CANCELLED','EXPIRED_WITHOUT_ENTRY','DATA_GAP')
    when 'ACTIVE' then p_new_state in ('ENTRY_TRIGGERED','CANCELLED','EXPIRED_WITHOUT_ENTRY','DATA_GAP')
    when 'ENTRY_TRIGGERED' then p_new_state in ('PARTIALLY_COMPLETED','TP_REACHED','SL_REACHED','TIME_EXIT','DATA_GAP')
    when 'PARTIALLY_COMPLETED' then p_new_state in ('TP_REACHED','SL_REACHED','TIME_EXIT','DATA_GAP')
    else false end;
  if not allowed then raise exception 'Invalid signal transition: % -> %',old_state,p_new_state; end if;
  update public.signals set lifecycle_state=p_new_state where id=p_signal_id;
  insert into public.signal_events(signal_id,previous_state,new_state,reason,event_payload)
    values(p_signal_id,old_state,p_new_state,coalesce(p_reason,'State transition'),coalesce(p_event_payload,'{}'::jsonb));
  return p_signal_id;
end; $$;

notify pgrst, 'reload schema';

-- >>> PART 3: SIGNAL ENGINE 1.1.1 PUBLICATION / OUTCOME FIXES <<<

-- VANTEX Signal Engine 1.1.1
-- Apply once in Supabase SQL Editor AFTER the existing VANTEX_database.sql.
-- Extends SHADOW outcome tracking to four partial targets without placing orders.

begin;

create or replace function public.record_shadow_signal_candle(
 p_signal_id bigint, p_candle jsonb, p_fee_rate numeric default 0.0004,
 p_slippage_rate numeric default 0.0005, p_max_holding_bars integer default 24
) returns jsonb
language plpgsql security invoker set search_path=public as $$
declare
 s public.signals%rowtype;
 ts timestamptz; close_ts timestamptz;
 op numeric; hi numeric; lo numeric; cl numeric;
 entry numeric; stopv numeric; targetv numeric; raw_exit numeric; exitv numeric; deadline_v timestamptz;
 gross numeric; netv numeric; newstate text; bars integer;
 payload_v jsonb; targets jsonb; target_v jsonb;
 idx integer; target_no integer; target_price numeric; fraction numeric;
 remaining numeric; realized_gross numeric; weighted_exit numeric; total_closed numeric;
 target_hit boolean:=false; stop_hit boolean:=false; mfe numeric; mae numeric;
 previous_state text; outcome text;
begin
 select * into s from public.signals where id=p_signal_id for update;
 if not found then raise exception 'Signal not found'; end if;
 if s.lifecycle_state not in ('CANDIDATE','ENTRY_TRIGGERED','PARTIALLY_COMPLETED') then
   return jsonb_build_object('ok',false,'reason','not_trackable','state',s.lifecycle_state);
 end if;
 ts:=to_timestamp((p_candle->>'timestamp')::numeric/1000.0);
 close_ts:=to_timestamp((p_candle->>'close_timestamp')::numeric/1000.0);
 op:=(p_candle->>'open')::numeric; hi:=(p_candle->>'high')::numeric;
 lo:=(p_candle->>'low')::numeric; cl:=(p_candle->>'close')::numeric;
 if ts is null or close_ts is null or close_ts<=ts or op is null or hi is null or lo is null or cl is null
    or op<=0 or hi<=0 or lo<=0 or cl<=0 or hi<greatest(op,cl,lo) or lo>least(op,cl,hi) then
   raise exception 'Invalid OHLC candle';
 end if;
 if s.issued_at is not null and close_ts<=s.issued_at then
   return jsonb_build_object('ok',false,'reason','candle_not_after_issue');
 end if;
 if s.last_evaluated_candle_at is not null and ts<=s.last_evaluated_candle_at then
   return jsonb_build_object('ok',false,'reason','duplicate_or_old_candle');
 end if;
 if p_fee_rate is null or p_slippage_rate is null or p_max_holding_bars is null
    or p_fee_rate<0 or p_fee_rate>=0.05 or p_slippage_rate<0 or p_slippage_rate>=0.05
    or p_max_holding_bars<1 or p_max_holding_bars>10000 then
   raise exception 'Invalid shadow execution assumptions';
 end if;
 payload_v:=coalesce(s.payload,'{}'::jsonb);
 stopv:=nullif(payload_v->>'reference_stop_loss','')::numeric;
 targets:=payload_v->'take_profit_targets';
 if stopv is null then raise exception 'Stop loss is required in signal payload'; end if;
 -- Backward compatibility: pre-1.1 open SHADOW observations had a single tracked TP1.
 -- Keep those records trackable without inventing additional targets.
 if jsonb_typeof(targets) is distinct from 'array' then targets:='[]'::jsonb; end if;
 if jsonb_array_length(targets)=0 then
   targetv:=nullif(payload_v->>'reference_take_profit_1','')::numeric;
   if targetv is null then raise exception 'Legacy signal has no TP1 price'; end if;
   targets:=jsonb_build_array(jsonb_build_object('number',1,'price',targetv,
       'close_fraction_pct',100,'status','PENDING','legacy_tracker',true));
 end if;
 if jsonb_array_length(targets) not in (1,4) then raise exception 'Signal must contain one legacy or four current take-profit targets'; end if;
 targetv:=nullif(targets->0->>'price','')::numeric;
 if targetv is null then raise exception 'TP1 price is missing'; end if;
 bars:=coalesce(s.bars_elapsed,0)+1;
 previous_state:=s.lifecycle_state;

 if s.lifecycle_state='CANDIDATE' then
   -- Candidate creation is not publication. Never simulate an entry until the
   -- Telegram publication timestamp has been persisted by the distribution worker.
   if nullif(payload_v->>'published_at','') is null or s.issued_at is null then
     return jsonb_build_object('ok',false,'reason','not_published','state','CANDIDATE');
   end if;
   -- Never assume an entry after the signal's published entry window.
   deadline_v:=nullif(payload_v->>'entry_deadline','')::timestamptz;
   if deadline_v is not null and close_ts>deadline_v then
     update public.signals set lifecycle_state='EXPIRED_WITHOUT_ENTRY',last_evaluated_candle_at=ts,
       bars_elapsed=bars,resolved_at=now() where id=p_signal_id;
     insert into public.signal_events(signal_id,previous_state,new_state,reason,event_payload)
       values(p_signal_id,'CANDIDATE','EXPIRED_WITHOUT_ENTRY','Entry deadline passed before a valid simulated entry',
         jsonb_build_object('price',cl,'candle_at',ts,'candle_close_at',close_ts,'entry_deadline',deadline_v));
     return jsonb_build_object('ok',true,'terminal',true,'state','EXPIRED_WITHOUT_ENTRY','outcome_counted',false);
   end if;
   -- No look-ahead: assumed entry is the first fully post-issue candle close.
   entry:=cl*(case when s.direction='LONG' then 1+p_slippage_rate else 1-p_slippage_rate end);
   if (s.direction='LONG' and not (stopv<entry and entry<targetv)) or
      (s.direction='SHORT' and not (targetv<entry and entry<stopv)) then
     update public.signals set lifecycle_state='EXPIRED_WITHOUT_ENTRY',last_evaluated_candle_at=ts,
       bars_elapsed=bars,resolved_at=now() where id=p_signal_id;
     insert into public.signal_events(signal_id,previous_state,new_state,reason,event_payload)
       values(p_signal_id,'CANDIDATE','EXPIRED_WITHOUT_ENTRY',
         'Price moved outside the original entry/target/stop structure before simulated entry',
         jsonb_build_object('candidate_close',cl,'assumed_entry',entry,'stop_loss',stopv,'take_profit_1',targetv,'price',cl,'candle_at',ts));
     return jsonb_build_object('ok',true,'terminal',true,'state','EXPIRED_WITHOUT_ENTRY','outcome_counted',false);
   end if;
   payload_v:=jsonb_set(payload_v,'{target_progress}',jsonb_build_object('remaining_position_pct',100,
       'realized_gross_return_fraction',0,'weighted_exit_value',0,'total_closed_pct',0,'mfe_pct',0,'mae_pct',0),true);
   payload_v:=jsonb_set(payload_v,'{assumed_entry}',jsonb_build_object('price',entry,'timestamp',close_ts,
       'verification_source','first fully post-issue closed exchange candle','slippage_rate_per_side',p_slippage_rate),true);
   update public.signals set lifecycle_state='ENTRY_TRIGGERED',entry_price=entry,bars_elapsed=0,
     last_evaluated_candle_at=ts,payload=payload_v where id=p_signal_id;
   insert into public.signal_events(signal_id,previous_state,new_state,reason,event_payload)
     values(p_signal_id,'CANDIDATE','VALIDATING','SHADOW candidate passed to outcome tracker',jsonb_build_object('candle_at',ts));
   insert into public.signal_events(signal_id,previous_state,new_state,reason,event_payload)
     values(p_signal_id,'VALIDATING','APPROVED','Existing experimental gates passed; SHADOW only','{}'::jsonb);
   insert into public.signal_events(signal_id,previous_state,new_state,reason,event_payload)
     values(p_signal_id,'APPROVED','ACTIVE','SHADOW observation window started','{}'::jsonb);
   insert into public.signal_events(signal_id,previous_state,new_state,reason,event_payload)
     values(p_signal_id,'ACTIVE','ENTRY_TRIGGERED','Assumed entry at first fully post-issue candle close',
       jsonb_build_object('entry_price',entry,'price',entry,'candle_at',ts));
   return jsonb_build_object('ok',true,'terminal',false,'state','ENTRY_TRIGGERED','entry_price',entry,'bars_elapsed',0);
 end if;

 entry:=s.entry_price;
 if entry is null or entry<=0 then raise exception 'Tracked signal has no assumed entry price'; end if;
 payload_v:=coalesce(s.payload,'{}'::jsonb);
 targets:=payload_v->'take_profit_targets';
 remaining:=coalesce(nullif(payload_v#>>'{target_progress,remaining_position_pct}','')::numeric,100);
 realized_gross:=coalesce(nullif(payload_v#>>'{target_progress,realized_gross_return_fraction}','')::numeric,0);
 weighted_exit:=coalesce(nullif(payload_v#>>'{target_progress,weighted_exit_value}','')::numeric,0);
 total_closed:=coalesce(nullif(payload_v#>>'{target_progress,total_closed_pct}','')::numeric,0);
 mfe:=coalesce(nullif(payload_v#>>'{target_progress,mfe_pct}','')::numeric,0);
 mae:=coalesce(nullif(payload_v#>>'{target_progress,mae_pct}','')::numeric,0);
 if s.direction='LONG' then
   mfe:=greatest(mfe,(hi/entry-1)*100); mae:=least(mae,(lo/entry-1)*100);
   stop_hit:=(op<=stopv or lo<=stopv);
   if op<=stopv then raw_exit:=op; elsif stop_hit then raw_exit:=stopv; end if;
 else
   mfe:=greatest(mfe,(entry/lo-1)*100); mae:=least(mae,(entry/hi-1)*100);
   stop_hit:=(op>=stopv or hi>=stopv);
   if op>=stopv then raw_exit:=op; elsif stop_hit then raw_exit:=stopv; end if;
 end if;

 if stop_hit and remaining>0 then
   fraction:=remaining;
   exitv:=raw_exit*(case when s.direction='LONG' then 1-p_slippage_rate else 1+p_slippage_rate end);
   if s.direction='LONG' then gross:=exitv/entry-1; else gross:=entry/exitv-1; end if;
   realized_gross:=realized_gross+(remaining/100)*gross;
   weighted_exit:=weighted_exit+(remaining/100)*exitv;
   total_closed:=total_closed+remaining; remaining:=0; newstate:='SL_REACHED';
   insert into public.signal_events(signal_id,previous_state,new_state,reason,event_payload)
     values(p_signal_id,previous_state,'SL_REACHED','Stop loss reached; remaining simulated position closed',
       jsonb_build_object('price',exitv,'stop_loss',stopv,'candle_at',ts,'remaining_closed_pct',fraction));
 else
   for idx in 0..jsonb_array_length(targets)-1 loop
     target_v:=targets->idx;
     if coalesce(target_v->>'status','PENDING')<>'HIT' and remaining>0 then
       target_no:=coalesce(nullif(target_v->>'number','')::integer,idx+1);
       target_price:=nullif(target_v->>'price','')::numeric;
       fraction:=nullif(target_v->>'close_fraction_pct','')::numeric;
       if target_price is null or fraction is null or fraction<=0 then raise exception 'Invalid TP target metadata'; end if;
       if (s.direction='LONG' and hi>=target_price) or (s.direction='SHORT' and lo<=target_price) then
         fraction:=least(fraction,remaining);
         exitv:=target_price*(case when s.direction='LONG' then 1-p_slippage_rate else 1+p_slippage_rate end);
         if s.direction='LONG' then gross:=exitv/entry-1; else gross:=entry/exitv-1; end if;
         realized_gross:=realized_gross+(fraction/100)*gross;
         weighted_exit:=weighted_exit+(fraction/100)*exitv;
         total_closed:=total_closed+fraction; remaining:=greatest(0,remaining-fraction);
         target_v:=jsonb_set(target_v,'{status}','"HIT"'::jsonb,true);
         target_v:=target_v||jsonb_build_object('achieved_at',close_ts,'achieved_price',exitv);
         targets:=jsonb_set(targets,array[idx::text],target_v,true);
         target_hit:=true;
         insert into public.signal_events(signal_id,previous_state,new_state,reason,event_payload)
           values(p_signal_id,previous_state,'TP'||target_no||'_HIT','Take-profit target reached; partial simulated close recorded',
             jsonb_build_object('target_number',target_no,'target_price',target_price,'price',exitv,
               'close_fraction_pct',fraction,'remaining_position_pct',remaining,'candle_at',ts,'achieved_at',close_ts));
         previous_state:='PARTIALLY_COMPLETED';
       end if;
     end if;
   end loop;
   if remaining<=0.000001 then newstate:='TP_REACHED';
   elsif bars>=p_max_holding_bars then
     exitv:=cl*(case when s.direction='LONG' then 1-p_slippage_rate else 1+p_slippage_rate end);
     if s.direction='LONG' then gross:=exitv/entry-1; else gross:=entry/exitv-1; end if;
     realized_gross:=realized_gross+(remaining/100)*gross;
     weighted_exit:=weighted_exit+(remaining/100)*exitv;
     total_closed:=total_closed+remaining; remaining:=0; newstate:='TIME_EXIT';
   elsif target_hit then newstate:='PARTIALLY_COMPLETED';
   else newstate:=s.lifecycle_state;
   end if;
 end if;

 payload_v:=jsonb_set(payload_v,'{take_profit_targets}',targets,true);
 payload_v:=jsonb_set(payload_v,'{last_update_time}',to_jsonb(now()),true);
 payload_v:=jsonb_set(payload_v,'{target_progress}',jsonb_build_object(
   'remaining_position_pct',remaining,'realized_gross_return_fraction',realized_gross,
   'weighted_exit_value',weighted_exit,'total_closed_pct',total_closed,
   'mfe_pct',mfe,'mae_pct',mae),true);
 if newstate in ('TP_REACHED','SL_REACHED','TIME_EXIT') then
   netv:=realized_gross-2*p_fee_rate-coalesce(s.funding_cost_fraction,0);
   outcome:=case when netv>0 then 'WIN' else 'LOSS' end;
   exitv:=case when total_closed>0 then weighted_exit/(total_closed/100) else cl end;
   payload_v:=jsonb_set(payload_v,'{verified_trade_result}',jsonb_build_object(
       'actual_entry_price',entry,'actual_exit_price',exitv,'final_result',outcome,
       'achieved_take_profit_targets',coalesce((select jsonb_agg((x->>'number')::integer order by (x->>'number')::integer)
           from jsonb_array_elements(targets) as t(x) where x->>'status'='HIT'),'[]'::jsonb),
       'realized_gross_profit_loss_pct',realized_gross*100,'net_profit_loss_after_estimated_fees_pct',netv*100,
       'estimated_fees_pct',2*p_fee_rate*100,'funding_cost_fraction',coalesce(s.funding_cost_fraction,0),
       'maximum_favorable_excursion_pct',mfe,'maximum_adverse_excursion_pct',mae,
       'actual_duration_seconds',extract(epoch from (now()-coalesce(s.issued_at,s.created_at))),
       'closing_timestamp',now(),'outcome_verification_source',coalesce(payload_v->>'outcome_verification_source','exchange closed OHLCV candles'),
       'fee_rate_per_side',p_fee_rate,'slippage_rate_per_side',p_slippage_rate),true);
   update public.signals set lifecycle_state=newstate,exit_price=exitv,
     gross_return_pct=realized_gross*100,net_return_pct=netv*100,
     outcome_label=outcome,resolved_at=now(),bars_elapsed=bars,last_evaluated_candle_at=ts,
     payload=payload_v where id=p_signal_id;
   if s.success_probability is not null and s.success_probability>0 and s.success_probability<1 then
     insert into public.signal_calibration_observations(signal_id,raw_probability,outcome,prediction_at,outcome_at)
       values(s.id,s.success_probability,case when netv>0 then 1 else 0 end,coalesce(s.issued_at,s.created_at),now())
       on conflict(signal_id) do nothing;
   end if;
   insert into public.signal_events(signal_id,previous_state,new_state,reason,event_payload)
     values(p_signal_id,case when target_hit and not stop_hit then 'PARTIALLY_COMPLETED' else previous_state end,newstate,
       'SHADOW signal observation resolved',jsonb_build_object('price',exitv,'entry_price',entry,'exit_price',exitv,
       'gross_return_pct',realized_gross*100,'net_return_pct',netv*100,'outcome',outcome,
       'mfe_pct',mfe,'mae_pct',mae,'fee_rate_per_side',p_fee_rate,'slippage_rate_per_side',p_slippage_rate,
       'funding_cost_fraction',coalesce(s.funding_cost_fraction,0),'funding_included',(s.market_type='futures' and s.funding_coverage_complete),
       'remaining_position_pct',remaining,'candle_at',ts,'resolved_at',now(),'same_candle_stop_and_target','stop_first'));
 else
   update public.signals set lifecycle_state=newstate,bars_elapsed=bars,last_evaluated_candle_at=ts,
     payload=payload_v where id=p_signal_id;
 end if;
 return jsonb_build_object('ok',true,'terminal',newstate in ('TP_REACHED','SL_REACHED','TIME_EXIT'),
   'state',newstate,'outcome_label',case when newstate in ('TP_REACHED','SL_REACHED','TIME_EXIT') then outcome else null end,
   'net_return_pct',case when newstate in ('TP_REACHED','SL_REACHED','TIME_EXIT') then round(netv*100,5) else null end,
   'remaining_position_pct',remaining,'target_hit',target_hit,'stop_hit',stop_hit,
   'mfe_pct',mfe,'mae_pct',mae,'bars_elapsed',bars);
end;
$$;

revoke all on function public.record_shadow_signal_candle(bigint,jsonb,numeric,numeric,integer) from public,anon,authenticated;
grant execute on function public.record_shadow_signal_candle(bigint,jsonb,numeric,numeric,integer) to service_role;

commit;

-- Installation bundle completed. Reload the Supabase API schema cache.
notify pgrst, 'reload schema';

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
 ('auto_signal_timeframes','["15m","1h","4h","1d"]'::jsonb,now()),
 ('auto_signal_interval_seconds','30'::jsonb,now()),
 ('auto_signal_batch_size','120'::jsonb,now())
on conflict (setting_key) do update set setting_value=excluded.setting_value,updated_at=now();

notify pgrst, 'reload schema';
commit;


-- ============================================================================
-- V4 FINALIZATION: lease protection, diagnostics, exchange registry and scanner defaults
-- ============================================================================
-- VANTEX V4 FINALIZATION MIGRATIONS
-- These migrations run after the complete base schema above.
-- They are included here to produce the final V4 schema and defaults.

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

-- ============================================================================
-- VANTEX V4.1 LOW-LOAD PROFILE (merged from standalone migration)
-- Overrides the higher-load V3/V4 scanner defaults above.
-- This is part of the NEW/EMPTY DATABASE installer; run the whole file once.
-- ============================================================================

-- VANTEX V4.1 low-load scanner profile. Safe to run repeatedly on an existing V4 database.
begin;

insert into public.app_settings(setting_key, setting_value, updated_at) values
  ('auto_signal_interval_seconds', '60'::jsonb, now()),
  ('auto_signal_batch_size', '30'::jsonb, now()),
  ('auto_signal_timeframes', '["15m","1h","4h","1d"]'::jsonb, now())
on conflict (setting_key) do update
set setting_value = excluded.setting_value, updated_at = now();

notify pgrst, 'reload schema';
commit;
