from __future__ import annotations
import math
from dataclasses import dataclass
from datetime import datetime, time as _datetime_time
from math import log, sqrt
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any
from datetime import datetime
from statistics import mean
import gzip
from datetime import datetime, timezone
from typing import Any, Iterable
from urllib.parse import quote
import httpx
import os, logging, math, html, asyncio, uuid, json, re, time, threading, hmac
from contextlib import asynccontextmanager
import ccxt.async_support as ccxt
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, Update, LabeledPrice, PreCheckoutQuery
from fastapi import FastAPI, Request, Header, HTTPException

# Single-file VANTEX build: all internal modules are inlined below.


# ===== Inlined from vantex_core.py =====
"""Pure, dependency-free VANTEX policy and indicator primitives."""


def market_allowed(market, kind):
    """Filter product type without banning leveraged Futures or ordinary Spot.

    A CCXT `margin=True` flag can mean an exchange supports margin accounts on
    the same public Spot instrument; it is not by itself proof of a margin-only
    product. Explicit margin-Spot product types and interest-bearing loans are
    excluded. Futures leverage metadata is intentionally ignored.
    """
    if kind == "spot":
        if market.get("type") != "spot" or market.get("spot") is not True:
            return False
    elif kind == "futures":
        if not (market.get("swap") or market.get("future")):
            return False
        # MVP market scope is USDT-M linear futures, not inverse/coin-margined contracts.
        if market.get("linear") is not True and str(market.get("settle", "")).upper() != "USDT":
            return False
        if market.get("settle") and str(market.get("settle")).upper() != "USDT":
            return False
    else:
        return False

    info = market.get("info") or {}
    if isinstance(info, dict):
        for key in ("interestBearingLoan", "interest_bearing_loan", "borrowWithInterest",
                    "isInterestBearingLoan", "interestBearing", "isLoanProduct"):
            value = info.get(key)
            if value is True or str(value).strip().lower() in {"true", "1", "yes"}:
                return False
        product_type = str(info.get("productType", info.get("instType", ""))).lower()
        if kind == "spot" and any(x in product_type for x in
                                   ("margin_spot", "spot_margin", "margin-spot")):
            return False
        loan_type = str(info.get("loanType", info.get("financingType", ""))).lower()
        if "interest" in loan_type or "loan" in loan_type:
            return False
    return True


SIGNAL_TRANSITIONS = {
    "CANDIDATE": {"VALIDATING", "CANCELLED"},
    "VALIDATING": {"APPROVED", "CANCELLED"},
    "APPROVED": {"ACTIVE", "CANCELLED", "EXPIRED_WITHOUT_ENTRY"},
    "ACTIVE": {"ENTRY_TRIGGERED", "CANCELLED", "EXPIRED_WITHOUT_ENTRY"},
    "ENTRY_TRIGGERED": {"PARTIALLY_COMPLETED", "TP_REACHED", "SL_REACHED", "TIME_EXIT"},
    "PARTIALLY_COMPLETED": {"TP_REACHED", "SL_REACHED", "TIME_EXIT"},
}

def is_valid_signal_transition(previous_state, new_state):
    return new_state in SIGNAL_TRANSITIONS.get(previous_state, set())


def validate_config(bot_token, supabase_url, supabase_key, bot_mode,
                    public_base_url="", webhook_secret=""):
    missing = []
    if not bot_token: missing.append("BOT_TOKEN")
    if not supabase_url: missing.append("SUPABASE_URL")
    if not supabase_key: missing.append("SUPABASE_SERVICE_ROLE_KEY")
    if bot_mode not in {"polling", "webhook"}:
        raise RuntimeError("BOT_MODE must be polling or webhook")
    if bot_mode == "webhook":
        if not public_base_url: missing.append("PUBLIC_BASE_URL (required for webhook mode)")
        if not webhook_secret: missing.append("WEBHOOK_SECRET (required for webhook mode)")
    if missing:
        raise RuntimeError("Missing required environment settings: " + ", ".join(missing))


def ema(values, period):
    if len(values) < period: return None
    alpha = 2.0 / (period + 1.0)
    value = sum(values[:period]) / period
    for item in values[period:]: value = alpha * item + (1 - alpha) * value
    return value


def rsi(values, period=14):
    """Wilder RSI, seeded from the first `period` changes."""
    if period <= 0 or len(values) < period + 1: return None
    changes = [float(values[i]) - float(values[i - 1]) for i in range(1, len(values))]
    gains = [max(x, 0.0) for x in changes]
    losses = [max(-x, 0.0) for x in changes]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(changes)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0: return 100.0 if avg_gain else 50.0
    return 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)


def atr(highs, lows, closes, period=14):
    """Wilder ATR using true ranges from the second candle onward."""
    if period <= 0 or len(closes) < period + 1: return None
    true_ranges = [max(float(highs[i]) - float(lows[i]),
                       abs(float(highs[i]) - float(closes[i - 1])),
                       abs(float(lows[i]) - float(closes[i - 1])))
                   for i in range(1, len(closes))]
    value = sum(true_ranges[:period]) / period
    for tr in true_ranges[period:]:
        value = (value * (period - 1) + tr) / period
    return value


def experimental_signal_gate(votes, market, relative_volume, spread_pct,
                              quote_volume_usdt, min_agreement=3,
                              min_relative_volume=1.2, max_spread_pct=0.10,
                              min_quote_volume_usdt=250000,
                              min_confluence_score=80):
    """Conservative SHADOW-only screening; score is not win probability."""
    if market not in ("spot", "futures"):
        return {"approved": False, "reason": "unsupported_market", "score": 0, "agreement": 0}
    long_votes = sum(value == "LONG" for value in votes.values())
    short_votes = sum(value == "SHORT" for value in votes.values()) if market == "futures" else 0
    agreement = max(long_votes, short_votes)
    if agreement < min_agreement:
        return {"approved": False, "reason": "insufficient_strategy_agreement", "score": 0, "agreement": agreement}
    if relative_volume is None or not math.isfinite(float(relative_volume)) or float(relative_volume) < min_relative_volume:
        return {"approved": False, "reason": "relative_volume_gate_failed", "score": 0, "agreement": agreement}
    if spread_pct is None or not math.isfinite(float(spread_pct)) or float(spread_pct) > max_spread_pct:
        return {"approved": False, "reason": "spread_gate_failed", "score": 0, "agreement": agreement}
    if quote_volume_usdt is None or not math.isfinite(float(quote_volume_usdt)) or float(quote_volume_usdt) < min_quote_volume_usdt:
        return {"approved": False, "reason": "quote_volume_gate_failed", "score": 0, "agreement": agreement}
    score = min(100, round((agreement / max(1, len(votes))) * 70
                            + 15 + (15 if float(spread_pct) <= max_spread_pct / 2 else 0)))
    if score < min_confluence_score:
        return {"approved": False, "reason": "experimental_score_below_threshold", "score": score, "agreement": agreement}
    return {"approved": True, "reason": "passed_shadow_filters", "score": score, "agreement": agreement}


def bollinger(values, period=20):
    if len(values) < period: return None
    window = values[-period:]
    middle = sum(window) / period
    deviation = math.sqrt(sum((x - middle) ** 2 for x in window) / period)
    return middle, middle + 2 * deviation, middle - 2 * deviation


def macd(values):
    if len(values) < 35: return None
    line = []
    for end in range(26, len(values) + 1):
        sample = values[:end]
        line.append(ema(sample, 12) - ema(sample, 26))
    signal = ema(line, 9)
    return (line[-1], signal, line[-1] - signal) if signal is not None else None


# ===== Inlined from vantex_services.py =====
"""VANTEX operational primitives: notification policy, retry math and research metrics.
Pure Python; intentionally independent from Telegram/Supabase for deterministic tests.
"""

CRITICAL_CATEGORIES = {"payment", "subscription_security", "account_security"}
OPTIONAL_CATEGORIES = {
    "signals", "entry", "entry_expiring", "take_profit", "stop_loss", "results",
    "price_alerts", "market_overview", "news", "funding_rate", "open_interest",
    "rewards", "campaigns", "marketing",
}

@dataclass(frozen=True)
class DeliveryDecision:
    allowed: bool
    reason: str


def _parse_time(value: str | _datetime_time | None) -> _datetime_time | None:
    if value is None or value == "":
        return None
    if isinstance(value, _datetime_time):
        return value
    try:
        hh, mm = str(value).split(":", 1)
        return _datetime_time(int(hh), int(mm))
    except Exception as exc:
        raise ValueError("Quiet-hour values must use HH:MM") from exc


def is_quiet_now(now: datetime, quiet_start, quiet_end, timezone_name="UTC") -> bool:
    start, end = _parse_time(quiet_start), _parse_time(quiet_end)
    if start is None or end is None or start == end:
        return False
    try:
        local = now.astimezone(ZoneInfo(timezone_name))
    except ZoneInfoNotFoundError as exc:
        raise ValueError("Unknown IANA timezone") from exc
    current = local.timetz().replace(tzinfo=None)
    if start < end:
        return start <= current < end
    return current >= start or current < end


def notification_decision(category: str, enabled: bool, now: datetime,
                          quiet_start=None, quiet_end=None, timezone_name="UTC") -> DeliveryDecision:
    if category in CRITICAL_CATEGORIES:
        return DeliveryDecision(True, "critical_notifications_are_not_muted")
    if category not in OPTIONAL_CATEGORIES:
        return DeliveryDecision(False, "unknown_category")
    if not enabled:
        return DeliveryDecision(False, "category_disabled")
    if is_quiet_now(now, quiet_start, quiet_end, timezone_name):
        return DeliveryDecision(False, "quiet_hours")
    return DeliveryDecision(True, "enabled")


def retry_delay_seconds(attempt: int, base=30, cap=3600) -> int:
    if attempt < 0:
        raise ValueError("attempt cannot be negative")
    return min(cap, base * (2 ** min(attempt, 20)))


def wilson_interval(successes: int, total: int, z=1.96):
    if total <= 0 or successes < 0 or successes > total:
        return None
    p = successes / total
    den = 1 + z*z/total
    center = (p + z*z/(2*total)) / den
    margin = z * sqrt((p*(1-p)/total) + z*z/(4*total*total)) / den
    return max(0.0, center-margin), min(1.0, center+margin)


def calibration_metrics(probabilities, outcomes, bins=10):
    """Return proper scoring rules and ECE; caller must pass OOS outcomes only."""
    if len(probabilities) != len(outcomes) or not probabilities:
        raise ValueError("probabilities and outcomes must be non-empty and equal length")
    pairs=[]
    for p, y in zip(probabilities, outcomes):
        p=float(p); y=int(y)
        if not 0 <= p <= 1 or y not in (0,1):
            raise ValueError("probabilities must be [0,1] and outcomes binary")
        pairs.append((p,y))
    eps=1e-15
    brier=sum((p-y)**2 for p,y in pairs)/len(pairs)
    logloss=-sum(y*log(max(eps,p))+(1-y)*log(max(eps,1-p)) for p,y in pairs)/len(pairs)
    ece=0.0; reliability=[]
    for idx in range(bins):
        lo=idx/bins; hi=(idx+1)/bins
        group=[(p,y) for p,y in pairs if lo <= p < hi or (idx==bins-1 and p==1)]
        if not group: continue
        mp=sum(p for p,_ in group)/len(group)
        observed=sum(y for _,y in group)/len(group)
        ece += len(group)/len(pairs)*abs(mp-observed)
        reliability.append({"bin_low":lo,"bin_high":hi,"count":len(group),
                            "mean_probability":mp,"observed_frequency":observed})
    return {"sample_size":len(pairs),"brier_score":brier,"log_loss":logloss,
            "expected_calibration_error":ece,"reliability_bins":reliability}


def percentile_rank(value: float, reference_values):
    """Empirical percentile rank. Empty reference set is deliberately unavailable."""
    vals=[float(x) for x in reference_values]
    if not vals:
        return None
    v=float(value)
    return 100.0 * (sum(x < v for x in vals) + 0.5*sum(x == v for x in vals)) / len(vals)


# ===== Inlined from vantex_costs.py =====
"""Exchange-aware cost utilities for VANTEX research tests.

Fee values are administrator-supplied assumptions, never asserted exchange fees.
Funding rates are historical observations supplied by the exchange's public API.
"""

SUPPORTED_EXCHANGES = {"binance", "bybit", "okx", "mexc"}
MARKETS = {"spot", "futures"}


def fee_setting_key(exchange_id: str, market_type: str) -> str:
    exchange = str(exchange_id).lower()
    market = str(market_type).lower()
    if exchange not in SUPPORTED_EXCHANGES or market not in MARKETS:
        raise ValueError("Unsupported exchange or market type")
    return f"shadow_fee_rate_{exchange}_{market}"


def resolve_fee_rate(exchange_id: str, market_type: str, overrides: dict | None = None,
                     fallback: float = 0.0004) -> dict:
    """Resolve per-exchange/per-market fee assumption, then global fallback."""
    key = fee_setting_key(exchange_id, market_type)
    values = overrides or {}
    raw = values.get(key, fallback)
    try:
        rate = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid fee assumption for {key}") from exc
    if not math.isfinite(rate) or not 0 <= rate < 0.05:
        raise ValueError(f"Fee assumption for {key} must be in [0, 0.05)")
    return {"fee_rate_per_side": rate,
            "source": "exchange_market_admin_override" if key in values else "global_admin_fallback",
            "setting_key": key}


def normalize_funding_events(events, start_ms: int, end_ms: int) -> list[dict]:
    """Validate CCXT-style funding rows and retain unique events in (start, end]."""
    if end_ms < start_ms:
        raise ValueError("Funding range end precedes start")
    normalized = {}
    for item in events or []:
        if not isinstance(item, dict):
            raise ValueError("Funding event must be an object")
        timestamp = item.get("timestamp") if item.get("timestamp") is not None else item.get("fundingTimestamp")
        if timestamp is None:
            raise ValueError("Funding event is missing timestamp")
        try:
            ts = int(timestamp)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Malformed funding timestamp") from exc
        if not (start_ms < ts <= end_ms):
            continue
        rate = item.get("fundingRate", item.get("rate"))
        if rate is None:
            raise ValueError("Funding event is missing rate")
        try:
            value = float(rate)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Malformed funding rate") from exc
        if not math.isfinite(value) or abs(value) >= 0.1:
            raise ValueError("Funding rate is non-finite or outside supported bounds")
        normalized[ts] = value
    return [{"timestamp": ts, "rate": normalized[ts]} for ts in sorted(normalized)]


def funding_cost_fraction(direction: str, events) -> float:
    """Return funding cost as fraction of notional; positive means paid.

    For linear USDT-M perpetuals: positive funding is paid by LONG and received
    by SHORT. This is not Spot Margin and does not model borrowed Spot funds.
    """
    if direction not in ("LONG", "SHORT"):
        raise ValueError("direction must be LONG or SHORT")
    sign = 1.0 if direction == "LONG" else -1.0
    total = 0.0
    for event in events or []:
        rate = float(event["rate"])
        if not math.isfinite(rate) or abs(rate) >= 0.1:
            raise ValueError("Invalid funding rate")
        total += sign * rate
    return total


def validate_funding_coverage(events, start_ms: int, end_ms: int,
                              max_edge_gap_ms: int = 12 * 60 * 60 * 1000) -> bool:
    """Conservative coverage check; no events over a long range is not proof of zero."""
    if end_ms <= start_ms:
        return False
    stamps = sorted(int(x["timestamp"]) for x in events or [])
    if not stamps:
        # An empty response is ambiguous: it may mean no settlement or missing API history.
        return False
    if stamps[0] - start_ms > max_edge_gap_ms or end_ms - stamps[-1] > max_edge_gap_ms:
        return False
    # Missing interior settlements can materially understate funding. Fail closed.
    if any((right - left) > max_edge_gap_ms for left, right in zip(stamps, stamps[1:])):
        return False
    return True


def funding_events_between(events, start_exclusive_ms: int, end_inclusive_ms: int) -> list[dict]:
    """Select settlement events in a non-overlapping interval (start, end]."""
    if end_inclusive_ms < start_exclusive_ms:
        raise ValueError("Funding interval end precedes start")
    selected=[]
    seen=set()
    for event in events or []:
        ts=int(event["timestamp"])
        rate=float(event["rate"])
        if not math.isfinite(rate) or abs(rate)>=0.1:
            raise ValueError("Invalid funding rate")
        if start_exclusive_ms < ts <= end_inclusive_ms and ts not in seen:
            selected.append({"timestamp":ts,"rate":rate})
            seen.add(ts)
    return sorted(selected,key=lambda x:x["timestamp"])


# ===== Inlined from vantex_signal_tracker.py =====
"""Deterministic SHADOW signal outcome evaluation; never places orders."""

TERMINAL = {"TP_REACHED", "SL_REACHED", "TIME_EXIT"}


def validate_shadow_candle(candle):
    if not isinstance(candle, (list, tuple)) or len(candle) < 6:
        raise ValueError("Malformed OHLCV candle")
    ts, op, high, low, close = map(float, candle[:5])
    if not all(math.isfinite(x) for x in (ts, op, high, low, close)):
        raise ValueError("Non-finite candle values")
    if min(op, high, low, close) <= 0 or high < max(op, close, low) or low > min(op, close, high):
        raise ValueError("Invalid OHLC candle")
    return {"timestamp": int(ts), "open": op, "high": high, "low": low, "close": close}


def evaluate_shadow_candle(*, direction, entry_price, stop_loss, take_profit,
                           candle, fee_rate=0.0004, slippage_rate=0.0005,
                           bars_elapsed=1, max_holding_bars=24):
    """Evaluate one closed candle; if SL and TP both touched, SL wins conservatively.

    Entry and exit slippage are adverse. Target gaps are capped at the target;
    stop gaps fill at the worse opening price. Fees are charged on both sides.
    """
    if direction not in ("LONG", "SHORT"):
        raise ValueError("direction must be LONG or SHORT")
    c = validate_shadow_candle(candle)
    vals = (entry_price, stop_loss, take_profit, fee_rate, slippage_rate)
    if not all(math.isfinite(float(x)) for x in vals):
        raise ValueError("Non-finite tracking parameter")
    entry, stop, target = map(float, vals[:3])
    fee, slip = float(fee_rate), float(slippage_rate)
    if min(entry, stop, target) <= 0 or not (0 <= fee < .05 and 0 <= slip < .05):
        raise ValueError("Invalid entry, levels, fees or slippage")
    if direction == "LONG" and not stop < entry < target:
        raise ValueError("LONG levels must satisfy stop < entry < target")
    if direction == "SHORT" and not target < entry < stop:
        raise ValueError("SHORT levels must satisfy target < entry < stop")

    o, h, l, close = c["open"], c["high"], c["low"], c["close"]
    reason, raw_exit = None, None
    if direction == "LONG":
        if o <= stop: reason, raw_exit = "SL_REACHED", o
        elif o >= target: reason, raw_exit = "TP_REACHED", target
        elif l <= stop: reason, raw_exit = "SL_REACHED", stop
        elif h >= target: reason, raw_exit = "TP_REACHED", target
    else:
        if o >= stop: reason, raw_exit = "SL_REACHED", o
        elif o <= target: reason, raw_exit = "TP_REACHED", target
        elif h >= stop: reason, raw_exit = "SL_REACHED", stop
        elif l <= target: reason, raw_exit = "TP_REACHED", target

    if reason is None and bars_elapsed >= max_holding_bars:
        reason, raw_exit = "TIME_EXIT", close
    if reason is None:
        return {"terminal": False, "last_evaluated_candle_at_ms": c["timestamp"],
                "bars_elapsed": bars_elapsed}

    exit_price = raw_exit * (1 - slip if direction == "LONG" else 1 + slip)
    gross = (exit_price / entry - 1) if direction == "LONG" else (entry / exit_price - 1)
    net = gross - 2 * fee
    return {"terminal": True, "state": reason,
            "outcome_label": "WIN" if net > 0 else "LOSS",
            "exit_price": exit_price, "gross_return_pct": gross * 100,
            "net_return_pct": net * 100,
            "last_evaluated_candle_at_ms": c["timestamp"],
            "bars_elapsed": bars_elapsed,
            "assumptions": {"fee_rate_per_side": fee, "slippage_rate_per_side": slip,
                            "funding_included": False,
                            "same_candle_stop_and_target": "stop_first"}}


# ===== Inlined from vantex_i18n.py =====
"""Arabic, English and Hindi UI catalogs for VANTEX."""

