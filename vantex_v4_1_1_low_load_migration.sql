-- VANTEX V4.1.1 low-load scanner profile.
-- Safe to run repeatedly on an existing VANTEX V4/V4.1 database.
-- This changes scanner settings only; it does not drop or recreate application data.
BEGIN;

INSERT INTO public.app_settings(setting_key, setting_value, updated_at) VALUES
  ('auto_signal_interval_seconds', '120'::jsonb, now()),
  ('auto_signal_batch_size', '8'::jsonb, now()),
  ('auto_signal_timeframes', '["15m","1h","4h","1d"]'::jsonb, now())
ON CONFLICT (setting_key) DO UPDATE
SET setting_value = EXCLUDED.setting_value,
    updated_at = now();

NOTIFY pgrst, 'reload schema';
COMMIT;
