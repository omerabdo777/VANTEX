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
 exchange_id text not null check(exchange_id in ('binance','bybit','okx','mexc')),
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
 exchange_id text not null check(exchange_id in ('binance','bybit','okx','mexc')),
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
 ('vip_annual_price_stars','4788'::jsonb),('vip_pro_annual_price_stars','11988'::jsonb),('free_price_alert_limit','3'::jsonb),('vip_price_alert_limit','15'::jsonb),('vip_pro_price_alert_limit','50'::jsonb),('max_spread_pct','0.10'::jsonb),('min_quote_volume_usdt','250000'::jsonb),('min_confluence_score','80'::jsonb),('min_strategy_agreement','3'::jsonb),('min_relative_volume','1.2'::jsonb)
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
update public.app_settings set setting_value='0.10'::jsonb
 where setting_key='max_spread_pct' and setting_value='0.15'::jsonb;
update public.app_settings set setting_value='250000'::jsonb
 where setting_key='min_quote_volume_usdt' and setting_value='100000'::jsonb;
update public.app_settings set setting_value='80'::jsonb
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
 min(resolved_at) as first_resolved_at,max(resolved_at) as last_resolved_at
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
 min(resolved_at) as first_resolved_at,max(resolved_at) as last_resolved_at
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
 min(resolved_at) as first_resolved_at,max(resolved_at) as last_resolved_at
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
 min(resolved_at) as first_resolved_at,max(resolved_at) as last_resolved_at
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