USER_TEXT = {'ar': {'welcome': 'مرحباً بك في <b>VANTEX Trading Bot</b>.\n'
                   'منصة لتحليل ومتابعة السوق، ولا تنفذ صفقات نيابةً عنك.',
        'menu': 'اختر الخدمة:',
        'lang': 'اختر اللغة:',
        'saved': 'تم حفظ اللغة.',
        'signals': 'محرك الإشارات في وضع SHADOW. لن تُنشر توصيات حية قبل اكتمال الاختبارات والمعايرة.',
        'policy': 'سياسة الأسواق:\n'
                  '• Spot عادي غير مقترض فقط.\n'
                  '• Futures بجميع أنواعه مسموح.\n'
                  '• Spot Margin والاقتراض ومساعدات الرافعة للسبوت محظورة.\n'
                  '• لا أوامر تداول أو سحب أموال.',
        'admin': 'لوحة الإدارة',
        'denied': 'هذا القسم للإدارة فقط.',
        'price_help': 'الاستخدام: /price BTC/USDT binance spot\nأو /price BTC/USDT bybit futures',
        'error': 'تعذر جلب البيانات. تحقق من الرمز والسوق والمنصة.'},
 'en': {'welcome': 'Welcome to <b>VANTEX Trading Bot</b>.\n'
                   'Market intelligence only. The bot does not execute trades.',
        'menu': 'Choose a service:',
        'lang': 'Choose language:',
        'saved': 'Language saved.',
        'signals': 'Signal engine is in SHADOW mode. Live recommendations are disabled pending validation '
                   'and calibration.',
        'policy': 'Market policy:\n'
                  '• Ordinary unborrowed Spot only.\n'
                  '• All Futures types are permitted.\n'
                  '• Spot Margin, Spot borrowing and Spot-leverage helpers are prohibited.\n'
                  '• No orders or withdrawals.',
        'admin': 'Admin panel',
        'denied': 'Admin only.',
        'price_help': 'Usage: /price BTC/USDT binance spot\nor /price BTC/USDT bybit futures',
        'error': 'Could not retrieve data. Check symbol, market and exchange.'},
 'hi': {'welcome': '<b>VANTEX Trading Bot</b> में आपका स्वागत है। यह बाजार की जानकारी देता है, ट्रेड '
                   'निष्पादित नहीं करता।',
        'menu': 'सेवा चुनें:',
        'lang': 'भाषा चुनें:',
        'saved': 'भाषा सहेजी गई।',
        'signals': 'सिग्नल इंजन SHADOW मोड में है। सत्यापन से पहले लाइव सुझाव बंद हैं।',
        'policy': 'बाजार नीति:\n'
                  '• केवल सामान्य बिना उधार वाला Spot।\n'
                  '• सभी Futures अनुमत हैं।\n'
                  '• Spot Margin और Spot borrowing प्रतिबंधित हैं।\n'
                  '• कोई ऑर्डर या निकासी नहीं।',
        'admin': 'एडमिन पैनल',
        'denied': 'केवल एडमिन।',
        'price_help': 'उपयोग: /price BTC/USDT binance spot',
        'error': 'बाजार डेटा प्राप्त नहीं हुआ।'}}

_EXTRA = {
 "ar": {
  "registration_failed": "تعذر حفظ حسابك حالياً. حاول لاحقاً.",
  "help": "الأوامر الأساسية:\n/price BTC/USDT binance spot\n/scan BTC/USDT binance spot 1h\n/backtest BTC/USDT binance spot 1h\n/walkforward BTC/USDT binance spot 1h\n/signal_stats\n/signal_history\n/calibration_status\n/language\n/policy\n/membership\n/buy vip\n/points\n/referrals\n/overview\n/coins",
  "scan_usage": "الاستخدام: /scan BTC/USDT binance spot 1h\nأو /scan BTC/USDT bybit futures 4h\nالأطر: 15m, 1h, 4h, 1d, 1w",
  "scan_progress": "جارٍ فحص الشموع والمؤشرات والسيولة...",
  "scan_wait": "انتظر 20 ثانية قبل إجراء فحص آخر.",
  "scan_title": "مرشح SHADOW — ليس توصية حية",
  "scan_probability": "غير متاحة — غير معايرة",
  "scan_notice": "هذه نتيجة تجريبية في SHADOW وليست توصية تداول. لا يوجد احتمال نجاح معاير.",
  "admin_only": "هذه الوظيفة للإدارة فقط.",
 },
 "en": {
  "registration_failed": "Could not save your account right now. Please try again later.",
  "help": "Core commands:\n/price BTC/USDT binance spot\n/scan BTC/USDT binance spot 1h\n/backtest BTC/USDT binance spot 1h\n/walkforward BTC/USDT binance spot 1h\n/signal_stats\n/signal_history\n/calibration_status\n/language\n/policy\n/membership\n/buy vip\n/points\n/referrals\n/overview\n/coins",
  "scan_usage": "Usage: /scan BTC/USDT binance spot 1h\nor /scan BTC/USDT bybit futures 4h\nTimeframes: 15m, 1h, 4h, 1d, 1w",
  "scan_progress": "Checking candles, indicators and liquidity...",
  "scan_wait": "Please wait 20 seconds before scanning again.",
  "scan_title": "SHADOW CANDIDATE — NOT A LIVE RECOMMENDATION",
  "scan_probability": "Unavailable — not calibrated",
  "scan_notice": "This is an experimental SHADOW result, not a trading recommendation. No calibrated success probability is available.",
  "admin_only": "Admin only.",
 },
 "hi": {
  "registration_failed": "अभी आपका खाता सहेजा नहीं जा सका। कृपया बाद में प्रयास करें।",
  "help": "मुख्य कमांड:\n/price BTC/USDT binance spot\n/scan BTC/USDT binance spot 1h\n/backtest BTC/USDT binance spot 1h\n/walkforward BTC/USDT binance spot 1h\n/signal_stats\n/signal_history\n/calibration_status\n/language\n/policy\n/membership\n/buy vip\n/points\n/referrals\n/overview\n/coins",
  "scan_usage": "उपयोग: /scan BTC/USDT binance spot 1h\nया /scan BTC/USDT bybit futures 4h\nसमय-अवधि: 15m, 1h, 4h, 1d, 1w",
  "scan_progress": "कैंडल, संकेतक और लिक्विडिटी की जाँच हो रही है...",
  "scan_wait": "दोबारा स्कैन करने से पहले 20 सेकंड प्रतीक्षा करें।",
  "scan_title": "SHADOW उम्मीदवार — लाइव सुझाव नहीं",
  "scan_probability": "उपलब्ध नहीं — कैलिब्रेट नहीं हुआ",
  "scan_notice": "यह प्रयोगात्मक SHADOW परिणाम है, ट्रेडिंग सुझाव नहीं। सफलता की कैलिब्रेटेड संभावना उपलब्ध नहीं है।",
  "admin_only": "केवल एडमिन।",
 }
}
for _lang, _values in _EXTRA.items():
    USER_TEXT[_lang].update(_values)


def user_text(language: str, key: str) -> str:
    lang = language if language in USER_TEXT else "ar"
    return USER_TEXT[lang].get(key, USER_TEXT["en"].get(key, key))

ADMIN_TEXT = {
    "ar": {
        "title": "لوحة إدارة VANTEX", "mode": "وضع التشغيل", "live_locked": "نشر الإشارات الحية: مقفل",
        "orders_off": "تنفيذ الصفقات: متوقف", "plans": "الاشتراكات والأسعار", "campaign": "حملة أول 100",
        "channels": "قنوات الاشتراك", "filters": "فلاتر الإشارات التجريبية", "tracker": "متتبع SHADOW",
        "affiliates": "روابط المنصات", "back": "العودة للوحة", "refresh": "تحديث",
        "admin_only": "هذه الوظيفة للإدارة فقط.", "saved": "تم تحديث الإعداد.",
        "tracking_on": "متتبع SHADOW: يعمل", "tracking_off": "متتبع SHADOW: متوقف",
        "campaign_on": "الحملة: مفعلة", "campaign_off": "الحملة: متوقفة",
        "use_set": "للتعديل استخدم /set المفتاح القيمة.", "not_configured": "غير مضبوط",
        "plans_hint": "الأسعار بوحدة Telegram Stars. التعديل عبر /set.",
        "filters_hint": "هذه عتبات بحث تجريبية وليست نسب نجاح.",
        "tracker_hint": "التتبع محاكاة SHADOW ولا يمثل صفقات منفذة.",
        "empty": "لا توجد سجلات.", "error": "تعذر تحميل بيانات هذا القسم.", "enable": "تفعيل", "disable": "إيقاف", "awarded": "عدد المستفيدين",
    },
    "en": {
        "title": "VANTEX Admin Panel", "mode": "Operating mode", "live_locked": "LIVE publication: locked",
        "orders_off": "Order execution: disabled", "plans": "Plans & pricing", "campaign": "First-100 campaign",
        "channels": "Mandatory channels", "filters": "SHADOW research filters", "tracker": "SHADOW tracker",
        "affiliates": "Exchange links", "back": "Back to panel", "refresh": "Refresh",
        "admin_only": "Admin only.", "saved": "Setting updated.",
        "tracking_on": "SHADOW tracker: enabled", "tracking_off": "SHADOW tracker: disabled",
        "campaign_on": "Campaign: enabled", "campaign_off": "Campaign: disabled",
        "use_set": "Edit with /set key value.", "not_configured": "Not configured",
        "plans_hint": "Prices are in Telegram Stars. Edit with /set.",
        "filters_hint": "These are experimental research gates, not win rates.",
        "tracker_hint": "SHADOW tracking is simulated and does not represent executed trades.",
        "empty": "No records.", "error": "Could not load this section.", "enable": "Enable", "disable": "Disable", "awarded": "Awarded users",
    },
    "hi": {
        "title": "VANTEX एडमिन पैनल", "mode": "सिस्टम मोड", "live_locked": "LIVE प्रकाशन: बंद",
        "orders_off": "ऑर्डर निष्पादन: बंद", "plans": "योजनाएँ और कीमतें", "campaign": "पहले 100 उपयोगकर्ता",
        "channels": "अनिवार्य चैनल", "filters": "SHADOW शोध फ़िल्टर", "tracker": "SHADOW ट्रैकर",
        "affiliates": "एक्सचेंज लिंक", "back": "पैनल पर वापस", "refresh": "रीफ़्रेश",
        "admin_only": "केवल एडमिन।", "saved": "सेटिंग अपडेट हुई।",
        "tracking_on": "SHADOW ट्रैकर: चालू", "tracking_off": "SHADOW ट्रैकर: बंद",
        "campaign_on": "अभियान: चालू", "campaign_off": "अभियान: बंद",
        "use_set": "बदलने के लिए /set key value उपयोग करें।", "not_configured": "सेट नहीं है",
        "plans_hint": "कीमतें Telegram Stars में हैं। /set से बदलें।",
        "filters_hint": "ये प्रयोगात्मक फ़िल्टर हैं, सफलता दर नहीं।",
        "tracker_hint": "SHADOW ट्रैकिंग सिमुलेशन है, वास्तविक ट्रेड नहीं।",
        "empty": "कोई रिकॉर्ड नहीं।", "error": "यह अनुभाग लोड नहीं हुआ।", "enable": "चालू करें", "disable": "बंद करें", "awarded": "लाभार्थी",
    },
}


def admin_text(lang: str, key: str) -> str:
    language = lang if lang in ADMIN_TEXT else "ar"
    return ADMIN_TEXT[language].get(key, ADMIN_TEXT["en"].get(key, key))


# ===== Inlined from vantex_ops.py =====
"""Operational telemetry, configuration checks and integrity helpers for VANTEX.

No secrets are returned by this module. Metrics are best-effort and never
invent unavailable container/provider billing figures.
"""



_SECRET_PATTERNS = (
    re.compile(r"(?i)(bot_token|supabase_service_role_key|adsgram_reward_secret|webhook_secret)\s*[:=]\s*([^\s,;]+)"),
    re.compile(r"(?i)(authorization\s*:\s*bearer)\s+[^\s,;]+"),
)


def redact_secrets(value: Any) -> str:
    """Convert arbitrary diagnostic text to a bounded, secret-redacted string."""
    text = str(value)
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(lambda m: f"{m.group(1)}=[REDACTED]", text)
    return text[:500]


