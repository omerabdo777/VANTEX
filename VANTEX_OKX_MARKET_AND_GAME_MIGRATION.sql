-- VANTEX: move automated market scanning and the daily BTC prediction game to OKX.
-- Run once in Supabase SQL Editor after the existing VANTEX schema.
-- This migration does not drop tables, truncate data, or delete user records.

begin;

-- OKX is the default public market-data venue for this deployment.
-- This intentionally replaces the old Binance/Bybit scanner configuration.
insert into public.app_settings(setting_key, setting_value, updated_at)
values ('auto_signal_exchanges', '["okx"]'::jsonb, now())
on conflict (setting_key) do update
set setting_value = excluded.setting_value,
    updated_at = now();

-- New prediction rounds lock their target price at 07:55 ET using OKX Spot.
alter table public.daily_prediction_rounds
  alter column baseline_source set default 'OKX_SPOT_BTCUSDT';

update public.daily_prediction_rounds
set baseline_source = 'OKX_SPOT_BTCUSDT',
    baseline_at = opens_at
where status = 'preopen'
  and baseline_price is null;

-- Keep the activation RPC's validation message aligned with the new source.
create or replace function public.activate_daily_prediction_round(
  p_round_id bigint,
  p_baseline_price numeric,
  p_baseline_price_at timestamptz
) returns jsonb
language plpgsql security definer set search_path=public as $$
declare r public.daily_prediction_rounds%rowtype;
begin
  if p_baseline_price is null or p_baseline_price <= 0 or p_baseline_price_at is null then
    raise exception 'Invalid OKX Spot reference price';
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

-- Voting is only accepted after a real target price has been fixed and the
-- round status is open. This prevents users from voting before seeing a target.
create or replace function public.submit_daily_prediction(
  p_round_id bigint,
  p_telegram_id bigint,
  p_direction text default null,
  p_exact_price numeric default null
) returns jsonb
language plpgsql security definer set search_path=public as $$
declare
  r public.daily_prediction_rounds%rowtype;
  was_existing boolean;
begin
  if p_direction is not null and p_direction not in ('UP','DOWN') then
    raise exception 'Direction must be UP or DOWN';
  end if;
  if p_exact_price is not null and p_exact_price <= 0 then
    raise exception 'Exact price must be positive';
  end if;
  if p_direction is null and p_exact_price is null then
    raise exception 'A prediction is required';
  end if;

  select * into r
  from public.daily_prediction_rounds
  where id = p_round_id
  for update;

  if not found
     or r.status <> 'open'
     or r.baseline_price is null
     or now() < r.opens_at
     or now() >= r.closes_at then
    return jsonb_build_object('ok', false, 'reason', 'round_closed_or_target_not_fixed');
  end if;

  if not exists (
    select 1 from public.users where telegram_id = p_telegram_id
  ) then
    raise exception 'User must start the bot before predicting';
  end if;

  select exists (
    select 1 from public.daily_predictions
    where round_id = p_round_id and telegram_id = p_telegram_id
  ) into was_existing;

  insert into public.daily_predictions(round_id, telegram_id, direction, exact_price)
  values (p_round_id, p_telegram_id, p_direction, p_exact_price)
  on conflict (round_id, telegram_id) do update set
    direction = coalesce(excluded.direction, daily_predictions.direction),
    exact_price = coalesce(excluded.exact_price, daily_predictions.exact_price),
    updated_at = now();

  return jsonb_build_object(
    'ok', true,
    'updated', was_existing,
    'round_status', r.status,
    'target_price', r.baseline_price,
    'target_source', r.baseline_source
  );
end;
$$;

revoke all on function public.submit_daily_prediction(bigint,bigint,text,numeric)
  from public, anon, authenticated;
grant execute on function public.submit_daily_prediction(bigint,bigint,text,numeric)
  to service_role;

notify pgrst, 'reload schema';
commit;