def _proc_status() -> dict[str, int]:
    result: dict[str, int] = {}
    try:
        for line in Path('/proc/self/status').read_text().splitlines():
            if line.startswith(('VmRSS:', 'VmHWM:', 'VmPeak:')):
                key, raw = line.split(':', 1)
                parts = raw.strip().split()
                if parts:
                    # Linux reports these fields in KiB.
                    result[key] = int(parts[0]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return result


class RuntimeMonitor:
    """Low-overhead process monitor; CPU is a delta since the prior sample."""
    def __init__(self) -> None:
        self.started_monotonic = time.monotonic()
        self._last_wall = None
        self._last_cpu = None

    def snapshot(self, *, active_workers: dict[str, bool] | None = None) -> dict[str, Any]:
        now = time.monotonic()
        cpu_now = time.process_time()
        cpu_pct = None
        if self._last_wall is not None and self._last_cpu is not None:
            wall_delta = now - self._last_wall
            cpu_delta = cpu_now - self._last_cpu
            if wall_delta > 0:
                cpu_pct = round(max(0.0, cpu_delta / wall_delta) * 100.0, 2)
        self._last_wall, self._last_cpu = now, cpu_now
        memory = _proc_status()
        return {
            'uptime_seconds': int(now - self.started_monotonic),
            'process_cpu_percent_one_core': cpu_pct,
            'memory_rss_bytes': memory.get('VmRSS'),
            'memory_peak_rss_bytes': memory.get('VmHWM'),
            'memory_virtual_peak_bytes': memory.get('VmPeak'),
            'active_workers': dict(active_workers or {}),
            'worker_count': sum(bool(x) for x in (active_workers or {}).values()),
            'metrics_source': 'procfs/process_time' if memory else 'process_time_only',
        }


def validate_environment(env: dict[str, str] | None = None) -> list[str]:
    """Return actionable configuration warnings without echoing secret values."""
    env = env if env is not None else os.environ
    warnings: list[str] = []
    token = env.get('BOT_TOKEN', '')
    if token and not re.fullmatch(r'\d{5,}:[A-Za-z0-9_-]{20,}', token):
        warnings.append('BOT_TOKEN_FORMAT_UNUSUAL')
    url = env.get('SUPABASE_URL', '').rstrip('/')
    if url and not url.startswith('https://'):
        warnings.append('SUPABASE_URL_MUST_USE_HTTPS')
    if env.get('BOT_MODE', 'polling').lower() not in {'polling', 'webhook'}:
        warnings.append('BOT_MODE_INVALID')
    if env.get('BOT_MODE', 'polling').lower() == 'polling' and env.get('PUBLIC_BASE_URL'):
        warnings.append('PUBLIC_BASE_URL_UNUSED_IN_POLLING_MODE')
    if env.get('WEBHOOK_SECRET') and len(env['WEBHOOK_SECRET']) < 32:
        warnings.append('WEBHOOK_SECRET_SHOULD_BE_AT_LEAST_32_CHARACTERS')
    if any(env.get(k) for k in ('ADSGRAM_TOKEN', 'ADSGRAM_BLOCK_ID', 'ADSGRAM_REWARD_SECRET')):
        if not all(env.get(k) for k in ('ADSGRAM_TOKEN', 'ADSGRAM_BLOCK_ID', 'ADSGRAM_REWARD_SECRET')):
            warnings.append('ADSGRAM_CONFIGURATION_INCOMPLETE')
        if env.get('ADSGRAM_REWARD_SECRET') and len(env['ADSGRAM_REWARD_SECRET']) < 32:
            warnings.append('ADSGRAM_REWARD_SECRET_SHOULD_BE_AT_LEAST_32_CHARACTERS')
    return warnings


def write_integrity_manifest(file_path: str | Path, manifest_path: str | Path | None = None) -> dict[str, Any]:
    """Create a SHA-256 manifest for a local backup/archive file."""
    source = Path(file_path)
    if not source.is_file():
        raise FileNotFoundError(source)
    digest = hashlib.sha256()
    size = 0
    with source.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
            size += len(chunk)
    result = {
        'format': 'vantex-integrity-manifest-v1',
        'file_name': source.name,
        'size_bytes': size,
        'sha256': digest.hexdigest(),
        'created_at_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
    }
    if manifest_path:
        Path(manifest_path).write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    return result


def verify_integrity_manifest(file_path: str | Path, manifest_path: str | Path) -> dict[str, Any]:
    """Verify file name, byte length and digest against a manifest."""
    manifest = json.loads(Path(manifest_path).read_text(encoding='utf-8'))
    actual = write_integrity_manifest(file_path)
    checks = {
        'format_valid': manifest.get('format') == 'vantex-integrity-manifest-v1',
        'file_name_matches': manifest.get('file_name') == actual['file_name'],
        'size_matches': manifest.get('size_bytes') == actual['size_bytes'],
        'sha256_matches': manifest.get('sha256') == actual['sha256'],
    }
    return {'valid': all(checks.values()), 'checks': checks, 'actual': actual}


# ===== Inlined from vantex_calibration.py =====
"""Leakage-resistant probability calibration for VANTEX SHADOW research.

This module never manufactures forecasts. It calibrates only probabilities that
were recorded before their corresponding outcomes, using an older fit segment
and a newer untouched chronological evaluation segment.
"""


def _logit(p: float) -> float:
    p = min(1.0 - 1e-9, max(1e-9, float(p)))
    return math.log(p / (1.0 - p))


def _sigmoid(x: float) -> float:
    if x >= 0:
        z = math.exp(-min(x, 700.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(x, -700.0))
    return z / (1.0 + z)


def _calibration_parse_time(value):
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("Calibration timestamps must include a timezone")
        return value.timestamp()
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("Calibration timestamps must include a timezone")
        return parsed.timestamp()
    raise ValueError("Each observation needs a sortable prediction timestamp")


def _fit_platt(probabilities, outcomes, regularization=1e-3, max_iter=100):
    """Fit a monotonic Platt scaler by regularized Newton updates."""
    xs = [_logit(p) for p in probabilities]
    ys = [int(y) for y in outcomes]
    a, b = 1.0, 0.0
    for _ in range(max_iter):
        g_a = regularization * (a - 1.0)
        g_b = regularization * b
        h_aa = regularization
        h_ab = 0.0
        h_bb = regularization
        for x, y in zip(xs, ys):
            p = _sigmoid(a * x + b)
            error = p - y
            weight = max(1e-9, p * (1.0 - p))
            g_a += error * x
            g_b += error
            h_aa += weight * x * x
            h_ab += weight * x
            h_bb += weight
        det = h_aa * h_bb - h_ab * h_ab
        if det <= 1e-18:
            raise ValueError("Calibration fit is numerically singular")
        step_a = (h_bb * g_a - h_ab * g_b) / det
        step_b = (h_aa * g_b - h_ab * g_a) / det
        # Damped updates avoid unstable jumps on near-separated samples.
        scale = 1.0
        old_a, old_b = a, b
        while scale > 1e-5:
            na = a - scale * step_a
            nb = b - scale * step_b
            if math.isfinite(na) and math.isfinite(nb) and abs(na) < 100 and abs(nb) < 100:
                a, b = na, nb
                break
            scale *= 0.5
        if abs(a - old_a) + abs(b - old_b) < 1e-8:
            break
    if not math.isfinite(a) or not math.isfinite(b) or a <= 0:
        raise ValueError("Raw forecast ranking is not monotonic; calibration is withheld")
    return {"slope": a, "intercept": b}


def _apply(probability, params):
    return _sigmoid(params["slope"] * _logit(probability) + params["intercept"])


def assess_calibration(observations, *, minimum_total=200, minimum_train=120,
                       minimum_test=50, minimum_class_train=30,
                       minimum_class_test=10, train_fraction=0.70, bins=10):
    """Fit on older observations and assess on a newer untouched holdout.

    Required fields: raw_probability, outcome (0/1), prediction_at,
    outcome_at. prediction_at must precede outcome_at.
    """
    if not 0.60 <= train_fraction <= 0.80:
        raise ValueError("train_fraction must be between 0.60 and 0.80")
    rows = []
    for item in observations or []:
        try:
            p = float(item["raw_probability"])
            raw_y = float(item["outcome"])
            if raw_y not in (0.0, 1.0):
                raise ValueError("outcome must be exactly 0 or 1")
            y = int(raw_y)
            predicted_at = _calibration_parse_time(item["prediction_at"])
            outcome_at = _calibration_parse_time(item["outcome_at"])
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"Malformed calibration observation: {exc}") from exc
        if not math.isfinite(p) or not 0.0 < p < 1.0 or y not in (0, 1):
            raise ValueError("raw_probability must be strictly between 0 and 1; outcome must be 0 or 1")
        if not predicted_at < outcome_at:
            raise ValueError("Forecast must be recorded before its outcome")
        rows.append((predicted_at, outcome_at, p, y))
    rows.sort(key=lambda x: (x[0], x[1]))
    n = len(rows)
    base = {"status": "INSUFFICIENT_DATA", "sample_size": n,
            "minimum_total": minimum_total, "calibrated_probability_available": False,
            "reason": None}
    if n < minimum_total:
        base["reason"] = f"Need at least {minimum_total} pre-outcome forecasts; only {n} available"
        return base
    unique_prediction_times = sorted({r[0] for r in rows})
    if len(unique_prediction_times) < 2:
        base["reason"] = "Need multiple distinct prediction timestamps for chronological evaluation"
        return base
    split_time = unique_prediction_times[max(1, min(len(unique_prediction_times)-1,
                                int(len(unique_prediction_times) * train_fraction)))]
    train = [r for r in rows if r[0] < split_time]
    test = [r for r in rows if r[0] >= split_time]
    if len(train) < minimum_train or len(test) < minimum_test:
        base["reason"] = "Chronological fit/evaluation segments are too small"
        return base
    train_y = [r[3] for r in train]
    test_y = [r[3] for r in test]
    if min(sum(train_y), len(train_y) - sum(train_y)) < minimum_class_train:
        base["reason"] = "Fit segment needs more examples from both outcome classes"
        return base
    if min(sum(test_y), len(test_y) - sum(test_y)) < minimum_class_test:
        base["reason"] = "Untouched evaluation segment needs more examples from both outcome classes"
        return base
    try:
        params = _fit_platt([r[2] for r in train], train_y)
    except ValueError as exc:
        base["status"] = "CALIBRATION_WITHHELD"
        base["reason"] = str(exc)
        return base
    raw_test = [r[2] for r in test]
    calibrated = [_apply(p, params) for p in raw_test]
    metrics = calibration_metrics(calibrated, test_y, bins=bins)
    raw_metrics = calibration_metrics(raw_test, test_y, bins=bins)
    positives = sum(test_y)
    interval = wilson_interval(positives, len(test_y))
    # Release gate is intentionally conservative and requires improvement over
    # raw probabilities, not merely a plausible-looking calibration curve.
    improved_brier = metrics["brier_score"] < raw_metrics["brier_score"]
    acceptable_ece = metrics["expected_calibration_error"] <= 0.05
    release_ready = (improved_brier and acceptable_ece and len(test) >= 100
                     and min(positives, len(test_y) - positives) >= 20)
    return {
        "status": "VALIDATED_HOLDOUT" if release_ready else "HOLDOUT_NOT_PASSED",
        "sample_size": n, "train_size": len(train), "test_size": len(test),
        "calibrated_probability_available": bool(release_ready),
        "release_gate": {"brier_improved_vs_raw": improved_brier,
                         "ece_at_most_0_05": acceptable_ece,
                         "test_at_least_100": len(test) >= 100,
                         "both_classes_at_least_20": min(positives, len(test_y)-positives) >= 20},
        "parameters": {"method": "Platt scaling", "slope": round(params["slope"], 8),
                       "intercept": round(params["intercept"], 8),
                       "fit_segment": "oldest chronological 70%",
                       "evaluation_segment": "newest untouched 30%"},
        "raw_holdout_metrics": raw_metrics,
        "calibrated_holdout_metrics": metrics,
        "observed_win_rate_pct": round(100 * positives / len(test_y), 2),
        "observed_win_rate_95pct_wilson": [round(interval[0] * 100, 2), round(interval[1] * 100, 2)] if interval else None,
        "reason": None if release_ready else "Calibration release gate not met; do not publish calibrated probabilities",
    }


# ===== Inlined from vantex_backtest.py =====
"""Deterministic research backtest. Not a calibrated forecast or live signal engine."""


def _stats(returns):
    if not returns:
        return {"trades": 0, "wins": 0, "losses": 0, "win_rate_pct": None,
                "win_rate_95pct_wilson": None, "mean_net_return_pct": None,
                "profit_factor": None, "max_drawdown_pct": None}
    wins = [x for x in returns if x > 0]
    losses = [x for x in returns if x <= 0]
    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    equity = peak = 1.0
    max_dd = 0.0
    for r in returns:
        equity *= max(0.000001, 1 + r)
        peak = max(peak, equity)
        max_dd = max(max_dd, (peak - equity) / peak)
    interval = wilson_interval(len(wins), len(returns))
    return {
        "trades": len(returns), "wins": len(wins), "losses": len(losses),
        "win_rate_pct": round(len(wins) / len(returns) * 100, 2),
        "win_rate_95pct_wilson": [round(interval[0] * 100, 2), round(interval[1] * 100, 2)],
        "mean_net_return_pct": round(mean(returns) * 100, 4),
        "profit_factor": round(gross_win / gross_loss, 3) if gross_loss else None,
        "max_drawdown_pct": round(max_dd * 100, 3),
    }


def _direction(rows, i, market, min_agreement=3):
    """Four-rule vote matching the live SHADOW scanner's rule definitions."""
    closes = [float(x[4]) for x in rows[:i + 1]]
    highs = [float(x[2]) for x in rows[:i + 1]]
    lows = [float(x[3]) for x in rows[:i + 1]]
    vols = [float(x[5]) for x in rows[:i + 1]]
    e20, e50, e200 = ema(closes, 20), ema(closes, 50), ema(closes, 200)
    rv, mc, av = rsi(closes), macd(closes), atr(highs, lows, closes)
    bb = bollinger(closes)
    if None in (e20, e50, e200, rv, mc, av, bb) or av <= 0:
        return None, None

    votes = {"trend": None, "momentum": None, "breakout": None, "mean_reversion": None}
    if e20 > e50 > e200 and closes[-1] > e20:
        votes["trend"] = "LONG"
    elif e20 < e50 < e200 and closes[-1] < e20:
        votes["trend"] = "SHORT"
    if rv >= 55 and mc[2] > 0:
        votes["momentum"] = "LONG"
    elif rv <= 45 and mc[2] < 0:
        votes["momentum"] = "SHORT"

    avg_volume = sum(vols[-21:-1]) / 20 if len(vols) >= 21 else 0.0
    relative_volume = vols[-1] / avg_volume if avg_volume > 0 else 0.0
    prior_high, prior_low = max(highs[-21:-1]), min(lows[-21:-1])
    if relative_volume >= 1.2 and closes[-1] > prior_high:
        votes["breakout"] = "LONG"
    elif relative_volume >= 1.2 and closes[-1] < prior_low:
        votes["breakout"] = "SHORT"

    _, upper, lower = bb
    if closes[-1] < lower and rv < 30:
        votes["mean_reversion"] = "LONG"
    elif closes[-1] > upper and rv > 70:
        votes["mean_reversion"] = "SHORT"

    longs = sum(v == "LONG" for v in votes.values())
    shorts = sum(v == "SHORT" for v in votes.values()) if market == "futures" else 0
    if longs >= min_agreement and longs > shorts:
        return "LONG", av
    if market == "futures" and shorts >= min_agreement and shorts > longs:
        return "SHORT", av
    return None, av


def run_backtest(rows, market="spot", fee_rate=0.0004, slippage_rate=0.0005,
                 train_fraction=0.70, max_holding_bars=24, timeframe_ms=None, min_agreement=3,
                 funding_events=None, funding_coverage_complete=False):
    """Use first 70% as in-sample and last 30% as untouched chronological OOS.

    Entry is next bar open. SL is 1.5 ATR and TP is 2 ATR. If both are touched
    in one candle, SL is assumed first (conservative). Costs are charged on both
    sides. Futures funding is applied only when verified historical events and
    coverage are supplied; ordinary Spot remains unborrowed Spot only.
    """
    if market not in ("spot", "futures"):
        raise ValueError("market must be spot or futures")
    if len(rows) < 450:
        raise ValueError("At least 450 candles are required for this baseline test")
    for i, row in enumerate(rows):
        if len(row) < 6:
            raise ValueError("Malformed OHLCV row")
        ts, op, high, low, close, volume = map(float, row[:6])
        if not all(math.isfinite(x) for x in (ts,op,high,low,close,volume)) or min(op,high,low,close)<=0 or volume<0:
            raise ValueError("Invalid OHLCV values")
        if high < max(op,close,low) or low > min(op,close,high):
            raise ValueError("OHLC integrity check failed")
        if i and ts <= float(rows[i-1][0]):
            raise ValueError("Duplicate or out-of-order candle timestamps")
        if i and timeframe_ms and ts-float(rows[i-1][0]) > timeframe_ms*1.5:
            raise ValueError("Historical candle gap detected; backtest rejected")
    if timeframe_ms and (len(rows)<2 or float(rows[-1][0])+timeframe_ms < __import__('time').time()*1000-timeframe_ms*2):
        raise ValueError("Historical candles are stale")
    if not (0.5 <= train_fraction <= 0.85):
        raise ValueError("train_fraction must be between 0.50 and 0.85")
    if not isinstance(max_holding_bars, int) or max_holding_bars < 1:
        raise ValueError("max_holding_bars must be a positive integer")
    if not isinstance(min_agreement, int) or not (1 <= min_agreement <= 4):
        raise ValueError("min_agreement must be between 1 and 4")
    split = int(len(rows) * train_fraction)
    if not (0 <= fee_rate < 0.05 and 0 <= slippage_rate < 0.05):
        raise ValueError("fee_rate and slippage_rate must be between 0 and 5%")
    if market == "spot" and funding_events:
        raise ValueError("Funding events cannot be applied to ordinary Spot")
    funding_rows = []
    if market == "futures":
        funding_rows = normalize_funding_events(funding_events or [], int(float(rows[0][0])), int(float(rows[-1][0])))
        if funding_rows and not funding_coverage_complete:
            raise ValueError("Funding history coverage is not confirmed; Futures net results cannot be reported")
        if funding_coverage_complete and not validate_funding_coverage(
                funding_rows, int(float(rows[0][0])), int(float(rows[-1][0]))):
            raise ValueError("Funding history does not cover the tested time range")
    trades = []
    segments = (("in_sample", 200, split), ("out_of_sample", max(200, split), len(rows)))
    for segment_name, segment_start, segment_end in segments:
        i = segment_start
        while i < segment_end - 2:
            direction, volatility = _direction(rows, i, market, min_agreement=min_agreement)
            if not direction or volatility is None:
                i += 1
                continue
            entry_i = i + 1
            entry = float(rows[entry_i][1]) * (1 + slippage_rate if direction == "LONG" else 1 - slippage_rate)
            distance = max(volatility * 1.5, entry * 0.002)
            stop = entry - distance if direction == "LONG" else entry + distance
            target = entry + distance * (2 / 1.5) if direction == "LONG" else entry - distance * (2 / 1.5)
            exit_i = min(segment_end - 1, entry_i + max_holding_bars)
            exit_price = float(rows[exit_i][4])
            exit_reason = "time_exit"
            for j in range(entry_i, exit_i + 1):
                bar_open = float(rows[j][1])
                high, low = float(rows[j][2]), float(rows[j][3])
                if direction == "LONG":
                    # A stop crossed by an opening gap fills at the worse open,
                    # not at the unavailable stop price. A favorable target gap
                    # is conservatively credited only at the target price.
                    if bar_open <= stop:
                        exit_price, exit_i, exit_reason = bar_open, j, "stop_loss_gap"
                        break
                    if bar_open >= target:
                        exit_price, exit_i, exit_reason = target, j, "take_profit"
                        break
                    if low <= stop:
                        exit_price, exit_i, exit_reason = stop, j, "stop_loss"
                        break
                    if high >= target:
                        exit_price, exit_i, exit_reason = target, j, "take_profit"
                        break
                else:
                    if bar_open >= stop:
                        exit_price, exit_i, exit_reason = bar_open, j, "stop_loss_gap"
                        break
                    if bar_open <= target:
                        exit_price, exit_i, exit_reason = target, j, "take_profit"
                        break
                    if high >= stop:
                        exit_price, exit_i, exit_reason = stop, j, "stop_loss"
                        break
                    if low <= target:
                        exit_price, exit_i, exit_reason = target, j, "take_profit"
                        break
            exit_price *= (1 - slippage_rate if direction == "LONG" else 1 + slippage_rate)
            gross = (exit_price / entry - 1) if direction == "LONG" else (entry / exit_price - 1)
            funding_for_trade = []
            funding_cost = 0.0
            if market == "futures" and funding_coverage_complete:
                entry_ts = int(float(rows[entry_i][0]))
                exit_ts = int(float(rows[exit_i][0]))
                funding_for_trade = [x for x in funding_rows if entry_ts < x["timestamp"] <= exit_ts]
                funding_cost = funding_cost_fraction(direction, funding_for_trade)
            net = gross - 2 * fee_rate - funding_cost
            trades.append({"signal_index": i, "entry_index": entry_i, "exit_index": exit_i,
                           "direction": direction, "entry": entry, "exit": exit_price,
                           "exit_reason": exit_reason, "net_return_pct": round(net * 100, 5),
                           "funding_cost_pct": round(funding_cost * 100, 6),
                           "funding_events": len(funding_for_trade), "segment": segment_name})
            i = exit_i + 1
    ins = [t["net_return_pct"] / 100 for t in trades if t["segment"] == "in_sample"]
    oos = [t["net_return_pct"] / 100 for t in trades if t["segment"] == "out_of_sample"]
    oos_stats = _stats(oos)
    # A descriptive interval is not a forecast. Keep the sample-size warning explicit.
    if oos_stats["trades"] < 100:
        assessment = "INSUFFICIENT_OOS_SAMPLE"
    elif oos_stats["mean_net_return_pct"] is None or oos_stats["mean_net_return_pct"] <= 0:
        assessment = "NO_POSITIVE_OOS_EDGE_OBSERVED"
    elif oos_stats["profit_factor"] is None or oos_stats["profit_factor"] <= 1:
        assessment = "OOS_EDGE_NOT_CONFIRMED"
    else:
        assessment = "PRELIMINARY_POSITIVE_OOS_RESULT_REQUIRES_WALK_FORWARD"
    return {"candles": len(rows), "split_index": split,
            "in_sample": _stats(ins), "out_of_sample": oos_stats,
            "oos_assessment": assessment,
            "trades": trades,
            "execution_assumptions": {
                "entry": "next candle open with configured adverse slippage",
                "exit": "stop gaps fill at the worse opening price; favorable target gaps are credited at target",
                "same_candle_stop_and_target": "stop loss is checked first",
                "fees": "flat fee_rate charged on entry and exit",
                "funding": ("historical exchange funding rates included" if market == "futures" and funding_coverage_complete else "not modeled; futures results are incomplete"),
                "leverage": "returns are unleveraged underlying-price returns, not leveraged account ROI",
                "market_impact": "not modeled beyond fixed slippage_rate",
                "funding_coverage_confirmed": bool(market == "futures" and funding_coverage_complete),
            },
            "notice": "Historical baseline only. Wilson interval describes sampling uncertainty in this test; it is not a calibrated success probability or a future forecast. No live approval or guarantee of performance."}



def run_walk_forward_backtest(rows, market="spot", fee_rate=0.0004, slippage_rate=0.0005,
                              window_candles=600, train_fraction=0.70,
                              max_holding_bars=24, timeframe_ms=None,
                              min_agreement=3, funding_events=None, funding_coverage_complete=False):
    """Rolling walk-forward evaluation with disjoint chronological OOS windows.

    Each fold uses only its own preceding training segment to form rules and
    evaluates only the immediately following OOS segment. The current rule set
    has no fitted parameters, so folds evaluate stability rather than train a
    predictive model. At least 450 candles per window are required.
    """
    if not isinstance(window_candles, int) or window_candles < 450:
        raise ValueError("window_candles must be an integer >= 450")
    if not (0.50 <= train_fraction <= 0.85):
        raise ValueError("train_fraction must be between 0.50 and 0.85")
    if not isinstance(min_agreement, int) or not (1 <= min_agreement <= 4):
        raise ValueError("min_agreement must be between 1 and 4")
    test_size = window_candles - int(window_candles * train_fraction)
    if test_size < 1:
        raise ValueError("Walk-forward test window is empty")
    if len(rows) < window_candles:
        raise ValueError(f"At least {window_candles} candles are required")

    folds = []
    all_oos = []
    start = 0
    fold_number = 1
    while start + window_candles <= len(rows):
        window = rows[start:start + window_candles]
        result = run_backtest(
            window, market=market, fee_rate=fee_rate,
            slippage_rate=slippage_rate, train_fraction=train_fraction,
            max_holding_bars=max_holding_bars, timeframe_ms=timeframe_ms,
            min_agreement=min_agreement, funding_events=funding_events,
            funding_coverage_complete=funding_coverage_complete)
        local_split = result["split_index"]
        fold_trades = []
        for trade in result["trades"]:
            if trade["segment"] != "out_of_sample":
                continue
            absolute = dict(trade)
            for key in ("signal_index", "entry_index", "exit_index"):
                absolute[key] += start
            absolute["fold"] = fold_number
            fold_trades.append(absolute)
        fold_stats = _stats([t["net_return_pct"] / 100 for t in fold_trades])
        folds.append({
            "fold": fold_number,
            "train_start_index": start,
            "train_end_index": start + local_split - 1,
            "test_start_index": start + local_split,
            "test_end_index": start + window_candles - 1,
            "out_of_sample": fold_stats,
        })
        all_oos.extend(fold_trades)
        start += test_size
        fold_number += 1

    aggregate = _stats([t["net_return_pct"] / 100 for t in all_oos])
    if aggregate["trades"] < 100:
        assessment = "INSUFFICIENT_WALK_FORWARD_OOS_SAMPLE"
    elif aggregate["mean_net_return_pct"] is None or aggregate["mean_net_return_pct"] <= 0:
        assessment = "NO_POSITIVE_WALK_FORWARD_EDGE_OBSERVED"
    elif aggregate["profit_factor"] is None or aggregate["profit_factor"] <= 1:
        assessment = "WALK_FORWARD_EDGE_NOT_CONFIRMED"
    else:
        assessment = "PRELIMINARY_POSITIVE_WALK_FORWARD_RESULT_REQUIRES_LIVE_SHADOW"

    return {
        "method": "rolling_window_walk_forward",
        "candles": len(rows),
        "window_candles": window_candles,
        "train_fraction": train_fraction,
        "test_candles_per_fold": test_size,
        "folds": folds,
        "fold_count": len(folds),
        "out_of_sample": aggregate,
        "assessment": assessment,
        "trades": all_oos,
        "execution_assumptions": {
            "fees": "flat fee_rate charged on entry and exit",
            "funding": ("historical exchange funding rates included" if market == "futures" and funding_coverage_complete else "not modeled; futures results are incomplete"),
            "funding_coverage_confirmed": bool(market == "futures" and funding_coverage_complete),
            "market_impact": "not modeled beyond fixed slippage_rate",
            "leverage": "returns are unleveraged underlying-price returns, not leveraged account ROI",
        },
        "notice": (
            "Walk-forward historical evaluation only. The four-rule strategy is "
            "not machine-trained; fold results do not establish a calibrated "
            "success probability or future performance. Funding is included only "
            "when verified historical funding coverage was supplied; market impact "
            "remains unmodeled. Keep publication in SHADOW mode."
        ),
    }


# ===== Inlined from vantex_archive.py =====
"""Private Supabase Storage archival for validated, closed OHLCV candles.

Archives are immutable content-addressed gzip JSON objects. This module never
stores exchange credentials or user data. It is opt-in to control free-tier use.
"""



_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,62}$")
_EXCHANGE_RE = re.compile(r"^[a-z0-9_-]{2,32}$")
_TIMEFRAME_RE = re.compile(r"^(?:[0-9]+[mhdw])$")


def _symbol_path(symbol: str) -> str:
    raw = symbol.upper()
    if not re.fullmatch(r"[A-Z0-9]{2,24}/[A-Z0-9]{2,24}(?::[A-Z0-9]{2,24})?", raw):
        raise ValueError("Unsafe symbol for archive path")
    return raw.replace(":", "_").replace("/", "_")


def normalize_candles(rows: Iterable[Iterable[Any]], *, max_rows: int = 1000) -> list[list[float | int]]:
    normalized: list[list[float | int]] = []
    previous = -1
    for row in rows:
        if len(row) < 6:
            raise ValueError("OHLCV row must contain six fields")
        ts = int(row[0])
        values = [float(x) for x in row[1:6]]
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
        if ts < 1_230_768_000_000 or ts > now_ms + 86_400_000:
            raise ValueError("Candle timestamp is outside the supported historical range")
        if ts <= previous or not all(math.isfinite(x) for x in values):
            raise ValueError("Candle timestamps must increase and values must be finite")
        op, high, low, close, volume = values
        if min(op, high, low, close) <= 0 or volume < 0:
            raise ValueError("Invalid OHLCV values")
        if high < max(op, close, low) or low > min(op, close, high):
            raise ValueError("Invalid OHLC range")
        normalized.append([ts, op, high, low, close, volume])
        previous = ts
        if len(normalized) > max_rows:
            raise ValueError("Archive row limit exceeded")
    if not normalized:
        raise ValueError("No candles to archive")
    return normalized


class SupabaseCandleArchive:
    def __init__(self, supabase_url: str, service_role_key: str, bucket: str = "vantex-market-history",
                 *, enabled: bool = False, max_rows: int = 1000, max_compressed_bytes: int = 2_000_000,
                 client: httpx.AsyncClient | None = None):
        self.enabled = bool(enabled)
        self.bucket = bucket
        self.max_rows = int(max_rows)
        self.max_compressed_bytes = int(max_compressed_bytes)
        if self.max_rows < 1 or self.max_rows > 5000:
            raise ValueError("max_rows must be between 1 and 5000")
        if self.max_compressed_bytes < 1024 or self.max_compressed_bytes > 2_000_000:
            raise ValueError("max_compressed_bytes must be between 1024 and the 2,000,000-byte bucket limit")
        if not _BUCKET_RE.fullmatch(bucket):
            raise ValueError("Invalid Supabase Storage bucket name")
        self._owns_client = client is None
        self.client = client or httpx.AsyncClient(
            base_url=supabase_url.rstrip("/"),
            headers={"apikey": service_role_key, "Authorization": f"Bearer {service_role_key}"},
            timeout=httpx.Timeout(20.0, connect=5.0),
        )

    async def close(self) -> None:
        if self._owns_client:
            await self.client.aclose()

    async def check_bucket(self) -> bool:
        response = await self.client.get(f"/storage/v1/bucket/{quote(self.bucket, safe='')}")
        return response.status_code == 200

    async def archive(self, *, exchange: str, market: str, symbol: str, timeframe: str,
                      rows: Iterable[Iterable[Any]]) -> dict[str, Any]:
        if not self.enabled:
            return {"status": "disabled"}
        if not _EXCHANGE_RE.fullmatch(exchange) or market not in {"spot", "futures"}:
            raise ValueError("Invalid exchange or market")
        if not _TIMEFRAME_RE.fullmatch(timeframe):
            raise ValueError("Invalid timeframe")
        candles = normalize_candles(rows, max_rows=self.max_rows)
        payload = {
            "schema": "vantex-ohlcv-v1", "exchange": exchange, "market": market,
            "symbol": symbol, "timeframe": timeframe, "timestamp_unit": "milliseconds",
            "candles": candles,
        }
        raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
        compressed = gzip.compress(raw, compresslevel=6, mtime=0)
        if len(compressed) > self.max_compressed_bytes:
            raise ValueError("Compressed archive exceeds configured size limit")
        digest = hashlib.sha256(compressed).hexdigest()
        first_ts, last_ts = candles[0][0], candles[-1][0]
        start = datetime.fromtimestamp(first_ts / 1000, timezone.utc)
        path = (f"{exchange}/{market}/{_symbol_path(symbol)}/{timeframe}/"
                f"{start:%Y/%m}/{first_ts}-{last_ts}-{digest[:16]}.json.gz")
        encoded_path = "/".join(quote(part, safe="") for part in path.split("/"))
        base = f"/storage/v1/object/{quote(self.bucket, safe='')}/{encoded_path}"
        headers = {"Content-Type": "application/gzip", "x-upsert": "false", "Cache-Control": "31536000"}
        response = await self.client.post(base, content=compressed, headers=headers)
        if response.status_code not in (200, 201):
            # A deterministic object name is immutable. A conflict means an
            # identical content-addressed object already exists, which is safe.
            if response.status_code != 409:
                response.raise_for_status()
        manifest = {
            "schema": "vantex-archive-manifest-v1", "object_path": path,
            "sha256_compressed": digest, "compressed_bytes": len(compressed),
            "uncompressed_bytes": len(raw), "rows": len(candles),
            "first_timestamp_ms": first_ts, "last_timestamp_ms": last_ts,
        }
        manifest_path = path + ".manifest.json"
        manifest_response = await self.client.post(
            f"/storage/v1/object/{quote(self.bucket, safe='')}/" +
            "/".join(quote(part, safe="") for part in manifest_path.split("/")),
            content=json.dumps(manifest, separators=(",", ":")).encode(),
            headers={"Content-Type": "application/json", "x-upsert": "true"},
        )
        manifest_response.raise_for_status()
        return {"status": "archived", **manifest}


TEXT = USER_TEXT

# ===== Main application =====
"""VANTEX Trading Bot — first executable MVP foundation.
No private exchange keys, order execution, withdrawals, Spot Margin or Spot borrowing.
All Futures market types are permitted unless exchange metadata explicitly marks
the product as an interest-bearing-loan product. LIVE signals remain disabled.
"""


BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "7432609021"))
BOT_NAME = os.getenv("BOT_NAME", "VANTEX Trading Bot")
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
WEBHOOK_PATH = os.getenv("WEBHOOK_PATH", "/telegram/webhook")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
SUPABASE_URL = os.getenv("SUPABASE_URL", "").rstrip("/")
SUPABASE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY", "")
BOT_MODE = os.getenv("BOT_MODE", "polling").strip().lower()
PORT = int(os.getenv("PORT", "8000"))
ADSGRAM_TOKEN=os.getenv("ADSGRAM_TOKEN","")
ADSGRAM_BLOCK_ID=os.getenv("ADSGRAM_BLOCK_ID","").removeprefix("bot-")
ADSGRAM_REWARD_SECRET=os.getenv("ADSGRAM_REWARD_SECRET","")
ADSGRAM_REWARD_POINTS=int(os.getenv("ADSGRAM_REWARD_POINTS","5"))
ADSGRAM_DAILY_LIMIT=int(os.getenv("ADSGRAM_DAILY_LIMIT","3"))
HISTORICAL_ARCHIVE_ENABLED=os.getenv("HISTORICAL_ARCHIVE_ENABLED","false").lower() in {"1","true","yes","on"}
HISTORICAL_ARCHIVE_BUCKET=os.getenv("HISTORICAL_ARCHIVE_BUCKET","vantex-market-history")
ARCHIVE_MAX_ROWS=int(os.getenv("ARCHIVE_MAX_ROWS","1000"))
ARCHIVE_MAX_COMPRESSED_BYTES=int(os.getenv("ARCHIVE_MAX_COMPRESSED_BYTES","2000000"))
EXCHANGE_IDS = ("binance", "bybit", "okx", "mexc")
MARKET_TYPES = ("spot", "futures")
DEFAULT_MODE = "SHADOW"

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("vantex")

class Store:
    def __init__(self):
        self.http = httpx.AsyncClient(
            base_url=(SUPABASE_URL + "/rest/v1") if SUPABASE_URL else "http://127.0.0.1/rest/v1",
            headers={"apikey": SUPABASE_KEY, "Authorization": "Bearer " + SUPABASE_KEY,
                     "Content-Type": "application/json"},
            timeout=15
        )
    async def close(self): await self.http.aclose()
    async def user(self, tg, lang="ar"):
        r = await self.http.post("/users?on_conflict=telegram_id",
            json={"telegram_id":tg.id,"username":tg.username,"first_name":tg.first_name,
                  "language":lang,"updated_at":datetime.now(timezone.utc).isoformat()},
            headers={"Prefer":"resolution=merge-duplicates,return=minimal"})
        r.raise_for_status()
    async def language(self, uid):
        r=await self.http.get("/users",params={"select":"language","telegram_id":f"eq.{uid}","limit":"1"})
        r.raise_for_status()
        rows=r.json()
        return rows[0]["language"] if rows and rows[0]["language"] in TEXT else "ar"
    async def set_language(self, uid, lang):
        r=await self.http.patch("/users",params={"telegram_id":f"eq.{uid}"},
            json={"language":lang,"updated_at":datetime.now(timezone.utc).isoformat()})
        r.raise_for_status()
    async def setting(self, key, default):
        r=await self.http.get("/app_settings",params={"select":"setting_value","setting_key":f"eq.{key}","limit":"1"})
        r.raise_for_status()
        return r.json()[0]["setting_value"] if r.json() else default
    async def audit(self, uid, action):
        r=await self.http.post("/audit_logs",json={"actor_telegram_id":uid,"action":action},
                               headers={"Prefer":"return=minimal"})
        r.raise_for_status()
    async def get_rows(self, table, params):
        r=await self.http.get("/"+table,params=params); r.raise_for_status(); return r.json()
    async def calibration_observations(self, page_size=1000, max_rows=10000):
        rows=[]
        for offset in range(0,max_rows,page_size):
            batch=await self.get_rows("signal_calibration_observations",{
                "select":"raw_probability,outcome,prediction_at,outcome_at",
                "order":"prediction_at.desc,id.desc","limit":str(page_size),"offset":str(offset)})
            rows.extend(batch)
            if len(batch)<page_size: break
        return rows
    async def insert(self, table, data, prefer="return=representation"):
        r=await self.http.post("/"+table,json=data,headers={"Prefer":prefer}); r.raise_for_status(); return r.json() if r.content else None
    async def patch(self, table, params, data):
        r=await self.http.patch("/"+table,params=params,json=data,headers={"Prefer":"return=representation"}); r.raise_for_status(); return r.json() if r.content else None
    async def rpc(self, name, data):
        r=await self.http.post("/rpc/"+name,json=data); r.raise_for_status(); return r.json()
    async def points_balance(self, uid):
        result=await self.rpc("points_balance",{"p_telegram_id":uid})
        return int(result or 0)
    async def active_subscription(self, uid):
        rows=await self.get_rows("subscriptions",{"select":"tier,expires_at,source","telegram_id":f"eq.{uid}","status":"eq.active","expires_at":"gt."+datetime.now(timezone.utc).isoformat(),"order":"expires_at.desc","limit":"1000"})
        if rows:
            rows.sort(key=lambda x:(2 if x["tier"]=="vip_pro" else 1 if x["tier"]=="vip" else 0,x.get("expires_at") or ""),reverse=True)
            return rows[0]
        return {"tier":"free","expires_at":None,"source":"default"}

    async def save_candidate(self, c):
        # One database transaction creates the candidate and its first lifecycle event.
        r = await self.http.post("/rpc/create_signal_candidate", json={"p_signal": {
            "exchange_id": c["exchange"], "market_type": c["market"],
            "symbol": c["symbol"], "direction": c["direction"],
            "lifecycle_state": "CANDIDATE", "quality_score": None,
            "success_probability": None, "execution_quality": None,
            "strategy_id": c["strategy"], "model_version": "vantex-shadow-0.3",
            "payload": c, "issued_at": datetime.now(timezone.utc).isoformat()
        }, "p_reason": "SHADOW research candidate created"})
        r.raise_for_status()
        data = r.json()
        if isinstance(data, int): return data
        if isinstance(data, list) and data: return data[0]
        if isinstance(data, dict): return data.get("id")
        return None

class ExchangeManager:
    def __init__(self):
        self.clients={}
        self.health={name:{"status":"NOT_CHECKED","calls":0,"last_success":None,"last_error":None}
                     for name in EXCHANGE_IDS}

    def _ok(self, exchange_id):
        h=self.health[exchange_id]; h["status"]="WORKING"; h["calls"]+=1
        h["last_success"]=datetime.now(timezone.utc).isoformat(); h["last_error"]=None

    def _fail(self, exchange_id, exc):
        h=self.health[exchange_id]; h["status"]="DEGRADED"; h["calls"]+=1
        h["last_error"]=redact_secrets(exc)[:240]
    @staticmethod
    def allowed(m, kind):
        return market_allowed(m, kind)

    async def get(self, exchange_id, kind):
        if exchange_id not in EXCHANGE_IDS or kind not in MARKET_TYPES: raise ValueError("Unsupported market")
        key=f"{exchange_id}:{kind}"
        if key not in self.clients:
            cls=getattr(ccxt,exchange_id)
            opts={"enableRateLimit":True,"timeout":15000}
            if exchange_id=="binance" and kind=="futures": opts["options"]={"defaultType":"future"}
            elif exchange_id in ("bybit","okx","mexc"):
                opts["options"]={"defaultType":"swap" if kind=="futures" else "spot"}
            ex=cls(opts)
            try:
                await ex.load_markets()
                self.clients[key]=ex
                self._ok(exchange_id)
            except Exception as exc:
                self._fail(exchange_id,exc)
                try: await ex.close()
                except Exception: pass
                raise
        return self.clients[key]
    async def ticker(self, exchange_id, kind, symbol):
        ex=await self.get(exchange_id,kind)
        market=ex.markets.get(symbol)
        if market is None and kind=="futures":
            base_quote=symbol.split(":")[0]
            found=[(s,m) for s,m in ex.markets.items() if s.split(":")[0]==base_quote and self.allowed(m,kind)]
            if len(found)==1: symbol,market=found[0]
        if not market or not self.allowed(market,kind):
            raise ValueError("Market excluded by product policy or unavailable")
        try:
            t=await ex.fetch_ticker(symbol)
            self._ok(exchange_id)
        except Exception as exc:
            self._fail(exchange_id,exc); raise
        return {"exchange":exchange_id,"market":kind,"symbol":symbol,"last":t.get("last"),
                "change_pct":t.get("percentage"),"quote_volume":t.get("quoteVolume"),
                "retrieved_at":datetime.now(timezone.utc).isoformat()}
    async def candles(self, exchange_id, kind, symbol, timeframe, limit=230):
        ex = await self.get(exchange_id, kind)
        market = ex.markets.get(symbol)
        if market is None and kind == "futures":
            base_quote = symbol.split(":")[0]
            found = [(s, m) for s, m in ex.markets.items()
                     if s.split(":")[0] == base_quote and self.allowed(m, kind)]
            if len(found) == 1:
                symbol, market = found[0]
        if not market or not self.allowed(market, kind):
            raise ValueError("Market excluded by policy or unavailable.")
        try:
            rows=await ex.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)
            self._ok(exchange_id)
            return symbol, rows
        except Exception as exc:
            self._fail(exchange_id,exc); raise

    async def funding_history(self, exchange_id, symbol, start_ms, end_ms):
        """Fetch and validate public historical funding for USDT-M linear futures."""
        ex = await self.get(exchange_id, "futures")
        if not ex.has.get("fetchFundingRateHistory"):
            raise RuntimeError(f"{exchange_id} does not expose historical funding-rate history through this CCXT adapter")
        try:
            rows = []
            cursor = int(start_ms)
            # Some venues cap a response below the requested limit. Page by the
            # last observed settlement timestamp; stop if the cursor stalls.
            for _ in range(25):
                batch = await ex.fetch_funding_rate_history(symbol, since=cursor, limit=1000)
                if not batch:
                    break
                rows.extend(batch)
                stamps = [int(x.get("timestamp") or x.get("fundingTimestamp") or 0)
                          for x in batch if isinstance(x, dict)]
                latest = max(stamps, default=0)
                if latest <= cursor or latest >= int(end_ms):
                    break
                cursor = latest + 1
            events = normalize_funding_events(rows, int(start_ms), int(end_ms))
            if not validate_funding_coverage(events, int(start_ms), int(end_ms)):
                raise RuntimeError("Exchange funding history does not cover the tested time range; Futures net results withheld")
            self._ok(exchange_id)
            return events
        except Exception as exc:
            self._fail(exchange_id, exc)
            raise

    async def close(self):
        for ex in self.clients.values():
            try: await ex.close()
            except Exception: log.exception("Exchange close failed")

store=Store()
exchanges=ExchangeManager()
history_archive=SupabaseCandleArchive(SUPABASE_URL, SUPABASE_KEY, HISTORICAL_ARCHIVE_BUCKET,
    enabled=HISTORICAL_ARCHIVE_ENABLED, max_rows=ARCHIVE_MAX_ROWS,
    max_compressed_bytes=ARCHIVE_MAX_COMPRESSED_BYTES)
bot=Bot(BOT_TOKEN,default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp=Dispatcher()
COMMAND_LAST_RUN={}
PROCESS_STARTED_AT=time.monotonic()
RUNTIME_MONITOR=RuntimeMonitor()
WORKER_STATES={"price_alerts":False,"notifications":False,"shadow_tracker":False,"telegram_polling":False}
def rate_allowed(user_id,command,seconds):
    now=asyncio.get_running_loop().time()
    key=(user_id,command)
    previous=COMMAND_LAST_RUN.get(key,0.0)
    if now-previous<seconds: return False
    COMMAND_LAST_RUN[key]=now
    return True

def keyboard(lang, admin=False):
    rows=[
      [InlineKeyboardButton(text=TEXT[lang]["menu"]+" / Market",callback_data="market")],
      [InlineKeyboardButton(text="Signals / الإشارات",callback_data="signals")],
      [InlineKeyboardButton(text="Language / اللغة",callback_data="language")],
      [InlineKeyboardButton(text="Market policy / سياسة الأسواق",callback_data="policy")]
    ]
    if admin: rows.append([InlineKeyboardButton(text=TEXT[lang]["admin"],callback_data="admin")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

def lang_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[[
      InlineKeyboardButton(text="العربية",callback_data="lang:ar"),
      InlineKeyboardButton(text="English",callback_data="lang:en"),
      InlineKeyboardButton(text="हिन्दी",callback_data="lang:hi")]])

@dp.message(CommandStart())
async def start(m:Message):
    try:
        existed=await store.get_rows("users",{"select":"telegram_id","telegram_id":f"eq.{m.from_user.id}","limit":"1"})
        saved_lang=await store.language(m.from_user.id) if existed else "ar"
        await store.user(m.from_user,saved_lang)
        try: await store.rpc("award_points",{"p_telegram_id":m.from_user.id,"p_points":int(await store.setting("registration_points",10)),"p_task_key":"registration","p_reference_id":"initial","p_details":{}})
        except Exception: log.exception("Registration points award failed")
        payload=(m.text or "").split(maxsplit=1)
        if len(payload)==2 and payload[1].startswith("ref_") and not existed:
            try:
                referrer=int(payload[1][4:])
                if referrer!=m.from_user.id:
                    await store.patch("users",{"telegram_id":f"eq.{m.from_user.id}","referred_by":"is.null"},{"referred_by":referrer})
                    await store.insert("referral_events",{"referrer_id":referrer,"referred_id":m.from_user.id},"resolution=ignore-duplicates,return=minimal")
                    await store.rpc("award_points",{"p_telegram_id":referrer,"p_points":int(await store.setting("referral_points",2)),"p_task_key":"referral_signup","p_reference_id":str(m.from_user.id),"p_details":{}})
            except Exception: log.exception("Referral attribution failed")
    except Exception:
        log.exception("Supabase user upsert failed")
        await m.answer(user_text("ar", "registration_failed")); return
    l=await store.language(m.from_user.id)
    await m.answer(TEXT[l]["welcome"],reply_markup=keyboard(l,m.from_user.id==ADMIN_ID))

@dp.message(Command("help"))
async def help_cmd(m:Message):
    l=await store.language(m.from_user.id)
    await m.answer(user_text(l, "help"),
                   reply_markup=keyboard(l,m.from_user.id==ADMIN_ID))

@dp.message(Command("language"))
async def language_cmd(m:Message):
    l=await store.language(m.from_user.id)
    await m.answer(TEXT[l]["lang"],reply_markup=lang_keyboard())

@dp.message(Command("policy"))
async def policy_cmd(m:Message):
    l=await store.language(m.from_user.id); await m.answer(TEXT[l]["policy"])

@dp.message(Command("price"))
async def price_cmd(m:Message):
    l=await store.language(m.from_user.id); parts=(m.text or "").split()
    if len(parts)!=4:
        await m.answer(TEXT[l]["price_help"]); return
    _,symbol,exchange_id,kind=parts
    try:
        d=await exchanges.ticker(exchange_id.lower(),kind.lower(),symbol.upper())
        await m.answer(f'<b>{d["exchange"].upper()} | {d["market"].upper()}</b>\n'
          f'{d["symbol"]}\nLast: <code>{d["last"]}</code>\n'
          f'24h change: <code>{d["change_pct"]}%</code>\n'
          f'Quote volume: <code>{d["quote_volume"]}</code>\n'
          f'Updated: <code>{d["retrieved_at"]}</code>')
    except Exception as e:
        log.warning("ticker failed: %s",e); await m.answer(TEXT[l]["error"])

@dp.callback_query(F.data.startswith("lang:"))
async def lang_cb(c:CallbackQuery):
    lang=c.data.split(":")[1]
    try:
        await store.set_language(c.from_user.id,lang)
        await c.message.edit_text(TEXT[lang]["saved"],reply_markup=keyboard(lang,c.from_user.id==ADMIN_ID))
    except Exception: log.exception("Language save failed")
    await c.answer()

@dp.callback_query(F.data=="language")
async def language_cb(c:CallbackQuery):
    l=await store.language(c.from_user.id); await c.message.answer(TEXT[l]["lang"],reply_markup=lang_keyboard()); await c.answer()

@dp.callback_query(F.data=="signals")
async def signals_cb(c:CallbackQuery):
    l=await store.language(c.from_user.id)
    await c.message.answer(TEXT[l]["signals"]+"\\n/scan BTC/USDT binance spot 1h\\n/scan BTC/USDT bybit futures 4h")
    await c.answer()

@dp.callback_query(F.data=="policy")
async def policy_cb(c:CallbackQuery):
    l=await store.language(c.from_user.id); await c.message.answer(TEXT[l]["policy"]); await c.answer()

@dp.callback_query(F.data=="market")
async def market_cb(c:CallbackQuery):
    await c.message.answer("Use /overview for the market snapshot, or /price BTC/USDT binance spot for a specific pair."); await c.answer()

def admin_panel_keyboard(lang="ar"):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=admin_text(lang,"plans"),callback_data="adm:plans"),
         InlineKeyboardButton(text=admin_text(lang,"campaign"),callback_data="adm:campaign")],
        [InlineKeyboardButton(text=admin_text(lang,"channels"),callback_data="adm:channels"),
         InlineKeyboardButton(text=admin_text(lang,"filters"),callback_data="adm:filters")],
        [InlineKeyboardButton(text=admin_text(lang,"tracker"),callback_data="adm:tracker"),
         InlineKeyboardButton(text=admin_text(lang,"affiliates"),callback_data="adm:affiliates")],
        [InlineKeyboardButton(text=admin_text(lang,"refresh"),callback_data="adm:home")],
    ])

async def admin_home_text(lang):
    mode=await store.setting("signal_mode",DEFAULT_MODE)
    tracking=bool(await store.setting("shadow_tracking_enabled",True))
    campaign=bool(await store.setting("first100_enabled",True))
    return (f"<b>{admin_text(lang,'title')}</b>\n"
            f"{admin_text(lang,'mode')}: <code>{html.escape(str(mode))}</code>\n"
            f"{admin_text(lang,'live_locked')}\n{admin_text(lang,'orders_off')}\n\n"
            f"{admin_text(lang,'tracking_on' if tracking else 'tracking_off')}\n"
            f"{admin_text(lang,'campaign_on' if campaign else 'campaign_off')}\n\n"
            f"{admin_text(lang,'use_set')}")

@dp.callback_query(F.data=="admin")
async def admin_cb(c:CallbackQuery):
    if c.from_user.id!=ADMIN_ID:
        l=await store.language(c.from_user.id); await c.answer(TEXT[l]["denied"],show_alert=True); return
    l=await store.language(c.from_user.id)
    try:
        await c.message.answer(await admin_home_text(l),reply_markup=admin_panel_keyboard(l))
        await store.audit(ADMIN_ID,"admin_open_panel")
    except Exception:
        log.exception("Admin panel load failed")
        await c.answer(admin_text(l,"error"),show_alert=True); return
    await c.answer()

@dp.message(Command("admin"))
async def admin_cmd(m:Message):
    if m.from_user.id!=ADMIN_ID:
        l=await store.language(m.from_user.id); await m.answer(TEXT[l]["denied"]); return
    l=await store.language(m.from_user.id)
    try:
        await m.answer(await admin_home_text(l),reply_markup=admin_panel_keyboard(l))
        await store.audit(ADMIN_ID,"admin_open_panel")
    except Exception:
        log.exception("Admin panel load failed")
        await m.answer(admin_text(l,"error"))

@dp.callback_query(F.data.startswith("admact:"))
async def admin_quick_action(c:CallbackQuery):
    if c.from_user.id!=ADMIN_ID:
        await c.answer("Admin only",show_alert=True); return
    _,key,value=c.data.split(":",2)
    if key not in {"shadow_tracking_enabled","first100_enabled"} or value not in {"true","false"}:
        await c.answer("Invalid action",show_alert=True); return
    try:
        parsed=value=="true"
        await store.insert("app_settings",{"setting_key":key,"setting_value":parsed,"updated_by":c.from_user.id},
                           "resolution=merge-duplicates,return=minimal")
        if key=="first100_enabled":
            await store.patch("first100_campaign",{"id":"eq.1"},{"enabled":parsed})
        await store.audit(c.from_user.id,"setting_changed:"+key)
        l=await store.language(c.from_user.id)
        await c.message.edit_text(await admin_home_text(l),reply_markup=admin_panel_keyboard(l))
        await c.answer(admin_text(l,"saved"))
    except Exception:
        log.exception("Admin quick action failed")
        await c.answer("Update failed",show_alert=True)

@dp.callback_query(F.data.startswith("adm:"))
async def admin_sections(c:CallbackQuery):
    if c.from_user.id!=ADMIN_ID: await c.answer("Admin only",show_alert=True); return
    section=c.data.split(":",1)[1]
    l=await store.language(c.from_user.id)
    back=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=admin_text(l,"back"),callback_data="adm:home")],
        [InlineKeyboardButton(text=admin_text(l,"refresh"),callback_data=f"adm:{section}")],
    ])
    try:
        if section=="home":
            await c.message.edit_text(await admin_home_text(l),reply_markup=admin_panel_keyboard(l))
        elif section=="plans":
            keys=("vip_price_stars","vip_pro_price_stars","vip_annual_price_stars","vip_pro_annual_price_stars","vip_duration_days","vip_pro_duration_days","free_daily_signal_limit")
            values={k:await store.setting(k,None) for k in keys}
            body=f"<b>{admin_text(l,'plans')}</b>\n{html.escape(json.dumps(values,ensure_ascii=False))}\n\n{admin_text(l,'plans_hint')}\n{admin_text(l,'use_set')}"
            await c.message.edit_text(body,reply_markup=back)
        elif section=="campaign":
            rows=await store.get_rows("first100_campaign",{"select":"*","id":"eq.1","limit":"1"})
            awards=await store.get_rows("first100_awards",{"select":"telegram_id"})
            enabled=bool(await store.setting("first100_enabled",True))
            body=f"<b>{admin_text(l,'campaign')}</b>\n{html.escape(json.dumps(rows[0] if rows else {},ensure_ascii=False,default=str))}\n{admin_text(l,'awarded')}: {len(awards)}\n{admin_text(l,'use_set')}"
            kb=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=admin_text(l,"disable" if enabled else "enable"),callback_data=f"admact:first100_enabled:{str(not enabled).lower()}")],
                [InlineKeyboardButton(text=admin_text(l,"back"),callback_data="adm:home")]])
            await c.message.edit_text(body,reply_markup=kb)
        elif section=="channels":
            channels=await store.setting("mandatory_channels",[])
            await c.message.edit_text(f"<b>{admin_text(l,'channels')}</b>\n{html.escape(json.dumps(channels,ensure_ascii=False))}\n{admin_text(l,'use_set')}\n/set mandatory_channels https://t.me/channel1,https://t.me/channel2",reply_markup=back)
        elif section=="filters":
            keys=("min_strategy_agreement","min_confluence_score","min_relative_volume","max_spread_pct","min_quote_volume_usdt")
            values={k:await store.setting(k,None) for k in keys}
            await c.message.edit_text(f"<b>{admin_text(l,'filters')}</b>\n{html.escape(json.dumps(values,ensure_ascii=False))}\n\n{admin_text(l,'filters_hint')}\n{admin_text(l,'use_set')}",reply_markup=back)
        elif section=="tracker":
            keys=("shadow_tracking_enabled","shadow_fee_rate","shadow_slippage_rate","shadow_max_holding_bars")
            values={k:await store.setting(k,None) for k in keys}
            enabled=bool(await store.setting("shadow_tracking_enabled",True))
            kb=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=admin_text(l,"disable" if enabled else "enable"),callback_data=f"admact:shadow_tracking_enabled:{str(not enabled).lower()}")],
                [InlineKeyboardButton(text=admin_text(l,"back"),callback_data="adm:home")]])
            await c.message.edit_text(f"<b>{admin_text(l,'tracker')}</b>\n{html.escape(json.dumps(values,ensure_ascii=False))}\n\n{admin_text(l,'tracker_hint')}\n{admin_text(l,'use_set')}",reply_markup=kb)
        elif section=="affiliates":
            links=await store.get_rows("affiliate_links",{"select":"exchange_name,url,enabled,sort_order","order":"sort_order.asc"})
            body="<b>"+admin_text(l,"affiliates")+"</b>\n"+html.escape(json.dumps(links,ensure_ascii=False))
            await c.message.edit_text(body if links else body+"\n"+admin_text(l,"empty"),reply_markup=back)
        else:
            await c.answer("Unknown section",show_alert=True); return
        await store.audit(c.from_user.id,"admin_section:"+section)
    except Exception:
        log.exception("Admin section load failed: %s",section)
        await c.answer(admin_text(l,"error"),show_alert=True); return
    await c.answer()

ALLOWED_ADMIN_SETTINGS={"shadow_fee_rate","shadow_slippage_rate","shadow_max_holding_bars","shadow_tracking_enabled","vip_price_stars","vip_pro_price_stars","vip_annual_price_stars","vip_pro_annual_price_stars","vip_duration_days","vip_pro_duration_days","free_daily_signal_limit","price_alert_limit","free_price_alert_limit","vip_price_alert_limit","vip_pro_price_alert_limit","referral_points","registration_points","channel_points","profile_points","activity_3d_points","activity_7d_points","activity_30d_points","points_per_vip_day","free_benefits","vip_benefits","vip_pro_benefits","first100_enabled","first100_max_users","first100_reward_days","mandatory_channels","signal_mode","max_spread_pct","min_quote_volume_usdt","min_confluence_score",
"min_strategy_agreement","min_relative_volume",
"shadow_fee_rate_binance_spot","shadow_fee_rate_binance_futures",
"shadow_fee_rate_bybit_spot","shadow_fee_rate_bybit_futures",
"shadow_fee_rate_okx_spot","shadow_fee_rate_okx_futures",
"shadow_fee_rate_mexc_spot","shadow_fee_rate_mexc_futures"}

@dp.message(Command("set"))
async def set_setting(m:Message):
    if m.from_user.id!=ADMIN_ID: await m.answer("Admin only."); return
    parts=(m.text or "").split(maxsplit=2)
    if len(parts)!=3 or parts[1] not in ALLOWED_ADMIN_SETTINGS:
        await m.answer("Usage: /set <allowed_key> <value>"); return
    key,value=parts[1],parts[2]
    try:
        if key=="mandatory_channels": parsed=[x.strip() for x in value.split(",") if x.strip()]
        elif key in ("free_benefits","vip_benefits","vip_pro_benefits"):
            parsed=json.loads(value)
            if not isinstance(parsed,list) or not all(isinstance(x,str) for x in parsed): raise ValueError("Benefits must be a JSON array of strings")
        elif key in ("first100_enabled","shadow_tracking_enabled"):
            if value.lower() not in ("true","1","yes","on","false","0","no","off"): raise ValueError("Use true or false")
            parsed=value.lower() in ("true","1","yes","on")
        elif key=="signal_mode":
            parsed=value.upper()
            if parsed!="SHADOW": raise ValueError("Only SHADOW mode is available; BACKTEST and LIVE activation are not implemented in this build")
        elif key in {"max_spread_pct","min_quote_volume_usdt","min_relative_volume","shadow_fee_rate","shadow_slippage_rate"} or key.startswith("shadow_fee_rate_"):
            parsed=float(value)
            if not math.isfinite(parsed) or (parsed<0 if key in {"shadow_fee_rate","shadow_slippage_rate"} else parsed<=0): raise ValueError("Value must be a finite non-negative number for rates; other values must be positive")
            if key=="max_spread_pct" and parsed>5: raise ValueError("Maximum spread threshold cannot exceed 5%")
            if key=="min_relative_volume" and parsed>20: raise ValueError("Relative-volume threshold cannot exceed 20x")
            if (key in {"shadow_fee_rate","shadow_slippage_rate"} or key.startswith("shadow_fee_rate_")) and parsed>=0.05: raise ValueError("Rate must be below 5% per side")
        else:
            parsed=int(value)
            if parsed<0: raise ValueError("Value must be non-negative")
            if key in {"points_per_vip_day","first100_max_users","first100_reward_days","vip_duration_days","vip_pro_duration_days","price_alert_limit","free_price_alert_limit","vip_price_alert_limit","vip_pro_price_alert_limit","min_confluence_score","min_strategy_agreement","shadow_max_holding_bars"} and parsed<=0:
                raise ValueError("This setting must be greater than zero")
            if key=="min_confluence_score" and parsed>100: raise ValueError("Score must be between 1 and 100")
            if key=="min_strategy_agreement" and parsed>4: raise ValueError("Strategy agreement must be between 1 and 4")
        await store.insert("app_settings",{"setting_key":key,"setting_value":parsed,"updated_by":m.from_user.id},"resolution=merge-duplicates,return=minimal")
        if key=="first100_enabled":
            await store.patch("first100_campaign",{"id":"eq.1"},{"enabled":parsed})
        elif key=="first100_max_users":
            await store.patch("first100_campaign",{"id":"eq.1"},{"max_users":parsed})
        elif key=="first100_reward_days":
            await store.patch("first100_campaign",{"id":"eq.1"},{"reward_days":parsed})
        await store.audit(m.from_user.id,"setting_changed:"+key)
        await m.answer(f"Saved {key} = {json.dumps(parsed,ensure_ascii=False)}")
    except Exception as e: await m.answer("Setting rejected: "+html.escape(str(e)))

@dp.message(Command("affiliate_add"))
async def affiliate_add(m:Message):
    if m.from_user.id!=ADMIN_ID: await m.answer("Admin only."); return
    parts=(m.text or "").split(maxsplit=3)
    if len(parts)<3 or not parts[2].startswith("https://"):
        await m.answer("Usage: /affiliate_add exchange_name https://url description"); return
    try:
        await store.insert("affiliate_links",{"exchange_name":parts[1][:60],"url":parts[2],"description":parts[3] if len(parts)>3 else "","enabled":True},"resolution=merge-duplicates,return=minimal")
        await m.answer("Affiliate link saved.")
    except Exception as e: await m.answer("Could not save link: "+html.escape(str(e)))

@dp.message(Command("affiliate_remove"))
async def affiliate_remove(m:Message):
    if m.from_user.id!=ADMIN_ID: await m.answer("Admin only."); return
    p=(m.text or "").split(maxsplit=1)
    if len(p)!=2: await m.answer("Usage: /affiliate_remove exchange_name"); return
    try:
        changed=await store.patch("affiliate_links",{"exchange_name":f"eq.{p[1]}"},{"enabled":False})
        if not changed: raise ValueError("Exchange link not found")
        await store.audit(m.from_user.id,"affiliate_link_disabled:"+p[1])
        await m.answer("Exchange link disabled. Historical click records were preserved.")
    except Exception as e: await m.answer("Could not disable link: "+html.escape(str(e)))


# ---------------------------------------------------------------------------
# PHASE 2: technical indicators, strategy confluence and SHADOW-only candidates
# ---------------------------------------------------------------------------
TIMEFRAME_MS = {"15m":900000, "1h":3600000, "4h":14400000,
                "1d":86400000, "1w":604800000}
MAX_SPREAD_PCT = float(os.getenv("MAX_SPREAD_PCT", "0.10"))
MIN_QUOTE_VOLUME_USDT = float(os.getenv("MIN_QUOTE_VOLUME_USDT", "250000"))
MIN_CONFLUENCE_SCORE = int(os.getenv("MIN_CONFLUENCE_SCORE", "80"))

async def analyze_candidate(exchange_id, market_type, symbol, timeframe):
    if exchange_id not in EXCHANGE_IDS or market_type not in ("spot","futures"):
        raise ValueError("Unsupported exchange or market.")
    if timeframe not in TIMEFRAME_MS: raise ValueError("Timeframe: 15m, 1h, 4h, 1d, 1w.")
    resolved, rows = await exchanges.candles(exchange_id,market_type,symbol.upper(),timeframe)
    # Use closed candles only; never evaluate the currently-forming candle.
    rows=rows[:-1]
    if len(rows)<200: raise ValueError("At least 200 closed candles are required.")
    now=int(datetime.now(timezone.utc).timestamp()*1000)
    candle_time=int(rows[-1][0])
    age=now-(candle_time+TIMEFRAME_MS[timeframe])
    if age>2*TIMEFRAME_MS[timeframe] or age < -TIMEFRAME_MS[timeframe]:
        raise ValueError("Stale or inconsistent candle data.")
    h=[float(x[2]) for x in rows]; l=[float(x[3]) for x in rows]
    c=[float(x[4]) for x in rows]; v=[float(x[5]) for x in rows]
    o=[float(x[1]) for x in rows]
    if any(not math.isfinite(x) or x<=0 for x in o+c+h+l):
        raise ValueError("Invalid OHLC data.")
    if any(not math.isfinite(float(x[5])) or float(x[5])<0 for x in rows):
        raise ValueError("Invalid candle volume.")
    stamps=[int(x[0]) for x in rows]
    if any(stamps[i] >= stamps[i+1] for i in range(len(stamps)-1)):
        raise ValueError("Duplicate or out-of-order candle timestamps.")
    if any(stamps[i+1]-stamps[i] > TIMEFRAME_MS[timeframe]*1.5 for i in range(len(stamps)-1)):
        raise ValueError("Historical candle gap detected; candidate rejected.")
    if any(h[i] < max(o[i], c[i], l[i]) or l[i] > min(o[i], c[i], h[i]) for i in range(len(rows))):
        raise ValueError("OHLC integrity check failed.")
    archive_result={"status":"disabled"}
    if HISTORICAL_ARCHIVE_ENABLED:
        try:
            archive_result=await history_archive.archive(exchange=exchange_id, market=market_type,
                symbol=resolved, timeframe=timeframe, rows=rows)
        except Exception as archive_error:
            # Archival is best-effort: a storage outage must not turn valid market
            # data into a false signal rejection. It is still visible in logs.
            log.warning("Historical candle archive failed: %s",redact_secrets(archive_error))
            archive_result={"status":"failed"}
    e20,e50,e200=ema(c,20),ema(c,50),ema(c,200)
    rv=rsi(c); av=atr(h,l,c); bb=bollinger(c); mc=macd(c)
    avgvol=sum(v[-21:-1])/20 if len(v)>=21 else 0
    relvol=v[-1]/avgvol if avgvol>0 else None
    if None in (e20,e50,e200,rv,av,bb,mc): raise ValueError("Indicator history insufficient.")
    ex=await exchanges.get(exchange_id,market_type)
    ticker=await ex.fetch_ticker(resolved)
    bid,ask=ticker.get("bid"),ticker.get("ask")
    qvol=ticker.get("quoteVolume")
    if not bid or not ask or ask<bid: raise ValueError("Bid/ask unavailable.")
    spread=((ask-bid)/((ask+bid)/2))*100
    max_spread=float(await store.setting("max_spread_pct",MAX_SPREAD_PCT))
    min_quote_volume=float(await store.setting("min_quote_volume_usdt",MIN_QUOTE_VOLUME_USDT))
    min_confluence=int(await store.setting("min_confluence_score",MIN_CONFLUENCE_SCORE))
    if spread>max_spread: raise ValueError(f"Spread gate failed: {spread:.4f}% > {max_spread:.4f}%.")
    if qvol is None or float(qvol)<min_quote_volume:
        raise ValueError("Insufficient or unavailable 24h quote volume.")

    # Transparent rule votes. They are not a trained model or calibrated forecast.
    votes={"Trend Following":None,"Momentum":None,"Breakout":None,"Mean Reversion":None}
    if e20>e50>e200 and c[-1]>e20: votes["Trend Following"]="LONG"
    elif e20<e50<e200 and c[-1]<e20: votes["Trend Following"]="SHORT"
    if rv>=55 and mc[2]>0: votes["Momentum"]="LONG"
    elif rv<=45 and mc[2]<0: votes["Momentum"]="SHORT"
    prior_high=max(h[-21:-1]); prior_low=min(l[-21:-1])
    if relvol is not None and relvol>=1.2 and c[-1]>prior_high: votes["Breakout"]="LONG"
    elif relvol is not None and relvol>=1.2 and c[-1]<prior_low: votes["Breakout"]="SHORT"
    mid,upper,lower=bb
    if c[-1]<lower and rv<30: votes["Mean Reversion"]="LONG"
    elif c[-1]>upper and rv>70: votes["Mean Reversion"]="SHORT"
    longs=sum(x=="LONG" for x in votes.values())
    shorts=sum(x=="SHORT" for x in votes.values())
    if market_type=="spot":
        direction="LONG" if longs>shorts else None
        agreeing=longs
    else:
        direction="LONG" if longs>shorts else ("SHORT" if shorts>longs else None)
        agreeing=max(longs,shorts)
    if direction is None:
        raise ValueError("No directional strategy agreement; no candidate.")
    min_agreement=int(await store.setting("min_strategy_agreement",3))
    min_relvol=float(await store.setting("min_relative_volume",1.2))
    gate=experimental_signal_gate(
        votes, market_type, relvol, spread, float(qvol),
        min_agreement=min_agreement, min_relative_volume=min_relvol,
        max_spread_pct=max_spread, min_quote_volume_usdt=min_quote_volume,
        min_confluence_score=min_confluence)
    if not gate["approved"]:
        raise ValueError(f"SHADOW filter rejected candidate: {gate['reason']} (score={gate['score']}, agreement={gate['agreement']}).")
    score=gate["score"]
    distance=max(av*1.5,c[-1]*0.002)
    if direction=="LONG": sl,tp1,tp2=c[-1]-distance,c[-1]+2*distance,c[-1]+3*distance
    else: sl,tp1,tp2=c[-1]+distance,c[-1]-2*distance,c[-1]-3*distance
    return {
      "exchange":exchange_id,"market":market_type,"symbol":resolved,
      "timeframe":timeframe,"direction":direction,"strategy":"multi_strategy_confluence_v1",
      "strategy_votes":votes,"strategy_agreement_count":gate["agreement"],
      "experimental_confluence_score":score,
      "validated_signal_quality_score":None,"success_probability":None,
      "reference_price":c[-1],"reference_stop_loss":sl,
      "reference_take_profit_1":tp1,"reference_take_profit_2":tp2,
      "ema20":e20,"ema50":e50,"ema200":e200,"rsi14":rv,
      "macd_histogram":mc[2],"atr14":av,"relative_volume20":relvol,
      "spread_pct":spread,"quote_volume_24h":float(qvol),
      "last_closed_candle_at":datetime.fromtimestamp(candle_time/1000,timezone.utc).isoformat(),
      "created_at":datetime.now(timezone.utc).isoformat(),
      "historical_archive":archive_result,
      "lifecycle_state":"CANDIDATE","mode":"SHADOW",
      "is_live_recommendation":False,
      "notice":"Experimental SHADOW candidate only. The confluence score is a screening score, not a win rate or success probability."
    }

@dp.message(Command("scan"))
async def scan_command(m:Message):
    if not rate_allowed(m.from_user.id,"scan",20): await m.answer(user_text(await store.language(m.from_user.id),"scan_wait")); return
    parts=(m.text or "").split()
    if len(parts)!=5:
        await m.answer(user_text(await store.language(m.from_user.id),"scan_usage"))
        return
    _,symbol,exchange_id,market,timeframe=parts
    lang=await store.language(m.from_user.id)
    status=await m.answer(user_text(lang,"scan_progress"))
    try:
        base=symbol.split("/")[0].upper()
        registry=await store.get_rows("market_registry",{"select":"enabled,spot_enabled,futures_enabled","symbol":f"eq.{base}","limit":"1"})
        if not registry or not registry[0]["enabled"] or not registry[0]["spot_enabled" if market.lower()=="spot" else "futures_enabled"]:
            raise ValueError("This asset or market is not enabled in the admin market registry.")
        c=await analyze_candidate(exchange_id.lower(),market.lower(),symbol,timeframe.lower())
        cid=await store.save_candidate(c)
        direction=("شراء Spot بحثي" if c["market"]=="spot" else
                   ("شراء Futures بحثي" if c["direction"]=="LONG" else "بيع Futures بحثي"))
        message_text=(
          f"<b>{user_text(lang, 'scan_title')}</b>\n"
          f'Market: <code>{c["market"]}</code> | Exchange: <code>{c["exchange"]}</code>\n'
          f'Symbol: <code>{c["symbol"]}</code> | Timeframe: <code>{c["timeframe"]}</code>\n'
          f'Direction: <code>{direction}</code>\n'
          f'Experimental confluence: <code>{c["experimental_confluence_score"]}/100</code>\n'
          f'Reference price: <code>{c["reference_price"]:.8g}</code>\n'
          f'Reference SL: <code>{c["reference_stop_loss"]:.8g}</code>\n'
          f'Reference TP1: <code>{c["reference_take_profit_1"]:.8g}</code>\n'
          f'Reference TP2: <code>{c["reference_take_profit_2"]:.8g}</code>\n'
          f'Spread: <code>{c["spread_pct"]:.4f}%</code>\n'
          f'Success probability: <code>{user_text(lang, "scan_probability")}</code>\n'
          f'Database ID: <code>{cid or "saved"}</code>\n\n'
          f'{user_text(lang, "scan_notice")}'
        )
        await status.edit_text(message_text)
    except Exception as e:
        log.info("Scan rejected: %s",e)
        await status.edit_text(("لم يتم إنشاء مرشح: " if lang=="ar" else "Candidate not created: ") + html.escape(str(e)))

@dp.message(Command("signal_stats"))
async def signal_stats_cmd(m:Message):
    try:
        rows=await store.get_rows("signal_performance_global",{"select":"*","limit":"1"})
        stats=rows[0] if rows else {"resolved_signals":0,"wins":0,"losses":0}
        total=int(stats.get("resolved_signals") or 0)
        wins=int(stats.get("wins") or 0); losses=int(stats.get("losses") or 0)
        if not total:
            await m.answer("<b>SHADOW observed outcomes</b>\nNo resolved observations yet."); return
        rate=float(stats.get("net_win_rate_pct") or 0)
        interval=wilson_interval(wins,total)
        interval_text=(f"{interval[0]*100:.2f}%–{interval[1]*100:.2f}%" if interval else "N/A")
        avg=stats.get("mean_net_return_pct")
        pf=stats.get("profit_factor")
        pf_text=f"{float(pf):.3f}" if pf is not None else "N/A"
        avg_text=f"{float(avg):.4f}%" if avg is not None else "N/A"
        await m.answer("<b>SHADOW observed outcomes — not live trading</b>\n"
            f"Resolved observations: {total} | Wins: {wins} | Losses: {losses}\n"
            f"Observed net-positive rate: {rate:.2f}% (95% Wilson CI: {interval_text})\n"
            f"Mean net return: {avg_text} | Profit factor: {pf_text}\n"
            "These are simulated historical observations only; small samples are unreliable. No calibrated success probability is available. Futures net outcomes subtract recorded historical funding events only when the venue coverage is verified.")
    except Exception as e:
        log.exception("Signal stats failed")
        await m.answer("Signal statistics are unavailable until the v0.6.3 SQL migration is applied: "+html.escape(str(e)))

@dp.message(Command("signal_history"))
async def signal_history_cmd(m:Message):
    try:
        rows=await store.get_rows("signals",{"select":"id,exchange_id,market_type,symbol,direction,lifecycle_state,outcome_label,net_return_pct,funding_cost_fraction,funding_event_count,resolved_at","lifecycle_state":"in.(TP_REACHED,SL_REACHED,TIME_EXIT)","order":"resolved_at.desc","limit":"10"})
        if not rows:
            await m.answer("No resolved SHADOW observations yet."); return
        lines=[]
        for r in rows:
            lines.append(f"#{r['id']} {r['symbol']} {r['market_type']} {r['direction']} — {r['lifecycle_state']} — {float(r['net_return_pct']):.4f}% net")
        await m.answer("<b>Last 10 resolved SHADOW observations</b>\n"+"\n".join(lines)+"\n\nNot executed trades; fees/slippage are configurable assumptions. Futures outcomes include recorded funding debits/credits only when historical coverage is verified.")
    except Exception as e:
        await m.answer("History unavailable; apply the v0.6.3 SQL migration first: "+html.escape(str(e)))

@dp.message(Command("calibration_status"))
async def calibration_status_cmd(m:Message):
    if m.from_user.id != ADMIN_ID:
        lang=await store.language(m.from_user.id)
        await m.answer(TEXT[lang]["denied"])
        return
    if not rate_allowed(m.from_user.id,"calibration_status",30):
        await m.answer("Please wait before requesting calibration status again.")
        return
    try:
        rows=await store.calibration_observations()
        result=assess_calibration(rows)
        if result["status"] == "INSUFFICIENT_DATA":
            await m.answer("<b>Probability calibration — NOT AVAILABLE</b>\n"
                f"Pre-outcome probability observations: {result['sample_size']} / {result['minimum_total']} minimum.\n"
                f"Reason: {html.escape(result['reason'])}\n\n"
                "The current SHADOW scanner deliberately stores no forecast probability. No win-rate or success probability is being invented.")
            return
        raw=result["raw_holdout_metrics"]; calibrated=result["calibrated_holdout_metrics"]
        gate=result["release_gate"]
        await m.answer("<b>Probability calibration — chronological holdout</b>\n"
            f"Status: <code>{result['status']}</code>\n"
            f"Samples: total {result['sample_size']} | fit {result['train_size']} | untouched test {result['test_size']}\n"
            f"Raw Brier: {raw['brier_score']:.4f} | Calibrated Brier: {calibrated['brier_score']:.4f}\n"
            f"Raw ECE: {raw['expected_calibration_error']:.4f} | Calibrated ECE: {calibrated['expected_calibration_error']:.4f}\n"
            f"Observed holdout positive outcomes: {result['observed_win_rate_pct']:.2f}%\n"
            f"95% Wilson interval: {result['observed_win_rate_95pct_wilson']}\n"
            f"Release checks: {html.escape(json.dumps(gate))}\n"
            "Calibrated probabilities remain unavailable unless every release check passes. This is an out-of-sample SHADOW evaluation, not a guarantee.")
    except Exception as e:
        log.exception("Calibration assessment failed")
        await m.answer("Calibration data unavailable. Apply calibration_migration_v067.sql after the prior signal-tracking migrations. " + html.escape(str(e)))

@dp.message(Command("backtest"))
async def backtest_cmd(m:Message):
    if not rate_allowed(m.from_user.id,"backtest",60): await m.answer("Please wait 60 seconds before starting another backtest."); return
    p=(m.text or "").split()
    if len(p)!=5:
        await m.answer("Usage: /backtest BTC/USDT binance spot 1h\nTimeframes: 15m, 1h, 4h, 1d, 1w")
        return
    _,symbol,exchange_id,market,timeframe=p
    if exchange_id.lower() not in EXCHANGE_IDS or market.lower() not in MARKET_TYPES or timeframe.lower() not in TIMEFRAME_MS:
        await m.answer("Unsupported exchange, market or timeframe."); return
    status=await m.answer("Fetching historical candles and running chronological out-of-sample test...")
    try:
        base=symbol.split("/")[0].upper()
        registry=await store.get_rows("market_registry",{"select":"enabled,spot_enabled,futures_enabled","symbol":f"eq.{base}","limit":"1"})
        if not registry or not registry[0]["enabled"] or not registry[0]["spot_enabled" if market.lower()=="spot" else "futures_enabled"]:
            raise ValueError("Asset/market disabled in registry")
        resolved,rows=await exchanges.candles(exchange_id.lower(),market.lower(),symbol.upper(),timeframe.lower(),limit=1000)
        rows=rows[:-1]
        min_agreement=int(await store.setting("min_strategy_agreement",3))
        fee_key=f"shadow_fee_rate_{exchange_id.lower()}_{market.lower()}"
        fee_values={}
        fee_override=await store.setting(fee_key,None)
        if fee_override is not None: fee_values[fee_key]=fee_override
        fee_cfg=resolve_fee_rate(exchange_id.lower(),market.lower(),fee_values,
                                 float(await store.setting("shadow_fee_rate",0.0004)))
        funding_events=None
        funding_complete=False
        if market.lower()=="futures":
            funding_events=await exchanges.funding_history(exchange_id.lower(),resolved,
                int(float(rows[0][0])),int(float(rows[-1][0])))
            funding_complete=True
        result=run_backtest(rows,market=market.lower(),fee_rate=fee_cfg["fee_rate_per_side"],
            timeframe_ms=TIMEFRAME_MS[timeframe.lower()],min_agreement=min_agreement,
            funding_events=funding_events,funding_coverage_complete=funding_complete)
        result["execution_assumptions"]["fee_source"] = fee_cfg["source"]
        result["execution_assumptions"]["fee_setting_key"] = fee_cfg["setting_key"]
        saved={k:v for k,v in result.items() if k!="trades"}
        await store.insert("backtest_runs",{"telegram_id":m.from_user.id,"exchange_id":exchange_id.lower(),"market_type":market.lower(),"symbol":resolved,"timeframe":timeframe.lower(),"candles":len(rows),"result":saved})
        ins=result["in_sample"]; oos=result["out_of_sample"]
        await status.edit_text("<b>BASELINE BACKTEST — NOT A LIVE SIGNAL</b>\n"
            f"{resolved} | {exchange_id.upper()} | {market.upper()} | {timeframe}\n"
            f"Candles: {len(rows)}\n\n"
            f"In-sample: trades={ins['trades']}, win rate={ins['win_rate_pct']}, mean net={ins['mean_net_return_pct']}%, PF={ins['profit_factor']}, max DD={ins['max_drawdown_pct']}%\n"
            f"Out-of-sample: trades={oos['trades']}, win rate={oos['win_rate_pct']}, mean net={oos['mean_net_return_pct']}%, PF={oos['profit_factor']}, max DD={oos['max_drawdown_pct']}%\n"
            f"Fee assumption: {fee_cfg['fee_rate_per_side']*100:.4f}% per side ({fee_cfg['source']})\n"
            f"Funding: {result['execution_assumptions']['funding']}\n\n"
            "لا توجد احتمالية نجاح معايرة. رسوم التداول تقدير إداري لكل منصة/نوع سوق؛ التمويل التاريخي يُدرج فقط عند توافر تغطية موثوقة. أثر السوق غير محسوب، ولا يسمح بتفعيل LIVE.")
    except Exception as e:
        log.exception("Backtest failed")
        await status.edit_text("Backtest unavailable: "+html.escape(str(e)))

@dp.message(Command("walkforward"))
async def walkforward_cmd(m:Message):
    if not rate_allowed(m.from_user.id,"walkforward",180):
        await m.answer("Please wait 180 seconds before another walk-forward test."); return
    p=(m.text or "").split()
    if len(p)!=5:
        await m.answer("Usage: /walkforward BTC/USDT binance spot 1h\nRequires at least 600 candles; results remain SHADOW research only."); return
    _,symbol,exchange_id,market,timeframe=p
    if exchange_id.lower() not in EXCHANGE_IDS or market.lower() not in MARKET_TYPES or timeframe.lower() not in TIMEFRAME_MS:
        await m.answer("Unsupported exchange, market or timeframe."); return
    status=await m.answer("Fetching candles and running rolling walk-forward evaluation...")
    try:
        base=symbol.split("/")[0].upper()
        registry=await store.get_rows("market_registry",{"select":"enabled,spot_enabled,futures_enabled","symbol":f"eq.{base}","limit":"1"})
        if not registry or not registry[0]["enabled"] or not registry[0]["spot_enabled" if market.lower()=="spot" else "futures_enabled"]:
            raise ValueError("Asset/market disabled in registry")
        resolved,rows=await exchanges.candles(exchange_id.lower(),market.lower(),symbol.upper(),timeframe.lower(),limit=1000)
        rows=rows[:-1]
        min_agreement=int(await store.setting("min_strategy_agreement",3))
        fee_key=f"shadow_fee_rate_{exchange_id.lower()}_{market.lower()}"
        fee_values={}
        fee_override=await store.setting(fee_key,None)
        if fee_override is not None: fee_values[fee_key]=fee_override
        fee_cfg=resolve_fee_rate(exchange_id.lower(),market.lower(),fee_values,
                                 float(await store.setting("shadow_fee_rate",0.0004)))
        funding_events=None
        funding_complete=False
        if market.lower()=="futures":
            funding_events=await exchanges.funding_history(exchange_id.lower(),resolved,
                int(float(rows[0][0])),int(float(rows[-1][0])))
            funding_complete=True
        result=run_walk_forward_backtest(rows,market=market.lower(),fee_rate=fee_cfg["fee_rate_per_side"],
            timeframe_ms=TIMEFRAME_MS[timeframe.lower()],min_agreement=min_agreement,
            funding_events=funding_events,funding_coverage_complete=funding_complete)
        result["execution_assumptions"]["fee_source"] = fee_cfg["source"]
        result["execution_assumptions"]["fee_setting_key"] = fee_cfg["setting_key"]
        saved={k:v for k,v in result.items() if k!="trades"}
        await store.insert("backtest_runs",{"telegram_id":m.from_user.id,"exchange_id":exchange_id.lower(),"market_type":market.lower(),"symbol":resolved,"timeframe":timeframe.lower(),"candles":len(rows),"result":saved})
        oos=result["out_of_sample"]
        fold_lines="\n".join(f"Fold {f['fold']}: trades={f['out_of_sample']['trades']}, win rate={f['out_of_sample']['win_rate_pct']}, mean net={f['out_of_sample']['mean_net_return_pct']}%, PF={f['out_of_sample']['profit_factor']}" for f in result["folds"])
        await status.edit_text("<b>ROLLING WALK-FORWARD — SHADOW RESEARCH</b>\n"
            f"{resolved} | {exchange_id.upper()} | {market.upper()} | {timeframe}\n"
            f"Folds: {result['fold_count']} | OOS trades: {oos['trades']}\n"
            f"Aggregate OOS win rate: {oos['win_rate_pct']} | mean net: {oos['mean_net_return_pct']}% | PF: {oos['profit_factor']} | max DD: {oos['max_drawdown_pct']}%\n"
            f"Assessment: {result['assessment']}\n"
            f"Fee assumption: {fee_cfg['fee_rate_per_side']*100:.4f}% per side ({fee_cfg['source']})\n"
            f"Funding: {result['execution_assumptions']['funding']}\n\n{html.escape(fold_lines)}\n\n"
            "لا توجد احتمالية نجاح معايرة. رسوم التداول تقدير إداري لكل منصة/نوع سوق؛ التمويل التاريخي يُدرج فقط عند توافر تغطية موثوقة. أثر السوق غير محسوب؛ لا يسمح بتفعيل LIVE.")
    except Exception as e:
        log.exception("Walk-forward test failed")
        await status.edit_text("Walk-forward unavailable: "+html.escape(str(e)))

@dp.message(Command("scanhelp"))
async def scan_help(m:Message):
    await m.answer("/scan BTC/USDT binance spot 1h\\n"
                   "/scan BTC/USDT bybit futures 4h\\n"
                   "Spot: LONG فقط. Futures: LONG/SHORT. جميع النتائج SHADOW.")



# ---------------------------------------------------------------------------
# MVP services: Stars subscriptions, channel campaign, rewards, alerts, portfolio
# ---------------------------------------------------------------------------
@dp.message(Command("paysupport"))
async def paysupport(m:Message):
    await m.answer("Payment support: send your Telegram Stars payment charge ID and a short description to the administrator. Do not send your bot token or account passwords.")

@dp.message(Command("refund"))
async def refund_stars(m:Message):
    if m.from_user.id!=ADMIN_ID: await m.answer("Admin only."); return
    parts=(m.text or "").split(maxsplit=1)
    if len(parts)!=2: await m.answer("Usage: /refund <telegram_payment_charge_id>"); return
    charge=parts[1].strip()
    try:
        rows=await store.get_rows("payment_orders",{"select":"telegram_id,payload,status","telegram_payment_charge_id":f"eq.{charge}","limit":"1"})
        if not rows or rows[0]["status"]!="paid": raise ValueError("Paid payment not found")
        await bot.refund_star_payment(user_id=int(rows[0]["telegram_id"]),telegram_payment_charge_id=charge)
        await store.rpc("mark_stars_refund",{"p_payload":rows[0]["payload"]})
        await m.answer("Refund requested successfully and the related subscription was cancelled.")
    except Exception as e:
        log.exception("Stars refund failed"); await m.answer("Refund failed: "+html.escape(str(e)))

@dp.message(Command("plans"))
async def plans_cmd(m:Message):
    free=await store.setting("free_benefits",[]); vip=await store.setting("vip_benefits",[]); pro=await store.setting("vip_pro_benefits",[])
    prices={"VIP monthly":await store.setting("vip_price_stars",399),"VIP Pro monthly":await store.setting("vip_pro_price_stars",999),"VIP annual":await store.setting("vip_annual_price_stars",4788),"VIP Pro annual":await store.setting("vip_pro_annual_price_stars",11988)}
    await m.answer("<b>Free</b>\n"+"\n".join("• "+str(x) for x in free)+"\n\n<b>VIP</b>\n"+"\n".join("• "+str(x) for x in vip)+"\n\n<b>VIP Pro</b>\n"+"\n".join("• "+str(x) for x in pro)+"\n\nPrices in Telegram Stars: "+html.escape(json.dumps(prices,ensure_ascii=False))+"\nBuy: /buy vip, /buy vip_pro, /buy vip_year, /buy vip_pro_year")

@dp.message(Command("membership"))
async def membership(m:Message):
    sub=await store.active_subscription(m.from_user.id)
    points=await store.points_balance(m.from_user.id)
    await m.answer(f"Plan: <b>{sub['tier'].upper()}</b>\nExpires: <code>{sub['expires_at'] or '—'}</code>\nPoints: <b>{points}</b>\nUse /buy vip or /buy vip_pro")

@dp.message(Command("buy"))
async def buy_plan(m:Message):
    parts=(m.text or "").split()
    if len(parts)!=2 or parts[1] not in ("vip","vip_pro","vip_year","vip_pro_year"):
        await m.answer("Usage: /buy vip | /buy vip_pro | /buy vip_year | /buy vip_pro_year"); return
    plan=parts[1]
    tier="vip_pro" if plan.startswith("vip_pro") else "vip"
    annual=plan.endswith("_year")
    price_key=("vip_pro_annual_price_stars" if tier=="vip_pro" else "vip_annual_price_stars") if annual else ("vip_pro_price_stars" if tier=="vip_pro" else "vip_price_stars")
    days_key="vip_pro_duration_days" if tier=="vip_pro" else "vip_duration_days"
    default_amount=(999*12 if tier=="vip_pro" else 399*12) if annual else (999 if tier=="vip_pro" else 399)
    amount=int(await store.setting(price_key,default_amount))
    days=365 if annual else int(await store.setting(days_key,30))
    if amount<=0 or days<=0: await m.answer("This plan is currently unavailable."); return
    payload=f"vtx:{tier}:{m.from_user.id}:{uuid.uuid4().hex}"
    await store.insert("payment_orders",{"payload":payload,"telegram_id":m.from_user.id,"tier":tier,"amount_stars":amount,"duration_days":days,"expires_at":(datetime.now(timezone.utc)+__import__('datetime').timedelta(minutes=15)).isoformat()})
    await bot.send_invoice(chat_id=m.chat.id,title=f"VANTEX {tier.upper()}",description=f"{days} days of {tier.upper()} membership",payload=payload,provider_token="",currency="XTR",prices=[LabeledPrice(label=f"{tier.upper()} — {days} days",amount=amount)])

@dp.pre_checkout_query()
async def pre_checkout(q:PreCheckoutQuery):
    try:
        rows=await store.get_rows("payment_orders",{"select":"telegram_id,amount_stars,status,expires_at","payload":f"eq.{q.invoice_payload}","limit":"1"})
        ok=bool(rows and int(rows[0]["telegram_id"])==q.from_user.id and int(rows[0]["amount_stars"])==q.total_amount and rows[0]["status"]=="pending" and rows[0]["expires_at"]>datetime.now(timezone.utc).isoformat() and q.currency=="XTR")
        await q.answer(ok=ok,error_message=None if ok else "Payment order is invalid or expired. Please create a new invoice.")
    except Exception:
        log.exception("Pre-checkout validation failed"); await q.answer(ok=False,error_message="Payment validation is temporarily unavailable.")

@dp.message(F.successful_payment)
async def successful_payment(m:Message):
    p=m.successful_payment
    try:
        result=await store.rpc("complete_stars_payment",{"p_payload":p.invoice_payload,"p_telegram_id":m.from_user.id,"p_total_amount":p.total_amount,"p_currency":p.currency,"p_charge_id":p.telegram_payment_charge_id,"p_provider_charge_id":p.provider_payment_charge_id})
        await m.answer("تم تأكيد الدفع وتفعيل الاشتراك.\n"+json.dumps(result,ensure_ascii=False))
    except Exception:
        log.exception("Stars payment fulfillment failed")
        await m.answer("تم استلام إشعار الدفع لكن تعذر تفعيل الاشتراك تلقائياً. تم تسجيل الحالة للمراجعة؛ لا تعاود الدفع.")

async def verify_required_channels(user_id:int):
    urls=await store.setting("mandatory_channels",["https://t.me/VANTEX_Trading1","https://t.me/VANTEX_Trading2"])
    missing=[]
    for url in urls:
        name=url.rstrip("/").split("/")[-1]
        try:
            member=await bot.get_chat_member("@"+name,user_id)
            if member.status not in ("member","administrator","creator") and not (member.status=="restricted" and getattr(member,"is_member",False)): missing.append(url)
        except Exception: missing.append(url)
    return missing

@dp.message(Command("verifychannels"))
async def verify_channels(m:Message):
    missing=await verify_required_channels(m.from_user.id)
    if missing:
        await m.answer("اشترك في القنوات الناقصة ثم أعد التحقق:\n"+"\n".join(missing)); return
    try:
        result=await store.rpc("claim_first100",{"p_telegram_id":m.from_user.id})
        await store.rpc("award_points",{"p_telegram_id":m.from_user.id,"p_points":int(await store.setting("channel_points",20)),"p_task_key":"channel_subscription","p_reference_id":"verified_once","p_details":{}})
        if result.get("awarded"):
            await m.answer(f"تم منحك VIP لمدة {int(await store.setting('first100_reward_days',30))} يوماً ضمن حملة أول 100. رقم المقعد: {result.get('slot')}")
        else: await m.answer("تم التحقق من القنوات. حالة الحملة: "+str(result.get("reason")))
    except Exception as e:
        log.exception("Campaign claim failed"); await m.answer("تعذر إكمال المطالبة حالياً: "+html.escape(str(e)))

@dp.message(Command("profile"))
async def profile_cmd(m:Message):
    rows=await store.get_rows("users",{"select":"onboarding_complete,language,created_at","telegram_id":f"eq.{m.from_user.id}","limit":"1"})
    if rows and not rows[0].get("onboarding_complete"):
        await store.patch("users",{"telegram_id":f"eq.{m.from_user.id}"},{"onboarding_complete":True,"updated_at":datetime.now(timezone.utc).isoformat()})
        await store.rpc("award_points",{"p_telegram_id":m.from_user.id,"p_points":int(await store.setting("profile_points",15)),"p_task_key":"profile_setup","p_reference_id":"completed","p_details":{}})
    await m.answer("Profile setup complete. Use /language, /notifications, /membership and /help to manage your account.")

@dp.message(Command("checkin"))
async def checkin_cmd(m:Message):
    try:
        result=await store.rpc("record_daily_checkin",{"p_telegram_id":m.from_user.id,"p_points_3d":int(await store.setting("activity_3d_points",20)),"p_points_7d":int(await store.setting("activity_7d_points",40)),"p_points_30d":int(await store.setting("activity_30d_points",100))})
        if result.get("already_checked_in"): await m.answer("تم تسجيل حضورك اليوم بالفعل.")
        else: await m.answer(f"تم تسجيل حضور اليوم. أيام النشاط: 3 أيام={result.get('checkins_3d',0)}، 7 أيام={result.get('checkins_7d',0)}، 30 يوماً={result.get('checkins_30d',0)}. النقاط المضافة: {result.get('points_awarded',0)}")
    except Exception as e: await m.answer("تعذر تسجيل النشاط: "+html.escape(str(e)))

@dp.message(Command("points"))
async def points_cmd(m:Message):
    bal=await store.points_balance(m.from_user.id)
    await m.answer(f"رصيدك: <b>{bal}</b> نقطة\nالاستبدال: /redeem <عدد_النقاط> (كل 100 نقطة = يوم VIP افتراضياً).")

@dp.message(Command("redeem"))
async def redeem_cmd(m:Message):
    parts=(m.text or "").split()
    try:
        points=int(parts[1]); rate=int(await store.setting("points_per_vip_day",100))
        if points<rate or points%rate: raise ValueError("يجب أن يكون العدد مضاعفاً صحيحاً من معدل النقاط لكل يوم VIP.")
        result=await store.rpc("redeem_points",{"p_telegram_id":m.from_user.id,"p_points":points,"p_days":points//rate})
        await m.answer(f"تم الاستبدال. رصيدك المتبقي: {result['remaining_points']} نقطة.")
    except Exception as e: await m.answer("تعذر الاستبدال: "+html.escape(str(e)))

@dp.message(Command("referrals"))
async def referrals_cmd(m:Message):
    rows=await store.get_rows("referral_events",{"select":"referred_id","referrer_id":f"eq.{m.from_user.id}"})
    me=await bot.get_me()
    await m.answer(f"رابط الإحالة الخاص بك:\nhttps://t.me/{me.username}?start=ref_{m.from_user.id}\nعدد المسجلين عبرك: {len(rows)}")

@dp.message(Command("ad"))
async def adsgram_ad(m:Message):
    if not (ADSGRAM_TOKEN and ADSGRAM_BLOCK_ID and ADSGRAM_REWARD_SECRET):
        await m.answer("الإعلانات غير مفعلة بعد. يلزم اعتماد منصة AdsGram وإضافة token وblock ID وsecret في متغيرات البيئة."); return
    try:
        prefs=await store.get_rows("notification_preferences",{"select":"marketing","telegram_id":f"eq.{m.from_user.id}","limit":"1"})
        if not prefs:
            await store.insert("notification_preferences",{"telegram_id":m.from_user.id})
            await m.answer("الإعلانات اختيارية ومعطلة افتراضياً. فعّلها من /notifications إذا رغبت."); return
        if not prefs[0]["marketing"]:
            await m.answer("الإعلانات الاختيارية معطلة في إعداداتك. استخدم /notifications لتغيير ذلك."); return
        await store.patch("adsgram_sessions",{"telegram_id":f"eq.{m.from_user.id}","status":"eq.pending","created_at":"lt."+(datetime.now(timezone.utc)-__import__('datetime').timedelta(hours=1)).isoformat()},{"status":"expired"})
        pending=await store.get_rows("adsgram_sessions",{"select":"id","telegram_id":f"eq.{m.from_user.id}","status":"eq.pending","created_at":"gt."+(datetime.now(timezone.utc)-__import__('datetime').timedelta(hours=1)).isoformat(),"limit":"1"})
        if pending:
            await m.answer("لديك إعلان سابق لم تُكمل المطالبة بمكافأته بعد. استخدم رابط المطالبة في رسالته أولاً."); return
        await store.insert("adsgram_sessions",{"telegram_id":m.from_user.id,"status":"pending"})
        lang=await store.language(m.from_user.id)
        r=await store.http.get("https://api.adsgram.ai/advbot",params={"tgid":m.from_user.id,"blockid":ADSGRAM_BLOCK_ID,"language":lang,"token":ADSGRAM_TOKEN},timeout=15)
        if r.status_code==204:
            await store.patch("adsgram_sessions",{"telegram_id":f"eq.{m.from_user.id}","status":"eq.pending"},{"status":"expired"})
            await m.answer("لا يوجد إعلان متاح الآن. حاول لاحقاً."); return
        r.raise_for_status(); ad=r.json()
        click=ad.get("click_url"); reward=ad.get("reward_url"); body=ad.get("text_html")
        if not click or not reward or not body: raise ValueError("AdsGram response missing required fields")
        kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=str(ad.get("button_name") or "Open ad"),url=click)], [InlineKeyboardButton(text=str(ad.get("button_reward_name") or "Claim reward"),url=reward)]])
        if ad.get("image_url"):
            await bot.send_photo(m.chat.id,photo=ad["image_url"],caption=(body[:1024] if len(body)<=1024 else "Sponsored message"),reply_markup=kb,protect_content=True)
            if len(body)>1024: await bot.send_message(m.chat.id,body[:4000],protect_content=True)
        else:
            await bot.send_message(m.chat.id,body[:4000],reply_markup=kb,protect_content=True)
    except Exception as e:
        log.exception("AdsGram ad request failed")
        try: await store.patch("adsgram_sessions",{"telegram_id":f"eq.{m.from_user.id}","status":"eq.pending"},{"status":"expired"})
        except Exception: log.exception("Could not expire failed AdsGram session")
        await m.answer("تعذر جلب إعلان حالياً. لم تُمنح أي نقاط.")

@dp.message(Command("coins"))
async def coins_cmd(m:Message):
    rows=await store.get_rows("market_registry",{"select":"symbol,enabled,spot_enabled,futures_enabled","order":"symbol.asc"})
    enabled=[x["symbol"] for x in rows if x["enabled"]]
    await m.answer("Supported assets (admin-controlled):\n"+", ".join(enabled)+f"\nEnabled: {len(enabled)}/{len(rows)}")

@dp.message(Command("coin_toggle"))
async def coin_toggle(m:Message):
    if m.from_user.id!=ADMIN_ID: await m.answer("Admin only."); return
    p=(m.text or "").split()
    if len(p)!=3 or p[2].lower() not in ("on","off"):
        await m.answer("Usage: /coin_toggle BTC on|off"); return
    sym=p[1].upper()
    try:
        result=await store.patch("market_registry",{"symbol":f"eq.{sym}"},{"enabled":p[2].lower()=="on","updated_at":datetime.now(timezone.utc).isoformat()})
        if not result: raise ValueError("Unknown symbol")
        await store.audit(m.from_user.id,"market_registry_toggle:"+sym)
        await m.answer(f"{sym} enabled={p[2].lower()=='on'}")
    except Exception as e: await m.answer("Could not update asset: "+html.escape(str(e)))

@dp.message(Command("coin_market"))
async def coin_market(m:Message):
    if m.from_user.id!=ADMIN_ID: await m.answer("Admin only."); return
    p=(m.text or "").split()
    if len(p)!=4 or p[2].lower() not in ("spot","futures") or p[3].lower() not in ("on","off"):
        await m.answer("Usage: /coin_market BTC spot on|off"); return
    column="spot_enabled" if p[2].lower()=="spot" else "futures_enabled"
    try:
        result=await store.patch("market_registry",{"symbol":f"eq.{p[1].upper()}"},{column:p[3].lower()=="on","updated_at":datetime.now(timezone.utc).isoformat()})
        if not result: raise ValueError("Unknown asset")
        await m.answer(f"{p[1].upper()} {p[2].upper()}={p[3].upper()}")
    except Exception as e: await m.answer("Could not update market: "+html.escape(str(e)))

@dp.message(Command("coin_add"))
async def coin_add(m:Message):
    if m.from_user.id!=ADMIN_ID: await m.answer("Admin only."); return
    p=(m.text or "").split()
    if len(p)!=2 or not p[1].isalnum(): await m.answer("Usage: /coin_add SYMBOL"); return
    sym=p[1].upper()
    try:
        await store.insert("market_registry",{"symbol":sym,"enabled":True,"spot_enabled":True,"futures_enabled":True},"resolution=merge-duplicates,return=minimal")
        await m.answer(f"{sym} added to the registry. Actual availability is checked independently on each exchange.")
    except Exception as e: await m.answer("Could not add asset: "+html.escape(str(e)))

@dp.message(Command("coin_remove"))
async def coin_remove(m:Message):
    if m.from_user.id!=ADMIN_ID: await m.answer("Admin only."); return
    p=(m.text or "").split()
    if len(p)!=2: await m.answer("Usage: /coin_remove SYMBOL"); return
    try:
        r=await store.http.delete("/market_registry",params={"symbol":f"eq.{p[1].upper()}"})
        r.raise_for_status(); await m.answer("Asset removed from the registry.")
    except Exception as e: await m.answer("Could not remove asset: "+html.escape(str(e)))

OVERVIEW_CACHE={}
@dp.message(Command("overview"))
async def overview_cmd(m:Message):
    p=(m.text or "").split(); exchange_id=p[1].lower() if len(p)>1 else "binance"
    if exchange_id not in EXCHANGE_IDS: await m.answer("Usage: /overview binance|bybit|okx|mexc"); return
    key=(exchange_id,"spot"); cached=OVERVIEW_CACHE.get(key)
    now=datetime.now(timezone.utc).timestamp()
    if cached and now-cached[0]<30:
        await m.answer(cached[1]); return
    symbols=["BTC/USDT","ETH/USDT","BNB/USDT","SOL/USDT","XRP/USDT","DOGE/USDT","ADA/USDT","LINK/USDT","LTC/USDT","TON/USDT"]
    sem=asyncio.Semaphore(3)
    async def get_one(sym):
        async with sem:
            try: return await exchanges.ticker(exchange_id,"spot",sym)
            except Exception: return None
    data=await asyncio.gather(*(get_one(x) for x in symbols))
    rows=[x for x in data if x and x.get("last") is not None]
    rows.sort(key=lambda x:float(x.get("change_pct") or 0),reverse=True)
    body=f"<b>Market Overview — {exchange_id.upper()} Spot</b>\n"+"\n".join(f"{x['symbol']}: <code>{x['last']}</code> | 24h <code>{float(x.get('change_pct') or 0):+.2f}%</code>" for x in rows)
    body+="\n\nMarket snapshot only; not a trading signal."
    OVERVIEW_CACHE[key]=(now,body)
    await m.answer(body or "No market data available.")

@dp.message(Command("alert"))
async def alert_cmd(m:Message):
    p=(m.text or "").split()
    if len(p)!=6 or p[1].lower() not in EXCHANGE_IDS or p[2].lower() not in MARKET_TYPES or p[5].lower() not in ("above","below"):
        await m.answer("Usage: /alert binance spot BTC/USDT 50000 above"); return
    try:
        existing=await store.get_rows("price_alerts",{"select":"id","telegram_id":f"eq.{m.from_user.id}","active":"eq.true"})
        sub=await store.active_subscription(m.from_user.id)
        tier=sub.get("tier","free")
        limit_key={"vip_pro":"vip_pro_price_alert_limit","vip":"vip_price_alert_limit"}.get(tier,"free_price_alert_limit")
        limit=int(await store.setting(limit_key,await store.setting("price_alert_limit",10)))
        if len(existing)>=limit: raise ValueError(f"Your {tier.upper()} active alert limit has been reached ({limit}).")
        symbol=p[3].upper()
        if not re.fullmatch(r"[A-Z0-9]{2,20}/USDT(?::USDT)?",symbol): raise ValueError("Symbol must look like BTC/USDT")
        if p[2].lower()=="spot" and ":" in symbol: raise ValueError("Spot uses ordinary unleveraged pairs only")
        price=float(p[4])
        if price<=0: raise ValueError("Price must be positive")
        await store.insert("price_alerts",{"telegram_id":m.from_user.id,"exchange_id":p[1].lower(),"market_type":p[2].lower(),"symbol":symbol,"target_price":price,"condition":p[5].lower()})
        await m.answer("Price alert saved.")
    except Exception as e: await m.answer("Alert rejected: "+html.escape(str(e)))

@dp.message(Command("alerts"))
async def alerts_cmd(m:Message):
    rows=await store.get_rows("price_alerts",{"select":"id,exchange_id,market_type,symbol,target_price,condition,active","telegram_id":f"eq.{m.from_user.id}","active":"eq.true","order":"created_at.desc","limit":"20"})
    await m.answer("Active alerts:\n"+("\n".join(f"#{x['id']} {x['exchange_id']} {x['market_type']} {x['symbol']} {x['condition']} {x['target_price']}" for x in rows) if rows else "None"))

@dp.message(Command("holding"))
async def holding_cmd(m:Message):
    p=(m.text or "").split()
    if len(p)==5 and p[1].lower()=="add":
        try:
            asset=p[2].upper(); qty=float(p[3]); entry=float(p[4])
            if not re.fullmatch(r"[A-Z0-9]{2,20}",asset): raise ValueError("asset must be a ticker such as BTC")
            if qty<=0 or entry<=0: raise ValueError("quantity and entry must be positive")
            await store.insert("portfolio_holdings",{"telegram_id":m.from_user.id,"asset":asset,"quantity":qty,"average_entry":entry},"resolution=merge-duplicates,return=minimal")
            await m.answer("Holding saved. Portfolio values are informational and are not exchange-synced.")
        except Exception as e: await m.answer("Holding rejected: "+html.escape(str(e)))
    elif len(p)==3 and p[1].lower()=="remove":
        r=await store.http.delete("/portfolio_holdings",params={"telegram_id":f"eq.{m.from_user.id}","asset":f"eq.{p[2].upper()}"})
        r.raise_for_status(); await m.answer("Holding removed.")
    else:
        rows=await store.get_rows("portfolio_holdings",{"select":"asset,quantity,average_entry","telegram_id":f"eq.{m.from_user.id}","order":"asset.asc"})
        await m.answer("Portfolio (manual entries):\n"+("\n".join(f"{html.escape(x['asset'])}: {x['quantity']} @ {x['average_entry']}" for x in rows) if rows else "Empty")+"\nAdd: /holding add BTC 0.01 60000")

@dp.message(Command("portfolio"))
async def portfolio_cmd(m:Message):
    p=(m.text or "").split(); venue=p[1].lower() if len(p)>1 else "binance"
    if venue not in EXCHANGE_IDS: await m.answer("Usage: /portfolio binance|bybit|okx|mexc"); return
    holdings=await store.get_rows("portfolio_holdings",{"select":"asset,quantity,average_entry","telegram_id":f"eq.{m.from_user.id}","order":"asset.asc"})
    if not holdings: await m.answer("Portfolio is empty. Add a manual holding with /holding add BTC 0.01 60000"); return
    total_value=total_cost=0.0; lines=[]
    for h in holdings:
        try:
            ticker=await exchanges.ticker(venue,"spot",h["asset"]+"/USDT")
            last=float(ticker["last"]); qty=float(h["quantity"]); entry=float(h["average_entry"])
            value=last*qty; cost=entry*qty; pnl=value-cost
            total_value+=value; total_cost+=cost
            lines.append(f"{html.escape(h['asset'])}: value {value:.4f} USDT | P/L {pnl:+.4f} USDT")
        except Exception: lines.append(f"{h['asset']}: current price unavailable on {venue}")
    await m.answer("<b>Manual Portfolio — Spot prices only</b>\n"+"\n".join(lines)+f"\n\nPriced holdings value: {total_value:.4f} USDT\nUnrealized P/L: {total_value-total_cost:+.4f} USDT\nPrices from {venue.upper()}; no exchange account is connected.")

@dp.message(Command("timezone"))
async def timezone_cmd(m:Message):
    parts=(m.text or "").split(maxsplit=1)
    if len(parts)!=2:
        await m.answer("Usage: /timezone Africa/Khartoum\nUse an IANA timezone such as Europe/London or Asia/Kolkata.")
        return
    zone=parts[1].strip()
    try:
        ZoneInfo(zone)
        await store.insert("notification_preferences",{"telegram_id":m.from_user.id,"timezone_name":zone},
                           "resolution=merge-duplicates,return=minimal")
        await m.answer(f"Timezone saved: {html.escape(zone)}")
    except ZoneInfoNotFoundError:
        await m.answer("Unknown timezone. Use a valid IANA timezone name.")
    except Exception as e:
        await m.answer("Could not save timezone: "+html.escape(str(e)))

NOTIFICATION_CATEGORIES={
    "signals":"Signals", "entry":"Entry", "entry_expiring":"Entry window ending",
    "take_profit":"Take profit", "stop_loss":"Stop loss", "results":"Results",
    "price_alerts":"Price alerts", "market_overview":"Market overview", "news":"News",
    "funding_rate":"Funding rate", "open_interest":"Open interest", "rewards":"Rewards",
    "campaigns":"Campaigns", "marketing":"Marketing",
}

def notification_keyboard(preferences):
    overrides=preferences.get("category_preferences") or {}
    legacy={"signals":preferences.get("signals",True),"price_alerts":preferences.get("price_alerts",True),
            "market_overview":preferences.get("market_updates",False),"marketing":preferences.get("marketing",False)}
    rows=[]
    items=list(NOTIFICATION_CATEGORIES.items())
    for i in range(0,len(items),2):
        row=[]
        for key,label in items[i:i+2]:
            enabled=bool(overrides.get(key,legacy.get(key,False)))
            row.append(InlineKeyboardButton(text=f"{'ON' if enabled else 'OFF'} · {label}",callback_data=f"pref:{key}"))
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)

@dp.message(Command("notifications"))
async def notifications_cmd(m:Message):
    rows=await store.get_rows("notification_preferences",{"select":"*","telegram_id":f"eq.{m.from_user.id}","limit":"1"})
    if not rows:
        await store.insert("notification_preferences",{"telegram_id":m.from_user.id})
        rows=await store.get_rows("notification_preferences",{"select":"*","telegram_id":f"eq.{m.from_user.id}","limit":"1"})
    row=rows[0]
    await m.answer("Notification preferences. Critical payment/account messages are never muted.\n"
                   f"Timezone: {html.escape(row.get('timezone_name') or 'UTC')}\n"
                   f"Quiet hours: {row.get('quiet_start') or 'off'} – {row.get('quiet_end') or 'off'}\n"
                   "Use /quiet 22:00 07:00 or /quiet off; /timezone Africa/Khartoum.",
                   reply_markup=notification_keyboard(row))

@dp.message(Command("quiet"))
async def quiet_hours_cmd(m:Message):
    parts=(m.text or "").split()
    try:
        if len(parts)==2 and parts[1].lower()=="off":
            values={"quiet_start":None,"quiet_end":None}
        elif len(parts)==3:
            from datetime import time as _time
            for value in parts[1:]:
                hh,mm=map(int,value.split(":"))
                _time(hh,mm)
            values={"quiet_start":parts[1],"quiet_end":parts[2]}
        else:
            await m.answer("Usage: /quiet 22:00 07:00 or /quiet off")
            return
        await store.insert("notification_preferences",{"telegram_id":m.from_user.id,**values},
                           "resolution=merge-duplicates,return=minimal")
        await m.answer("Quiet hours updated. Critical account and payment notifications remain enabled.")
    except Exception as e:
        await m.answer("Invalid quiet hours: "+html.escape(str(e)))

@dp.callback_query(F.data.startswith("pref:"))
async def preference_toggle(c:CallbackQuery):
    key=c.data.split(":",1)[1]
    if key not in NOTIFICATION_CATEGORIES:
        await c.answer("Unknown notification category",show_alert=True); return
    rows=await store.get_rows("notification_preferences",{"select":"*","telegram_id":f"eq.{c.from_user.id}","limit":"1"})
    row=rows[0] if rows else {"category_preferences":{},"signals":True,"price_alerts":True}
    overrides=row.get("category_preferences") or {}
    legacy={"signals":row.get("signals",True),"price_alerts":row.get("price_alerts",True),
            "market_overview":row.get("market_updates",False),"marketing":row.get("marketing",False)}
    current=bool(overrides.get(key,legacy.get(key,False)))
    overrides[key]=not current
    data={"telegram_id":c.from_user.id,"category_preferences":overrides}
    # Keep legacy columns in sync for compatibility with older integrations.
    if key in ("signals","price_alerts","marketing"):
        data[key]=not current
    elif key=="market_overview":
        data["market_updates"]=not current
    await store.insert("notification_preferences",data,"resolution=merge-duplicates,return=minimal")
    rows=await store.get_rows("notification_preferences",{"select":"*","telegram_id":f"eq.{c.from_user.id}","limit":"1"})
    await c.answer("Updated")
    await c.message.edit_reply_markup(reply_markup=notification_keyboard(rows[0]))

@dp.message(Command("exchanges"))
async def exchanges_cmd(m:Message):
    rows=await store.get_rows("affiliate_links",{"select":"id,exchange_name,description,disclosure","enabled":"eq.true","order":"sort_order.asc"})
    if not rows: await m.answer("No recommended exchange links are configured yet."); return
    kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=x["exchange_name"],callback_data=f"aff:{x['id']}")] for x in rows])
    await m.answer("Recommended exchanges (commercial relationships may apply):",reply_markup=kb)

@dp.callback_query(F.data.startswith("aff:"))
async def affiliate_click(c:CallbackQuery):
    try:
        link_id=int(c.data.split(":",1)[1])
        rows=await store.get_rows("affiliate_links",{"select":"url,exchange_name,description,disclosure","id":f"eq.{link_id}","enabled":"eq.true","limit":"1"})
        if not rows: await c.answer("Link unavailable",show_alert=True); return
        x=rows[0]
        await store.insert("affiliate_clicks",{"link_id":link_id,"telegram_id":c.from_user.id},"return=minimal")
        kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Visit",url=x["url"])]] )
        await c.message.answer(f"<b>{html.escape(x['exchange_name'])}</b>\n{html.escape(x['description'])}\n<i>{html.escape(x['disclosure'])}</i>",reply_markup=kb)
        await c.answer()
    except Exception: log.exception("Affiliate click failed"); await c.answer("Unavailable",show_alert=True)

@dp.message(Command("archive_status"))
async def archive_status_cmd(m:Message):
    if m.from_user.id!=ADMIN_ID:
        await m.answer("Admin only."); return
    status={"enabled":HISTORICAL_ARCHIVE_ENABLED,"bucket":HISTORICAL_ARCHIVE_BUCKET,
            "max_rows_per_object":ARCHIVE_MAX_ROWS,
            "max_compressed_bytes":ARCHIVE_MAX_COMPRESSED_BYTES,
            "privacy":"private Supabase Storage bucket; service-role access only",
            "scope":"validated closed OHLCV snapshots captured during /scan; not a full backfill"}
    if HISTORICAL_ARCHIVE_ENABLED:
        try: status["bucket_reachable"]=await history_archive.check_bucket()
        except Exception as exc:
            status["bucket_reachable"]=False
            log.warning("Archive bucket check failed: %s",redact_secrets(exc))
    await m.answer("<b>Historical archive status</b>\n<pre>"+
        html.escape(json.dumps(status,ensure_ascii=False,indent=2))+"</pre>")

@dp.message(Command("system_status"))
async def system_status_cmd(m:Message):
    if m.from_user.id!=ADMIN_ID:
        await m.answer("Admin only."); return
    try:
        queue=await store.get_rows("notification_outbox",{"select":"status","limit":"500"})
        counts={state:sum(1 for x in queue if x.get("status")==state) for state in ("pending","sending","sent","failed")}
    except Exception:
        counts={"unavailable":"could not read notification queue"}
    health=[]
    for name,h in exchanges.health.items():
        health.append(f"{name}: {h['status']} | calls={h['calls']} | last={h['last_success'] or 'never'} | error={h['last_error'] or '—'}")
    runtime=RUNTIME_MONITOR.snapshot(active_workers=WORKER_STATES)
    warnings=validate_environment()
    runtime_text=(f"Uptime: {runtime['uptime_seconds']}s\n"
        f"RSS: {runtime['memory_rss_bytes']} bytes\n"
        f"Peak RSS: {runtime['memory_peak_rss_bytes']} bytes\n"
        f"CPU: {runtime['process_cpu_percent_one_core']}% of one core (since previous sample)\n"
        f"Active threads: {threading.active_count()} | workers: {runtime['worker_count']}\n"
        f"Workers: {html.escape(json.dumps(runtime['active_workers']))}\n"
        f"Configuration warnings: {html.escape(', '.join(warnings) if warnings else 'none detected')}\n")
    await m.answer("<b>VANTEX Runtime Status — 0.6.9</b>\n"
        +runtime_text+
        f"Notification queue sample (max 500 rows): {html.escape(json.dumps(counts))}\n\n"
        "<b>Exchange adapters</b>\n"+"\n".join(html.escape(x) for x in health)+
        "\n\nDatabase size, provider billing, external API quotas and Object Storage usage are not exposed here and are not estimated. CPU is a process-level interval sample, not container-wide utilization.")

async def shadow_signal_outcome_worker():
    """Observe closed candles for SHADOW candidates; never sends or places orders."""
    while True:
        try:
            enabled=await store.setting("shadow_tracking_enabled",False)
            if enabled:
                rows=await store.get_rows("signals",{
                    "select":"id,exchange_id,market_type,symbol,direction,lifecycle_state,payload,issued_at,last_evaluated_candle_at,bars_elapsed",
                    "lifecycle_state":"in.(CANDIDATE,ENTRY_TRIGGERED)","order":"created_at.asc","limit":"80"})
                fallback_fee=float(await store.setting("shadow_fee_rate",0.0004))
                slip=float(await store.setting("shadow_slippage_rate",0.0005))
                max_bars=int(await store.setting("shadow_max_holding_bars",24))
                candle_cache={}
                funding_cache={}
                for signal in rows:
                    try:
                        payload=signal.get("payload") or {}
                        timeframe=payload.get("timeframe")
                        if timeframe not in TIMEFRAME_MS: continue
                        fee_key=f"shadow_fee_rate_{signal['exchange_id']}_{signal['market_type']}"
                        fee_override=await store.setting(fee_key,None)
                        fee_cfg=resolve_fee_rate(signal["exchange_id"],signal["market_type"],
                            {fee_key:fee_override} if fee_override is not None else {},fallback_fee)
                        fee=fee_cfg["fee_rate_per_side"]
                        cache_key=(signal["exchange_id"],signal["market_type"],signal["symbol"],timeframe)
                        if cache_key not in candle_cache:
                            candle_cache[cache_key]=await exchanges.candles(*cache_key,limit=100)
                        resolved, candles=candle_cache[cache_key]
                        if len(candles)<2: continue
                        # The last exchange candle may still be forming; never evaluate it.
                        closed=candles[:-1]
                        if not closed: continue
                        latest_closed=validate_shadow_candle(closed[-1])
                        now_ms=int(datetime.now(timezone.utc).timestamp()*1000)
                        if now_ms-(latest_closed["timestamp"]+TIMEFRAME_MS[timeframe])>TIMEFRAME_MS[timeframe]*2.5:
                            await store.rpc("transition_signal",{
                                "p_signal_id":signal["id"],"p_new_state":"DATA_GAP",
                                "p_reason":"Exchange candle feed is stale; outcome excluded from performance statistics",
                                "p_event_payload":{"latest_closed_candle_open_ms":latest_closed["timestamp"],"timeframe":timeframe}})
                            continue
                        issued=datetime.fromisoformat(signal["issued_at"].replace("Z","+00:00")) if signal.get("issued_at") else datetime.min.replace(tzinfo=timezone.utc)
                        issued_ms=int(issued.timestamp()*1000)
                        last=(datetime.fromisoformat(signal["last_evaluated_candle_at"].replace("Z","+00:00"))
                              if signal.get("last_evaluated_candle_at") else None)
                        last_ms=int(last.timestamp()*1000) if last else None
                        interval=TIMEFRAME_MS[timeframe]
                        funding_rows=[]
                        if signal["market_type"]=="futures" and signal["lifecycle_state"]=="ENTRY_TRIGGERED":
                            # Funding history is required before settling a Futures observation.
                            # If the venue cannot prove coverage yet, defer processing and replay
                            # the candles on the next cycle rather than publishing incomplete PnL.
                            entry_start=(last_ms+interval) if last_ms is not None else issued_ms
                            funding_key=(signal["exchange_id"],resolved,entry_start,latest_closed["timestamp"]+interval)
                            if funding_key not in funding_cache:
                                try:
                                    funding_cache[funding_key]=await exchanges.funding_history(
                                        signal["exchange_id"],resolved,entry_start,latest_closed["timestamp"]+interval)
                                except Exception as funding_error:
                                    log.warning("Deferring Futures SHADOW signal %s: funding history unavailable: %s",
                                                signal["id"],funding_error)
                                    continue
                            funding_rows=funding_cache[funding_key]
                            await store.rpc("mark_shadow_funding_coverage",{"p_signal_id":signal["id"]})
                        for candle in closed:
                            try: c=validate_shadow_candle(candle)
                            except ValueError: continue
                            candle_close_ms=c["timestamp"]+interval
                            # A candidate can only enter after a candle that closed strictly after issuance.
                            if candle_close_ms<=issued_ms: continue
                            if last_ms is not None and c["timestamp"]<=last_ms: continue
                            # Missing candles make the result unverifiable; never silently skip unseen stop/target hits.
                            if ((last_ms is not None and c["timestamp"]-last_ms>interval*1.5) or
                                (last_ms is None and candle_close_ms-issued_ms>interval*1.5)):
                                await store.rpc("transition_signal",{
                                    "p_signal_id":signal["id"],"p_new_state":"DATA_GAP",
                                    "p_reason":"Historical observation gap; outcome excluded from performance statistics",
                                    "p_event_payload":{"expected_interval_ms":interval,"observed_candle_open_ms":c["timestamp"]}})
                                log.warning("SHADOW signal %s excluded due to candle data gap",signal["id"])
                                break
                            if signal["market_type"]=="futures" and signal["lifecycle_state"]=="ENTRY_TRIGGERED":
                                previous_close=(last_ms+interval) if last_ms is not None else issued_ms
                                for funding_event in funding_events_between(funding_rows,previous_close,candle_close_ms):
                                    await store.rpc("record_shadow_funding_event",{
                                        "p_signal_id":signal["id"],
                                        "p_funding_timestamp_ms":funding_event["timestamp"],
                                        "p_funding_rate":funding_event["rate"]})
                            result=await store.rpc("record_shadow_signal_candle",{
                                "p_signal_id":signal["id"],
                                "p_candle":{"timestamp":c["timestamp"],"close_timestamp":candle_close_ms,
                                            "open":c["open"],"high":c["high"],"low":c["low"],"close":c["close"]},
                                "p_fee_rate":fee,"p_slippage_rate":slip,"p_max_holding_bars":max_bars})
                            last_ms=c["timestamp"]
                            if isinstance(result,dict) and result.get("terminal"):
                                log.info("SHADOW signal %s resolved: %s net=%s%%",signal["id"],result.get("state"),result.get("net_return_pct"))
                                break
                            if signal["market_type"]=="futures" and signal["lifecycle_state"]=="CANDIDATE":
                                # The entry is persisted at this candle close. Re-fetch funding
                                # history next cycle from the exact assumed entry timestamp.
                                break
                    except Exception:
                        log.exception("SHADOW outcome tracking failed for signal %s",signal.get("id"))
        except Exception:
            log.exception("SHADOW outcome worker failed; verify the required funding/tracking SQL migrations")
        await asyncio.sleep(60)

async def price_alert_worker():
    while True:
        try:
            rows=await store.get_rows("price_alerts",{"select":"*","active":"eq.true","limit":"100"})
            for a in rows:
                try:
                    t=await exchanges.ticker(a["exchange_id"],a["market_type"],a["symbol"])
                    last=float(t["last"]); target=float(a["target_price"])
                    hit=(last>=target if a["condition"]=="above" else last<=target)
                    if hit:
                        changed=await store.patch("price_alerts",{"id":f"eq.{a['id']}","active":"eq.true"},{"active":False,"triggered_at":datetime.now(timezone.utc).isoformat()})
                        if changed:
                            message=(f"Price alert: {a['symbol']} on {a['exchange_id']} {a['market_type']} "
                                     f"reached {last} ({a['condition']} {target}).")
                            await store.rpc("enqueue_notification",{
                                "p_telegram_id":int(a["telegram_id"]),"p_category":"price_alerts",
                                "p_dedupe_key":f"price-alert:{a['id']}","p_message":message})
                except Exception: log.warning("Alert check failed for %s",a.get("id"),exc_info=True)
        except Exception: log.warning("Price alert worker failed",exc_info=True)
        await asyncio.sleep(60)



async def notification_delivery_worker():
    """Deliver queued messages with DB-backed atomic claims, quiet hours and retries."""
    legacy_columns={"signals":"signals","price_alerts":"price_alerts",
                    "market_overview":"market_updates","marketing":"marketing"}
    while True:
        try:
            batch=await store.rpc("claim_notification_batch",{"p_limit":20})
            for item in batch or []:
                try:
                    prefs_rows=await store.get_rows("notification_preferences",{
                        "select":"signals,price_alerts,market_updates,marketing,quiet_start,quiet_end,timezone_name,category_preferences",
                        "telegram_id":f"eq.{item['telegram_id']}","limit":"1"})
                    prefs=prefs_rows[0] if prefs_rows else {}
                    category=item["category"]
                    overrides=prefs.get("category_preferences") or {}
                    enabled=overrides.get(category)
                    if enabled is None:
                        legacy=legacy_columns.get(category)
                        enabled=bool(prefs.get(legacy, category in ("signals","price_alerts"))) if legacy else False
                    decision=notification_decision(category,bool(enabled),datetime.now(timezone.utc),
                        prefs.get("quiet_start"),prefs.get("quiet_end"),prefs.get("timezone_name") or "UTC")
                    if not decision.allowed:
                        if decision.reason=="quiet_hours":
                            await store.rpc("defer_notification",{"p_id":item["id"],"p_seconds":300})
                        else:
                            await store.rpc("finish_notification",{"p_id":item["id"],"p_success":True,"p_error":decision.reason})
                        continue
                    await bot.send_message(int(item["telegram_id"]),item["message"])
                    await store.rpc("finish_notification",{"p_id":item["id"],"p_success":True,"p_error":None})
                except Exception as exc:
                    log.warning("Notification delivery failed id=%s",item.get("id"),exc_info=True)
                    try:
                        await store.rpc("finish_notification",{"p_id":item["id"],"p_success":False,"p_error":str(exc)[:900]})
                    except Exception: log.exception("Could not record notification failure")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("Notification queue worker failed",exc_info=True)
        await asyncio.sleep(5)


def validate_runtime_config():
    validate_config(BOT_TOKEN, SUPABASE_URL, SUPABASE_KEY, BOT_MODE,
                    PUBLIC_BASE_URL, WEBHOOK_SECRET)
    if ADMIN_ID <= 0:
        raise RuntimeError("ADMIN_ID must be a positive Telegram user ID")
    if not SUPABASE_URL.startswith("https://"):
        raise RuntimeError("SUPABASE_URL must use HTTPS")
    if BOT_MODE == "webhook":
        if not PUBLIC_BASE_URL.startswith("https://"):
            raise RuntimeError("PUBLIC_BASE_URL must use HTTPS in webhook mode")
        if len(WEBHOOK_SECRET) < 32:
            raise RuntimeError("WEBHOOK_SECRET must contain at least 32 characters")
    ads_values=(ADSGRAM_TOKEN,ADSGRAM_BLOCK_ID,ADSGRAM_REWARD_SECRET)
    if any(ads_values) and not all(ads_values):
        raise RuntimeError("AdsGram requires ADSGRAM_TOKEN, ADSGRAM_BLOCK_ID and ADSGRAM_REWARD_SECRET together")
    if ADSGRAM_BLOCK_ID and not ADSGRAM_BLOCK_ID.isdigit():
        raise RuntimeError("ADSGRAM_BLOCK_ID must be numeric (without bot- prefix)")
    if ADSGRAM_REWARD_POINTS<=0 or ADSGRAM_DAILY_LIMIT<=0:
        raise RuntimeError("ADSGRAM_REWARD_POINTS and ADSGRAM_DAILY_LIMIT must be positive")
    if ARCHIVE_MAX_ROWS<1 or ARCHIVE_MAX_ROWS>5000 or ARCHIVE_MAX_COMPRESSED_BYTES<1024 or ARCHIVE_MAX_COMPRESSED_BYTES>2_000_000:
        raise RuntimeError("Invalid historical archive size limits")
    if HISTORICAL_ARCHIVE_ENABLED and not SUPABASE_URL.startswith("https://"):
        raise RuntimeError("Historical archive requires an HTTPS Supabase URL")
    for warning in validate_environment():
        log.warning("Runtime configuration warning: %s", warning)

@asynccontextmanager
async def lifespan(app):
    validate_runtime_config()
    polling_task = None
    alert_task = asyncio.create_task(price_alert_worker(), name="price-alert-worker")
    notification_task = asyncio.create_task(notification_delivery_worker(), name="notification-delivery-worker")
    shadow_task = asyncio.create_task(shadow_signal_outcome_worker(), name="shadow-signal-outcome-worker")
    WORKER_STATES.update(price_alerts=True, notifications=True, shadow_tracker=True)
    alert_task.add_done_callback(lambda _task: WORKER_STATES.__setitem__("price_alerts", False))
    notification_task.add_done_callback(lambda _task: WORKER_STATES.__setitem__("notifications", False))
    shadow_task.add_done_callback(lambda _task: WORKER_STATES.__setitem__("shadow_tracker", False))
    if BOT_MODE == "webhook":
        await bot.set_webhook(PUBLIC_BASE_URL+WEBHOOK_PATH, secret_token=WEBHOOK_SECRET,
                              allowed_updates=dp.resolve_used_update_types())
        log.info("Telegram webhook configured")
    else:
        # Outbound long polling works on free container plans without a public IP.
        await bot.delete_webhook(drop_pending_updates=False)
        polling_task = asyncio.create_task(
            dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types(), handle_signals=False),
            name="telegram-long-polling")
        WORKER_STATES["telegram_polling"] = True
        polling_task.add_done_callback(lambda _task: WORKER_STATES.__setitem__("telegram_polling", False))
        log.info("Telegram long polling started")
    try:
        yield
    finally:
        WORKER_STATES.update(price_alerts=False, notifications=False, shadow_tracker=False, telegram_polling=False)
        alert_task.cancel()
        notification_task.cancel()
        shadow_task.cancel()
        try: await shadow_task
        except asyncio.CancelledError: pass
        try: await alert_task
        except asyncio.CancelledError: pass
        try: await notification_task
        except asyncio.CancelledError: pass
        if polling_task:
            polling_task.cancel()
            try: await polling_task
            except asyncio.CancelledError: pass
            except Exception: log.exception("Polling task shutdown failed")
        if BOT_MODE == "webhook":
            try: await bot.delete_webhook(drop_pending_updates=False)
            except Exception: log.exception("Webhook cleanup error")
        await exchanges.close(); await history_archive.close(); await store.close(); await bot.session.close()

app=FastAPI(title=BOT_NAME,version="0.6.9",lifespan=lifespan)

@app.get("/")
async def root():
    return {"service":BOT_NAME,"version":"0.6.9","status":"online","mode":DEFAULT_MODE,
            "bot_mode":BOT_MODE,"live_signals":False,"automatic_execution":False,"shadow_outcome_tracking":True,
            "hosting_target":"Docker-compatible hosting"}

@app.get("/health")
async def health():
    return {"status":"ok","time":datetime.now(timezone.utc).isoformat(),
            "bot_mode":BOT_MODE,"signal_mode":DEFAULT_MODE}

@app.get("/ready")
async def ready(request: Request):
    missing = [name for name, value in (("BOT_TOKEN", BOT_TOKEN),
               ("SUPABASE_URL", SUPABASE_URL), ("SUPABASE_SERVICE_ROLE_KEY", SUPABASE_KEY)) if not value]
    if BOT_MODE == "webhook" and (not PUBLIC_BASE_URL or not WEBHOOK_SECRET):
        missing.append("WEBHOOK_CONFIGURATION")
    if missing:
        raise HTTPException(status_code=503, detail={"ready":False,"missing":missing})
    result={"ready":True,"configuration_ready":True,"bot_mode":BOT_MODE,
            "live_signals":False,"automatic_execution":False}
    # Deep mode performs real outbound checks; default readiness remains cheap.
    if request.query_params.get("deep", "false").lower() in {"1", "true", "yes"}:
        checks={}
        try:
            response=await store.http.get("/users",params={"select":"telegram_id","limit":"1"},timeout=5)
            response.raise_for_status(); checks["supabase"]="ok"
        except Exception as exc:
            checks["supabase"]="failed"; log.warning("Deep readiness Supabase check failed: %s",redact_secrets(exc))
        try:
            await asyncio.wait_for(bot.get_me(),timeout=5); checks["telegram"]="ok"
        except Exception as exc:
            checks["telegram"]="failed"; log.warning("Deep readiness Telegram check failed: %s",redact_secrets(exc))
        if HISTORICAL_ARCHIVE_ENABLED:
            try:
                checks["historical_archive_bucket"]="ok" if await asyncio.wait_for(history_archive.check_bucket(),timeout=5) else "missing"
            except Exception as exc:
                checks["historical_archive_bucket"]="failed"
                log.warning("Deep readiness archive check failed: %s",redact_secrets(exc))
        result["dependencies"]=checks
        result["ready"]=all(value=="ok" for value in checks.values())
        if not result["ready"]:
            raise HTTPException(status_code=503,detail=result)
    return result

@app.get("/system/policy")
async def policy():
    return {"spot":"ordinary_unleveraged_only","spot_margin":"prohibited",
            "spot_borrowing":"prohibited","futures":"all_types_permitted",
            "interest_bearing_loan_products":"prohibited",
            "futures_funding_rate":"permitted_not_automatically_classified_as_interest_loan",
            "live_signal_publication":False,"automatic_order_execution":False}

@app.get("/adsgram/reward")
async def adsgram_reward(userid:int, secret:str):
    # AdsGram server-side Reward URL callback. The shared secret is configured
    # in the provider dashboard URL and must never be exposed in bot messages.
    if not ADSGRAM_REWARD_SECRET or not hmac.compare_digest(secret.encode("utf-8"), ADSGRAM_REWARD_SECRET.encode("utf-8")):
        raise HTTPException(status_code=403,detail="Invalid reward callback secret")
    try:
        result=await store.rpc("claim_adsgram_reward",{"p_telegram_id":userid,"p_points":ADSGRAM_REWARD_POINTS,"p_daily_limit":ADSGRAM_DAILY_LIMIT})
        if result.get("ok"):
            await bot.send_message(userid,f"تم تأكيد مشاهدة الإعلان من AdsGram. أضيفت {ADSGRAM_REWARD_POINTS} نقاط.")
        return result
    except Exception:
        log.exception("AdsGram reward callback failed")
        raise HTTPException(status_code=500,detail="Reward processing failed")

@app.post(WEBHOOK_PATH)
async def telegram_webhook(request:Request,
    x_telegram_bot_api_secret_token:str|None=Header(default=None)):
    if not WEBHOOK_SECRET or not x_telegram_bot_api_secret_token or not hmac.compare_digest(x_telegram_bot_api_secret_token.encode("utf-8"), WEBHOOK_SECRET.encode("utf-8")):
        raise HTTPException(status_code=403,detail="Invalid webhook secret")
    try:
        update=Update.model_validate(await request.json(),context={"bot":bot})
        await dp.feed_update(bot,update)
    except Exception:
        log.exception("Webhook update failed"); raise HTTPException(status_code=400,detail="Invalid update")
    return {"ok":True}
