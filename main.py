from __future__ import annotations
import copy
import math
from dataclasses import dataclass
from datetime import datetime, time as _datetime_time
from math import log, sqrt
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import hashlib
import calendar
import json
import os
import re
import time
from pathlib import Path
from typing import Any
from datetime import datetime
from statistics import mean
import gzip
from datetime import datetime, timezone, timedelta, date
from typing import Any, Iterable
from urllib.parse import quote
import httpx
import aiohttp
import os, logging, math, html, asyncio, uuid, json, re, time, threading, hmac
from contextlib import asynccontextmanager
import ccxt.async_support as ccxt
from aiogram import Bot, Dispatcher, F
from aiogram.dispatcher.middlewares.base import BaseMiddleware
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
        # Linear stablecoin/USD-settled futures only; inverse contracts are excluded.
        settle=str(market.get("settle") or market.get("quote") or "").upper()
        if market.get("inverse") is True or market.get("linear") is False or settle not in {"USDT","USDC","USD"}:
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
                              quote_volume_usdt, min_agreement=2,
                              min_relative_volume=1.0, max_spread_pct=0.20,
                              min_quote_volume_usdt=100000,
                              min_confluence_score=65):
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
    "rewards", "campaigns", "marketing", "game",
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
    # Daily game rounds are time-bound: do not defer the 08:00 open/settlement
    # notice beyond the 07:59 cutoff. Users can disable the game category.
    if category == "game":
        return DeliveryDecision(True, "time_sensitive_game")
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

SUPPORTED_EXCHANGES = {"binance", "coinbase", "okx", "bybit", "kraken", "bitget", "gate", "mexc", "kucoin", "cryptocom"}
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
        'signals_status': 'الماسح الآلي يعمل على فحص الأسواق وإرسال المرشحات البحثية المطابقة لتفضيلاتك. هذه ليست توصيات تداول حية ولا توجد احتمالات نجاح معايرة بعد.',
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
        'signals_status': 'The automatic scanner checks configured markets and distributes matching research candidates. These are not live trading recommendations; calibrated probabilities are not yet available.',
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
        'signals_status': 'स्वचालित स्कैनर बाजारों की जाँच करता है और आपकी प्राथमिकताओं से मेल खाने वाले शोध उम्मीदवार भेजता है। ये लाइव ट्रेडिंग सुझाव नहीं हैं।',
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
  "help": "الأوامر الأساسية:\n/price BTC/USDT binance spot\n/scan BTC/USDT binance spot 1h\n/backtest BTC/USDT binance spot 1h\n/walkforward BTC/USDT binance spot 1h\n/signal_stats\n/signal_history\n/calibration_status\n/predict_price 105000\n/language\n/membership\n/buy vip\n/points\n/referrals\n/overview\n/coins",
  "scan_usage": "الاستخدام: /scan BTC/USDT binance spot 1h\nأو /scan BTC/USDT bybit futures 4h\nالأطر: 15m, 1h, 4h, 1d, 1w",
  "scan_progress": "جارٍ فحص الشموع والمؤشرات والسيولة...",
  "scan_wait": "انتظر 20 ثانية قبل إجراء فحص آخر.",
  "scan_title": "مرشح SHADOW — ليس توصية حية",
  "scan_probability": "غير متاحة — غير معايرة",
  "scan_notice": "هذه نتيجة تجريبية في SHADOW وليست توصية تداول. لا يوجد احتمال نجاح معاير.",
  "admin_only": "هذه الوظيفة للإدارة فقط.",
  "last_price": "السعر الحالي", "change_24h": "التغير خلال 24 ساعة", "volume_24h": "حجم التداول خلال 24 ساعة", "updated_at": "آخر تحديث",
  "choose_coin": "اختر العملة:", "choose_exchange": "اختر المنصة:", "market_error": "بيانات السوق غير متاحة مؤقتاً.",
  "prefs_title": "تخصيص الإشارات", "coin_mode": "نمط العملات", "markets": "الأسواق", "styles": "أنماط الإشارات", "coin_management": "إدارة العملات",
  "saved_short": "تم الحفظ.", "settings_notifications": "الإشعارات", "settings_signals": "تخصيص الإشارات", "settings_language": "اللغة",
  "game_wait": "ستفتح لعبة توقع BTC اليومية تلقائياً الساعة 7:55 صباحاً بتوقيت نيويورك.", "game_title": "توقع BTC اليومي",
  "game_reference": "السعر المستهدف المثبت من OKX Spot", "game_closes": "إغلاق التوقع", "game_instructions": "اختر هل سيكون السعر فوق المستوى المستهدف المثبت أم تحته، أو أرسل /predict_price متبوعاً بالسعر الدقيق.", "game_error": "تعذر تحميل الجولة حالياً. حاول لاحقاً.",
  "signal_auto_title": "VANTEX — إشارة بحثية آلية (SHADOW)", "signal_coin": "العملة", "signal_market": "السوق", "signal_exchange": "المنصة", "signal_timeframe": "الإطار الزمني", "signal_direction": "الاتجاه البحثي", "signal_reference": "السعر المرجعي", "signal_confluence": "درجة توافق الاستراتيجيات", "signal_shadow_note": "نتيجة بحثية SHADOW وليست توصية حية؛ الدرجة ليست احتمال نجاح.",
    "mycoins_usage": "الاستخدام: /mycoins all | /mycoins only BTC,ETH | /mycoins mute DOGE", "mycoins_mode_error": "اختر all أو only أو mute.", "mycoins_symbols_required": "أدخل رموز العملات مفصولة بفواصل، مثل /mycoins only BTC,ETH", "mycoins_invalid": "قائمة العملات غير صحيحة.", "mycoins_saved": "تم حفظ تفضيلات العملات.", "pref_keep_market": "يجب إبقاء سوق واحد على الأقل مفعلاً.", "pref_keep_style": "يجب إبقاء نمط إشارة واحد على الأقل مفعلاً.", "pref_invalid": "إعداد غير صالح.", "prediction_usage": "الاستخدام: /predict_price 105000", "prediction_positive": "يجب أن يكون السعر رقماً موجباً.", "prediction_no_round": "لا توجد جولة مفتوحة حالياً.", "prediction_saved": "تم حفظ آخر توقع لك.", "prediction_exact_saved": "تم حفظ توقع السعر الدقيق. آخر توقع سعر ترسله هو المعتمد.", "prediction_failed": "تعذر حفظ التوقع.",
  'notification_title': 'تفضيلات الإشعارات', 'critical_notifications': 'إشعارات الدفع والحساب المهمة لا يمكن كتمها.', 'timezone': 'المنطقة الزمنية', 'quiet_hours': 'ساعات الهدوء', 'on': 'مفعل', 'off': 'متوقف', 'updated': 'تم التحديث', 'unknown_category': 'فئة إشعارات غير معروفة.', 'plans_free': 'مجاني', 'telegram_stars': 'نجوم تيليجرام', 'buy': 'للشراء', 'points_balance': 'رصيد النقاط', 'points_title': 'اللقب',
  'notification_signals': 'الإشارات',
  'notification_entry': 'الدخول',
  'notification_entry_expiring': 'انتهاء نافذة الدخول',
  'notification_take_profit': 'جني الأرباح',
  'notification_stop_loss': 'وقف الخسارة',
  'notification_results': 'النتائج',
  'notification_price_alerts': 'تنبيهات الأسعار',
  'notification_market_overview': 'ملخص السوق',
  'notification_news': 'الأخبار',
  'notification_funding_rate': 'معدل التمويل',
  'notification_open_interest': 'الفائدة المفتوحة',
  'notification_rewards': 'المكافآت',
  'notification_campaigns': 'الحملات',
  'notification_marketing': 'التسويق',
  'notification_game': 'لعبة التوقع اليومي',
  "game_open_message": "<b>توقع اليوم — BTC / OKX Spot</b>\nالسعر المستهدف المثبت: <code>{price:,.8g} USDT</code>\nغداً الساعة 8:00 صباحاً بتوقيت نيويورك: هل سيكون سعر BTC فوق هذا السعر أم تحته؟\n🟢 فوق السعر المحدد / 🔴 تحت السعر المحدد\nللسعر الدقيق أرسل: <code>/predict_price 105000</code>\nيمكن تحديث توقعك حتى 7:59 صباحاً؛ آخر توقع هو المعتمد.",
  "game_result_title": "نتيجة توقع BTC", "reference_price": "السعر المرجعي", "final_price": "السعر النهائي", "result": "النتيجة", "your_prediction": "توقعك", "not_selected": "لم تختر", "direction_points": "نقاط الاتجاه", "exact_reward": "مكافأة السعر الدقيق", "your_balance": "رصيدك", "exact_king": "🏆 لقب ملك التوقع!", "very_close": "قريب جداً", "close_prediction": "توقع قريب", "encouragement": "مكافأة تشجيعية", "price_difference": "فرق السعر",
  "game_summary": "<b>نتيجة توقع BTC اليومي</b>\nالسعر السابق: <code>{baseline:,.8g}</code>\nالسعر عند 8:00: <code>{price:,.8g}</code>\nالنتيجة: <b>{outcome}</b>",
 },
 "en": {
  "registration_failed": "Could not save your account right now. Please try again later.",
  "help": "Core commands:\n/price BTC/USDT binance spot\n/scan BTC/USDT binance spot 1h\n/backtest BTC/USDT binance spot 1h\n/walkforward BTC/USDT binance spot 1h\n/signal_stats\n/signal_history\n/calibration_status\n/predict_price 105000\n/language\n/membership\n/buy vip\n/points\n/referrals\n/overview\n/coins",
  "scan_usage": "Usage: /scan BTC/USDT binance spot 1h\nor /scan BTC/USDT bybit futures 4h\nTimeframes: 15m, 1h, 4h, 1d, 1w",
  "scan_progress": "Checking candles, indicators and liquidity...",
  "scan_wait": "Please wait 20 seconds before scanning again.",
  "scan_title": "SHADOW CANDIDATE — NOT A LIVE RECOMMENDATION",
  "scan_probability": "Unavailable — not calibrated",
  "scan_notice": "This is an experimental SHADOW result, not a trading recommendation. No calibrated success probability is available.",
  "admin_only": "Admin only.",
  "last_price": "Last price", "change_24h": "24h change", "volume_24h": "24h quote volume", "updated_at": "Last updated",
  "choose_coin": "Choose a coin:", "choose_exchange": "Choose an exchange:", "market_error": "Market data is temporarily unavailable.",
  "prefs_title": "Signal preferences", "coin_mode": "Coin mode", "markets": "Markets", "styles": "Signal styles", "coin_management": "Coin management",
  "saved_short": "Saved.", "settings_notifications": "Notifications", "settings_signals": "Signal preferences", "settings_language": "Language",
  "game_wait": "The daily BTC prediction game opens automatically at 7:55 AM New York time.", "game_title": "Daily BTC prediction",
  "game_reference": "Binance Spot reference price", "game_closes": "Prediction closes", "game_instructions": "Choose a direction or send /predict_price followed by your exact price.", "game_error": "Could not load the round. Please try again later.",
  "signal_auto_title": "VANTEX — Automatic research signal (SHADOW)", "signal_coin": "Coin", "signal_market": "Market", "signal_exchange": "Exchange", "signal_timeframe": "Timeframe", "signal_direction": "Research direction", "signal_reference": "Reference price", "signal_confluence": "Strategy confluence score", "signal_shadow_note": "SHADOW research result, not a live recommendation; the score is not a success probability.",
    "mycoins_usage": "Usage: /mycoins all | /mycoins only BTC,ETH | /mycoins mute DOGE", "mycoins_mode_error": "Choose all, only or mute.", "mycoins_symbols_required": "Provide comma-separated symbols, e.g. /mycoins only BTC,ETH", "mycoins_invalid": "Invalid coin list.", "mycoins_saved": "Coin preferences saved.", "pref_keep_market": "At least one market must remain enabled.", "pref_keep_style": "At least one signal style must remain enabled.", "pref_invalid": "Invalid preference.", "prediction_usage": "Usage: /predict_price 105000", "prediction_positive": "Price must be a positive number.", "prediction_no_round": "There is no open prediction round.", "prediction_saved": "Your latest prediction was saved.", "prediction_exact_saved": "Exact-price prediction saved. Your latest submitted exact price is used.", "prediction_failed": "Could not save the prediction.",
  'notification_title': 'Notification preferences', 'critical_notifications': 'Critical payment and account notifications cannot be muted.', 'timezone': 'Timezone', 'quiet_hours': 'Quiet hours', 'on': 'ON', 'off': 'OFF', 'updated': 'Updated', 'unknown_category': 'Unknown notification category.', 'plans_free': 'Free', 'telegram_stars': 'Telegram Stars', 'buy': 'Buy', 'points_balance': 'Points balance', 'points_title': 'Title',
  'notification_signals': 'Signals',
  'notification_entry': 'Entry',
  'notification_entry_expiring': 'Entry window ending',
  'notification_take_profit': 'Take profit',
  'notification_stop_loss': 'Stop loss',
  'notification_results': 'Results',
  'notification_price_alerts': 'Price alerts',
  'notification_market_overview': 'Market overview',
  'notification_news': 'News',
  'notification_funding_rate': 'Funding rate',
  'notification_open_interest': 'Open interest',
  'notification_rewards': 'Rewards',
  'notification_campaigns': 'Campaigns',
  'notification_marketing': 'Marketing',
  'notification_game': 'Daily prediction game',
  "game_open_message": "<b>Today's prediction — BTC / OKX Spot</b>\nFixed target price: <code>{price:,.8g} USDT</code>\nTomorrow at 8:00 AM New York time, will BTC be above or below this exact target?\n🟢 ABOVE target / 🔴 BELOW target\nFor an exact price, send: <code>/predict_price 105000</code>\nYou can update your prediction until 7:59 AM; the latest one counts.",
  "game_result_title": "BTC prediction result", "reference_price": "Reference price", "final_price": "Final price", "result": "Result", "your_prediction": "Your prediction", "not_selected": "Not selected", "direction_points": "Direction points", "exact_reward": "Exact-price reward", "your_balance": "Your balance", "exact_king": "🏆 Title: Prediction King!", "very_close": "Very close", "close_prediction": "Close prediction", "encouragement": "Encouragement reward", "price_difference": "Price difference",
  "game_summary": "<b>Daily BTC prediction result</b>\nPrevious price: <code>{baseline:,.8g}</code>\nPrice at 8:00: <code>{price:,.8g}</code>\nResult: <b>{outcome}</b>",
 },
 "hi": {
  "registration_failed": "अभी आपका खाता सहेजा नहीं जा सका। कृपया बाद में प्रयास करें।",
  "help": "मुख्य कमांड:\n/price BTC/USDT binance spot\n/scan BTC/USDT binance spot 1h\n/backtest BTC/USDT binance spot 1h\n/walkforward BTC/USDT binance spot 1h\n/signal_stats\n/signal_history\n/calibration_status\n/predict_price 105000\n/language\n/membership\n/buy vip\n/points\n/referrals\n/overview\n/coins",
  "scan_usage": "उपयोग: /scan BTC/USDT binance spot 1h\nया /scan BTC/USDT bybit futures 4h\nसमय-अवधि: 15m, 1h, 4h, 1d, 1w",
  "scan_progress": "कैंडल, संकेतक और लिक्विडिटी की जाँच हो रही है...",
  "scan_wait": "दोबारा स्कैन करने से पहले 20 सेकंड प्रतीक्षा करें।",
  "scan_title": "SHADOW उम्मीदवार — लाइव सुझाव नहीं",
  "scan_probability": "उपलब्ध नहीं — कैलिब्रेट नहीं हुआ",
  "scan_notice": "यह प्रयोगात्मक SHADOW परिणाम है, ट्रेडिंग सुझाव नहीं। सफलता की कैलिब्रेटेड संभावना उपलब्ध नहीं है।",
  "admin_only": "केवल एडमिन।",
  "last_price": "अंतिम कीमत", "change_24h": "24 घंटे का बदलाव", "volume_24h": "24 घंटे का ट्रेडिंग वॉल्यूम", "updated_at": "अंतिम अपडेट",
  "choose_coin": "कॉइन चुनें:", "choose_exchange": "एक्सचेंज चुनें:", "market_error": "बाज़ार डेटा अभी उपलब्ध नहीं है।",
  "prefs_title": "सिग्नल प्राथमिकताएँ", "coin_mode": "कॉइन मोड", "markets": "बाज़ार", "styles": "सिग्नल शैली", "coin_management": "कॉइन प्रबंधन",
  "saved_short": "सहेजा गया।", "settings_notifications": "सूचनाएँ", "settings_signals": "सिग्नल प्राथमिकताएँ", "settings_language": "भाषा",
  "game_wait": "दैनिक BTC अनुमान गेम न्यूयॉर्क समयानुसार सुबह 7:55 बजे अपने आप खुलेगा।", "game_title": "दैनिक BTC अनुमान",
  "game_reference": "OKX Spot से तय लक्ष्य कीमत", "game_closes": "अनुमान बंद होगा", "game_instructions": "चुनें कि अंतिम कीमत तय लक्ष्य से ऊपर होगी या नीचे, या सटीक कीमत के साथ /predict_price भेजें।", "game_error": "राउंड लोड नहीं हो सका। कृपया बाद में प्रयास करें।",
  "signal_auto_title": "VANTEX — स्वचालित शोध सिग्नल (SHADOW)", "signal_coin": "कॉइन", "signal_market": "बाज़ार", "signal_exchange": "एक्सचेंज", "signal_timeframe": "समय-अवधि", "signal_direction": "शोध दिशा", "signal_reference": "संदर्भ कीमत", "signal_confluence": "रणनीति सहमति स्कोर", "signal_shadow_note": "SHADOW शोध परिणाम है, लाइव सुझाव नहीं; यह स्कोर सफलता की संभावना नहीं है।",
    "mycoins_usage": "उपयोग: /mycoins all | /mycoins only BTC,ETH | /mycoins mute DOGE", "mycoins_mode_error": "all, only या mute चुनें।", "mycoins_symbols_required": "कॉमा से अलग किए गए कॉइन प्रतीक दें, जैसे /mycoins only BTC,ETH", "mycoins_invalid": "कॉइन सूची अमान्य है।", "mycoins_saved": "कॉइन प्राथमिकताएँ सहेजी गईं।", "pref_keep_market": "कम से कम एक बाज़ार चालू रहना चाहिए।", "pref_keep_style": "कम से कम एक सिग्नल शैली चालू रहनी चाहिए।", "pref_invalid": "अमान्य प्राथमिकता।", "prediction_usage": "उपयोग: /predict_price 105000", "prediction_positive": "कीमत सकारात्मक संख्या होनी चाहिए।", "prediction_no_round": "कोई खुला अनुमान राउंड नहीं है।", "prediction_saved": "आपका नवीनतम अनुमान सहेजा गया।", "prediction_exact_saved": "सटीक कीमत का अनुमान सहेजा गया। नवीनतम भेजी गई कीमत मान्य होगी।", "prediction_failed": "अनुमान सहेजा नहीं जा सका।",
  'notification_title': 'सूचना प्राथमिकताएँ', 'critical_notifications': 'महत्वपूर्ण भुगतान और खाता सूचनाएँ म्यूट नहीं की जा सकतीं।', 'timezone': 'समय क्षेत्र', 'quiet_hours': 'शांत समय', 'on': 'चालू', 'off': 'बंद', 'updated': 'अपडेट किया गया', 'unknown_category': 'अज्ञात सूचना श्रेणी।', 'plans_free': 'मुफ़्त', 'telegram_stars': 'Telegram Stars', 'buy': 'खरीदें', 'points_balance': 'अंक बैलेंस', 'points_title': 'उपाधि',
  'notification_signals': 'सिग्नल',
  'notification_entry': 'एंट्री',
  'notification_entry_expiring': 'एंट्री विंडो समाप्त',
  'notification_take_profit': 'लाभ लक्ष्य',
  'notification_stop_loss': 'स्टॉप लॉस',
  'notification_results': 'परिणाम',
  'notification_price_alerts': 'कीमत अलर्ट',
  'notification_market_overview': 'बाज़ार सारांश',
  'notification_news': 'समाचार',
  'notification_funding_rate': 'फंडिंग दर',
  'notification_open_interest': 'ओपन इंटरेस्ट',
  'notification_rewards': 'रिवॉर्ड',
  'notification_campaigns': 'अभियान',
  'notification_marketing': 'मार्केटिंग',
  'notification_game': 'दैनिक अनुमान गेम',
  "game_open_message": "<b>आज का अनुमान — BTC / OKX Spot</b>\nतय लक्ष्य कीमत: <code>{price:,.8g} USDT</code>\nकल न्यूयॉर्क समय सुबह 8 बजे BTC इस कीमत से ऊपर होगा या नीचे?\n🟢 लक्ष्य से ऊपर / 🔴 लक्ष्य से नीचे\nसटीक कीमत के लिए भेजें: <code>/predict_price 105000</code>\nसुबह 7:59 तक अनुमान बदल सकते हैं; आखिरी अनुमान मान्य होगा।",
  "game_result_title": "BTC अनुमान परिणाम", "reference_price": "संदर्भ कीमत", "final_price": "अंतिम कीमत", "result": "परिणाम", "your_prediction": "आपका अनुमान", "not_selected": "चयन नहीं किया", "direction_points": "दिशा अंक", "exact_reward": "सटीक कीमत इनाम", "your_balance": "आपका बैलेंस", "exact_king": "🏆 उपाधि: अनुमान किंग!", "very_close": "बहुत करीब", "close_prediction": "करीबी अनुमान", "encouragement": "प्रोत्साहन इनाम", "price_difference": "कीमत का अंतर",
  "game_summary": "<b>दैनिक BTC अनुमान परिणाम</b>\nपिछली कीमत: <code>{baseline:,.8g}</code>\nसुबह 8 बजे कीमत: <code>{price:,.8g}</code>\nपरिणाम: <b>{outcome}</b>",
 }
}
for _lang, _values in _EXTRA.items():
    USER_TEXT[_lang].update(_values)



PHASE5_TEXT = {
 "ar": {
  "screening_buckets_title":"مجموعات درجة الفحص البحثي", "pref_quality":"أقل درجة فحص بحثي", "back_settings":"العودة إلى إعدادات الإشارات", "style_day":"يومي", "style_swing":"متوسط المدى", "style_long_term":"طويل المدى", "plans_free":"المجاني", "plans_vip":"VIP", "plans_vip_pro":"VIP Pro", "plans_intro":"اختر الاشتراك المناسب لك. لا يوجد تجديد تلقائي.",
  "period_daily":"يومي", "period_weekly":"أسبوعي", "period_monthly":"شهري", "period_yearly":"سنوي",
  "buy_stars":"شراء بنجوم Telegram", "redeem_points":"استبدال بالنقاط", "unavailable":"غير متاح حالياً",
  "subscription_active":"تم تفعيل اشتراكك بنجاح", "subscription_expiry":"ينتهي في", "subscription_tier":"نوع الاشتراك",
  "payment_failed":"تعذر تأكيد الدفع. لم يتم إنشاء اشتراك مكرر؛ تواصل مع الدعم إذا تم خصم النجوم.",
  "redeem_usage":"الاستخدام: /redeem vip daily|weekly|monthly أو /redeem vip_pro daily|weekly|monthly",
  "redeem_success":"تم تفعيل الاشتراك بالنقاط بنجاح", "insufficient_points":"رصيد نقاطك غير كافٍ لهذا الاشتراك.",
  "points_text":"رصيدك الحالي: {balance} نقطة.", "reward_menu":"مركز المكافآت", "ad_unavailable":"لا يوجد إعلان متاح الآن. حاول لاحقاً.",
  "ad_rewarded":"تم التحقق من إكمال الإعلان وإضافة {points} نقطة.", "ad_optin":"اضغط لطلب إعلان مكافأة. لن تُمنح النقاط إلا بعد تفعيل رابط المطالبة من AdsGram.",
  "channel_required":"للاستخدام، اشترك أولاً في القنوات التالية ثم اضغط «تحققت من الاشتراك».", "channel_reward_offer":"🎁 مكافأة الاشتراك: ستحصل على {points} نقطة بعد التحقق من اشتراكك في جميع القنوات المطلوبة. اجمع النقاط واستبدلها باشتراك VIP مجاني. تكلفة VIP الشهري الحالية: {cost} نقطة. تُمنح المكافأة مرة واحدة فقط.", "channel_reward_success":"تم التحقق من الاشتراك. النقاط المضافة الآن: {points}. رصيدك الحالي: {balance} نقطة.", "verify_channels":"تحققت من الاشتراك",
  "channels_ok":"تم التحقق من الاشتراك بالقنوات.", "channel_missing":"لم يكتمل الاشتراك في جميع القنوات المطلوبة.",
  "history_title":"سجل إشارات VANTEX — نتائج SHADOW المرصودة", "history_90":"درجة فحص 90+", "history_80":"درجة فحص 80–89", "history_70":"درجة فحص 70–79", "history_all":"كل الدرجات",
  "history_note":"الدرجة هنا درجة توافق/فحص بحثي وليست احتمال نجاح. النتائج محاكاة SHADOW وليست صفقات منفذة.",
  "history_empty":"لا توجد إشارات محسومة في هذه الفئة حتى الآن.", "scanner_title":"تشخيص ماسح الإشارات", "scanner_no_data":"لا توجد سجلات فحص بعد. تحقق من تشغيل الماسح وتطبيق ترحيل قاعدة البيانات.",
  "scanner_started":"بدأ الفحص", "scanner_created":"مرشح أُنشئ", "scanner_rejected":"رُفضت الفرصة وفق الفلاتر", "scanner_error":"خطأ في الفحص",
  "coin_choose":"اختر العملات التي تريد استقبال إشاراتها:", "coin_page":"صفحة العملات", "coin_selected":"محدد", "coin_not_selected":"غير محدد", "coin_mode_all":"كل العملات", "coin_mode_only":"المحددة فقط", "coin_mode_mute":"كتم المحددة",
  "game_preopen":"تجهيز جولة توقع BTC. سيُثبت السعر المستهدف من OKX Spot عند فتح التصويت الساعة 7:55 صباحاً بتوقيت نيويورك.",
  "game_baseline_locked":"<b>تم تثبيت السعر المستهدف لـ BTC عند {price} USDT من OKX Spot.</b> غداً الساعة 8:00 صباحاً بتوقيت نيويورك سنقارن السعر بهذا الرقم: اختر هل سيكون فوقه أم تحته. يستمر التصويت حتى 7:59 صباحاً غداً.",
  "admin_setting_saved":"تم حفظ الإعداد: {key} = {value}", "admin_live_blocked":"لا يمكن تفعيل LIVE حالياً: لا توجد احتمالات نجاح معايرة ونتائج خارج العينة مثبتة بعد. بقي النشر SHADOW لحماية المستخدمين.",
  "plans_custom_default":"اختر VIP أو VIP Pro، ثم حدد المدة. الأسعار والمزايا المعروضة قابلة للتعديل من الإدارة.",
  "daily":"يومي", "weekly":"أسبوعي", "monthly":"شهري", "yearly":"سنوي", "spot":"Spot", "futures":"Futures",
  "join_channel":"الاشتراك في القناة", "ads_disabled":"خدمة الإعلانات غير مهيأة بعد. يلزم إضافة بيانات AdsGram في Nodaroo.", "ad_pending":"لديك إعلان سابق لم تُكمل المطالبة بمكافأته بعد. استخدم رابط المطالبة أولاً.",
  "choose_exchange":"اختر منصة التداول والسوق", "volume_estimated":"حجم تداول تقديري", "redeem_failed":"تعذر استبدال النقاط:", "payment_invalid":"تعذر التحقق من طلب الدفع. أنشئ فاتورة جديدة.", "weekly_leaderboard_title":"الترتيب الأسبوعي — النقاط المكتسبة هذا الأسبوع", "weekly_points_label":"نقطة", "participant":"مشارك {rank}", "ad_reward_not_configured":"مكافأة الإعلان لم يحددها الأدمن بعد. حاول لاحقاً.", "ad_reward_rate":"مكافأة الإعلان المكتمل: {points} نقطة", "referral_reward_rate":"مكافأة الإحالة: {points} نقطة عند التسجيل، ومكافأة اللعب الأولى: {game_points} نقطة.",
  "profile_complete":"اكتمل إعداد ملفك الشخصي. يمكنك تغيير اللغة والإشعارات والاشتراك من الإعدادات.", "checkin_already":"سجلت حضورك اليوم بالفعل.", "checkin_success":"تم تسجيل حضورك. أيام النشاط: 3 أيام={d3}، 7 أيام={d7}، 30 يوماً={d30}. النقاط المضافة: {points}.", "referral_link":"رابط الإحالة الخاص بك", "referral_count":"عدد المسجلين عبرك: {count}",
  'checkin_error': 'تعذر تسجيل النشاط:', 'coins_list_title': 'العملات المدعومة (تدار من الأدمن)', 'coins_count': 'المفعّل: {enabled}/{total}', 'overview_usage': 'الاستخدام: /overview <exchange_id>', 'overview_title': 'ملخص السوق — {exchange} Spot', 'overview_note': 'لقطة للسوق فقط وليست إشارة تداول.', 'overview_empty': 'لا تتوفر بيانات السوق الآن.', 'alert_usage': 'الاستخدام: /alert binance spot BTC/USDT 50000 above', 'alert_limit': 'وصلت إلى الحد الأقصى للتنبيهات النشطة في خطتك ({limit}).', 'alert_symbol': 'صيغة العملة يجب أن تكون مثل BTC/USDT.', 'alert_spot': 'سوق Spot يدعم الأزواج الفورية العادية غير المرفوعة فقط.', 'alert_price': 'يجب أن يكون السعر أكبر من صفر.', 'alert_saved': 'تم حفظ تنبيه السعر.', 'alert_failed': 'تعذر إنشاء التنبيه:', 'alerts_title': 'التنبيهات النشطة', 'alerts_empty': 'لا توجد تنبيهات نشطة.', 'holding_asset': 'اكتب رمزاً مثل BTC.', 'holding_positive': 'الكمية وسعر الدخول يجب أن يكونا أكبر من صفر.', 'holding_saved': 'تم حفظ الأصل. قيم المحفظة إرشادية ولا تتم مزامنتها مع منصة التداول.', 'holding_removed': 'تم حذف الأصل.', 'holding_failed': 'تعذر حفظ الأصل:', 'portfolio_title': 'المحفظة اليدوية — أسعار Spot فقط', 'portfolio_empty': 'المحفظة فارغة. أضف أصلاً عبر /holding add BTC 0.01 60000', 'portfolio_value': 'قيمة الأصول المسعّرة', 'portfolio_pnl': 'الربح/الخسارة غير المحققة', 'portfolio_note': 'الأسعار من {exchange}؛ لا يوجد ربط بحساب التداول.', 'portfolio_usage': 'الاستخدام: /portfolio <exchange_id>', 'timezone_usage': 'الاستخدام: /timezone Africa/Khartoum\nاستخدم اسم منطقة زمنية IANA مثل Europe/London أو Asia/Kolkata.', 'timezone_saved': 'تم حفظ المنطقة الزمنية: {zone}', 'timezone_invalid': 'منطقة زمنية غير معروفة. استخدم اسماً صحيحاً من IANA.', 'timezone_failed': 'تعذر حفظ المنطقة الزمنية:', 'quiet_usage': 'الاستخدام: /quiet 22:00 07:00 أو /quiet off', 'quiet_saved': 'تم تحديث ساعات الهدوء. ستظل إشعارات الحساب والمدفوعات المهمة مفعّلة.', 'quiet_invalid': 'ساعات هدوء غير صحيحة:', 'notification_help': '/quiet 22:00 07:00 | /quiet off | /timezone Africa/Khartoum', 'exchanges_none': 'لم تتم إضافة روابط منصات موصى بها بعد.', 'exchanges_title': 'المنصات الموصى بها (قد تنطبق علاقات تجارية).', 'visit': 'زيارة المنصة', 'link_unavailable': 'الرابط غير متاح', 'unavailable_short': 'غير متاح الآن', 
  'admin_only': 'هذا الأمر مخصص للأدمن فقط.', 'invalid_action': 'إجراء غير صالح.', 'admin_update_failed': 'تعذر تحديث الإعداد.', 'admin_invalid_period': 'فترة التقرير غير صالحة.', 'admin_unknown_section': 'قسم غير معروف.', 'setting_usage': 'الاستخدام: /set <اسم_الإعداد> <القيمة>', 'setting_saved': 'تم حفظ الإعداد {key}: {value}', 'setting_rejected': 'رُفض الإعداد:', 'affiliate_add_usage': 'الاستخدام: /affiliate_add exchange_name https://url description', 'affiliate_saved': 'تم حفظ رابط المنصة.', 'affiliate_save_failed': 'تعذر حفظ الرابط:', 'affiliate_remove_usage': 'الاستخدام: /affiliate_remove exchange_name', 'affiliate_removed': 'تم تعطيل رابط المنصة مع الاحتفاظ بسجل النقرات.', 'affiliate_remove_failed': 'تعذر تعطيل الرابط:', 'performance_wait': 'انتظر قليلاً قبل تحديث مركز الأداء.', 'signal_report_usage': 'الاستخدام: /signal_report day|week|month', 'signal_stats_unavailable': 'إحصاءات الإشارات غير متاحة. نفّذ VANTEX_database.sql:', 'calibration_wait': 'انتظر قليلاً قبل طلب حالة المعايرة مرة أخرى.', 'calibration_unavailable': 'بيانات المعايرة غير متاحة. تحقق من ترحيل قاعدة البيانات:', 'backtest_wait': 'انتظر 60 ثانية قبل بدء اختبار آخر.', 'backtest_usage': 'الاستخدام: /backtest BTC/USDT binance spot 1h\nالأطر: 15m, 1h, 4h, 1d, 1w', 'backtest_unsupported': 'المنصة أو السوق أو الإطار الزمني غير مدعوم.', 'backtest_running': 'جارٍ جلب الشموع التاريخية وتنفيذ اختبار زمني خارج العينة...', 'walkforward_wait': 'انتظر 180 ثانية قبل اختبار Walk-Forward آخر.', 'walkforward_usage': 'الاستخدام: /walkforward BTC/USDT binance spot 1h\nيتطلب 600 شمعة على الأقل؛ النتائج بحث SHADOW فقط.', 'walkforward_unsupported': 'المنصة أو السوق أو الإطار الزمني غير مدعوم.', 'walkforward_running': 'جارٍ جلب الشموع وتنفيذ تقييم Walk-Forward متحرك...', 'payment_support': 'دعم الدفع: أرسل معرّف عملية Telegram Stars ووصفاً مختصراً للأدمن. لا ترسل رمز البوت أو كلمات المرور.', 'refund_usage': 'الاستخدام: /refund <telegram_payment_charge_id>', 'refund_success': 'تم طلب الاسترداد بنجاح وإلغاء الاشتراك المرتبط.', 'refund_failed': 'فشل الاسترداد:', 'coin_toggle_usage': 'الاستخدام: /coin_toggle BTC on|off', 'coin_update_failed': 'تعذر تحديث العملة:', 'coin_market_usage': 'الاستخدام: /coin_market BTC spot on|off', 'coin_market_failed': 'تعذر تحديث السوق:', 'coin_add_usage': 'الاستخدام: /coin_add SYMBOL', 'coin_add_failed': 'تعذر إضافة العملة:', 'coin_remove_usage': 'الاستخدام: /coin_remove SYMBOL', 'coin_remove_failed': 'تعذر حذف العملة:', 'asset_removed': 'تم حذف العملة من القائمة.', 
 },
 "en": {
  "screening_buckets_title":"Research screening-score buckets", "pref_quality":"Minimum research score", "back_settings":"Back to signal settings", "style_day":"Day", "style_swing":"Swing", "style_long_term":"Long-term", "plans_free":"Free", "plans_vip":"VIP", "plans_vip_pro":"VIP Pro", "plans_intro":"Choose the subscription that suits you. No automatic renewal.",
  "period_daily":"Daily", "period_weekly":"Weekly", "period_monthly":"Monthly", "period_yearly":"Yearly",
  "buy_stars":"Buy with Telegram Stars", "redeem_points":"Redeem with points", "unavailable":"Currently unavailable",
  "subscription_active":"Your subscription has been activated", "subscription_expiry":"Expires at", "subscription_tier":"Plan",
  "payment_failed":"Payment confirmation failed. No duplicate subscription was created; contact support if Stars were charged.",
  "redeem_usage":"Usage: /redeem vip daily|weekly|monthly or /redeem vip_pro daily|weekly|monthly",
  "redeem_success":"Your points subscription is now active", "insufficient_points":"You do not have enough points for this plan.",
  "points_text":"Your current balance: {balance} points.", "reward_menu":"Rewards Center", "ad_unavailable":"No ad is available right now. Please try again later.",
  "ad_rewarded":"AdsGram confirmed completion. {points} points were added.", "ad_optin":"Tap to request a rewarded ad. Points are granted only after AdsGram activates the reward-claim link.",
  "channel_required":"Join the channels below, then tap “I joined” to verify.", "channel_reward_offer":"🎁 Channel reward: receive {points} points after your membership in every required channel is verified. Collect points and redeem them for free VIP. Current monthly VIP redemption cost: {cost} points. This reward is granted once only.", "channel_reward_success":"Channel membership verified. Points added now: {points}. Current balance: {balance} points.", "verify_channels":"I joined",
  "channels_ok":"Your channel memberships have been verified.", "channel_missing":"You have not joined all required channels yet.",
  "history_title":"VANTEX Signal History — observed SHADOW results", "history_90":"Screening score 90+", "history_80":"Screening score 80–89", "history_70":"Screening score 70–79", "history_all":"All scores",
  "history_note":"This is a research confluence/screening score, not a success probability. Results are SHADOW simulations, not executed trades.",
  "history_empty":"No resolved signals in this category yet.", "scanner_title":"Signal Scanner Diagnostics", "scanner_no_data":"No scan records yet. Check that the scanner is enabled and the database migration was applied.",
  "scanner_started":"Scan started", "scanner_created":"Candidate created", "scanner_rejected":"Opportunity rejected by filters", "scanner_error":"Scan error",
  "coin_choose":"Choose the coins whose signals you want to receive:", "coin_page":"Coin page", "coin_selected":"Selected", "coin_not_selected":"Not selected", "coin_mode_all":"All coins", "coin_mode_only":"Selected only", "coin_mode_mute":"Mute selected",
  "game_preopen":"Preparing the BTC prediction round. The OKX Spot target price will be fixed when voting opens at 7:55 AM New York time.",
  "game_baseline_locked":"<b>BTC target price fixed at {price} USDT from OKX Spot.</b> Tomorrow at 8:00 AM New York time, the price will be compared with this exact threshold. Choose ABOVE or BELOW. Voting closes at 7:59 AM tomorrow.",
  "admin_setting_saved":"Saved setting: {key} = {value}", "admin_live_blocked":"LIVE cannot be enabled yet: calibrated success probabilities and verified out-of-sample results are not available. SHADOW remains active to protect users.",
  "plans_custom_default":"Choose VIP or VIP Pro, then select a duration. Prices and benefits are configurable by the admin.",
  "daily":"Daily", "weekly":"Weekly", "monthly":"Monthly", "yearly":"Yearly", "spot":"Spot", "futures":"Futures",
  "join_channel":"Join channel", "ads_disabled":"Ads are not configured yet. Add the AdsGram settings in Nodaroo.", "ad_pending":"You have an unfinished rewarded ad. Use its claim-reward link first.",
  "choose_exchange":"Choose an exchange and market", "volume_estimated":"Estimated quote volume", "redeem_failed":"Point redemption failed:", "payment_invalid":"Payment request could not be validated. Create a new invoice.", "weekly_leaderboard_title":"Weekly leaderboard — points earned this week", "weekly_points_label":"points", "participant":"Participant {rank}", "ad_reward_not_configured":"The admin has not configured rewarded-ad points yet. Please try later.", "ad_reward_rate":"Reward for a completed ad: {points} points", "referral_reward_rate":"Referral reward: {points} points on signup; first-game reward: {game_points} points.",
  "profile_complete":"Profile setup is complete. Manage language, notifications and membership in Settings.", "checkin_already":"You have already checked in today.", "checkin_success":"Check-in recorded. Activity: 3 days={d3}, 7 days={d7}, 30 days={d30}. Points added: {points}.", "referral_link":"Your referral link", "referral_count":"Registered referrals: {count}",
  'checkin_error': 'Could not record activity:', 'coins_list_title': 'Supported assets (admin-controlled)', 'coins_count': 'Enabled: {enabled}/{total}', 'overview_usage': 'Usage: /overview <exchange_id>', 'overview_title': 'Market overview — {exchange} Spot', 'overview_note': 'Market snapshot only; not a trading signal.', 'overview_empty': 'No market data available right now.', 'alert_usage': 'Usage: /alert binance spot BTC/USDT 50000 above', 'alert_limit': "Your plan's active alert limit has been reached ({limit}).", 'alert_symbol': 'Symbol must look like BTC/USDT.', 'alert_spot': 'Spot supports ordinary unleveraged pairs only.', 'alert_price': 'Price must be greater than zero.', 'alert_saved': 'Price alert saved.', 'alert_failed': 'Alert rejected:', 'alerts_title': 'Active alerts', 'alerts_empty': 'No active alerts.', 'holding_asset': 'Asset must be a ticker such as BTC.', 'holding_positive': 'Quantity and entry price must be positive.', 'holding_saved': 'Holding saved. Portfolio values are informational and are not exchange-synced.', 'holding_removed': 'Holding removed.', 'holding_failed': 'Holding rejected:', 'portfolio_title': 'Manual portfolio — Spot prices only', 'portfolio_empty': 'Portfolio is empty. Add a holding with /holding add BTC 0.01 60000', 'portfolio_value': 'Priced holdings value', 'portfolio_pnl': 'Unrealized P/L', 'portfolio_note': 'Prices from {exchange}; no exchange account is connected.', 'portfolio_usage': 'Usage: /portfolio <exchange_id>', 'timezone_usage': 'Usage: /timezone Africa/Khartoum\nUse an IANA timezone such as Europe/London or Asia/Kolkata.', 'timezone_saved': 'Timezone saved: {zone}', 'timezone_invalid': 'Unknown timezone. Use a valid IANA timezone name.', 'timezone_failed': 'Could not save timezone:', 'quiet_usage': 'Usage: /quiet 22:00 07:00 or /quiet off', 'quiet_saved': 'Quiet hours updated. Critical account and payment notifications remain enabled.', 'quiet_invalid': 'Invalid quiet hours:', 'notification_help': '/quiet 22:00 07:00 | /quiet off | /timezone Africa/Khartoum', 'exchanges_none': 'No recommended exchange links are configured yet.', 'exchanges_title': 'Recommended exchanges (commercial relationships may apply).', 'visit': 'Visit exchange', 'link_unavailable': 'Link unavailable', 'unavailable_short': 'Unavailable', 
  'admin_only': 'This command is restricted to the bot owner.', 'invalid_action': 'Invalid action.', 'admin_update_failed': 'Could not update the setting.', 'admin_invalid_period': 'Invalid report period.', 'admin_unknown_section': 'Unknown admin section.', 'setting_usage': 'Usage: /set <allowed_key> <value>', 'setting_saved': 'Saved setting {key}: {value}', 'setting_rejected': 'Setting rejected:', 'affiliate_add_usage': 'Usage: /affiliate_add exchange_name https://url description', 'affiliate_saved': 'Exchange link saved.', 'affiliate_save_failed': 'Could not save link:', 'affiliate_remove_usage': 'Usage: /affiliate_remove exchange_name', 'affiliate_removed': 'Exchange link disabled; historical click records were preserved.', 'affiliate_remove_failed': 'Could not disable link:', 'performance_wait': 'Please wait before refreshing the performance center.', 'signal_report_usage': 'Usage: /signal_report day|week|month', 'signal_stats_unavailable': 'Signal statistics are unavailable. Run VANTEX_database.sql:', 'calibration_wait': 'Please wait before requesting calibration status again.', 'calibration_unavailable': 'Calibration data is unavailable. Check the database migration:', 'backtest_wait': 'Please wait 60 seconds before starting another backtest.', 'backtest_usage': 'Usage: /backtest BTC/USDT binance spot 1h\nTimeframes: 15m, 1h, 4h, 1d, 1w', 'backtest_unsupported': 'Unsupported exchange, market or timeframe.', 'backtest_running': 'Fetching historical candles and running chronological out-of-sample test...', 'walkforward_wait': 'Please wait 180 seconds before another walk-forward test.', 'walkforward_usage': 'Usage: /walkforward BTC/USDT binance spot 1h\nRequires at least 600 candles; results remain SHADOW research only.', 'walkforward_unsupported': 'Unsupported exchange, market or timeframe.', 'walkforward_running': 'Fetching candles and running rolling walk-forward evaluation...', 'payment_support': 'Payment support: send your Telegram Stars charge ID and a short description to the administrator. Never send your bot token or passwords.', 'refund_usage': 'Usage: /refund <telegram_payment_charge_id>', 'refund_success': 'Refund requested successfully and the related subscription was cancelled.', 'refund_failed': 'Refund failed:', 'coin_toggle_usage': 'Usage: /coin_toggle BTC on|off', 'coin_update_failed': 'Could not update asset:', 'coin_market_usage': 'Usage: /coin_market BTC spot on|off', 'coin_market_failed': 'Could not update market:', 'coin_add_usage': 'Usage: /coin_add SYMBOL', 'coin_add_failed': 'Could not add asset:', 'coin_remove_usage': 'Usage: /coin_remove SYMBOL', 'coin_remove_failed': 'Could not remove asset:', 'asset_removed': 'Asset removed from the registry.', 
 },
 "hi": {
  "screening_buckets_title":"शोध स्क्रीनिंग स्कोर समूह", "pref_quality":"न्यूनतम शोध स्कोर", "back_settings":"सिग्नल सेटिंग्स पर वापस जाएँ", "style_day":"डे ट्रेड", "style_swing":"स्विंग", "style_long_term":"लॉन्ग-टर्म", "plans_free":"मुफ़्त", "plans_vip":"VIP", "plans_vip_pro":"VIP Pro", "plans_intro":"अपने लिए सही सदस्यता चुनें। स्वतः नवीनीकरण नहीं है।",
  "period_daily":"दैनिक", "period_weekly":"साप्ताहिक", "period_monthly":"मासिक", "period_yearly":"वार्षिक",
  "buy_stars":"Telegram Stars से खरीदें", "redeem_points":"अंकों से रिडीम करें", "unavailable":"अभी उपलब्ध नहीं",
  "subscription_active":"आपकी सदस्यता सक्रिय हो गई है", "subscription_expiry":"समाप्ति समय", "subscription_tier":"योजना",
  "payment_failed":"भुगतान की पुष्टि नहीं हो सकी। डुप्लिकेट सदस्यता नहीं बनाई गई; Stars कटे हों तो सहायता से संपर्क करें।",
  "redeem_usage":"उपयोग: /redeem vip daily|weekly|monthly या /redeem vip_pro daily|weekly|monthly",
  "redeem_success":"आपकी पॉइंट सदस्यता सक्रिय हो गई है", "insufficient_points":"इस योजना के लिए आपके पास पर्याप्त अंक नहीं हैं।",
  "points_text":"आपका वर्तमान बैलेंस: {balance} अंक।", "reward_menu":"रिवॉर्ड केंद्र", "ad_unavailable":"अभी कोई विज्ञापन उपलब्ध नहीं है। बाद में प्रयास करें।",
  "ad_rewarded":"AdsGram ने विज्ञापन पूरा होने की पुष्टि की। {points} अंक जोड़े गए।", "ad_optin":"रिवॉर्ड विज्ञापन माँगने के लिए दबाएँ। AdsGram के रिवॉर्ड लिंक को सक्रिय करने के बाद ही अंक मिलेंगे।",
  "channel_required":"नीचे दिए गए चैनलों से जुड़ें, फिर सत्यापन के लिए “मैं जुड़ गया” दबाएँ।", "channel_reward_offer":"🎁 चैनल रिवॉर्ड: सभी आवश्यक चैनलों की सदस्यता सत्यापित होने पर {points} अंक पाएँ। अंक जमा करके मुफ़्त VIP सदस्यता लें। वर्तमान मासिक VIP रिडेम्प्शन लागत: {cost} अंक। यह रिवॉर्ड केवल एक बार मिलेगा।", "channel_reward_success":"चैनल सदस्यता सत्यापित। अभी जोड़े गए अंक: {points}। वर्तमान बैलेंस: {balance} अंक।", "verify_channels":"मैं जुड़ गया",
  "channels_ok":"आपकी चैनल सदस्यता सत्यापित हो गई है।", "channel_missing":"आप अभी सभी आवश्यक चैनलों से नहीं जुड़े हैं।",
  "history_title":"VANTEX सिग्नल इतिहास — SHADOW परिणाम", "history_90":"स्क्रीनिंग स्कोर 90+", "history_80":"स्क्रीनिंग स्कोर 80–89", "history_70":"स्क्रीनिंग स्कोर 70–79", "history_all":"सभी स्कोर",
  "history_note":"यह शोध स्क्रीनिंग स्कोर है, सफलता की संभावना नहीं। परिणाम SHADOW सिमुलेशन हैं, वास्तविक ट्रेड नहीं।",
  "history_empty":"इस श्रेणी में अभी कोई पूरा परिणाम नहीं है।", "scanner_title":"सिग्नल स्कैनर डायग्नोस्टिक्स", "scanner_no_data":"अभी कोई स्कैन रिकॉर्ड नहीं है। स्कैनर और डेटाबेस माइग्रेशन जाँचें।",
  "scanner_started":"स्कैन शुरू", "scanner_created":"उम्मीदवार बनाया गया", "scanner_rejected":"फ़िल्टर ने अवसर अस्वीकार किया", "scanner_error":"स्कैन त्रुटि",
  "coin_choose":"वे कॉइन चुनें जिनके सिग्नल आप पाना चाहते हैं:", "coin_page":"कॉइन पृष्ठ", "coin_selected":"चुना गया", "coin_not_selected":"नहीं चुना", "coin_mode_all":"सभी कॉइन", "coin_mode_only":"केवल चुने हुए", "coin_mode_mute":"चुने हुए म्यूट करें",
  "game_preopen":"BTC अनुमान राउंड तैयार हो रहा है। न्यूयॉर्क समय सुबह 7:55 बजे वोटिंग खुलते ही OKX Spot से लक्ष्य कीमत तय होगी।",
  "game_baseline_locked":"<b>OKX Spot से BTC लक्ष्य कीमत {price} USDT तय हुई।</b> कल न्यूयॉर्क समय सुबह 8 बजे कीमत की तुलना इसी स्तर से होगी। ऊपर या नीचे चुनें। मतदान कल सुबह 7:59 बजे बंद होगा।",
  "admin_setting_saved":"सेटिंग सहेजी गई: {key} = {value}", "admin_live_blocked":"LIVE अभी चालू नहीं हो सकता: कैलिब्रेटेड सफलता संभावना और सत्यापित आउट-ऑफ-सैंपल परिणाम उपलब्ध नहीं हैं। SHADOW सक्रिय रहेगा।",
  "plans_custom_default":"VIP या VIP Pro चुनें, फिर अवधि चुनें। कीमतें और लाभ एडमिन बदल सकता है।",
  "daily":"दैनिक", "weekly":"साप्ताहिक", "monthly":"मासिक", "yearly":"वार्षिक", "spot":"Spot", "futures":"Futures",
  "join_channel":"चैनल से जुड़ें", "ads_disabled":"विज्ञापन अभी सेट नहीं हैं। Nodaroo में AdsGram सेटिंग जोड़ें।", "ad_pending":"आपका पिछला रिवॉर्ड विज्ञापन अधूरा है। पहले उसका रिवॉर्ड लिंक खोलें।",
  "choose_exchange":"एक्सचेंज और बाज़ार चुनें", "volume_estimated":"अनुमानित ट्रेडिंग वॉल्यूम", "redeem_failed":"अंक रिडीम नहीं हुए:", "payment_invalid":"भुगतान अनुरोध सत्यापित नहीं हुआ। नया इनवॉइस बनाएँ।", "weekly_leaderboard_title":"साप्ताहिक लीडरबोर्ड — इस सप्ताह अर्जित अंक", "weekly_points_label":"अंक", "participant":"प्रतिभागी {rank}", "ad_reward_not_configured":"एडमिन ने विज्ञापन रिवॉर्ड पॉइंट अभी तय नहीं किए हैं। बाद में प्रयास करें।", "ad_reward_rate":"पूरा विज्ञापन रिवॉर्ड: {points} अंक", "referral_reward_rate":"रेफ़रल रिवॉर्ड: पंजीकरण पर {points} अंक; पहले गेम पर {game_points} अंक।",
  "profile_complete":"प्रोफ़ाइल सेटअप पूरा हुआ। सेटिंग्स में भाषा, सूचनाएँ और सदस्यता बदलें।", "checkin_already":"आज आपकी उपस्थिति पहले ही दर्ज है।", "checkin_success":"उपस्थिति दर्ज। गतिविधि: 3 दिन={d3}, 7 दिन={d7}, 30 दिन={d30}। जोड़े गए अंक: {points}।", "referral_link":"आपका रेफ़रल लिंक", "referral_count":"पंजीकृत रेफ़रल: {count}",
  'checkin_error': 'गतिविधि दर्ज नहीं हो सकी:', 'coins_list_title': 'समर्थित कॉइन (एडमिन द्वारा नियंत्रित)', 'coins_count': 'सक्रिय: {enabled}/{total}', 'overview_usage': 'उपयोग: /overview <exchange_id>', 'overview_title': 'बाज़ार सारांश — {exchange} Spot', 'overview_note': 'यह केवल बाज़ार स्नैपशॉट है, ट्रेडिंग सिग्नल नहीं।', 'overview_empty': 'अभी बाज़ार डेटा उपलब्ध नहीं है।', 'alert_usage': 'उपयोग: /alert binance spot BTC/USDT 50000 above', 'alert_limit': 'आपकी योजना की सक्रिय अलर्ट सीमा पूरी हो गई है ({limit})।', 'alert_symbol': 'कॉइन का फ़ॉर्मैट BTC/USDT जैसा होना चाहिए।', 'alert_spot': 'Spot में केवल सामान्य बिना-लीवरेज जोड़े समर्थित हैं।', 'alert_price': 'कीमत शून्य से अधिक होनी चाहिए।', 'alert_saved': 'प्राइस अलर्ट सहेजा गया।', 'alert_failed': 'अलर्ट अस्वीकार हुआ:', 'alerts_title': 'सक्रिय अलर्ट', 'alerts_empty': 'कोई सक्रिय अलर्ट नहीं है।', 'holding_asset': 'BTC जैसे टिकर का उपयोग करें।', 'holding_positive': 'मात्रा और एंट्री कीमत सकारात्मक होनी चाहिए।', 'holding_saved': 'होल्डिंग सहेजी गई। पोर्टफोलियो मूल्य केवल जानकारी के लिए हैं और एक्सचेंज से सिंक नहीं होते।', 'holding_removed': 'होल्डिंग हटाई गई।', 'holding_failed': 'होल्डिंग अस्वीकार हुई:', 'portfolio_title': 'मैनुअल पोर्टफोलियो — केवल Spot कीमतें', 'portfolio_empty': 'पोर्टफोलियो खाली है। /holding add BTC 0.01 60000 से जोड़ें', 'portfolio_value': 'मूल्यांकित होल्डिंग का मूल्य', 'portfolio_pnl': 'अवास्तविक लाभ/हानि', 'portfolio_note': 'कीमतें {exchange} से हैं; कोई एक्सचेंज खाता जुड़ा नहीं है।', 'portfolio_usage': 'उपयोग: /portfolio <exchange_id>', 'timezone_usage': 'उपयोग: /timezone Africa/Khartoum\nEurope/London या Asia/Kolkata जैसे IANA टाइमज़ोन का उपयोग करें।', 'timezone_saved': 'टाइमज़ोन सहेजा गया: {zone}', 'timezone_invalid': 'अज्ञात टाइमज़ोन। सही IANA नाम उपयोग करें।', 'timezone_failed': 'टाइमज़ोन सहेजा नहीं जा सका:', 'quiet_usage': 'उपयोग: /quiet 22:00 07:00 या /quiet off', 'quiet_saved': 'शांत समय अपडेट हुआ। महत्वपूर्ण खाता और भुगतान सूचनाएँ चालू रहेंगी।', 'quiet_invalid': 'शांत समय अमान्य है:', 'notification_help': '/quiet 22:00 07:00 | /quiet off | /timezone Africa/Khartoum', 'exchanges_none': 'अभी कोई सुझाए गए एक्सचेंज लिंक कॉन्फ़िगर नहीं हैं।', 'exchanges_title': 'सुझाए गए एक्सचेंज (व्यावसायिक संबंध लागू हो सकते हैं)।', 'visit': 'एक्सचेंज खोलें', 'link_unavailable': 'लिंक उपलब्ध नहीं', 'unavailable_short': 'अभी उपलब्ध नहीं', 
  'admin_only': 'यह आदेश केवल बॉट मालिक के लिए है।', 'invalid_action': 'अमान्य कार्रवाई।', 'admin_update_failed': 'सेटिंग अपडेट नहीं हो सकी।', 'admin_invalid_period': 'रिपोर्ट अवधि अमान्य है।', 'admin_unknown_section': 'अज्ञात एडमिन अनुभाग।', 'setting_usage': 'उपयोग: /set <allowed_key> <value>', 'setting_saved': 'सेटिंग सहेजी गई {key}: {value}', 'setting_rejected': 'सेटिंग अस्वीकार हुई:', 'affiliate_add_usage': 'उपयोग: /affiliate_add exchange_name https://url description', 'affiliate_saved': 'एक्सचेंज लिंक सहेजा गया।', 'affiliate_save_failed': 'लिंक सहेजा नहीं जा सका:', 'affiliate_remove_usage': 'उपयोग: /affiliate_remove exchange_name', 'affiliate_removed': 'एक्सचेंज लिंक बंद किया गया; पुराने क्लिक रिकॉर्ड सुरक्षित हैं।', 'affiliate_remove_failed': 'लिंक बंद नहीं हो सका:', 'performance_wait': 'परफ़ॉर्मेंस सेंटर रीफ़्रेश करने से पहले प्रतीक्षा करें।', 'signal_report_usage': 'उपयोग: /signal_report day|week|month', 'signal_stats_unavailable': 'सिग्नल आँकड़े उपलब्ध नहीं हैं। VANTEX_database.sql चलाएँ:', 'calibration_wait': 'कैलिब्रेशन स्थिति फिर माँगने से पहले प्रतीक्षा करें।', 'calibration_unavailable': 'कैलिब्रेशन डेटा उपलब्ध नहीं है। डेटाबेस माइग्रेशन जाँचें:', 'backtest_wait': 'दूसरा बैकटेस्ट शुरू करने से पहले 60 सेकंड प्रतीक्षा करें।', 'backtest_usage': 'उपयोग: /backtest BTC/USDT binance spot 1h\nटाइमफ़्रेम: 15m, 1h, 4h, 1d, 1w', 'backtest_unsupported': 'एक्सचेंज, बाज़ार या टाइमफ़्रेम समर्थित नहीं है।', 'backtest_running': 'ऐतिहासिक कैंडल प्राप्त कर आउट-ऑफ़-सैंपल परीक्षण चल रहा है...', 'walkforward_wait': 'दूसरे Walk-Forward परीक्षण से पहले 180 सेकंड प्रतीक्षा करें।', 'walkforward_usage': 'उपयोग: /walkforward BTC/USDT binance spot 1h\nकम से कम 600 कैंडल चाहिए; परिणाम SHADOW शोध हैं।', 'walkforward_unsupported': 'एक्सचेंज, बाज़ार या टाइमफ़्रेम समर्थित नहीं है।', 'walkforward_running': 'कैंडल प्राप्त कर रोलिंग Walk-Forward मूल्यांकन चल रहा है...', 'payment_support': 'भुगतान सहायता: Telegram Stars चार्ज ID और संक्षिप्त विवरण एडमिन को भेजें। बॉट टोकन या पासवर्ड न भेजें।', 'refund_usage': 'उपयोग: /refund <telegram_payment_charge_id>', 'refund_success': 'रिफंड अनुरोध सफल हुआ और संबंधित सदस्यता रद्द कर दी गई।', 'refund_failed': 'रिफंड विफल:', 'coin_toggle_usage': 'उपयोग: /coin_toggle BTC on|off', 'coin_update_failed': 'कॉइन अपडेट नहीं हो सका:', 'coin_market_usage': 'उपयोग: /coin_market BTC spot on|off', 'coin_market_failed': 'बाज़ार अपडेट नहीं हो सका:', 'coin_add_usage': 'उपयोग: /coin_add SYMBOL', 'coin_add_failed': 'कॉइन जोड़ा नहीं जा सका:', 'coin_remove_usage': 'उपयोग: /coin_remove SYMBOL', 'coin_remove_failed': 'कॉइन हटाया नहीं जा सका:', 'asset_removed': 'कॉइन सूची से हटा दिया गया।', 
 }
}
for _phase5_lang, _phase5_values in PHASE5_TEXT.items():
    USER_TEXT[_phase5_lang].update(_phase5_values)


def user_text(language: str, key: str) -> str:
    lang = language if language in USER_TEXT else "ar"
    return USER_TEXT[lang].get(key, USER_TEXT["en"].get(key, key))

ADMIN_TEXT = {
    "ar": {
        "title": "لوحة إدارة VANTEX", "mode": "وضع التشغيل", "live_locked": "نشر الإشارات الحية: مقفل", "rewards": "النقاط والمكافآت", "identity": "اسم البوت ووصفه",
        "orders_off": "تنفيذ الصفقات: متوقف", "plans": "الاشتراكات والأسعار", "campaign": "حملة أول 100",
        "channels": "قنوات الاشتراك", "filters": "فلاتر الإشارات التجريبية", "tracker": "متتبع SHADOW",
        "affiliates": "روابط المنصات", "automation": "الإشارات الآلية ولعبة التوقعات", "back": "العودة للوحة", "refresh": "تحديث",
        "admin_only": "هذه الوظيفة للإدارة فقط.", "saved": "تم تحديث الإعداد.",
        "tracking_on": "متتبع SHADOW: يعمل", "tracking_off": "متتبع SHADOW: متوقف",
        "campaign_on": "الحملة: مفعلة", "campaign_off": "الحملة: متوقفة",
        "use_set": "للتعديل اضغط زر «تعديل إعدادات هذا القسم» أو «جميع الإعدادات». يمكنك أيضاً استخدام /set.", "not_configured": "غير مضبوط",
        "plans_hint": "الأسعار بوحدة Telegram Stars. التعديل عبر /set.",
        "filters_hint": "هذه عتبات بحث تجريبية وليست نسب نجاح.",
        "tracker_hint": "التتبع محاكاة SHADOW ولا يمثل صفقات منفذة.",
        "empty": "لا توجد سجلات.", "error": "تعذر تحميل بيانات هذا القسم.", "enable": "تفعيل", "disable": "إيقاف", "awarded": "عدد المستفيدين",
        "performance": "مركز أداء الإشارات", "performance_title": "مركز أداء إشارات VANTEX (SHADOW)", "by_market": "الأداء حسب نوع السوق", "issued_today": "إشارات أُنشئت اليوم",
        "performance_sample": "الإشارات المحسومة", "wins": "ناجحة", "losses": "خاسرة", "win_rate": "نسبة النتائج الإيجابية المرصودة",
        "avg_return": "متوسط العائد الصافي", "profit_factor": "معامل الربحية", "active": "قيد المتابعة", "data_gap": "مستبعدة لنقص البيانات",
        "by_symbol": "الأداء حسب العملة", "by_exchange": "الأداء حسب المنصة", "by_strategy": "الأداء حسب الاستراتيجية", "by_timeframe": "الأداء حسب الإطار الزمني",
        "recent": "أحدث النتائج", "daily_report": "التقرير اليومي", "weekly_report": "التقرير الأسبوعي", "monthly_report": "التقرير الشهري",
        "report_note": "هذه نتائج SHADOW محاكاة وليست صفقات منفذة أو ضماناً للأداء المستقبلي.",
        "no_sample": "لا توجد نتائج محسومة كافية حتى الآن.", "reports_enabled": "التقارير الآلية: مفعلة", "reports_disabled": "التقارير الآلية: متوقفة",
        "period": "الفترة", "total": "الإجمالي", "net": "العائد الصافي", "strategy": "الاستراتيجية", "exchange": "المنصة", "market": "السوق", "timeframe": "الإطار", "symbol": "العملة",
    },
    "en": {
        "title": "VANTEX Admin Panel", "mode": "Operating mode", "live_locked": "LIVE publication: locked", "rewards": "Points & rewards", "identity": "Bot name & description",
        "orders_off": "Order execution: disabled", "plans": "Plans & pricing", "campaign": "First-100 campaign",
        "channels": "Mandatory channels", "filters": "SHADOW research filters", "tracker": "SHADOW tracker",
        "affiliates": "Exchange links", "automation": "Auto signals & prediction game", "back": "Back to panel", "refresh": "Refresh",
        "admin_only": "Admin only.", "saved": "Setting updated.",
        "tracking_on": "SHADOW tracker: enabled", "tracking_off": "SHADOW tracker: disabled",
        "campaign_on": "Campaign: enabled", "campaign_off": "Campaign: disabled",
        "use_set": "Use the Edit Settings or All Settings buttons. /set key value is also available.", "not_configured": "Not configured",
        "plans_hint": "Prices are in Telegram Stars. Edit with /set.",
        "filters_hint": "These are experimental research gates, not win rates.",
        "tracker_hint": "SHADOW tracking is simulated and does not represent executed trades.",
        "empty": "No records.", "error": "Could not load this section.", "enable": "Enable", "disable": "Disable", "awarded": "Awarded users",
        "performance": "Signal Performance Center", "performance_title": "VANTEX Signal Performance Center (SHADOW)", "by_market": "Performance by market type", "issued_today": "Signals created today",
        "performance_sample": "Resolved observations", "wins": "Wins", "losses": "Losses", "win_rate": "Observed net-positive rate",
        "avg_return": "Mean net return", "profit_factor": "Profit factor", "active": "Being tracked", "data_gap": "Excluded data gaps",
        "by_symbol": "Performance by coin", "by_exchange": "Performance by exchange", "by_strategy": "Performance by strategy", "by_timeframe": "Performance by timeframe",
        "recent": "Recent outcomes", "daily_report": "Daily report", "weekly_report": "Weekly report", "monthly_report": "Monthly report",
        "report_note": "These are simulated SHADOW observations, not executed trades or a guarantee of future performance.",
        "no_sample": "There are no resolved observations yet.", "reports_enabled": "Automatic reports: enabled", "reports_disabled": "Automatic reports: disabled",
        "period": "Period", "total": "Total", "net": "Net return", "strategy": "Strategy", "exchange": "Exchange", "market": "Market", "timeframe": "Timeframe", "symbol": "Coin",
    },
    "hi": {
        "title": "VANTEX एडमिन पैनल", "mode": "सिस्टम मोड", "live_locked": "LIVE प्रकाशन: बंद", "rewards": "अंक और रिवॉर्ड", "identity": "बॉट का नाम और विवरण",
        "orders_off": "ऑर्डर निष्पादन: बंद", "plans": "योजनाएँ और कीमतें", "campaign": "पहले 100 उपयोगकर्ता",
        "channels": "अनिवार्य चैनल", "filters": "SHADOW शोध फ़िल्टर", "tracker": "SHADOW ट्रैकर",
        "affiliates": "एक्सचेंज लिंक", "automation": "ऑटो सिग्नल और अनुमान गेम", "back": "पैनल पर वापस", "refresh": "रीफ़्रेश",
        "admin_only": "केवल एडमिन।", "saved": "सेटिंग अपडेट हुई।",
        "tracking_on": "SHADOW ट्रैकर: चालू", "tracking_off": "SHADOW ट्रैकर: बंद",
        "campaign_on": "अभियान: चालू", "campaign_off": "अभियान: बंद",
        "use_set": "बदलने के लिए Edit Settings या All Settings बटन दबाएँ। /set भी उपलब्ध है।", "not_configured": "सेट नहीं है",
        "plans_hint": "कीमतें Telegram Stars में हैं। /set से बदलें।",
        "filters_hint": "ये प्रयोगात्मक फ़िल्टर हैं, सफलता दर नहीं।",
        "tracker_hint": "SHADOW ट्रैकिंग सिमुलेशन है, वास्तविक ट्रेड नहीं।",
        "empty": "कोई रिकॉर्ड नहीं।", "error": "यह अनुभाग लोड नहीं हुआ।", "enable": "चालू करें", "disable": "बंद करें", "awarded": "लाभार्थी",
        "performance": "सिग्नल प्रदर्शन केंद्र", "performance_title": "VANTEX सिग्नल प्रदर्शन केंद्र (SHADOW)", "by_market": "बाज़ार प्रकार के अनुसार प्रदर्शन", "issued_today": "आज बनाए गए सिग्नल",
        "performance_sample": "समाप्त अवलोकन", "wins": "सफल", "losses": "असफल", "win_rate": "देखी गई शुद्ध सकारात्मक दर",
        "avg_return": "औसत शुद्ध रिटर्न", "profit_factor": "प्रॉफिट फैक्टर", "active": "ट्रैक हो रहे", "data_gap": "डेटा अंतर के कारण हटाए गए",
        "by_symbol": "कॉइन के अनुसार प्रदर्शन", "by_exchange": "एक्सचेंज के अनुसार प्रदर्शन", "by_strategy": "रणनीति के अनुसार प्रदर्शन", "by_timeframe": "समय-अवधि के अनुसार प्रदर्शन",
        "recent": "हाल के परिणाम", "daily_report": "दैनिक रिपोर्ट", "weekly_report": "साप्ताहिक रिपोर्ट", "monthly_report": "मासिक रिपोर्ट",
        "report_note": "ये SHADOW सिमुलेशन अवलोकन हैं, वास्तविक ट्रेड या भविष्य के प्रदर्शन की गारंटी नहीं।",
        "no_sample": "अभी कोई समाप्त अवलोकन उपलब्ध नहीं है।", "reports_enabled": "स्वचालित रिपोर्ट: चालू", "reports_disabled": "स्वचालित रिपोर्ट: बंद",
        "period": "अवधि", "total": "कुल", "net": "शुद्ध रिटर्न", "strategy": "रणनीति", "exchange": "एक्सचेंज", "market": "बाज़ार", "timeframe": "समय-अवधि", "symbol": "कॉइन",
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
    re.compile(r"(?i)(https?://)[^/@\s:]+:[^/@\s]+@"),
)


def redact_secrets(value: Any) -> str:
    """Convert arbitrary diagnostic text to a bounded, secret-redacted string."""
    text = str(value)
    for pattern in _SECRET_PATTERNS:
        if pattern.pattern.startswith("(?i)(https?"):
            text = pattern.sub(lambda m: f"{m.group(1)}[REDACTED]@", text)
        else:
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
ADSGRAM_REWARD_POINTS=int(os.getenv("ADSGRAM_REWARD_POINTS","0"))
ADSGRAM_DAILY_LIMIT=int(os.getenv("ADSGRAM_DAILY_LIMIT","3"))
HISTORICAL_ARCHIVE_ENABLED=os.getenv("HISTORICAL_ARCHIVE_ENABLED","false").lower() in {"1","true","yes","on"}
HISTORICAL_ARCHIVE_BUCKET=os.getenv("HISTORICAL_ARCHIVE_BUCKET","vantex-market-history")
ARCHIVE_MAX_ROWS=int(os.getenv("ARCHIVE_MAX_ROWS","1000"))
ARCHIVE_MAX_COMPRESSED_BYTES=int(os.getenv("ARCHIVE_MAX_COMPRESSED_BYTES","2000000"))
EXCHANGE_IDS = ("binance", "coinbase", "okx", "bybit", "kraken", "bitget", "gate", "mexc", "kucoin", "cryptocom")
EXCHANGE_DISPLAY_NAMES = {"binance":"Binance", "coinbase":"Coinbase", "okx":"OKX", "bybit":"Bybit",
    "kraken":"Kraken", "bitget":"Bitget", "gate":"Gate.io", "mexc":"MEXC", "kucoin":"KuCoin", "cryptocom":"Crypto.com"}
MARKET_TYPES = ("spot", "futures")
DEFAULT_MODE = "SHADOW"
BINANCE_SPOT_PUBLIC_API_BASE = os.getenv("BINANCE_SPOT_PUBLIC_API_BASE", "https://data-api.binance.vision/api/v3").strip().rstrip("/")
# Optional provider-authorized HTTP(S) VPN/proxy egress for exchange API traffic.
# Keep this value in Render Environment Variables; never hard-code credentials.
EXCHANGE_VPN_PROXY_URL = os.getenv("EXCHANGE_VPN_PROXY_URL", "").strip()
EXCHANGE_CLASS_BY_MARKET = {
    ("kraken", "futures"): "krakenfutures",
    ("kucoin", "futures"): "kucoinfutures",
}
INSTANCE_OWNER_ID = str(uuid.uuid4())
INSTANCE_LEASE_TTL_SECONDS = 120
INSTANCE_LEASE_HEARTBEAT_SECONDS = 30

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("vantex")

class Store:
    def __init__(self):
        self._settings_cache = {}
        self.http = httpx.AsyncClient(
            base_url=(SUPABASE_URL + "/rest/v1") if SUPABASE_URL else "http://127.0.0.1/rest/v1",
            headers={"apikey": SUPABASE_KEY, "Authorization": "Bearer " + SUPABASE_KEY,
                     "Content-Type": "application/json"},
            timeout=httpx.Timeout(15.0, connect=5.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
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
        cached=self._settings_cache.get(key)
        if cached and time.monotonic()-cached[0]<20:
            return copy.deepcopy(cached[1])
        r=await self.http.get("/app_settings",params={"select":"setting_value","setting_key":f"eq.{key}","limit":"1"})
        r.raise_for_status()
        rows=r.json()
        value=rows[0]["setting_value"] if rows else default
        self._settings_cache[key]=(time.monotonic(),copy.deepcopy(value))
        return value
    def invalidate_setting(self,key):
        self._settings_cache.pop(key,None)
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
        r=await self.http.post("/rpc/"+name,json=data)
        r.raise_for_status()
        if not r.content:
            return None
        try:
            return r.json()
        except ValueError as exc:
            raise RuntimeError(f"Supabase RPC {name} returned a non-JSON response (HTTP {r.status_code})") from exc
    async def upsert_setting(self, key, value, uid):
        r=await self.http.post("/app_settings",params={"on_conflict":"setting_key"},
            json={"setting_key":key,"setting_value":value,"updated_by":uid,
                  "updated_at":datetime.now(timezone.utc).isoformat()},
            headers={"Prefer":"resolution=merge-duplicates,return=representation"})
        r.raise_for_status()
        return r.json() if r.content else None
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
            "strategy_id": c["strategy"], "model_version": "vantex-shadow-1.1",
            "payload": c, "issued_at": datetime.now(timezone.utc).isoformat()
        }, "p_reason": "SHADOW research candidate created"})
        r.raise_for_status()
        if not r.content:
            return None
        try:
            data = r.json()
        except ValueError as exc:
            raise RuntimeError(f"create_signal_candidate returned non-JSON HTTP {r.status_code}") from exc
        if isinstance(data, int): return data
        if isinstance(data, list) and data: return data[0]
        if isinstance(data, dict): return data.get("id")
        return None

class ExchangeManager:
    """Exchange data access with direct-first, optional authorized VPN-proxy fallback.

    EXCHANGE_VPN_PROXY_URL must be an HTTP(S) proxy endpoint supplied by the user's
    VPN provider. A normal WireGuard/OpenVPN profile is not an HTTP proxy and cannot
    be consumed by CCXT directly. Direct access is always preferred and periodically
    retried; VPN routing is used only after direct access fails.
    """
    def __init__(self):
        self.clients={}
        self.cooldowns={}
        self.active_routes={}
        self.health={name:{"status":"NOT_CHECKED","calls":0,"last_success":None,
                           "last_error":None,"failure_class":None,"retry_at":None,
                           "last_checked":None,"retry_count":0,"route":"NONE"}
                     for name in EXCHANGE_IDS}
        # Binance Spot public data: WebSocket for live tickers, REST only for candles.
        self._binance_ws_session=None
        self._binance_ws_tasks={}
        self._binance_ws_data={}
        self._binance_rest_http=None
        self._binance_rest_cooldown_until=0.0
        self._binance_rest_retry_at=None
        self._binance_rest_lock=asyncio.Lock()
        self._binance_rest_last_request=0.0
        self._binance_candle_cache={}

    def is_cooling_down(self, exchange_id, kind):
        """Return True only when no configured route for this venue/market can be tried."""
        now=time.monotonic()
        direct=self.cooldowns.get(f"{exchange_id}:{kind}")
        direct_active=bool(direct and now<direct[0])
        if not direct_active:
            return False
        if EXCHANGE_VPN_PROXY_URL:
            vpn=self.cooldowns.get(f"{exchange_id}:{kind}:vpn")
            vpn_active=bool(vpn and now<vpn[0])
            return vpn_active
        return True

    @staticmethod
    def _error_class(exc):
        text=redact_secrets(exc); low=text.lower()
        status=getattr(exc,"http_status",None) or getattr(exc,"status",None)
        if status is not None:
            try: status=int(status)
            except (TypeError,ValueError): status=None
        if status is None:
            import re as _re
            match=_re.search(r"(?:http(?: status)?[=: ]+|status[=: ]+)(4\d\d|5\d\d)|\b([45]\d\d)\b",low)
            if match: status=int(next(x for x in match.groups() if x))
        if status in (403,451) or any(x in low for x in
                ("400302","restricted location","restricted area","regional restriction",
                 "not available in your region","country/region","eligibility")):
            return "ACCESS_RESTRICTED"
        if status==429 or "rate limit" in low or "too many requests" in low: return "RATE_LIMITED"
        if status and 500 <= int(status) <= 599: return "PROVIDER_5XX"
        if any(x in low for x in ("timeout","timed out","networkerror","connection reset",
                "connection refused","temporary failure","name or service not known","dns",
                "server disconnected","remote end closed")): return "NETWORK_TRANSIENT"
        if status and 400 <= int(status) <= 499: return "REQUEST_OR_ADAPTER_ERROR"
        return "UNKNOWN"

    async def _request(self, operation, *, attempts=3):
        last=None
        for attempt in range(max(1,int(attempts))):
            try: return await operation()
            except asyncio.CancelledError: raise
            except Exception as exc:
                last=exc
                if self._error_class(exc) not in {"NETWORK_TRANSIENT","PROVIDER_5XX"} or attempt+1>=attempts:
                    raise
                await asyncio.sleep(0.6*(2**attempt))
        raise last

    def _ok(self, exchange_id, kind=None, route="direct"):
        h=self.health[exchange_id]; h["status"]="WORKING"; h["calls"]+=1
        stamp=datetime.now(timezone.utc).isoformat()
        h["last_success"]=stamp; h["last_checked"]=stamp
        h["last_error"]=None; h["failure_class"]=None; h["retry_at"]=None
        h["retry_count"]=0; h["route"]="VPN" if route=="vpn" else "DIRECT"
        key=f"{exchange_id}:{kind}" if kind else None
        if key:
            if route=="direct": self.cooldowns.pop(key,None)
            else: self.cooldowns.pop(key+":vpn",None)

    def _set_cooldown(self, exchange_id, kind, exc, route="direct"):
        summary=redact_secrets(exc)[:240]; category=self._error_class(exc)
        delay=(1800 if category=="ACCESS_RESTRICTED" else 900 if category=="RATE_LIMITED"
               else 90 if category in {"NETWORK_TRANSIENT","PROVIDER_5XX"} else 180)
        # Binance 418/-1003 can include the exact ban expiry as epoch milliseconds.
        # Respect it instead of retrying after an arbitrary 15-minute cooldown.
        if exchange_id=="binance" and category=="RATE_LIMITED":
            import re as _re
            match=_re.search(r"banned\s+until\s+(\d{13})",str(exc),_re.IGNORECASE)
            if match:
                try:
                    expiry=datetime.fromtimestamp(int(match.group(1))/1000,tz=timezone.utc)
                    delay=max(delay,(expiry-datetime.now(timezone.utc)).total_seconds()+5)
                except (ValueError,OverflowError,OSError):
                    pass
        retry_at=datetime.now(timezone.utc)+timedelta(seconds=delay)
        key=f"{exchange_id}:{kind}"+(":vpn" if route=="vpn" else "")
        self.cooldowns[key]=(time.monotonic()+delay,summary)
        h=self.health[exchange_id]; h["failure_class"]=category; h["retry_at"]=retry_at.isoformat()

    def _fail(self, exchange_id, exc, route="direct"):
        h=self.health[exchange_id]; h["status"]="DEGRADED"; h["calls"]+=1
        h["last_error"]=redact_secrets(exc)[:240]
        h["last_checked"]=datetime.now(timezone.utc).isoformat()
        h["failure_class"]=self._error_class(exc)
        h["route"]="VPN_FAILED" if route=="vpn" else "DIRECT_FAILED"
        if h["failure_class"]=="ACCESS_RESTRICTED": h["status"]="ACCESS_RESTRICTED"
        elif h["failure_class"]=="RATE_LIMITED": h["status"]="RATE_LIMITED"

    async def _handle_failure(self, exchange_id, kind, exc, route="direct"):
        self._fail(exchange_id,exc,route); self._set_cooldown(exchange_id,kind,exc,route)

    @staticmethod
    def allowed(m, kind): return market_allowed(m, kind)

    async def _get_route(self, exchange_id, kind, route="direct", force_probe=False):
        key=f"{exchange_id}:{kind}"
        cooldown_key=key+(":vpn" if route=="vpn" else "")
        cooldown=self.cooldowns.get(cooldown_key)
        if cooldown and time.monotonic()<cooldown[0] and not force_probe:
            raise RuntimeError(f"{exchange_id} {kind} {route} route cooling down: {cooldown[1]}")
        if force_probe or (cooldown and time.monotonic()>=cooldown[0]): self.cooldowns.pop(cooldown_key,None)
        client_key=f"{key}:{route}"
        if client_key in self.clients: return self.clients[client_key]
        if route=="vpn" and not EXCHANGE_VPN_PROXY_URL:
            raise RuntimeError("VPN proxy is not configured; set EXCHANGE_VPN_PROXY_URL in Render")
        if route=="vpn" and not EXCHANGE_VPN_PROXY_URL.lower().startswith(("http://","https://")):
            raise RuntimeError("EXCHANGE_VPN_PROXY_URL must be an HTTP(S) proxy URL; raw WireGuard/OpenVPN profiles need a proxy gateway")
        class_id=EXCHANGE_CLASS_BY_MARKET.get((exchange_id,kind),exchange_id)
        if not hasattr(ccxt,class_id): raise RuntimeError(f"Installed CCXT build does not expose exchange adapter: {class_id}")
        cls=getattr(ccxt,class_id)
        opts={"enableRateLimit":True,"timeout":25000}
        if exchange_id=="binance":
            opts.update(apiKey=os.getenv("BINANCE_API_KEY",""),secret=os.getenv("BINANCE_API_SECRET",""))
            if kind=="futures": opts["options"]={"defaultType":"future"}
        elif exchange_id=="bybit":
            opts.update(apiKey=os.getenv("BYBIT_API_KEY",""),secret=os.getenv("BYBIT_API_SECRET",""))
            opts["options"]={"defaultType":"swap" if kind=="futures" else "spot"}
        elif exchange_id in {"okx","mexc","bitget","gate","cryptocom"}:
            opts["options"]={"defaultType":"swap" if kind=="futures" else "spot"}
        ex=cls(opts)
        if route=="vpn":
            # CCXT async_support (aiohttp) accepts aiohttp_proxy for HTTP(S) proxies.
            ex.aiohttp_proxy=EXCHANGE_VPN_PROXY_URL
        if exchange_id=="binance" and kind=="spot":
            api=ex.urls.get("api",{})
            if isinstance(api,dict) and isinstance(api.get("public"),str): api["public"]=BINANCE_SPOT_PUBLIC_API_BASE
        try:
            await self._request(ex.load_markets,attempts=3)
            self.clients[client_key]=ex
            self.active_routes[key]=route
            self._ok(exchange_id,kind,route)
            return ex
        except asyncio.CancelledError:
            try:
                await asyncio.shield(ex.close())
            except Exception:
                log.exception("Exchange client cleanup failed after cancellation: %s/%s", exchange_id, kind)
            raise
        except Exception as exc:
            await self._handle_failure(exchange_id,kind,exc,route)
            try: await ex.close()
            except Exception: pass
            raise

    async def get(self, exchange_id, kind, force_probe=False, route="auto"):
        if exchange_id not in EXCHANGE_IDS or kind not in MARKET_TYPES:
            raise ValueError("Unsupported exchange or market")
        if route in {"direct","vpn"}:
            ex=await self._get_route(exchange_id,kind,route,force_probe)
            self.active_routes[f"{exchange_id}:{kind}"]=route
            return ex
        if route!="auto": raise ValueError("Unsupported connection route")
        # Always prefer direct. When direct is in cooldown, move to the VPN route;
        # once the cooldown expires, direct is tested again automatically.
        try:
            ex=await self._get_route(exchange_id,kind,"direct",force_probe)
            self.active_routes[f"{exchange_id}:{kind}"]="direct"
            return ex
        except Exception as direct_error:
            if not EXCHANGE_VPN_PROXY_URL: raise
            try:
                ex=await self._get_route(exchange_id,kind,"vpn",force_probe)
                self.active_routes[f"{exchange_id}:{kind}"]="vpn"
                return ex
            except Exception as vpn_error:
                raise RuntimeError(f"Direct route failed ({redact_secrets(direct_error)[:120]}); VPN route failed ({redact_secrets(vpn_error)[:120]})") from vpn_error

    @staticmethod
    def _symbol_parts(symbol: str):
        raw=str(symbol or "").strip().upper().replace(" ","")
        if ":" in raw: raw=raw.split(":",1)[0]
        if "/" in raw: base,quote=raw.split("/",1)
        elif raw.endswith("USDT") and len(raw)>4: base,quote=raw[:-4],"USDT"
        elif raw.endswith("USD") and len(raw)>3: base,quote=raw[:-3],"USD"
        else: raise ValueError("Use a market symbol such as BTC/USDT")
        return base,quote

    def resolve_market(self, exchange_id, kind, symbol, route=None):
        route=route or self.active_routes.get(f"{exchange_id}:{kind}","direct")
        ex=self.clients.get(f"{exchange_id}:{kind}:{route}")
        if ex is None: raise RuntimeError("Exchange market catalogue is not loaded")
        base,requested_quote=self._symbol_parts(symbol)
        quotes=[requested_quote]
        if kind=="spot": quotes.extend(q for q in ("USDT","USDC","USD") if q not in quotes)
        else: quotes.extend(q for q in ("USDT","USDC","USD") if q not in quotes)
        candidates=[]
        for canonical,market in ex.markets.items():
            if str(market.get("base","" )).upper()!=base: continue
            quote=str(market.get("quote","")).upper()
            if quote not in quotes or not self.allowed(market,kind): continue
            if kind=="futures":
                settle=str(market.get("settle") or quote).upper()
                if settle not in {"USDT","USDC","USD"} or market.get("linear") is False: continue
            candidates.append((canonical,market,quotes.index(quote)))
        if not candidates: raise ValueError(f"{exchange_id} has no supported {kind} market for {base}; tried {','.join(quotes)}")
        candidates.sort(key=lambda item:(item[2],bool(item[1].get("active",True)),
            bool(item[1].get("linear",False)) if kind=="futures" else bool(item[1].get("spot",False)),
            bool(item[1].get("swap",False)) if kind=="futures" else False))
        best_quote=candidates[0][2]; preferred=[x for x in candidates if x[2]==best_quote]
        preferred.sort(key=lambda item:(bool(item[1].get("active",True)),
            bool(item[1].get("linear",False)) if kind=="futures" else bool(item[1].get("spot",False)),
            bool(item[1].get("swap",False)) if kind=="futures" else False),reverse=True)
        return preferred[0][0],preferred[0][1]

    async def _execute(self, exchange_id, kind, operation_builder):
        errors=[]
        routes=("direct","vpn") if EXCHANGE_VPN_PROXY_URL else ("direct",)
        for route in routes:
            try:
                ex=await self._get_route(exchange_id,kind,route)
                canonical,market=self.resolve_market(exchange_id,kind,operation_builder["symbol"],route)
                result=await self._request(lambda: operation_builder["call"](ex,canonical),attempts=3)
                self._ok(exchange_id,kind,route)
                return canonical,market,result,route
            except Exception as exc:
                errors.append(f"{route}: {redact_secrets(exc)[:140]}")
                # Do not extend an existing cooldown merely because this request
                # observed that the route is already cooling down.
                if "route cooling down:" not in str(exc):
                    await self._handle_failure(exchange_id,kind,exc,route)
        raise RuntimeError("; ".join(errors))

    @staticmethod
    def _binance_symbol(symbol):
        base,quote=ExchangeManager._symbol_parts(symbol)
        return base+quote, f"{base}/{quote}"

    async def _ensure_binance_ws(self, symbol):
        stream_symbol,canonical=self._binance_symbol(symbol)
        if stream_symbol in self._binance_ws_tasks and not self._binance_ws_tasks[stream_symbol].done():
            return
        if self._binance_ws_session is None or self._binance_ws_session.closed:
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=None)
            self._binance_ws_session=aiohttp.ClientSession(timeout=timeout)
        async def consume():
            url=f"wss://data-stream.binance.vision/ws/{stream_symbol.lower()}@ticker"
            while True:
                try:
                    async with self._binance_ws_session.ws_connect(url,heartbeat=30,autoping=True) as ws:
                        async for message in ws:
                            if message.type==aiohttp.WSMsgType.TEXT:
                                try:
                                    payload=json.loads(message.data)
                                    price=float(payload.get("c") or 0)
                                    if price>0:
                                        self._binance_ws_data[stream_symbol]={
                                            "symbol":canonical,"last":price,
                                            "change_pct":float(payload.get("P") or 0),
                                            "quote_volume":float(payload.get("q") or 0),
                                            "bid":float(payload.get("b") or 0) or None,
                                            "ask":float(payload.get("a") or 0) or None,
                                            "timestamp":time.monotonic(),
                                            "retrieved_at":datetime.now(timezone.utc).isoformat()}
                                except (ValueError,TypeError,json.JSONDecodeError):
                                    continue
                            elif message.type in (aiohttp.WSMsgType.CLOSED,aiohttp.WSMsgType.ERROR):
                                break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning("Binance Spot WebSocket %s: %s",stream_symbol,redact_secrets(exc)[:160])
                await asyncio.sleep(5)
        self._binance_ws_tasks[stream_symbol]=asyncio.create_task(consume(),name=f"binance-ws-{stream_symbol}")

    async def _binance_spot_ticker(self, symbol):
        stream_symbol,canonical=self._binance_symbol(symbol)
        await self._ensure_binance_ws(symbol)
        # Give the stream a short opportunity to provide its first live update.
        deadline=time.monotonic()+4.0
        while time.monotonic()<deadline:
            item=self._binance_ws_data.get(stream_symbol)
            if item and time.monotonic()-item["timestamp"]<=20:
                health=self.health["binance"]
                health.update(status="WORKING",route="WEBSOCKET",last_success=item["retrieved_at"],
                              last_checked=item["retrieved_at"])
                return {"exchange":"binance","market":"spot","symbol":canonical,
                        "last":item["last"],"change_pct":item["change_pct"],
                        "quote_volume":item["quote_volume"],"quote_volume_estimated":False,
                        "bid":item["bid"],"ask":item["ask"],"route_used":"WEBSOCKET",
                        "retrieved_at":item["retrieved_at"]}
            await asyncio.sleep(0.1)
        # Do not fall back to REST polling here: the stream is the live-price source.
        raise RuntimeError("Binance Spot WebSocket has not delivered a fresh ticker yet")

    async def _binance_rest_get(self, path, params):
        now=time.monotonic()
        if now<self._binance_rest_cooldown_until:
            raise RuntimeError(f"Binance Spot REST is rate-limited until {self._binance_rest_retry_at or 'cooldown expiry'}; WebSocket remains available for live prices")
        if self._binance_rest_http is None or self._binance_rest_http.is_closed:
            self._binance_rest_http=httpx.AsyncClient(timeout=httpx.Timeout(20.0,connect=10.0),
                headers={"User-Agent":"VANTEX-MarketData/1.0"})
        async with self._binance_rest_lock:
            wait=0.25-(time.monotonic()-self._binance_rest_last_request)
            if wait>0: await asyncio.sleep(wait)
            try:
                response=await self._binance_rest_http.get(f"{BINANCE_SPOT_PUBLIC_API_BASE}/{path.lstrip('/')}",params=params)
                self._binance_rest_last_request=time.monotonic()
                if response.status_code in (418,429):
                    body=response.text[:1000]
                    retry_seconds=0.0
                    retry_header=response.headers.get("Retry-After")
                    if retry_header:
                        try: retry_seconds=max(0.0,float(retry_header))
                        except ValueError: pass
                    import re as _re
                    match=_re.search(r"banned\s+until\s+(\d{13})",body,_re.IGNORECASE)
                    if match:
                        try:
                            expiry=datetime.fromtimestamp(int(match.group(1))/1000,tz=timezone.utc)
                            retry_seconds=max(retry_seconds,(expiry-datetime.now(timezone.utc)).total_seconds()+5)
                        except (ValueError,OverflowError,OSError): pass
                    retry_seconds=max(retry_seconds,900)
                    self._binance_rest_cooldown_until=time.monotonic()+retry_seconds
                    self._binance_rest_retry_at=(datetime.now(timezone.utc)+timedelta(seconds=retry_seconds)).isoformat()
                    h=self.health["binance"]
                    h.update(status="RATE_LIMITED",route="REST_RATE_LIMITED",failure_class="RATE_LIMITED",
                             retry_at=self._binance_rest_retry_at,last_error=body[:240],
                             last_checked=datetime.now(timezone.utc).isoformat())
                    response.raise_for_status()
                response.raise_for_status()
                self._binance_rest_last_request=time.monotonic()
                return response.json()
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in (418,429):
                    h=self.health["binance"]
                    h.update(status="DEGRADED",route="REST_FAILED",last_error=exc.response.text[:240],
                             last_checked=datetime.now(timezone.utc).isoformat())
                raise

    async def ticker(self, exchange_id, kind, symbol):
        if exchange_id not in EXCHANGE_IDS or kind not in MARKET_TYPES: raise ValueError("Unsupported exchange or market")
        if exchange_id=="binance" and kind=="spot":
            return await self._binance_spot_ticker(symbol)
        canonical,market,t,route=await self._execute(exchange_id,kind,{"symbol":symbol,"call":lambda ex,s: ex.fetch_ticker(s)})
        last=t.get("last") or t.get("close")
        if last is None or not math.isfinite(float(last)) or float(last)<=0: raise ValueError("The exchange returned no valid last price")
        quote_volume=t.get("quoteVolume"); estimated=False
        if quote_volume is None and t.get("baseVolume") is not None:
            quote_volume=float(t["baseVolume"])*float(last); estimated=True
        return {"exchange":exchange_id,"market":kind,"symbol":canonical,"last":float(last),
                "change_pct":t.get("percentage"),"quote_volume":quote_volume,
                "quote_volume_estimated":estimated,"bid":t.get("bid"),"ask":t.get("ask"),
                "route_used":"VPN" if route=="vpn" else "DIRECT",
                "retrieved_at":datetime.now(timezone.utc).isoformat()}

    async def ticker_with_fallback(self, exchange_id, kind, symbol):
        """User-facing quote fallback; alternate venue is explicitly identified as reference data."""
        try:
            data=await self.ticker(exchange_id,kind,symbol)
            data["requested_exchange"]=exchange_id; data["is_fallback"]=False
            return data
        except Exception as exc:
            primary_error=redact_secrets(exc)[:180]
        preferred=("okx","kraken","bitget","gate","mexc","cryptocom","coinbase","binance","bybit","kucoin")
        for fallback_id in (x for x in preferred if x!=exchange_id):
            try:
                data=await self.ticker(fallback_id,kind,symbol)
                data["requested_exchange"]=exchange_id; data["is_fallback"]=True
                data["data_source_exchange"]=fallback_id; data["primary_error"]=primary_error
                return data
            except Exception: continue
        raise RuntimeError(f"Requested exchange and all reference venues failed; primary error: {primary_error}")

    async def candles(self, exchange_id, kind, symbol, timeframe, limit=230, since=None):
        if exchange_id not in EXCHANGE_IDS or kind not in MARKET_TYPES: raise ValueError("Unsupported exchange or market")
        if timeframe not in TIMEFRAME_MS: raise ValueError("Unsupported timeframe")
        if exchange_id=="binance" and kind=="spot":
            stream_symbol,canonical=self._binance_symbol(symbol)
            cache_key=(stream_symbol,timeframe,int(limit),int(since or 0))
            cached=self._binance_candle_cache.get(cache_key)
            if cached and time.monotonic()-cached[0]<30:
                self._ok("binance","spot","rest-cache")
                self.health["binance"]["last_candle_route"]="REST_CACHE"
                return canonical,copy.deepcopy(cached[1])
            params={"symbol":stream_symbol,"interval":timeframe,"limit":max(1,min(int(limit),1000))}
            if since is not None: params["startTime"]=int(since)
            rows=await self._binance_rest_get("klines",params)
            normalized=[]
            for row in rows:
                if not isinstance(row,(list,tuple)) or len(row)<6: continue
                try:
                    normalized.append([int(row[0]),float(row[1]),float(row[2]),float(row[3]),
                                       float(row[4]),float(row[5])])
                except (TypeError,ValueError): continue
            if not normalized:
                raise RuntimeError("Binance returned no valid Spot candles")
            self._binance_candle_cache[cache_key]=(time.monotonic(),normalized)
            self.health["binance"].update(status="WORKING",route="REST",last_success=datetime.now(timezone.utc).isoformat(),
                last_checked=datetime.now(timezone.utc).isoformat(),last_error=None,failure_class=None,retry_at=None)
            self.health["binance"]["last_candle_route"]="REST"
            return canonical,copy.deepcopy(normalized)
        if exchange_id=="coinbase" and timeframe=="4h":
            raise ValueError("Coinbase does not accept native 4h candle granularity; use 1h or 1d on Coinbase")
        request_limit=max(limit,300) if exchange_id=="coinbase" else limit
        canonical,market,rows,route=await self._execute(exchange_id,kind,{"symbol":symbol,
            "call":lambda ex,s: ex.fetch_ohlcv(s,timeframe=timeframe,since=since,limit=request_limit)})
        # Return route metadata through manager state; candle row schema remains CCXT-compatible.
        self.health[exchange_id]["last_candle_route"]="VPN" if route=="vpn" else "DIRECT"
        return canonical,rows

    async def funding_history(self, exchange_id, symbol, start_ms, end_ms):
        ex=None; last_error=None
        routes=("direct","vpn") if EXCHANGE_VPN_PROXY_URL else ("direct",)
        for route in routes:
            try:
                ex=await self._get_route(exchange_id,"futures",route)
                if not ex.has.get("fetchFundingRateHistory"):
                    raise RuntimeError(f"{exchange_id} does not expose historical funding-rate history through this CCXT adapter")
                rows=[]; cursor=int(start_ms)
                for _ in range(25):
                    batch=await self._request(lambda: ex.fetch_funding_rate_history(symbol,since=cursor,limit=1000),attempts=3)
                    if not batch: break
                    rows.extend(batch)
                    stamps=[int(x.get("timestamp") or x.get("fundingTimestamp") or 0) for x in batch if isinstance(x,dict)]
                    latest=max(stamps,default=0)
                    if latest<=cursor or latest>=int(end_ms): break
                    cursor=latest+1
                events=normalize_funding_events(rows,int(start_ms),int(end_ms))
                if not validate_funding_coverage(events,int(start_ms),int(end_ms)):
                    raise RuntimeError("Exchange funding history does not cover the tested time range; Futures net results withheld")
                self._ok(exchange_id,"futures",route)
                return events
            except Exception as exc:
                last_error=exc; await self._handle_failure(exchange_id,"futures",exc,route)
        raise RuntimeError(f"Funding history unavailable on direct and VPN routes: {redact_secrets(last_error)[:180]}")

    async def close(self):
        ws_tasks=list(self._binance_ws_tasks.values())
        for task in ws_tasks:
            if not task.done(): task.cancel()
        if ws_tasks:
            await asyncio.gather(*ws_tasks,return_exceptions=True)
        self._binance_ws_tasks.clear()
        if self._binance_ws_session is not None and not self._binance_ws_session.closed:
            try: await self._binance_ws_session.close()
            except Exception: log.exception("Binance WebSocket session close failed")
        if self._binance_rest_http is not None and not self._binance_rest_http.is_closed:
            try: await self._binance_rest_http.aclose()
            except Exception: log.exception("Binance REST client close failed")
        for client_key,ex in list(self.clients.items()):
            try: await ex.close()
            except Exception: log.exception("Exchange close failed for %s",client_key)
        self.clients.clear()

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
RUNTIME_SESSION_ID=str(uuid.uuid4())
RUNTIME_PREVIOUS_SESSION=None
RUNTIME_HEARTBEAT_SECONDS=30
SCANNER_RUNTIME_COUNTS={"duplicate_attempt":0,"cooldown_skipped":0,"catalogue_failures":0,"last_cycle_at":None,"last_cycle_seconds":None,"universe_jobs":0,"universe_symbols":0,"universe_by_venue_market":{}}
WORKER_STATES={"runtime_heartbeat":False,"price_alerts":False,"notifications":False,"shadow_tracker":False,"auto_signal_discovery":False,"signal_distribution":False,"prediction_game":False,"signal_reports":False,"signal_events":False,"telegram_polling":False,"lease_heartbeat":False}
def rate_allowed(user_id,command,seconds):
    now=asyncio.get_running_loop().time()
    key=(user_id,command)
    previous=COMMAND_LAST_RUN.get(key,0.0)
    if now-previous<seconds: return False
    COMMAND_LAST_RUN[key]=now
    return True

async def begin_runtime_session():
    """Persist a process session and infer downtime from the last durable heartbeat."""
    global RUNTIME_PREVIOUS_SESSION
    now=datetime.now(timezone.utc)
    previous_rows=await store.get_rows("vantex_runtime_sessions",{
        "select":"session_id,status,started_at,last_heartbeat_at,ended_at,uptime_seconds,stop_reason",
        "order":"started_at.desc","limit":"1"})
    if previous_rows:
        previous=previous_rows[0]
        reference=previous.get("last_heartbeat_at") or previous.get("ended_at") or previous.get("started_at")
        try:
            reference_dt=datetime.fromisoformat(str(reference).replace("Z","+00:00"))
            if reference_dt.tzinfo is None: reference_dt=reference_dt.replace(tzinfo=timezone.utc)
            gap=max(0,int((now-reference_dt).total_seconds()))
        except Exception:
            gap=None
        if previous.get("status")=="running":
            try:
                started_dt=datetime.fromisoformat(str(previous["started_at"]).replace("Z","+00:00"))
                hb_dt=datetime.fromisoformat(str(previous.get("last_heartbeat_at") or previous["started_at"]).replace("Z","+00:00"))
                if started_dt.tzinfo is None: started_dt=started_dt.replace(tzinfo=timezone.utc)
                if hb_dt.tzinfo is None: hb_dt=hb_dt.replace(tzinfo=timezone.utc)
                previous_uptime=max(0,int((hb_dt-started_dt).total_seconds()))
            except Exception:
                previous_uptime=int(previous.get("uptime_seconds") or 0)
            await store.patch("vantex_runtime_sessions",{"session_id":f"eq.{previous['session_id']}"},{
                "status":"interrupted","ended_at":previous.get("last_heartbeat_at") or previous.get("started_at"),
                "uptime_seconds":previous_uptime,"estimated_downtime_seconds":gap,
                "interruption_detected_at":now.isoformat(),"stop_reason":"UNEXPECTED_STOP_OR_HOST_SLEEP"})
            RUNTIME_PREVIOUS_SESSION={"status":"interrupted","uptime_seconds":previous_uptime,
                "estimated_downtime_seconds":gap,"stop_reason":"UNEXPECTED_STOP_OR_HOST_SLEEP",
                "started_at":previous.get("started_at"),"last_heartbeat_at":previous.get("last_heartbeat_at")}
        else:
            await store.patch("vantex_runtime_sessions",{"session_id":f"eq.{previous['session_id']}"},{
                "estimated_downtime_seconds":gap})
            RUNTIME_PREVIOUS_SESSION={"status":previous.get("status"),"uptime_seconds":int(previous.get("uptime_seconds") or 0),
                "estimated_downtime_seconds":gap,"stop_reason":previous.get("stop_reason"),
                "started_at":previous.get("started_at"),"last_heartbeat_at":previous.get("last_heartbeat_at"),
                "ended_at":previous.get("ended_at")}
    await store.insert("vantex_runtime_sessions",{
        "session_id":RUNTIME_SESSION_ID,"owner_id":INSTANCE_OWNER_ID,"status":"running",
        "started_at":now.isoformat(),"last_heartbeat_at":now.isoformat(),
        "heartbeat_interval_seconds":RUNTIME_HEARTBEAT_SECONDS,"uptime_seconds":0,
        "stop_reason":None})

async def runtime_heartbeat_worker():
    while True:
        await asyncio.sleep(RUNTIME_HEARTBEAT_SECONDS)
        now=datetime.now(timezone.utc)
        uptime=max(0,int(time.monotonic()-PROCESS_STARTED_AT))
        try:
            changed=await store.patch("vantex_runtime_sessions",{"session_id":f"eq.{RUNTIME_SESSION_ID}","status":"eq.running"},{
                "last_heartbeat_at":now.isoformat(),"uptime_seconds":uptime})
            if not changed:
                log.error("Runtime heartbeat row was not updated; runtime history may be incomplete")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Could not persist VANTEX runtime heartbeat")

async def finish_runtime_session():
    now=datetime.now(timezone.utc)
    try:
        await store.patch("vantex_runtime_sessions",{"session_id":f"eq.{RUNTIME_SESSION_ID}"},{
            "status":"stopped","ended_at":now.isoformat(),"last_heartbeat_at":now.isoformat(),
            "uptime_seconds":max(0,int(time.monotonic()-PROCESS_STARTED_AT)),"stop_reason":"GRACEFUL_SHUTDOWN"})
    except Exception:
        log.exception("Could not persist clean VANTEX shutdown")


def _duration_text(seconds):
    if seconds is None: return "غير متاح"
    seconds=max(0,int(seconds)); days,rem=divmod(seconds,86400); hours,rem=divmod(rem,3600); minutes,secs=divmod(rem,60)
    parts=[]
    if days: parts.append(f"{days} يوم")
    if hours: parts.append(f"{hours} ساعة")
    if minutes: parts.append(f"{minutes} دقيقة")
    if not parts or (not days and not hours and not minutes): parts.append(f"{secs} ثانية")
    return " و ".join(parts)

async def runtime_admin_report():
    current=RUNTIME_MONITOR.snapshot(active_workers=WORKER_STATES)
    rows=await store.get_rows("vantex_runtime_sessions",{
        "select":"status,started_at,last_heartbeat_at,ended_at,uptime_seconds,estimated_downtime_seconds,stop_reason,interruption_detected_at",
        "order":"started_at.desc","limit":"8"})
    lines=["<b>مراقبة تشغيل VANTEX</b>",
        f"حالة العملية الحالية: <b>{'تعمل' if any(WORKER_STATES.values()) else 'غير نشطة/لم تبدأ المهام'}</b>",
        f"مدة التشغيل الحالية: <b>{_duration_text(current.get('uptime_seconds'))}</b>",
        f"عدد المهام النشطة: <b>{current.get('worker_count',0)}</b>",
        f"معرّف الجلسة: <code>{html.escape(RUNTIME_SESSION_ID[:8])}</code>"]
    if rows:
        latest=rows[0]
        lines.append("\n<b>الجلسة الحالية</b>")
        lines.append(f"الحالة: <code>{html.escape(str(latest.get('status')))}</code>")
        lines.append(f"بدأت: <code>{html.escape(str(latest.get('started_at') or '—'))}</code>")
        lines.append(f"آخر نبضة محفوظة: <code>{html.escape(str(latest.get('last_heartbeat_at') or '—'))}</code>")
    previous=rows[1] if len(rows)>1 else None
    if previous:
        lines.append("\n<b>آخر جلسة سابقة</b>")
        lines.append(f"الحالة: <code>{html.escape(str(previous.get('status')))}</code>")
        lines.append(f"مدة العمل: <b>{_duration_text(previous.get('uptime_seconds'))}</b>")
        if previous.get("estimated_downtime_seconds") is not None:
            lines.append(f"الانقطاع المقدّر حتى عودة الخدمة: <b>{_duration_text(previous.get('estimated_downtime_seconds'))}</b>")
        lines.append(f"سبب التوقف المسجل: <code>{html.escape(str(previous.get('stop_reason') or 'غير محدد'))}</code>")
    elif RUNTIME_PREVIOUS_SESSION:
        previous=RUNTIME_PREVIOUS_SESSION
        lines.append("\n<b>آخر جلسة سابقة</b>")
        lines.append(f"الحالة: <code>{html.escape(str(previous.get('status')))}</code>")
        lines.append(f"مدة العمل: <b>{_duration_text(previous.get('uptime_seconds'))}</b>")
        if previous.get("estimated_downtime_seconds") is not None:
            lines.append(f"الانقطاع المقدّر حتى عودة الخدمة: <b>{_duration_text(previous.get('estimated_downtime_seconds'))}</b>")
        lines.append(f"سبب التوقف المسجل: <code>{html.escape(str(previous.get('stop_reason') or 'غير محدد'))}</code>")
    lines.append("\n<b>سجل الجلسات الأخيرة</b>")
    for row in rows[:6]:
        lines.append(f"• {html.escape(str(row.get('status')))} | uptime={_duration_text(row.get('uptime_seconds'))} | start={html.escape(str(row.get('started_at') or '—'))}")
    lines.append("\nملاحظة: الانقطاع بين آخر نبضة وعودة الخدمة تقديري، وقد يشمل غفوة Render أو انهيار العملية أو انقطاع الاتصال بقاعدة البيانات. لا يمكن للتطبيق تحديد السبب الدقيق أثناء توقفه.")
    return "\n".join(lines)


def keyboard(lang, admin=False):
    labels = {
      "ar": ["أسعار العملات", "الإشارات", "تخصيص الإشارات", "لعبة التوقعات", "الاشتراكات", "المكافآت", "الإعدادات", "اللغة"],
      "en": ["Coin prices", "Signals", "Signal preferences", "Prediction game", "Plans", "Rewards", "Settings", "Language"],
      "hi": ["कॉइन की कीमतें", "सिग्नल", "सिग्नल प्राथमिकताएँ", "अनुमान खेल", "योजनाएँ", "रिवॉर्ड", "सेटिंग्स", "भाषा"]
    }.get(lang, ["Coin prices", "Signals", "Signal preferences", "Prediction game", "Plans", "Rewards", "Settings", "Language"])
    actions = ["market", "signals", "sigprefs", "game", "plans", "rewards", "settings", "language"]
    rows = [[InlineKeyboardButton(text=labels[i], callback_data=actions[i])] for i in range(len(actions))]
    if admin:
        rows.append([InlineKeyboardButton(text=TEXT[lang]["admin"], callback_data="admin")])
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
    bot_display_name=await store.setting("bot_display_name",BOT_NAME)
    welcome=TEXT[l]["welcome"].replace("VANTEX Trading Bot",html.escape(str(bot_display_name)))
    if m.from_user.id!=ADMIN_ID:
        missing=await verify_required_channels(m.from_user.id,force=True)
        if missing:
            await m.answer(welcome)
            await send_channel_gate(m.chat.id,missing,l)
            return
    await m.answer(welcome,reply_markup=keyboard(l,m.from_user.id==ADMIN_ID))

@dp.message(Command("help"))
async def help_cmd(m:Message):
    l=await store.language(m.from_user.id)
    await m.answer(user_text(l, "help"),
                   reply_markup=keyboard(l,m.from_user.id==ADMIN_ID))

@dp.message(Command("language"))
async def language_cmd(m:Message):
    l=await store.language(m.from_user.id)
    await m.answer(TEXT[l]["lang"],reply_markup=lang_keyboard())

@dp.message(Command("price"))
async def price_cmd(m:Message):
    lang=await store.language(m.from_user.id); parts=(m.text or "").split()
    if len(parts)!=4:
        await m.answer(TEXT[lang]["price_help"]); return
    _,symbol,exchange_id,kind=parts
    try:
        d=await exchanges.ticker_with_fallback(exchange_id.lower(),kind.lower(),symbol.upper())
        volume_label=user_text(lang,"volume_estimated") if d.get("quote_volume_estimated") else user_text(lang,"volume_24h")
        fallback_note = ""
        if d.get("is_fallback"):
            fallback_note = {"ar": f"\nمصدر السعر البديل: {d['exchange'].upper()} (تعذر المصدر المطلوب: {d['requested_exchange'].upper()})",
                "en": f"\nReference price source: {d['exchange'].upper()} (requested: {d['requested_exchange'].upper()} unavailable)",
                "hi": f"\nसंदर्भ मूल्य स्रोत: {d['exchange'].upper()} (अनुरोधित स्रोत {d['requested_exchange'].upper()} उपलब्ध नहीं है)"}.get(lang, "")
        await m.answer(f'<b>{d["exchange"].upper()} | {html.escape(user_text(lang,d["market"]))}</b>\n'
          f'{html.escape(d["symbol"])}{html.escape(fallback_note)}\n{user_text(lang,"last_price")}: <code>{d["last"]}</code>\n'
          f'{user_text(lang,"change_24h")}: <code>{d["change_pct"] if d["change_pct"] is not None else "N/A"}%</code>\n'
          f'{volume_label}: <code>{d["quote_volume"] if d["quote_volume"] is not None else "N/A"}</code>\n'
          f'{user_text(lang,"updated_at")}: <code>{d["retrieved_at"]}</code>')
    except Exception as e:
        log.warning("ticker failed: %s",redact_secrets(e)); await m.answer(user_text(lang,"market_error"))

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
    lang=await store.language(c.from_user.id)
    kb=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=user_text(lang,"history_title"),callback_data="sighist:all")],
        [InlineKeyboardButton(text=user_text(lang,"history_90"),callback_data="sighist:90"),
         InlineKeyboardButton(text=user_text(lang,"history_80"),callback_data="sighist:80")],
        [InlineKeyboardButton(text=user_text(lang,"history_70"),callback_data="sighist:70")]])
    await c.message.answer(TEXT[lang]["signals"]+"\n"+TEXT[lang]["signals_status"],reply_markup=kb)
    await c.answer()

@dp.callback_query(F.data=="market")
async def market_cb(c:CallbackQuery):
    try:
        rows=await store.get_rows("market_registry",{"select":"symbol,enabled","enabled":"eq.true","order":"symbol.asc","limit":"80"})
        symbols=[x["symbol"] for x in rows]
        if not symbols:
            symbols=["BTC","ETH","BNB","SOL","XRP","DOGE","ADA","LINK"]
        buttons=[[InlineKeyboardButton(text=s,callback_data=f"coin:{s}")] for s in symbols[:80]]
        lang=await store.language(c.from_user.id)
        await c.message.answer(user_text(lang,"choose_coin"),reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    except Exception:
        log.exception("Coin menu failed")
        lang=await store.language(c.from_user.id)
        await c.answer(user_text(lang,"market_error"),show_alert=True)
        return
    await c.answer()

@dp.callback_query(F.data.startswith("coin:"))
async def coin_selected(c:CallbackQuery):
    symbol=c.data.split(":",1)[1].upper()
    rows=[]
    lang=await store.language(c.from_user.id)
    for kind in ("spot","futures"):
        label=user_text(lang,kind)
        venues=list(EXCHANGE_IDS)
        for offset in range(0,len(venues),2):
            pair=venues[offset:offset+2]
            rows.append([InlineKeyboardButton(text=f"{EXCHANGE_DISPLAY_NAMES[exid]} {label}",
                callback_data=f"quote:{symbol}:{exid}:{kind}") for exid in pair])
    kb=InlineKeyboardMarkup(inline_keyboard=rows)
    await c.message.answer(f"{html.escape(symbol)}/USDT — {user_text(lang,'choose_exchange')}",reply_markup=kb)
    await c.answer()

@dp.callback_query(F.data.startswith("quote:"))
async def quote_selected(c:CallbackQuery):
    lang=await store.language(c.from_user.id)
    try:
        _,base,exchange_id,kind=c.data.split(":")
        d=await exchanges.ticker_with_fallback(exchange_id,kind,f"{base}/USDT")
        volume_label=user_text(lang,"volume_estimated") if d.get("quote_volume_estimated") else user_text(lang,"volume_24h")
        fallback_note = ""
        if d.get("is_fallback"):
            fallback_note = {"ar": f"\nمصدر السعر البديل: {d['exchange'].upper()} (تعذر المصدر المطلوب: {d['requested_exchange'].upper()})",
                "en": f"\nReference price source: {d['exchange'].upper()} (requested: {d['requested_exchange'].upper()} unavailable)",
                "hi": f"\nसंदर्भ मूल्य स्रोत: {d['exchange'].upper()} (अनुरोधित स्रोत {d['requested_exchange'].upper()} उपलब्ध नहीं है)"}.get(lang, "")
        text=(f"<b>{html.escape(d['exchange'].upper())} · {html.escape(user_text(lang,d['market']))}</b>\n"
              f"{html.escape(d['symbol'])}{html.escape(fallback_note)}\n"
              f"{user_text(lang,'last_price')}: <code>{d['last']}</code>\n"
              f"{user_text(lang,'change_24h')}: <code>{d['change_pct'] if d['change_pct'] is not None else 'N/A'}%</code>\n"
              f"{volume_label}: <code>{d['quote_volume'] if d['quote_volume'] is not None else 'N/A'}</code>\n"
              f"{user_text(lang,'updated_at')}: <code>{d['retrieved_at']}</code>")
        await c.message.answer(text)
        await c.answer()
    except Exception as exc:
        log.warning("Interactive ticker failed: %s",redact_secrets(exc))
        await c.answer(user_text(lang,"market_error"),show_alert=True)

def admin_panel_keyboard(lang="ar"):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=admin_text(lang,"plans"),callback_data="adm:plans"),
         InlineKeyboardButton(text=admin_text(lang,"campaign"),callback_data="adm:campaign")],
        [InlineKeyboardButton(text=admin_text(lang,"rewards"),callback_data="adm:rewards")],
        [InlineKeyboardButton(text=admin_text(lang,"channels"),callback_data="adm:channels"),
         InlineKeyboardButton(text=admin_text(lang,"filters"),callback_data="adm:filters")],
        [InlineKeyboardButton(text=admin_text(lang,"identity"),callback_data="adm:identity")],
        [InlineKeyboardButton(text=admin_text(lang,"tracker"),callback_data="adm:tracker"),
         InlineKeyboardButton(text=admin_text(lang,"affiliates"),callback_data="adm:affiliates")],
        [InlineKeyboardButton(text=admin_text(lang,"automation"),callback_data="adm:automation")],
        [InlineKeyboardButton(text="حدود الاستخدام / Limits",callback_data="adm:limits")],
        [InlineKeyboardButton(text=admin_text(lang,"performance"),callback_data="adm:performance")],
        [InlineKeyboardButton(text=user_text(lang,"scanner_title"),callback_data="adm:scanner")],
        [InlineKeyboardButton(text="🖥️ حالة السيرفر ومدة التشغيل",callback_data="adm:runtime")],
        [InlineKeyboardButton(text="⚙️ جميع الإعدادات / All settings",callback_data="adm_edit_section:all")],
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
        await c.answer(user_text(await store.language(c.from_user.id),"admin_only"),show_alert=True); return
    _,key,value=c.data.split(":",2)
    if key not in {"shadow_tracking_enabled","first100_enabled","auto_signal_enabled","admin_signal_reports_enabled"} or value not in {"true","false"}:
        await c.answer(user_text(await store.language(c.from_user.id),"invalid_action"),show_alert=True); return
    try:
        parsed=await apply_admin_setting(c.from_user.id,key,value)
        l=await store.language(c.from_user.id)
        await c.message.edit_text(await admin_home_text(l),reply_markup=admin_panel_keyboard(l))
        await c.answer(admin_text(l,"saved"))
    except Exception:
        log.exception("Admin quick action failed")
        await c.answer(user_text(await store.language(c.from_user.id),"admin_update_failed"),show_alert=True)

@dp.callback_query(F.data.startswith("sigreport:"))
async def signal_report_callback(c:CallbackQuery):
    if c.from_user.id!=ADMIN_ID:
        await c.answer(user_text(await store.language(c.from_user.id),"admin_only"),show_alert=True); return
    period=c.data.split(":",1)[1]
    if period not in {"day","week","month"}:
        await c.answer(user_text(await store.language(c.from_user.id),"admin_invalid_period"),show_alert=True); return
    lang=await store.language(c.from_user.id)
    try:
        await c.message.edit_text(await build_signal_performance_report(lang,period),reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=admin_text(lang,"performance"),callback_data="adm:performance")],
            [InlineKeyboardButton(text=admin_text(lang,"back"),callback_data="adm:home")]]))
    except Exception:
        log.exception("Signal report callback failed"); await c.answer(admin_text(lang,"error"),show_alert=True); return
    await c.answer()

@dp.callback_query(F.data.startswith("adm:"))
async def admin_sections(c:CallbackQuery):
    if c.from_user.id!=ADMIN_ID: await c.answer(user_text(await store.language(c.from_user.id),"admin_only"),show_alert=True); return
    section=c.data.split(":",1)[1]
    l=await store.language(c.from_user.id)
    back=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✏️ تعديل إعدادات هذا القسم",callback_data=f"adm_edit_section:{section}")],
        [InlineKeyboardButton(text=admin_text(l,"back"),callback_data="adm:home")],
        [InlineKeyboardButton(text=admin_text(l,"refresh"),callback_data=f"adm:{section}")],
    ])
    try:
        if section=="home":
            await c.message.edit_text(await admin_home_text(l),reply_markup=admin_panel_keyboard(l))
        elif section=="plans":
            keys=("vip_price_stars","vip_pro_price_stars","vip_annual_price_stars","vip_pro_annual_price_stars",
                  "vip_daily_price_stars","vip_weekly_price_stars","vip_pro_daily_price_stars","vip_pro_weekly_price_stars",
                  "vip_duration_days","vip_pro_duration_days","points_cost_vip_daily","points_cost_vip_weekly","points_cost_vip_monthly",
                  "points_cost_vip_pro_daily","points_cost_vip_pro_weekly","points_cost_vip_pro_monthly","free_daily_signal_limit",
                  f"subscription_message_{l}")
            values={k:await store.setting(k,None) for k in keys}
            body=f"<b>{admin_text(l,'plans')}</b>\n{html.escape(json.dumps(values,ensure_ascii=False))}\n\n{admin_text(l,'plans_hint')}\n{admin_text(l,'use_set')}\n/set subscription_message_{l} your custom text"
            await c.message.edit_text(body,reply_markup=back)
        elif section=="rewards":
            keys=("registration_points","referral_points","channel_points","profile_points","activity_3d_points","activity_7d_points","activity_30d_points",
                  "game_points_correct","game_points_participation","game_points_invite","adsgram_reward_points","adsgram_daily_limit",
                  "game_reward_exact","game_reward_very_close","game_reward_close","game_reward_encouragement",
                  "game_weekly_prize_1","game_weekly_prize_2_3","game_weekly_prize_4_10",
                  "points_cost_vip_daily","points_cost_vip_weekly","points_cost_vip_monthly",
                  "points_cost_vip_pro_daily","points_cost_vip_pro_weekly","points_cost_vip_pro_monthly")
            values={key:await store.setting(key,0) for key in keys}
            reward_kb=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✏️ تعديل النقاط والمكافآت",callback_data="adm_edit_section:rewards")],
                [InlineKeyboardButton(text="العودة للوحة",callback_data="adm:home")],
                [InlineKeyboardButton(text="تحديث",callback_data="adm:rewards")]])
            body=f"<b>{admin_text(l,'rewards')}</b>\n{html.escape(json.dumps(values,ensure_ascii=False))}\n\nيمكن تعديل نقاط التسجيل والإحالة والاشتراك والملف والنشاط والإعلانات والتوقعات، وكذلك تكلفة استبدال النقاط باشتراكات VIP."
            await c.message.edit_text(body,reply_markup=reward_kb)
        elif section=="campaign":
            rows=await store.get_rows("first100_campaign",{"select":"*","id":"eq.1","limit":"1"})
            awards=await store.get_rows("first100_awards",{"select":"telegram_id"})
            enabled=bool(await store.setting("first100_enabled",True))
            body=f"<b>{admin_text(l,'campaign')}</b>\n{html.escape(json.dumps(rows[0] if rows else {},ensure_ascii=False,default=str))}\n{admin_text(l,'awarded')}: {len(awards)}\n{admin_text(l,'use_set')}\n/set first100_max_users 100\n/set first100_reward_days 30\n/set first100_starts_at 2026-12-10T08:00:00+00:00\n/set first100_ends_at none"
            kb=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=admin_text(l,"disable" if enabled else "enable"),callback_data=f"admact:first100_enabled:{str(not enabled).lower()}")],
                [InlineKeyboardButton(text="✏️ تعديل إعدادات الحملة",callback_data="adm_edit_section:campaign")],
                [InlineKeyboardButton(text=admin_text(l,"back"),callback_data="adm:home")]])
            await c.message.edit_text(body,reply_markup=kb)
        elif section=="identity":
            values={key:await store.setting(key,None) for key in ("bot_display_name","bot_description","bot_short_description")}
            body=f"<b>{admin_text(l,'identity')}</b>\n{html.escape(json.dumps(values,ensure_ascii=False))}\n/set bot_display_name VANTEX Trading Bot\n/set bot_description Your description\n/set bot_short_description Short description"
            await c.message.edit_text(body,reply_markup=back)
        elif section=="channels":
            channels=await store.setting("mandatory_channels",[])
            await c.message.edit_text(f"<b>{admin_text(l,'channels')}</b>\n{html.escape(json.dumps(channels,ensure_ascii=False))}\n{admin_text(l,'use_set')}\n/set mandatory_channels https://t.me/channel1,https://t.me/channel2\n/set mandatory_channels none",reply_markup=back)
        elif section=="limits":
            keys=("free_daily_signal_limit","vip_daily_signal_limit","vip_pro_daily_signal_limit","price_alert_limit",
                  "free_price_alert_limit","vip_price_alert_limit","vip_pro_price_alert_limit")
            values={key:await store.setting(key,None) for key in keys}
            await c.message.edit_text(f"<b>حدود الاستخدام / Usage limits</b>\n{html.escape(json.dumps(values,ensure_ascii=False))}\nاضغط تعديل الإعدادات لتغيير أي قيمة.",reply_markup=back)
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
                [InlineKeyboardButton(text="✏️ تعديل إعدادات المتتبع",callback_data="adm_edit_section:tracker")],
                [InlineKeyboardButton(text=admin_text(l,"back"),callback_data="adm:home")]])
            await c.message.edit_text(f"<b>{admin_text(l,'tracker')}</b>\n{html.escape(json.dumps(values,ensure_ascii=False))}\n\n{admin_text(l,'tracker_hint')}\n{admin_text(l,'use_set')}",reply_markup=kb)
        elif section=="runtime":
            await c.message.edit_text(await runtime_admin_report(),reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔄 تحديث",callback_data="adm:runtime")],
                [InlineKeyboardButton(text=admin_text(l,"back"),callback_data="adm:home")]]))
        elif section=="scanner":
            rows=await store.get_rows("scanner_diagnostics",{"select":"exchange_id,market_type,symbol,timeframe,status,reason,details,created_at","order":"created_at.desc","limit":"200"})
            counts={}; rejection_reasons={}; distribution_counts={}
            for row in rows:
                counts[row["status"]]=counts.get(row["status"],0)+1
                if row["status"]=="rejected":
                    reason=(row.get("reason") or "unspecified")[:150]
                    rejection_reasons[reason]=rejection_reasons.get(reason,0)+1
                distribution=(row.get("details") or {}).get("distribution") or {}
                if distribution.get("status"):
                    key=distribution["status"]
                    distribution_counts[key]=distribution_counts.get(key,0)+1
            configured=await store.setting("auto_signal_exchanges",list(EXCHANGE_IDS))
            distribution_jobs=await store.get_rows("signal_distribution_jobs",{"select":"status,last_error,attempts","order":"created_at.desc","limit":"500"})
            queue_counts={}
            for job in distribution_jobs: queue_counts[job.get("status","unknown")]=queue_counts.get(job.get("status","unknown"),0)+1
            outbox=await store.get_rows("notification_outbox",{"select":"status","order":"created_at.desc","limit":"500"})
            outbox_counts={}
            for item in outbox: outbox_counts[item.get("status","unknown")]=outbox_counts.get(item.get("status","unknown"),0)+1
            health={k:{"status":v.get("status"),"route":v.get("route"),"failure_class":v.get("failure_class"),"last_success":v.get("last_success"),"retry_at":v.get("retry_at"),"last_error":v.get("last_error")} for k,v in exchanges.health.items()}
            recent=[]
            for x in rows[:20]:
                distribution=(x.get("details") or {}).get("distribution") or {}
                recent.append(f"{x['exchange_id']} {x['market_type']} {x['symbol']} {x['timeframe']} — {x['status']}: {str(x.get('reason') or '')[:140]} | distribution={json.dumps(distribution,ensure_ascii=False)[:180]}")
            body=f"<b>{user_text(l,'scanner_title')}</b>\nConfigured: <code>{html.escape(json.dumps(configured,ensure_ascii=False))}</code>\nMarkets: spot + linear stablecoin Futures where the venue actually lists them. Timeframes: 15m, 1h, 4h, 1d.\nScheduler: <code>{html.escape(json.dumps(SCANNER_RUNTIME_COUNTS,ensure_ascii=False))}</code>\nCounts: {html.escape(json.dumps(counts,ensure_ascii=False))}\nRejection reasons: {html.escape(json.dumps(rejection_reasons,ensure_ascii=False))}\nDistribution diagnostics: {html.escape(json.dumps(distribution_counts,ensure_ascii=False))}\nDistribution jobs: {html.escape(json.dumps(queue_counts,ensure_ascii=False))}\nTelegram outbox: {html.escape(json.dumps(outbox_counts,ensure_ascii=False))}\nExchange health: <code>{html.escape(json.dumps(health,ensure_ascii=False))}</code>\n\n"+"\n".join(html.escape(x) for x in recent)
            await c.message.edit_text(body or user_text(l,"scanner_no_data"),reply_markup=back)
        elif section=="performance":
            body=await build_signal_performance_report(l,"all")
            await c.message.edit_text(body,reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=admin_text(l,"daily_report"),callback_data="sigreport:day"),
                 InlineKeyboardButton(text=admin_text(l,"weekly_report"),callback_data="sigreport:week")],
                [InlineKeyboardButton(text=admin_text(l,"monthly_report"),callback_data="sigreport:month")],
                [InlineKeyboardButton(text=admin_text(l,"back"),callback_data="adm:home")]]))
        elif section=="automation":
            keys=("auto_signal_enabled","auto_signal_interval_seconds","auto_signal_batch_size","admin_signal_reports_enabled","auto_signal_exchanges",
                  "auto_signal_markets","auto_signal_timeframes","game_points_correct","game_points_participation",
                  "game_points_invite","game_reward_exact","game_reward_very_close","game_reward_close",
                  "game_reward_encouragement","game_weekly_prize_1","game_weekly_prize_2_3","game_weekly_prize_4_10",
                  "adsgram_reward_points","adsgram_daily_limit")
            values={k:await store.setting(k,None) for k in keys}
            enabled=bool(await store.setting("auto_signal_enabled",True))
            reports_enabled=bool(await store.setting("admin_signal_reports_enabled",True))
            kb=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=admin_text(l,"disable" if enabled else "enable"),
                    callback_data=f"admact:auto_signal_enabled:{str(not enabled).lower()}")],
                [InlineKeyboardButton(text=admin_text(l,"reports_enabled" if reports_enabled else "reports_disabled"),
                    callback_data=f"admact:admin_signal_reports_enabled:{str(not reports_enabled).lower()}")],
                [InlineKeyboardButton(text="✏️ تعديل إعدادات التشغيل",callback_data="adm_edit_section:automation")],
                [InlineKeyboardButton(text=admin_text(l,"back"),callback_data="adm:home")]])
            commands=("/set game_points_correct N\n/set game_points_participation N\n/set game_points_invite N\n"
                "/set game_reward_exact N\n/set game_reward_very_close N\n/set game_reward_close N\n"
                "/set game_reward_encouragement N\n/set game_weekly_prize_1 N\n/set game_weekly_prize_2_3 N\n"
                "/set game_weekly_prize_4_10 N\n/set adsgram_reward_points N\n/set adsgram_daily_limit N")
            await c.message.edit_text(f"<b>{admin_text(l,'automation')}</b>\n{html.escape(json.dumps(values,ensure_ascii=False))}\n\n{admin_text(l,'use_set')}\n<code>{commands}</code>",reply_markup=kb)
        elif section=="affiliates":
            links=await store.get_rows("affiliate_links",{"select":"exchange_name,url,enabled,sort_order","order":"sort_order.asc"})
            body="<b>"+admin_text(l,"affiliates")+"</b>\n"+html.escape(json.dumps(links,ensure_ascii=False))
            await c.message.edit_text((body if links else body+"\n"+admin_text(l,"empty"))+"\n/affiliate_add Binance https://example.com description\n/affiliate_remove Binance",reply_markup=back)
        else:
            await c.answer(user_text(await store.language(c.from_user.id),"admin_unknown_section"),show_alert=True); return
        try:
            await store.audit(c.from_user.id,"admin_section:"+section)
        except Exception:
            log.warning("Admin section audit failed: %s",section,exc_info=True)
    except Exception as exc:
        log.exception("Admin section load failed: %s",section)
        await c.answer((admin_text(l,"error")+": "+str(exc)[:180]),show_alert=True); return
    await c.answer()

ALLOWED_ADMIN_SETTINGS={"shadow_fee_rate","shadow_slippage_rate","shadow_max_holding_bars","shadow_tracking_enabled","vip_price_stars","vip_pro_price_stars","vip_annual_price_stars","vip_pro_annual_price_stars","vip_duration_days","vip_pro_duration_days","free_daily_signal_limit","price_alert_limit","free_price_alert_limit","vip_price_alert_limit","vip_pro_price_alert_limit","referral_points","registration_points","channel_points","profile_points","activity_3d_points","activity_7d_points","activity_30d_points","points_per_vip_day","free_benefits","vip_benefits","vip_pro_benefits","first100_enabled","first100_max_users","first100_reward_days","first100_starts_at","first100_ends_at","mandatory_channels","signal_mode","max_spread_pct","min_quote_volume_usdt","min_confluence_score",
"min_strategy_agreement","min_relative_volume",
"auto_signal_enabled","auto_signal_interval_seconds","auto_signal_batch_size","admin_signal_reports_enabled","vip_daily_signal_limit","vip_pro_daily_signal_limit",
"auto_signal_exchanges","auto_signal_markets","auto_signal_timeframes",
"signal_detail_level_free","signal_detail_level_vip","signal_detail_level_vip_pro","signal_tp_close_allocations",
"game_points_correct","game_points_participation","game_points_invite",
"game_reward_exact","game_reward_very_close","game_reward_close","game_reward_encouragement",
"game_weekly_prize_1","game_weekly_prize_2_3","game_weekly_prize_4_10",
"adsgram_reward_points","adsgram_daily_limit",
"vip_daily_price_stars","vip_weekly_price_stars","vip_daily_duration_days","vip_weekly_duration_days",
"vip_pro_daily_price_stars","vip_pro_weekly_price_stars","vip_pro_daily_duration_days","vip_pro_weekly_duration_days",
"points_cost_vip_daily","points_cost_vip_weekly","points_cost_vip_monthly",
"points_cost_vip_pro_daily","points_cost_vip_pro_weekly","points_cost_vip_pro_monthly",
"subscription_message_ar","subscription_message_en","subscription_message_hi",
"exchange_links_message_ar","exchange_links_message_en","exchange_links_message_hi",
"bot_display_name","bot_description","bot_short_description",
"shadow_fee_rate_binance_spot","shadow_fee_rate_binance_futures",
"shadow_fee_rate_bybit_spot","shadow_fee_rate_bybit_futures",
"shadow_fee_rate_okx_spot","shadow_fee_rate_okx_futures",
"shadow_fee_rate_binance_spot","shadow_fee_rate_binance_futures","shadow_fee_rate_coinbase_spot","shadow_fee_rate_coinbase_futures","shadow_fee_rate_okx_spot","shadow_fee_rate_okx_futures","shadow_fee_rate_bybit_spot","shadow_fee_rate_bybit_futures","shadow_fee_rate_kraken_spot","shadow_fee_rate_kraken_futures","shadow_fee_rate_bitget_spot","shadow_fee_rate_bitget_futures","shadow_fee_rate_gate_spot","shadow_fee_rate_gate_futures","shadow_fee_rate_mexc_spot","shadow_fee_rate_mexc_futures","shadow_fee_rate_kucoin_spot","shadow_fee_rate_kucoin_futures","shadow_fee_rate_cryptocom_spot","shadow_fee_rate_cryptocom_futures"}

ADMIN_EDIT_PENDING = {}
ADMIN_AFFILIATE_PENDING = {}
ADMIN_BOOL_SETTINGS = {"first100_enabled","shadow_tracking_enabled","auto_signal_enabled","admin_signal_reports_enabled"}
ADMIN_SECTION_KEYS = {
    "plans": ["vip_price_stars","vip_pro_price_stars","vip_annual_price_stars","vip_pro_annual_price_stars",
        "vip_daily_price_stars","vip_weekly_price_stars","vip_pro_daily_price_stars","vip_pro_weekly_price_stars",
        "vip_duration_days","vip_pro_duration_days","vip_daily_duration_days","vip_weekly_duration_days",
        "vip_pro_daily_duration_days","vip_pro_weekly_duration_days","free_daily_signal_limit","vip_daily_signal_limit",
        "vip_pro_daily_signal_limit","points_cost_vip_daily","points_cost_vip_weekly","points_cost_vip_monthly",
        "points_cost_vip_pro_daily","points_cost_vip_pro_weekly","points_cost_vip_pro_monthly",
        "free_benefits","vip_benefits","vip_pro_benefits","subscription_message_ar","subscription_message_en","subscription_message_hi"],
    "rewards": ["registration_points","referral_points","channel_points","profile_points","activity_3d_points",
        "activity_7d_points","activity_30d_points","game_points_correct","game_points_participation",
        "game_points_invite","game_reward_exact","game_reward_very_close","game_reward_close","game_reward_encouragement",
        "game_weekly_prize_1","game_weekly_prize_2_3","game_weekly_prize_4_10","adsgram_reward_points","adsgram_daily_limit",
        "points_cost_vip_daily","points_cost_vip_weekly","points_cost_vip_monthly",
        "points_cost_vip_pro_daily","points_cost_vip_pro_weekly","points_cost_vip_pro_monthly"],
    "campaign": ["first100_enabled","first100_max_users","first100_reward_days","first100_starts_at","first100_ends_at"],
    "identity": ["bot_display_name","bot_description","bot_short_description"],
    "channels": ["mandatory_channels"],
    "filters": ["max_spread_pct","min_quote_volume_usdt","min_confluence_score","min_strategy_agreement","min_relative_volume"],
    "tracker": ["shadow_tracking_enabled","shadow_fee_rate","shadow_slippage_rate","shadow_max_holding_bars",
        "shadow_fee_rate_binance_spot","shadow_fee_rate_binance_futures","shadow_fee_rate_bybit_spot","shadow_fee_rate_bybit_futures",
        "shadow_fee_rate_okx_spot","shadow_fee_rate_okx_futures","shadow_fee_rate_mexc_spot","shadow_fee_rate_mexc_futures",
        "shadow_fee_rate_coinbase_spot","shadow_fee_rate_coinbase_futures","shadow_fee_rate_kraken_spot","shadow_fee_rate_kraken_futures",
        "shadow_fee_rate_bitget_spot","shadow_fee_rate_bitget_futures","shadow_fee_rate_gate_spot","shadow_fee_rate_gate_futures",
        "shadow_fee_rate_kucoin_spot","shadow_fee_rate_kucoin_futures","shadow_fee_rate_cryptocom_spot","shadow_fee_rate_cryptocom_futures"],
    "automation": ["auto_signal_enabled","auto_signal_interval_seconds","auto_signal_batch_size","auto_signal_exchanges",
        "auto_signal_markets","auto_signal_timeframes","admin_signal_reports_enabled","signal_mode",
        "signal_detail_level_free","signal_detail_level_vip","signal_detail_level_vip_pro","signal_tp_close_allocations"],
    "limits": ["free_daily_signal_limit","vip_daily_signal_limit","vip_pro_daily_signal_limit","price_alert_limit",
        "free_price_alert_limit","vip_price_alert_limit","vip_pro_price_alert_limit"],
    "scanner": ["auto_signal_enabled","auto_signal_exchanges","auto_signal_markets","auto_signal_timeframes",
        "auto_signal_interval_seconds","auto_signal_batch_size","min_strategy_agreement","min_confluence_score",
        "min_relative_volume","max_spread_pct","min_quote_volume_usdt",
        "signal_detail_level_free","signal_detail_level_vip","signal_detail_level_vip_pro","signal_tp_close_allocations"],
    "affiliates": [],
    "affiliate_messages": ["exchange_links_message_ar","exchange_links_message_en","exchange_links_message_hi"],
}
ADMIN_SECTION_KEYS["all"] = sorted(set().union(*[set(v) for v in ADMIN_SECTION_KEYS.values()]))

ADMIN_SETTING_LABELS_AR = {
    "vip_price_stars":"سعر VIP الشهري (Stars)","vip_pro_price_stars":"سعر VIP Pro الشهري (Stars)",
    "vip_duration_days":"مدة VIP بالأيام","vip_pro_duration_days":"مدة VIP Pro بالأيام",
    "free_daily_signal_limit":"حد إشارات المجاني يومياً","vip_daily_signal_limit":"حد VIP يومياً",
    "vip_pro_daily_signal_limit":"حد VIP Pro يومياً","registration_points":"نقاط التسجيل",
    "referral_points":"نقاط الإحالة","channel_points":"نقاط الاشتراك بالقنوات","profile_points":"نقاط إكمال الملف",
    "first100_enabled":"تفعيل حملة أول 100","first100_max_users":"عدد المستفيدين","first100_reward_days":"أيام VIP المجانية",
    "mandatory_channels":"قنوات الاشتراك الإجباري","auto_signal_enabled":"تفعيل ماسح الإشارات",
    "auto_signal_exchanges":"منصات الفحص","auto_signal_markets":"أنواع الأسواق","auto_signal_timeframes":"الأطر الزمنية",
    "auto_signal_interval_seconds":"فاصل الفحص بالثواني","auto_signal_batch_size":"حجم دفعة الفحص",
    "min_confluence_score":"أقل درجة توافق","min_strategy_agreement":"أقل عدد استراتيجيات نشطة",
    "min_relative_volume":"أقل حجم نسبي","max_spread_pct":"أقصى فرق سعري %","min_quote_volume_usdt":"أقل حجم تداول USDT",
    "shadow_tracking_enabled":"تفعيل تتبع SHADOW","admin_signal_reports_enabled":"تقارير الإشارات الآلية",
    "adsgram_reward_points":"نقاط مشاهدة الإعلان","adsgram_daily_limit":"حد الإعلانات اليومي",
    "points_cost_vip_daily":"تكلفة VIP يوم واحد بالنقاط","points_cost_vip_weekly":"تكلفة VIP أسبوع بالنقاط",
    "points_cost_vip_monthly":"تكلفة VIP شهر بالنقاط","points_cost_vip_pro_daily":"تكلفة VIP Pro يوم بالنقاط",
    "points_cost_vip_pro_weekly":"تكلفة VIP Pro أسبوع بالنقاط","points_cost_vip_pro_monthly":"تكلفة VIP Pro شهر بالنقاط",
    "exchange_links_message_ar":"رسالة روابط المنصات بالعربية","exchange_links_message_en":"رسالة روابط المنصات بالإنجليزية",
    "exchange_links_message_hi":"رسالة روابط المنصات بالهندية",
    "subscription_message_ar":"رسالة الاشتراك العربية","subscription_message_en":"رسالة الاشتراك الإنجليزية",
    "subscription_message_hi":"رسالة الاشتراك الهندية","bot_display_name":"اسم البوت","bot_description":"وصف البوت",
    "bot_short_description":"الوصف المختصر",
    "signal_detail_level_free":"مستوى تفاصيل إشارة المجاني (1-3)",
    "signal_detail_level_vip":"مستوى تفاصيل إشارة VIP (1-3)",
    "signal_detail_level_vip_pro":"مستوى تفاصيل إشارة VIP Pro (1-3)",
    "signal_tp_close_allocations":"نسب الإغلاق الجزئي للأهداف الأربعة (مجموعها 100)",
}

def admin_setting_label(key, lang):
    if lang == "ar":
        return ADMIN_SETTING_LABELS_AR.get(key, key.replace("_", " "))
    return key.replace("_", " ").title()

async def apply_admin_setting(uid:int, key:str, value:str):
    if key not in ALLOWED_ADMIN_SETTINGS:
        raise ValueError("Unknown setting key")
    value=str(value).strip()
    if key == "mandatory_channels":
        parsed=[] if value.lower() in {"none","off","disabled"} else [x.strip() for x in value.split(",") if x.strip()]
        if any(not ((x.startswith("https://t.me/") and re.fullmatch(r"https://t\.me/[A-Za-z0-9_]+/?",x)) or re.fullmatch(r"@[A-Za-z0-9_]+",x)) for x in parsed):
            raise ValueError("Use public channel links such as https://t.me/channelname or @channelname")
    elif key in ("subscription_message_ar","subscription_message_en","subscription_message_hi",
                 "exchange_links_message_ar","exchange_links_message_en","exchange_links_message_hi"):
        parsed=value
        if not parsed or len(parsed)>1800: raise ValueError("Message must contain 1–1800 characters")
    elif key in ("first100_starts_at","first100_ends_at"):
        if value.lower() in {"none","off","clear"}:
            parsed=None
        else:
            dt=datetime.fromisoformat(value.replace("Z","+00:00"))
            if dt.tzinfo is None: raise ValueError("Use an ISO-8601 timestamp with timezone, e.g. 2026-12-10T08:00:00+00:00")
            parsed=dt.astimezone(timezone.utc).isoformat()
    elif key in ("bot_display_name","bot_description","bot_short_description"):
        parsed=value
        limit=64 if key=="bot_display_name" else 512 if key=="bot_description" else 120
        if not parsed or len(parsed)>limit: raise ValueError(f"Value must contain 1–{limit} characters")
    elif key=="signal_tp_close_allocations":
        parsed=json.loads(value) if value.startswith("[") else [x.strip() for x in value.split(",") if x.strip()]
        if not isinstance(parsed,list) or len(parsed)!=4:
            raise ValueError("Provide exactly four partial-close percentages, e.g. 40,30,20,10")
        try: parsed=[float(x) for x in parsed]
        except (TypeError,ValueError) as exc: raise ValueError("Each partial-close percentage must be numeric") from exc
        if any(not math.isfinite(x) or x<=0 or x>100 for x in parsed) or abs(sum(parsed)-100)>0.000001:
            raise ValueError("The four partial-close percentages must be positive and sum to exactly 100")
    elif key in ("auto_signal_exchanges","auto_signal_markets","auto_signal_timeframes"):
        if value.startswith("["):
            parsed=json.loads(value)
        else:
            parsed=[x.strip().lower() for x in value.split(",") if x.strip()]
        if not isinstance(parsed,list) or not parsed or not all(isinstance(x,str) for x in parsed):
            raise ValueError("Use comma-separated values or a JSON array")
        parsed=[x.strip().lower() for x in parsed]
        allowed={"auto_signal_exchanges":set(EXCHANGE_IDS),
                 "auto_signal_markets":{"spot","futures"},"auto_signal_timeframes":{"15m","1h","4h","1d"}}[key]
        if any(x not in allowed for x in parsed): raise ValueError("Unsupported item in list")
        parsed=list(dict.fromkeys(parsed))
    elif key in ("free_benefits","vip_benefits","vip_pro_benefits"):
        parsed=json.loads(value) if value.startswith("[") else [x.strip() for x in value.split("|") if x.strip()]
        if not isinstance(parsed,list) or not all(isinstance(x,str) for x in parsed): raise ValueError("Benefits must be a JSON array or | separated text")
    elif key in ADMIN_BOOL_SETTINGS:
        if value.lower() not in ("true","1","yes","on","false","0","no","off"): raise ValueError("Use true or false")
        parsed=value.lower() in ("true","1","yes","on")
    elif key=="signal_mode":
        parsed=value.upper()
        if parsed not in {"SHADOW","LIVE"}: raise ValueError("Use SHADOW or LIVE")
        if parsed=="LIVE": raise ValueError(user_text(await store.language(uid),"admin_live_blocked"))
    elif key in {"max_spread_pct","min_quote_volume_usdt","min_relative_volume","shadow_fee_rate","shadow_slippage_rate"} or key.startswith("shadow_fee_rate_"):
        parsed=float(value)
        if not math.isfinite(parsed) or (parsed<0 if key in {"shadow_fee_rate","shadow_slippage_rate"} or key.startswith("shadow_fee_rate_") else parsed<=0):
            raise ValueError("Value must be a finite non-negative number for rates; other values must be positive")
        if key=="max_spread_pct" and parsed>5: raise ValueError("Maximum spread threshold cannot exceed 5%")
        if key=="min_relative_volume" and parsed>20: raise ValueError("Relative-volume threshold cannot exceed 20x")
        if (key in {"shadow_fee_rate","shadow_slippage_rate"} or key.startswith("shadow_fee_rate_")) and parsed>=0.05:
            raise ValueError("Rate must be below 5% per side")
    else:
        parsed=int(value)
        if parsed<0: raise ValueError("Value must be non-negative")
        positive={"points_per_vip_day","first100_max_users","first100_reward_days","vip_duration_days","vip_pro_duration_days",
            "price_alert_limit","free_price_alert_limit","vip_price_alert_limit","vip_pro_price_alert_limit","min_confluence_score",
            "min_strategy_agreement","shadow_max_holding_bars","auto_signal_interval_seconds","auto_signal_batch_size","adsgram_daily_limit",
            "vip_daily_signal_limit","vip_pro_daily_signal_limit","vip_daily_duration_days","vip_weekly_duration_days",
            "vip_pro_daily_duration_days","vip_pro_weekly_duration_days"}
        if key in positive and parsed<=0: raise ValueError("This setting must be greater than zero")
        if key in {"vip_duration_days","vip_pro_duration_days","vip_daily_duration_days","vip_weekly_duration_days","vip_pro_daily_duration_days","vip_pro_weekly_duration_days"} and parsed>365:
            raise ValueError("Subscription duration cannot exceed 365 days")
        if key=="min_confluence_score" and parsed>100: raise ValueError("Score must be between 1 and 100")
        if key=="min_strategy_agreement" and not 2<=parsed<=4: raise ValueError("Adaptive scanner requires 2 to 4 active strategy families")
        if key.startswith("signal_detail_level_") and parsed not in {1,2,3}: raise ValueError("Signal detail level must be 1, 2 or 3")
        if key=="auto_signal_interval_seconds" and parsed<120: raise ValueError("Auto-scan interval must be at least 120 seconds in the low-load profile")
        if key=="auto_signal_batch_size" and parsed>8: raise ValueError("Batch size cannot exceed 8 in the low-load profile")
    # Apply Telegram profile updates before persisting, so a Bot API rejection is not reported as a saved setting.
    if key=="bot_display_name": await bot.set_my_name(name=parsed)
    elif key=="bot_description": await bot.set_my_description(description=parsed)
    elif key=="bot_short_description": await bot.set_my_short_description(short_description=parsed)
    campaign_keys={"first100_enabled","first100_max_users","first100_reward_days","first100_starts_at","first100_ends_at"}
    if key in campaign_keys:
        result=await store.rpc("update_first100_campaign_setting",{"p_key":key,"p_value":parsed,"p_uid":uid})
        if isinstance(result,dict) and result.get("ok") is False:
            raise RuntimeError(result.get("reason") or "Campaign update was rejected")
    else:
        await store.upsert_setting(key,parsed,uid)
    store.invalidate_setting(key)
    if key=="mandatory_channels": CHANNEL_MEMBERSHIP_CACHE.clear()
    try:
        await store.audit(uid,"setting_changed:"+key)
    except Exception:
        log.warning("Setting saved but audit log failed for %s",key,exc_info=True)
    return parsed

ADMIN_SETTING_DEFAULTS={
    "signal_detail_level_free":1,"signal_detail_level_vip":2,"signal_detail_level_vip_pro":3,
    "signal_tp_close_allocations":[40,30,20,10],
}

async def admin_setting_keyboard(section, lang):
    keys=ADMIN_SECTION_KEYS.get(section,[])
    rows=[]
    for key in keys:
        current=await store.setting(key,ADMIN_SETTING_DEFAULTS.get(key))
        display=json.dumps(current,ensure_ascii=False,default=str)
        if len(display)>18: display=display[:15]+"..."
        label=admin_setting_label(key,lang)
        if key in ADMIN_BOOL_SETTINGS:
            rows.append([InlineKeyboardButton(text=f"{label}: {'ON' if bool(current) else 'OFF'}",callback_data=f"adm_toggle:{key}")])
        else:
            rows.append([InlineKeyboardButton(text=f"✏️ {label} · {display}",callback_data=f"adm_edit:{key}")])
    rows.append([InlineKeyboardButton(text=admin_text(lang,"back"),callback_data=f"adm:{section if section!='all' else 'home'}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

@dp.callback_query(F.data.startswith("adm_edit_section:"))
async def admin_edit_section(c:CallbackQuery):
    if c.from_user.id!=ADMIN_ID:
        await c.answer(user_text(await store.language(c.from_user.id),"admin_only"),show_alert=True); return
    section=c.data.split(":",1)[1]
    if section not in ADMIN_SECTION_KEYS:
        await c.answer(user_text(await store.language(c.from_user.id),"admin_unknown_section"),show_alert=True); return
    lang=await store.language(c.from_user.id)
    if section=="affiliates":
        kb=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✏️ تعديل رسالة عرض الروابط",callback_data="adm_edit_section:affiliate_messages")],
            [InlineKeyboardButton(text="➕ إضافة رابط منصة",callback_data="adm_aff:add")],
            [InlineKeyboardButton(text="➖ تعطيل رابط منصة",callback_data="adm_aff:remove")],
            [InlineKeyboardButton(text=admin_text(lang,"back"),callback_data="adm:affiliates")]])
        await c.message.answer("إدارة روابط المنصات ورسالتها: اختر الإجراء. عند الإضافة أرسل: الاسم | https://الرابط | وصف اختياري.",reply_markup=kb)
    else:
        await c.message.answer("<b>اختر الإعداد الذي تريد تغييره</b>\nاضغط على الإعداد ثم أرسل القيمة الجديدة في رسالة منفصلة. اكتب /cancel للإلغاء.",
            reply_markup=await admin_setting_keyboard(section,lang))
    await c.answer()

@dp.callback_query(F.data.startswith("adm_aff:"))
async def admin_affiliate_action(c:CallbackQuery):
    if c.from_user.id!=ADMIN_ID:
        await c.answer(user_text(await store.language(c.from_user.id),"admin_only"),show_alert=True); return
    action=c.data.split(":",1)[1]
    if action not in {"add","remove"}:
        await c.answer("إجراء غير صالح",show_alert=True); return
    ADMIN_EDIT_PENDING.pop(c.from_user.id,None)
    ADMIN_AFFILIATE_PENDING[c.from_user.id]=action
    if action=="add":
        await c.message.answer("أرسل: اسم المنصة | https://الرابط | وصف اختياري")
    else:
        await c.message.answer("أرسل اسم المنصة كما يظهر في قائمة الروابط لتعطيله.")
    await c.answer()

@dp.message(lambda m: bool(m.from_user and m.from_user.id==ADMIN_ID and m.from_user.id in ADMIN_AFFILIATE_PENDING and m.text and not m.text.startswith("/")))
async def admin_affiliate_value_input(m:Message):
    action=ADMIN_AFFILIATE_PENDING.get(m.from_user.id)
    if not action: return
    try:
        if action=="add":
            parts=[x.strip() for x in m.text.split("|",2)]
            if len(parts)<2 or not parts[0] or not parts[1].startswith("https://"):
                raise ValueError("الصيغة: اسم المنصة | https://الرابط | وصف اختياري")
            await store.insert("affiliate_links",{"exchange_name":parts[0][:60],"url":parts[1],
                "description":parts[2][:300] if len(parts)>2 else "","enabled":True},
                "resolution=merge-duplicates,return=minimal")
            await store.audit(m.from_user.id,"affiliate_link_added:"+parts[0][:60])
            await m.answer("✅ تم حفظ رابط المنصة.")
        else:
            name=m.text.strip()
            if not name: raise ValueError("اسم المنصة مطلوب")
            changed=await store.patch("affiliate_links",{"exchange_name":f"eq.{name}"},{"enabled":False})
            if not changed: raise ValueError("لم يتم العثور على رابط بهذا الاسم")
            await store.audit(m.from_user.id,"affiliate_link_disabled:"+name[:60])
            await m.answer("✅ تم تعطيل الرابط مع الاحتفاظ بسجل النقرات.")
        ADMIN_AFFILIATE_PENDING.pop(m.from_user.id,None)
    except Exception as exc:
        await m.answer("❌ تعذر تنفيذ العملية: "+html.escape(str(exc))+"\nحاول مجدداً أو اكتب /cancel للإلغاء.")

@dp.callback_query(F.data.startswith("adm_edit:"))
async def admin_edit_prompt(c:CallbackQuery):
    if c.from_user.id!=ADMIN_ID:
        await c.answer(user_text(await store.language(c.from_user.id),"admin_only"),show_alert=True); return
    key=c.data.split(":",1)[1]
    if key not in ALLOWED_ADMIN_SETTINGS:
        await c.answer(user_text(await store.language(c.from_user.id),"invalid_action"),show_alert=True); return
    ADMIN_AFFILIATE_PENDING.pop(c.from_user.id,None)
    ADMIN_EDIT_PENDING[c.from_user.id]=key
    lang=await store.language(c.from_user.id)
    current=await store.setting(key,None)
    await c.message.answer(f"<b>{html.escape(admin_setting_label(key,lang))}</b>\nالقيمة الحالية: <code>{html.escape(json.dumps(current,ensure_ascii=False,default=str))}</code>\nأرسل القيمة الجديدة الآن. اكتب /cancel للإلغاء.")
    await c.answer()

@dp.callback_query(F.data.startswith("adm_toggle:"))
async def admin_toggle_setting(c:CallbackQuery):
    if c.from_user.id!=ADMIN_ID:
        await c.answer(user_text(await store.language(c.from_user.id),"admin_only"),show_alert=True); return
    key=c.data.split(":",1)[1]
    if key not in ADMIN_BOOL_SETTINGS:
        await c.answer(user_text(await store.language(c.from_user.id),"invalid_action"),show_alert=True); return
    try:
        current=await store.setting(key,False)
        parsed=await apply_admin_setting(c.from_user.id,key,"false" if bool(current) else "true")
        await c.answer(admin_text(await store.language(c.from_user.id),"saved"))
        await c.message.answer(f"{html.escape(admin_setting_label(key,await store.language(c.from_user.id)))}: {'ON' if parsed else 'OFF'}")
    except Exception as exc:
        log.exception("Admin toggle failed for %s",key)
        await c.answer(str(exc)[:180],show_alert=True)

@dp.message(Command("cancel"))
async def admin_edit_cancel(m:Message):
    edit_pending=ADMIN_EDIT_PENDING.pop(m.from_user.id,None) if m.from_user.id==ADMIN_ID else None
    affiliate_pending=ADMIN_AFFILIATE_PENDING.pop(m.from_user.id,None) if m.from_user.id==ADMIN_ID else None
    if edit_pending or affiliate_pending:
        await m.answer("تم إلغاء العملية.")
    else:
        await m.answer("لا يوجد تعديل معلّق.")

@dp.message(Command("set"))
async def set_setting(m:Message):
    if m.from_user.id!=ADMIN_ID:
        await m.answer(user_text(await store.language(m.from_user.id),"admin_only")); return
    parts=(m.text or "").split(maxsplit=2)
    if len(parts)!=3 or parts[1] not in ALLOWED_ADMIN_SETTINGS:
        await m.answer(user_text(await store.language(m.from_user.id),"setting_usage")); return
    try:
        parsed=await apply_admin_setting(m.from_user.id,parts[1],parts[2])
        ADMIN_EDIT_PENDING.pop(m.from_user.id,None)
        lang=await store.language(m.from_user.id)
        await m.answer(user_text(lang,"setting_saved").format(key=html.escape(parts[1]),value=html.escape(json.dumps(parsed,ensure_ascii=False))))
    except Exception as exc:
        await m.answer(user_text(await store.language(m.from_user.id),"setting_rejected")+" "+html.escape(str(exc)))

@dp.message(lambda m: bool(m.from_user and m.from_user.id==ADMIN_ID and m.from_user.id in ADMIN_EDIT_PENDING and m.text and not m.text.startswith("/")))
async def admin_edit_value_input(m:Message):
    key=ADMIN_EDIT_PENDING.get(m.from_user.id)
    if not key: return
    try:
        parsed=await apply_admin_setting(m.from_user.id,key,m.text)
        ADMIN_EDIT_PENDING.pop(m.from_user.id,None)
        lang=await store.language(m.from_user.id)
        await m.answer(f"✅ تم تحديث <b>{html.escape(admin_setting_label(key,lang))}</b> إلى:\n<code>{html.escape(json.dumps(parsed,ensure_ascii=False,default=str))}</code>")
    except Exception as exc:
        await m.answer("❌ لم يتم حفظ القيمة: "+html.escape(str(exc))+"\nأرسل قيمة صحيحة أو اكتب /cancel للإلغاء.")

@dp.message(Command("affiliate_add"))
async def affiliate_add(m:Message):
    if m.from_user.id!=ADMIN_ID: await m.answer(user_text(await store.language(m.from_user.id),"admin_only")); return
    parts=(m.text or "").split(maxsplit=3)
    if len(parts)<3 or not parts[2].startswith("https://"):
        await m.answer(user_text(await store.language(m.from_user.id),"affiliate_add_usage")); return
    try:
        await store.insert("affiliate_links",{"exchange_name":parts[1][:60],"url":parts[2],"description":parts[3] if len(parts)>3 else "","enabled":True},"resolution=merge-duplicates,return=minimal")
        await m.answer(user_text(await store.language(m.from_user.id),"affiliate_saved"))
    except Exception as e: await m.answer(user_text(await store.language(m.from_user.id),"affiliate_save_failed")+" "+html.escape(str(e)))

@dp.message(Command("affiliate_remove"))
async def affiliate_remove(m:Message):
    if m.from_user.id!=ADMIN_ID: await m.answer(user_text(await store.language(m.from_user.id),"admin_only")); return
    p=(m.text or "").split(maxsplit=1)
    if len(p)!=2: await m.answer(user_text(await store.language(m.from_user.id),"affiliate_remove_usage")); return
    try:
        changed=await store.patch("affiliate_links",{"exchange_name":f"eq.{p[1]}"},{"enabled":False})
        if not changed: raise ValueError("Exchange link not found")
        await store.audit(m.from_user.id,"affiliate_link_disabled:"+p[1])
        await m.answer(user_text(await store.language(m.from_user.id),"affiliate_removed"))
    except Exception as e: await m.answer(user_text(await store.language(m.from_user.id),"affiliate_remove_failed")+" "+html.escape(str(e)))


# ---------------------------------------------------------------------------
# PHASE 2: technical indicators, strategy confluence and SHADOW-only candidates
# ---------------------------------------------------------------------------
TIMEFRAME_MS = {"5m":300000, "15m":900000, "30m":1800000, "1h":3600000,
                "4h":14400000, "1d":86400000, "1w":604800000}
MAX_SPREAD_PCT = float(os.getenv("MAX_SPREAD_PCT", "0.20"))
MIN_QUOTE_VOLUME_USDT = float(os.getenv("MIN_QUOTE_VOLUME_USDT", "100000"))
MIN_CONFLUENCE_SCORE = int(os.getenv("MIN_CONFLUENCE_SCORE", "65"))

def _sma(values, period):
    return sum(values[-period:]) / period if len(values) >= period else None


def _adx(highs, lows, closes, period=14):
    if len(closes) < period * 2 + 1:
        return None
    trs=[]; plus_dm=[]; minus_dm=[]
    for i in range(1, len(closes)):
        up=float(highs[i])-float(highs[i-1]); down=float(lows[i-1])-float(lows[i])
        plus_dm.append(up if up>down and up>0 else 0.0)
        minus_dm.append(down if down>up and down>0 else 0.0)
        trs.append(max(float(highs[i])-float(lows[i]), abs(float(highs[i])-float(closes[i-1])), abs(float(lows[i])-float(closes[i-1]))))
    def smooth(xs):
        out=[sum(xs[:period])]
        for x in xs[period:]: out.append(out[-1]-out[-1]/period+x)
        return out
    tr_s, p_s, m_s = smooth(trs), smooth(plus_dm), smooth(minus_dm)
    dx=[]
    for tr, pdm, mdm in zip(tr_s,p_s,m_s):
        if tr<=0: continue
        pdi=100*pdm/tr; mdi=100*mdm/tr
        dx.append(100*abs(pdi-mdi)/max(pdi+mdi,1e-12))
    return sum(dx[-period:])/period if len(dx)>=period else None


def _rsi_series(values, period=14):
    if len(values)<period+1: return []
    changes=[float(values[i])-float(values[i-1]) for i in range(1,len(values))]
    gain=sum(max(x,0.0) for x in changes[:period])/period
    loss=sum(max(-x,0.0) for x in changes[:period])/period
    out=[]
    def value(g,l): return 100.0 if l==0 and g>0 else 50.0 if l==0 else 100.0-100.0/(1.0+g/l)
    out.append(value(gain,loss))
    for x in changes[period:]:
        gain=(gain*(period-1)+max(x,0.0))/period
        loss=(loss*(period-1)+max(-x,0.0))/period
        out.append(value(gain,loss))
    return out


def _stoch_rsi(values, period=14):
    series=_rsi_series(values,period)
    if len(series)<period: return None
    window=series[-period:]; lo=min(window); hi=max(window)
    return 50.0 if hi==lo else (series[-1]-lo)/(hi-lo)*100.0


def _vwap(highs,lows,closes,volumes,period=20):
    if len(closes)<period: return None
    tp=[(highs[i]+lows[i]+closes[i])/3 for i in range(-period,0)]
    vv=volumes[-period:]; total=sum(vv)
    return sum(a*b for a,b in zip(tp,vv))/total if total>0 else None


def _obv_trend(closes,volumes,period=20):
    if len(closes)<period+1: return None
    obv=[0.0]
    for i in range(1,len(closes)):
        obv.append(obv[-1]+(volumes[i] if closes[i]>closes[i-1] else -volumes[i] if closes[i]<closes[i-1] else 0.0))
    return "RISING" if obv[-1]>obv[-period] else "FALLING" if obv[-1]<obv[-period] else "FLAT"


def _pct_change(a,b):
    return ((float(a)/float(b))-1.0)*100.0 if b else None


def _indicator_record(value, interpretation, bias="NEUTRAL", confirmed=False):
    return {"value":value,"interpretation":interpretation,"bias":bias,"confirmed":bool(confirmed)}


def detect_market_regime(closes, highs, lows, volumes, *, ema20_value, ema50_value,
                         ema200_value, adx_value, atr_value, bollinger_values):
    """Classify the closed-candle market regime without using future data."""
    current=float(closes[-1])
    atr_pct=(float(atr_value)/current*100.0) if current>0 and atr_value is not None else None
    middle, upper, lower=bollinger_values
    width_pct=((float(upper)-float(lower))/float(middle)*100.0) if middle else None
    ema_spread=abs(float(ema20_value)-float(ema50_value))/current*100.0 if current else 0.0
    if adx_value is not None and adx_value>=23 and ema_spread>=0.12:
        regime="TRENDING"
    elif adx_value is not None and adx_value<=18:
        regime="RANGING"
    elif width_pct is not None and atr_pct is not None and width_pct<=max(atr_pct*2.0,0.35):
        regime="VOLATILITY_COMPRESSION"
    else:
        regime="TRANSITIONAL"
    if ema20_value>ema50_value>ema200_value:
        bias="BULLISH"
    elif ema20_value<ema50_value<ema200_value:
        bias="BEARISH"
    else:
        bias="NEUTRAL"
    return {"regime":regime,"bias":bias,"adx":adx_value,"atr_pct":atr_pct,
            "bollinger_width_pct":width_pct,"ema_spread_pct":ema_spread}


def adaptive_strategy_engine(closes, highs, lows, volumes, *, ema20_value, ema50_value,
                             ema200_value, rsi_value, atr_value, bollinger_values,
                             macd_histogram, adx_value, relative_volume):
    """Regime-aware, closed-candle strategy votes with transparent directional weights."""
    current=float(closes[-1]); previous=float(closes[-2])
    middle, upper, lower=bollinger_values
    regime_info=detect_market_regime(closes,highs,lows,volumes,ema20_value=ema20_value,
        ema50_value=ema50_value,ema200_value=ema200_value,adx_value=adx_value,
        atr_value=atr_value,bollinger_values=bollinger_values)
    votes={"Trend Following":None,"Momentum":None,"Breakout":None,
           "Mean Reversion":None,"Volatility Breakout":None}
    weights={"Trend Following":0.0,"Momentum":0.0,"Breakout":0.0,
             "Mean Reversion":0.0,"Volatility Breakout":0.0}
    # Regime-specific prior weights; weights are used for ranking, not claimed probabilities.
    priors={
        "TRENDING":{"Trend Following":1.35,"Momentum":1.20,"Breakout":1.0,"Mean Reversion":0.35,"Volatility Breakout":0.75},
        "RANGING":{"Trend Following":0.55,"Momentum":0.65,"Breakout":0.55,"Mean Reversion":1.35,"Volatility Breakout":0.45},
        "VOLATILITY_COMPRESSION":{"Trend Following":0.65,"Momentum":0.75,"Breakout":1.0,"Mean Reversion":0.45,"Volatility Breakout":1.35},
        "TRANSITIONAL":{"Trend Following":0.85,"Momentum":1.0,"Breakout":0.85,"Mean Reversion":0.75,"Volatility Breakout":0.85}}
    weights.update(priors[regime_info["regime"]])
    # Trend: require directional EMA structure plus ADX confirmation.
    if adx_value is not None and adx_value>=18:
        if ema20_value>ema50_value>ema200_value and current>ema20_value:
            votes["Trend Following"]="LONG"
        elif ema20_value<ema50_value<ema200_value and current<ema20_value:
            votes["Trend Following"]="SHORT"
    # Momentum: RSI regime and MACD histogram must agree; avoid neutral RSI readings.
    if rsi_value>=54 and macd_histogram>0 and current>previous:
        votes["Momentum"]="LONG"
    elif rsi_value<=46 and macd_histogram<0 and current<previous:
        votes["Momentum"]="SHORT"
    # Breakout: close beyond the prior 20 completed candles with volume confirmation.
    prior_high=max(highs[-21:-1]); prior_low=min(lows[-21:-1])
    if relative_volume is not None and relative_volume>=1.15:
        if current>prior_high: votes["Breakout"]="LONG"
        elif current<prior_low: votes["Breakout"]="SHORT"
    # Mean reversion is enabled only in a range/weak-trend regime.
    if regime_info["regime"]=="RANGING":
        if current<lower and rsi_value<=35: votes["Mean Reversion"]="LONG"
        elif current>upper and rsi_value>=65: votes["Mean Reversion"]="SHORT"
    # Volatility breakout: compression followed by a confirmed range escape and volume expansion.
    if regime_info["regime"]=="VOLATILITY_COMPRESSION" and relative_volume is not None and relative_volume>=1.10:
        if current>prior_high: votes["Volatility Breakout"]="LONG"
        elif current<prior_low: votes["Volatility Breakout"]="SHORT"
    long_weight=sum(weights[k] for k,v in votes.items() if v=="LONG")
    short_weight=sum(weights[k] for k,v in votes.items() if v=="SHORT")
    total_active=sum(weights[k] for k,v in votes.items() if v is not None)
    direction="LONG" if long_weight>short_weight else "SHORT" if short_weight>long_weight else None
    winning_weight=max(long_weight,short_weight)
    directional_share=(winning_weight/total_active) if total_active>0 else 0.0
    return {"votes":votes,"weights":weights,"regime":regime_info,
            "direction":direction,"long_weight":round(long_weight,4),
            "short_weight":round(short_weight,4),"directional_share":directional_share,
            "active_strategies":sum(v is not None for v in votes.values())}


def adaptive_signal_gate(engine, market, relative_volume, spread_pct, quote_volume_usdt,
                         *, min_active_strategies=2, min_relative_volume=0.85, max_spread_pct=0.20,
                         min_quote_volume_usdt=100000, min_confluence_score=65):
    """Hard data/liquidity safeguards plus regime-aware weighted confluence screening."""
    if market not in ("spot","futures"):
        return {"approved":False,"reason":"unsupported_market","score":0}
    direction=engine.get("direction")
    if market=="spot" and direction!="LONG":
        return {"approved":False,"reason":"spot_long_only","score":0}
    if direction not in {"LONG","SHORT"}:
        return {"approved":False,"reason":"no_directional_edge","score":0}
    if relative_volume is None or not math.isfinite(float(relative_volume)) or float(relative_volume)<min_relative_volume:
        return {"approved":False,"reason":"relative_volume_gate_failed","score":0}
    if spread_pct is None or not math.isfinite(float(spread_pct)) or float(spread_pct)>max_spread_pct:
        return {"approved":False,"reason":"spread_gate_failed","score":0}
    if quote_volume_usdt is None or not math.isfinite(float(quote_volume_usdt)) or float(quote_volume_usdt)<min_quote_volume_usdt:
        return {"approved":False,"reason":"quote_volume_gate_failed","score":0}
    share=float(engine.get("directional_share") or 0.0)
    active=int(engine.get("active_strategies") or 0)
    # Require at least two independent strategy families; regime weights decide their relative influence.
    if active<max(2,int(min_active_strategies)) or share<0.70:
        return {"approved":False,"reason":"insufficient_weighted_confluence","score":round(share*100),"directional_share":share}
    volume_bonus=min(8.0,max(0.0,(float(relative_volume)-1.0)*8.0))
    spread_bonus=5.0 if float(spread_pct)<=max_spread_pct*0.5 else 0.0
    score=min(100,round(share*82+volume_bonus+spread_bonus))
    if score<min_confluence_score:
        return {"approved":False,"reason":"adaptive_score_below_threshold","score":score,"directional_share":share}
    return {"approved":True,"reason":"passed_adaptive_shadow_filters","score":score,
            "directional_share":share,"active_strategies":active}


def _build_signal_message(signal_id, candidate, lang="ar", tier="free", detail_level=None):
    """Compact Telegram HTML message; never fabricates missing statistics."""
    ar=lang=="ar"
    if detail_level is None:
        detail_level={"free":1,"vip":2,"vip_pro":3}.get(tier,1)
    detail_level=max(1,min(3,int(detail_level)))
    def label(a,e): return a if ar else e
    def fmt(value, digits=8):
        if value is None: return "غير متاح" if ar else "N/A"
        try: return f"{float(value):.{digits}g}"
        except (TypeError,ValueError): return html.escape(str(value))
    def pct(value): return (fmt(value,5)+"%") if value is not None else ("غير متاح" if ar else "N/A")
    p=candidate; targets=p.get("take_profit_targets") or []
    lines=["<b>🚀 VANTEX TRADING BOT</b>",
           "<b>🟡 SHADOW RESEARCH CANDIDATE — NOT A LIVE TRADE RECOMMENDATION</b>",
           "━━━━━━━━━━━━━━━━━━",
           "<b>📊 "+label("معلومات السوق","MARKET INFORMATION")+"</b>",
           f"🪙 {label('العملة','Coin')}: <code>{html.escape(p['symbol'])}</code>",
           f"🏦 {label('المنصة','Exchange')}: <code>{html.escape(p['exchange'])}</code>",
           f"📈 {label('السوق','Market')}: <code>{p['market'].upper()}</code>   🎯 {html.escape(p['direction'])}",
           f"⚡ {label('الاستراتيجية','Strategy')}: <code>{html.escape(p['strategy'])}</code>",
           f"🏷 {label('الفئة','Category')}: <code>{html.escape(p.get('signal_category','N/A'))}</code> | {label('الحالة','Status')}: <code>{html.escape(p.get('signal_status','CANDIDATE / SHADOW'))}</code>",
           f"⏱ {label('الإطار الأساسي','Primary timeframe')}: <code>{p['timeframe']}</code> | {label('المساندة','Supporting')}: <code>N/A</code>",
           f"🆔 Signal ID: <code>{signal_id}</code> | Ref: <code>{html.escape(str(p.get('signal_uid','N/A'))[:18])}</code>",
           f"👤 {label('الخطة','Subscription')}: <code>{tier.upper()}</code>",
           f"🕒 {label('وقت الإنشاء UTC','Created UTC')}: <code>{html.escape(p['created_at'])}</code>",
           f"📤 {label('وقت النشر UTC','Published UTC')}: <code>{html.escape(p.get('published_at') or 'N/A')}</code>",
           "━━━━━━━━━━━━━━━━━━",
           "<b>💰 "+label("بيانات الدخول المرجعية","REFERENCE ENTRY")+"</b>",
           f"💵 {label('السعر الحالي','Current')}: <code>{fmt(p.get('current_market_price'))}</code>",
           f"🎯 {label('الدخول المرجعي','Reference Entry')}: <code>{fmt(p.get('recommended_entry_price'))}</code>",
           f"📍 {label('نطاق الدخول (Bid / Ask)','Entry zone (Bid / Ask)')}: <code>{fmt(p.get('entry_zone',{}).get('min'))} – {fmt(p.get('entry_zone',{}).get('max'))}</code>",
           f"⌛ {label('انتهاء نافذة البحث UTC','Entry Window Ends UTC')}: <code>{html.escape(p.get('entry_deadline') or 'N/A')}</code>",
           f"🛡 {label('أقصى انحراف مرجعي','Max Reference Deviation')}: <code>{pct(p.get('maximum_entry_deviation_pct'))}</code>",
           f"🧾 {label('تأكيد الدخول','Entry confirmation')}: <code>{html.escape(p.get('entry_confirmation','N/A'))}</code>",
           "━━━━━━━━━━━━━━━━━━",
           "<b>🎯 "+label("أهداف السعر","PRICE TARGETS")+"</b>"]
    for item in targets:
        n=item.get("number"); emoji={1:"🥇",2:"🥈",3:"🥉",4:"🏆"}.get(n,"🎯")
        lines.append(f"{emoji} TP{n}: <code>{fmt(item.get('price'))}</code> | <code>{pct(item.get('expected_return_pct'))}</code> | {item.get('close_fraction_pct')}% {label('إغلاق افتراضي','planned partial')} | <code>{html.escape(item.get('status','PENDING'))}</code>")
    lines += ["━━━━━━━━━━━━━━━━━━", "<b>🛑 "+label("وقف الخسارة والمخاطر","STOP & RISK")+"</b>",
              f"🔴 SL: <code>{fmt(p.get('reference_stop_loss'))}</code> | {pct(p.get('stop_loss_distance_pct'))}",
              f"⚖️ R/R: <code>1R / 1.5R / 2R / 3R</code>",
              f"⚠️ {label('مستوى المخاطرة','Risk level')}: <code>{html.escape(p.get('maximum_risk_level','N/A'))}</code>",
              f"🔐 {label('التعادل','Break-even')}: <code>{label('غير مفعل في وضع SHADOW','Not activated in SHADOW mode')}</code>",
              f"📌 {label('الوقف المتحرك','Trailing stop')}: <code>OFF</code>",
              f"📉 {label('التقلب ATR','ATR volatility')}: <code>{pct(p.get('atr_pct'))}</code>",
              "━━━━━━━━━━━━━━━━━━", "<b>🧠 "+label("التحليل الفني","TECHNICAL ANALYSIS")+"</b>",
              f"📈 {label('الاتجاه','Trend')}: <code>{html.escape(p.get('market_analysis',{}).get('overall_trend','N/A'))}</code>",
              f"📊 RSI: <code>{fmt(p.get('indicators',{}).get('RSI',{}).get('value'),5)}</code>",
              f"📉 MACD: <code>{html.escape(p.get('indicators',{}).get('MACD',{}).get('interpretation','N/A'))}</code>",
              f"📐 EMA: <code>{html.escape(p.get('indicators',{}).get('EMA',{}).get('interpretation','N/A'))}</code>",
              f"📦 {label('الحجم النسبي','Relative Volume')}: <code>{fmt(p.get('relative_volume20'),5)}x</code>",
              f"💧 {label('حجم التداول 24h','24h Quote Volume')}: <code>{fmt(p.get('quote_volume_24h'),8)}</code>",
              f"🌊 {label('السيولة','Liquidity')}: <code>{html.escape(str(p.get('market_analysis',{}).get('liquidity','N/A')))}</code>",
              f"🟢 {label('الدعم','Support')}: <code>{fmt(p.get('market_analysis',{}).get('support'))}</code>",
              f"🔴 {label('المقاومة','Resistance')}: <code>{fmt(p.get('market_analysis',{}).get('resistance'))}</code>",
              "━━━━━━━━━━━━━━━━━━", "<b>⭐ "+label("تقييم المرشح","CANDIDATE ASSESSMENT")+"</b>",
              f"🧪 {label('توافق الاستراتيجيات','Strategy Agreement')}: <code>{p.get('strategy_agreement_pct')}%</code>",
              f"💎 {label('درجة الفحص التجريبية','Experimental Screening Score')}: <code>{p.get('experimental_confluence_score')}/100</code>",
              f"⭐ {label('جودة الإشارة المعتمدة','Validated Signal Quality')}: <code>{label('غير متاحة بعد','Not available yet')}</code>",
              f"📊 {label('احتمالية النجاح المعايرة','Calibrated Win Probability')}: <code>{label('غير متاحة — لا يوجد نموذج معاير','Unavailable — no calibrated model')}</code>",
              f"📚 {label('الدقة التاريخية','Historical Accuracy')}: <code>{label('غير متاحة','N/A')}</code>",
              "━━━━━━━━━━━━━━━━━━", "<b>🔎 "+label("الشفافية","TRANSPARENCY")+"</b>",
              f"📡 {label('مصدر البيانات','Data Source')}: <code>{html.escape(p.get('data_source','N/A'))}</code>",
              f"🕒 {label('وقت البيانات UTC','Data Timestamp UTC')}: <code>{html.escape(p.get('data_timestamp') or 'N/A')}</code>",
              f"🔄 {label('آخر تحديث UTC','Last Updated UTC')}: <code>{html.escape(p.get('last_update_time') or 'N/A')}</code>",
              f"🔌 {label('مسار الاتصال','Connection Route')}: <code>{html.escape(p.get('connection_route','N/A'))}</code>",
              f"💸 {label('رسوم تقديرية لكل جانب','Estimated Fee / Side')}: <code>{pct(p.get('estimated_fee_pct'))}</code>",
              f"↔️ {label('انزلاق سعري تقديري','Estimated Slippage')}: <code>{pct(p.get('estimated_slippage_pct'))}</code>",
              f"⚠️ {html.escape(p.get('warnings_text_ar' if ar else 'warnings_text_en',''))}",
              "━━━━━━━━━━━━━━━━━━",
              label("هذه نتيجة بحث SHADOW: لا تنفذ صفقة ولا تمثل توصية تداول حية. لا توجد احتمالية نجاح معايرة أو نتائج أداء تاريخية مثبتة لهذه الاستراتيجية بعد.",
                    "SHADOW research only: no order is executed and this is not a live trading recommendation. No calibrated win probability or validated historical strategy performance is currently available."),
              "<b>VANTEX | SMART TRADING INTELLIGENCE</b>"]
    if p.get("market")=="futures":
        lines += ["━━━━━━━━━━━━━━━━━━", "<b>📑 "+label("معلومات العقود الآجلة","FUTURES INFORMATION")+"</b>",
                  f"{label('نوع العقد','Contract')}: <code>{html.escape(str(p.get('contract_type') or 'N/A'))}</code> | {label('الرمز','Symbol')}: <code>{html.escape(str(p.get('contract_symbol') or 'N/A'))}</code>",
                  f"{label('الرافعة المقترحة','Leverage')}: <code>{html.escape(str(p.get('suggested_leverage') or 'غير محددة' if ar else p.get('suggested_leverage') or 'Not specified'))}</code> | {label('نمط الهامش','Margin mode')}: <code>{html.escape(str(p.get('margin_mode') or 'N/A'))}</code>",
                  f"{label('معدل التمويل','Funding rate')}: <code>{html.escape(str(p.get('funding_rate') or 'N/A'))}</code> | {label('سعر التصفية','Liquidation')}: <code>{html.escape(str(p.get('estimated_liquidation_price') or 'N/A'))}</code>"]
    lines += [f"⏳ {label('المدة المتوقعة','Expected duration')}: <code>{html.escape(str(p.get('expected_trade_duration') or 'N/A'))}</code>",
              f"🧪 {label('موثوقية البيانات','Data reliability')}: <code>{html.escape(str(p.get('data_reliability') or 'N/A'))}</code>"]
    if detail_level>=2:
        lines += ["━━━━━━━━━━━━━━━━━━", "<b>🔬 "+label("تفاصيل إضافية للمشتركين","ADVANCED DETAILS")+"</b>",
                  f"ADX: <code>{fmt(p.get('indicators',{}).get('ADX',{}).get('value'),5)}</code> | Stoch RSI: <code>{fmt(p.get('indicators',{}).get('Stochastic RSI',{}).get('value'),5)}</code>",
                  f"VWAP: <code>{fmt(p.get('indicators',{}).get('VWAP',{}).get('value'))}</code> | OBV: <code>{html.escape(p.get('indicators',{}).get('OBV',{}).get('interpretation','N/A'))}</code>",
                  f"Fibonacci retracements: <code>{html.escape(json.dumps((p.get('fibonacci',{}).get('retracement') or {}),ensure_ascii=False))}</code>"]
    if detail_level>=3:
        lines += [f"SMA: <code>{html.escape(json.dumps(p.get('indicators',{}).get('SMA',{}).get('value'),ensure_ascii=False))}</code>",
                  f"Bollinger: <code>{html.escape(json.dumps(p.get('indicators',{}).get('Bollinger Bands',{}).get('value'),ensure_ascii=False))}</code>"]
    return "\n".join(lines)


async def analyze_candidate(exchange_id, market_type, symbol, timeframe):
    if exchange_id not in EXCHANGE_IDS or market_type not in ("spot","futures"):
        raise ValueError("Unsupported exchange or market.")
    if timeframe not in TIMEFRAME_MS: raise ValueError("Timeframe: 5m, 15m, 30m, 1h, 4h, 1d, 1w.")
    resolved, rows = await exchanges.candles(exchange_id,market_type,symbol.upper(),timeframe)
    # Select by exchange candle close timestamp; do not blindly drop the last row because
    # some adapters omit the still-forming candle while others include it.
    now=datetime.now(timezone.utc); now_ms=int(now.timestamp()*1000)
    tf_ms=TIMEFRAME_MS[timeframe]
    rows=[row for row in rows if isinstance(row,(list,tuple)) and len(row)>=6
          and int(row[0])+tf_ms<=now_ms-1000]
    if len(rows)<200: raise ValueError("At least 200 closed candles are required.")
    candle_time=int(rows[-1][0]); age=now_ms-(candle_time+tf_ms)
    if age>2*tf_ms or age < 0:
        raise ValueError("Stale or inconsistent candle data.")
    h=[float(x[2]) for x in rows]; l=[float(x[3]) for x in rows]
    c=[float(x[4]) for x in rows]; v=[float(x[5]) for x in rows]; o=[float(x[1]) for x in rows]
    if any(not math.isfinite(x) or x<=0 for x in o+c+h+l): raise ValueError("Invalid OHLC data.")
    if any(not math.isfinite(x) or x<0 for x in v): raise ValueError("Invalid candle volume.")
    stamps=[int(x[0]) for x in rows]
    if any(stamps[i]>=stamps[i+1] for i in range(len(stamps)-1)): raise ValueError("Duplicate or out-of-order candle timestamps.")
    if any(stamps[i+1]-stamps[i]>TIMEFRAME_MS[timeframe]*1.5 for i in range(len(stamps)-1)):
        raise ValueError("Historical candle gap detected; candidate rejected.")
    if any(h[i]<max(o[i],c[i],l[i]) or l[i]>min(o[i],c[i],h[i]) for i in range(len(rows))):
        raise ValueError("OHLC integrity check failed.")
    archive_result={"status":"disabled"}
    if HISTORICAL_ARCHIVE_ENABLED:
        try: archive_result=await history_archive.archive(exchange=exchange_id,market=market_type,symbol=resolved,timeframe=timeframe,rows=rows)
        except Exception as archive_error:
            log.warning("Historical candle archive failed: %s",redact_secrets(archive_error)); archive_result={"status":"failed"}

    e20,e50,e200=ema(c,20),ema(c,50),ema(c,200); rv=rsi(c); av=atr(h,l,c)
    bb=bollinger(c); mc=macd(c); adxv=_adx(h,l,c); stoch=_stoch_rsi(c); vwapv=_vwap(h,l,c,v)
    sma20,sma50=_sma(c,20),_sma(c,50); obv=_obv_trend(c,v)
    if None in (e20,e50,e200,rv,av,bb,mc): raise ValueError("Indicator history insufficient.")
    ticker=await exchanges.ticker(exchange_id,market_type,resolved)
    bid,ask=ticker.get("bid"),ticker.get("ask"); qvol=ticker.get("quote_volume")
    if bid is None or ask is None: raise ValueError("Bid/ask unavailable.")
    bid=float(bid); ask=float(ask); current=float(ticker.get("last") or 0)
    if not all(math.isfinite(x) and x>0 for x in (bid,ask,current)) or ask<bid:
        raise ValueError("Invalid bid/ask/last ticker values.")
    spread=((ask-bid)/((ask+bid)/2))*100
    max_spread=float(await store.setting("max_spread_pct",MAX_SPREAD_PCT))
    min_quote_volume=float(await store.setting("min_quote_volume_usdt",MIN_QUOTE_VOLUME_USDT))
    min_confluence=int(await store.setting("min_confluence_score",MIN_CONFLUENCE_SCORE))
    if spread>max_spread: raise ValueError(f"Spread gate failed: {spread:.4f}% > {max_spread:.4f}%.")
    if qvol is None or float(qvol)<min_quote_volume: raise ValueError("Insufficient or unavailable 24h quote volume.")
    qvol=float(qvol)
    avgvol=sum(v[-21:-1])/20 if len(v)>=21 else 0; relvol=v[-1]/avgvol if avgvol>0 else None
    prior_high=max(h[-21:-1]); prior_low=min(l[-21:-1])

    adaptive=adaptive_strategy_engine(c,h,l,v,ema20_value=e20,ema50_value=e50,ema200_value=e200,
        rsi_value=rv,atr_value=av,bollinger_values=bb,macd_histogram=mc[2],
        adx_value=adxv,relative_volume=relvol)
    votes=adaptive["votes"]
    direction=adaptive["direction"]
    if market_type=="spot" and direction=="SHORT":
        raise ValueError("Spot market is long-only; bearish setups are not emitted as Spot signals.")
    if direction is None:
        raise ValueError("No directional edge from regime-matched strategies.")
    min_agreement=int(await store.setting("min_strategy_agreement",2))
    min_relvol=float(await store.setting("min_relative_volume",0.85))
    gate=adaptive_signal_gate(adaptive,market_type,relvol,spread,qvol,
        min_active_strategies=min_agreement,min_relative_volume=min_relvol,max_spread_pct=max_spread,
        min_quote_volume_usdt=min_quote_volume,min_confluence_score=min_confluence)
    if not gate["approved"]:
        raise ValueError(f"Adaptive SHADOW filter rejected candidate: {gate['reason']} (score={gate['score']}, directional_share={gate.get('directional_share',0):.3f}).")
    agreeing=int(adaptive["active_strategies"])

    # Risk levels are deterministic ATR multiples; no account-size assumptions are made.
    entry=current; stop_distance=max(av*1.5,current*0.002)
    stop=entry-stop_distance if direction=="LONG" else entry+stop_distance
    target_multiples=(1.0,1.5,2.0,3.0)
    close_allocations=await store.setting("signal_tp_close_allocations",[40,30,20,10])
    if not isinstance(close_allocations,list) or len(close_allocations)!=4:
        raise ValueError("Admin TP partial-close allocation must contain four values")
    try: close_allocations=tuple(float(x) for x in close_allocations)
    except (TypeError,ValueError) as exc: raise ValueError("Invalid TP partial-close allocation") from exc
    if any(not math.isfinite(x) or x<=0 or x>100 for x in close_allocations) or abs(sum(close_allocations)-100)>0.000001:
        raise ValueError("TP partial-close allocations must be positive and total exactly 100%")
    targets=[]
    for index,(multiple,allocation) in enumerate(zip(target_multiples,close_allocations),1):
        target=entry+stop_distance*multiple if direction=="LONG" else entry-stop_distance*multiple
        move=_pct_change(target,entry)
        targets.append({"number":index,"price":target,"multiple_r":multiple,"expected_return_pct":move,
            "expected_price_movement":target-entry,"close_fraction_pct":allocation,"status":"PENDING","achieved_at":None})
    stop_pct=abs(_pct_change(stop,entry)); atr_pct=av/current*100
    entry_deviation_pct=(av*0.25/current)*100
    support=min(l[-50:]); resistance=max(h[-50:])
    trend="BULLISH" if e20>e50>e200 else "BEARISH" if e20<e50<e200 else "MIXED"
    recent_high=max(h[-10:]); prior_swing_high=max(h[-20:-10])
    recent_low=min(l[-10:]); prior_swing_low=min(l[-20:-10])
    market_structure=("HIGHER_HIGHS_AND_LOWS" if recent_high>prior_swing_high and recent_low>prior_swing_low
        else "LOWER_HIGHS_AND_LOWS" if recent_high<prior_swing_high and recent_low<prior_swing_low else "MIXED_STRUCTURE")
    market_conditions=("TRENDING" if adxv is not None and adxv>=25 else "RANGING_OR_WEAK_TREND" if adxv is not None else "NOT_ASSESSED")
    short_trend="BULLISH" if e20>e50 else "BEARISH" if e20<e50 else "NEUTRAL"
    mid_trend="BULLISH" if e50>e200 else "BEARISH" if e50<e200 else "NEUTRAL"
    rsi_bias="BULLISH" if rv>=55 else "BEARISH" if rv<=45 else "NEUTRAL"
    macd_bias="BULLISH" if mc[2]>0 else "BEARISH" if mc[2]<0 else "NEUTRAL"
    ema_bias="BULLISH" if e20>e50>e200 else "BEARISH" if e20<e50<e200 else "NEUTRAL"
    vwap_bias="BULLISH" if vwapv is not None and current>vwapv else "BEARISH" if vwapv is not None and current<vwapv else "NEUTRAL"
    indicators={
      "RSI":_indicator_record(rv,"Overbought" if rv>=70 else "Oversold" if rv<=30 else "Neutral",rsi_bias, votes["Momentum"]==direction),
      "MACD":_indicator_record(mc[2],"Histogram positive" if mc[2]>0 else "Histogram negative" if mc[2]<0 else "Flat",macd_bias, votes["Momentum"]==direction),
      "EMA":_indicator_record({"ema20":e20,"ema50":e50,"ema200":e200},trend,ema_bias,votes["Trend Following"]==direction),
      "SMA":_indicator_record({"sma20":sma20,"sma50":sma50},"SMA20 above SMA50" if sma20>sma50 else "SMA20 below SMA50" if sma20<sma50 else "SMA aligned", "BULLISH" if sma20>sma50 else "BEARISH" if sma20<sma50 else "NEUTRAL",False),
      "Bollinger Bands":_indicator_record({"middle":mid,"upper":upper,"lower":lower},"Price above upper band" if current>upper else "Price below lower band" if current<lower else "Price within bands","NEUTRAL",False),
      "ATR":_indicator_record(av,f"{atr_pct:.4f}% of price","NEUTRAL",False),
      "ADX":_indicator_record(adxv,"Trend strength; directional bias not implied" if adxv is not None else "Insufficient history","NEUTRAL",False),
      "Stochastic RSI":_indicator_record(stoch,"Overbought" if stoch is not None and stoch>=80 else "Oversold" if stoch is not None and stoch<=20 else "Neutral","BULLISH" if stoch is not None and stoch<=20 else "BEARISH" if stoch is not None and stoch>=80 else "NEUTRAL",False),
      "VWAP":_indicator_record(vwapv,"Price above VWAP" if vwap_bias=="BULLISH" else "Price below VWAP" if vwap_bias=="BEARISH" else "Unavailable/neutral",vwap_bias,False),
      "OBV":_indicator_record(None,obv or "Insufficient history","BULLISH" if obv=="RISING" else "BEARISH" if obv=="FALLING" else "NEUTRAL",False),
    }
    fib_high=max(h[-100:]); fib_low=min(l[-100:]); fib_range=fib_high-fib_low
    fibonacci={"swing_high":fib_high,"swing_low":fib_low,
       "retracement":{"23.6%":fib_high-fib_range*.236,"38.2%":fib_high-fib_range*.382,"50%":fib_high-fib_range*.5,"61.8%":fib_high-fib_range*.618,"78.6%":fib_high-fib_range*.786},
       "extension":{"127.2%":fib_high+fib_range*.272,"161.8%":fib_high+fib_range*.618}}
    created=now.isoformat(); deadline=(now+timedelta(milliseconds=TIMEFRAME_MS[timeframe])).isoformat()
    route=exchanges.health.get(exchange_id,{}).get("last_candle_route") or ticker.get("route_used") or "UNKNOWN"
    _,market_meta=exchanges.resolve_market(exchange_id,market_type,resolved)
    contract_type=("PERPETUAL_SWAP" if market_meta.get("swap") else "DATED_FUTURE" if market_meta.get("future") else "UNKNOWN") if market_type=="futures" else None
    fee_key=fee_setting_key(exchange_id,market_type)
    fee_override=await store.setting(fee_key,None)
    fee_cfg=resolve_fee_rate(exchange_id,market_type,{fee_key:fee_override} if fee_override is not None else {},0.0004)
    shadow_slippage_rate=float(await store.setting("shadow_slippage_rate",0.0005))
    if not math.isfinite(shadow_slippage_rate) or not 0<=shadow_slippage_rate<0.05:
        raise ValueError("Invalid configured slippage assumption.")
    estimated_slippage_pct=spread/2+shadow_slippage_rate*100
    strategy_agreement_pct=round(float(adaptive["directional_share"])*100,2)
    market_analysis={"market_regime":adaptive["regime"],"strategy_weights":adaptive["weights"],
       "weighted_long_score":adaptive["long_weight"],"weighted_short_score":adaptive["short_weight"],
       "overall_trend":trend,"short_term_trend":short_trend,"medium_term_trend":mid_trend,
       "long_term_trend":"NOT_ASSESSED","market_structure":market_structure,"market_conditions":market_conditions,
       "volatility_pct":atr_pct,"relative_volume":relvol,"volume_confirmation":bool(relvol is not None and relvol>=min_relvol),
       "quote_volume_24h":qvol,"spread_pct":spread,
       "liquidity":"PASSING_CONFIGURED_VOLUME_AND_SPREAD_FILTERS","support":support,"support_levels":[support],
       "resistance":resistance,"resistance_levels":[resistance],
       "supply_demand_zones":None,"breakout_analysis":{"prior_high_20":prior_high,"prior_low_20":prior_low,
       "status":"BREAKOUT_UP" if c[-1]>prior_high else "BREAKDOWN" if c[-1]<prior_low else "NO_CONFIRMED_BREAKOUT"}}
    warnings=[]
    if atr_pct>=5: warnings.append("High volatility on the selected timeframe.")
    if relvol is not None and relvol<1.2: warnings.append("Relative volume is not elevated.")
    if ticker.get("quote_volume_estimated"): warnings.append("24h quote volume is estimated from base volume.")
    return {
      "signal_uid":str(uuid.uuid4()),"exchange":exchange_id,"market":market_type,"symbol":resolved,
      "timeframe":timeframe,"supporting_timeframes":[],"direction":direction,"strategy":"adaptive_multi_strategy_v2",
      "strategy_version":"2.0-adaptive","strategy_type":"ADAPTIVE_MULTI_STRATEGY","strategy_timeframe":timeframe,
      "market_regime":adaptive["regime"],"strategy_weights":adaptive["weights"],
      "strategy_entry_conditions":{"votes":votes,"active_strategies":adaptive["active_strategies"],
        "directional_share":adaptive["directional_share"],"min_relative_volume":min_relvol,
        "max_spread_pct":max_spread,"min_quote_volume_usdt":min_quote_volume},
      "strategy_exit_conditions":{"stop_atr_multiple":1.5,"target_r_multiples":list(target_multiples),"max_holding_bars":int(await store.setting("shadow_max_holding_bars",24))},
      "strategy_confirmation_conditions":{"closed_candle_only":True,"spread_pass":True,"volume_pass":True},
      "strategy_votes":votes,"strategy_agreement_count":adaptive["active_strategies"],"strategy_agreement_pct":strategy_agreement_pct,
      "strategy_weighted_scores":{"long":adaptive["long_weight"],"short":adaptive["short_weight"]},
      "experimental_confluence_score":gate["score"],"quality_score":None,"validated_signal_quality_score":None,
      "success_probability":None,"estimated_win_probability":None,"confidence_level":None,
      "technical_confirmation_score":None,"volume_confirmation_score":None,"trend_confirmation_score":None,
      "risk_assessment_score":None,"historical_strategy_accuracy":None,"historical_sample_size":None,
      "similar_historical_setups":None,"backtesting_performance":None,"historical_win_rate":None,
      "average_return":None,"maximum_drawdown":None,"number_of_historical_trades":None,
      "reference_price":entry,"current_market_price":current,"recommended_entry_price":entry,
      "entry_zone":{"min":bid,"max":ask,"basis":"live bid/ask spread"},"entry_method":"REFERENCE_ONLY_NOT_EXECUTABLE",
      "entry_confirmation":"SHADOW filters passed; no live execution confirmation",
      "entry_validity_ms":TIMEFRAME_MS[timeframe],"entry_deadline":deadline,
      "maximum_entry_deviation_pct":entry_deviation_pct,"late_entry_protection":True,"catch_up_entry":False,
      "reference_stop_loss":stop,"stop_loss_distance_pct":stop_pct,"risk_reward_ratio_tp1":1.0,
      "risk_per_trade_pct":None,"maximum_risk_level":"UNASSESSED_WITHOUT_ACCOUNT_SIZE",
      "risk_reward_ratios":{f"TP{i+1}":target_multiples[i] for i in range(4)},
      "break_even_price":None,"break_even_activation_condition":None,"stop_loss_update_history":[],
      "trailing_stop":{"enabled":False,"activation":None,"distance":None},
      "take_profit_targets":targets,"reference_take_profit_1":targets[0]["price"],"reference_take_profit_2":targets[1]["price"],
      "reference_take_profit_3":targets[2]["price"],"reference_take_profit_4":targets[3]["price"],
      "market_analysis":market_analysis,"indicators":indicators,"fibonacci":fibonacci,
      "btc_market_correlation":None,"btc_dominance":None,"market_sentiment":None,"news_event_risk":None,
      "atr_pct":atr_pct,"rsi14":rv,"ema20":e20,"ema50":e50,"ema200":e200,"macd_histogram":mc[2],
      "atr14":av,"relative_volume20":relvol,"spread_pct":spread,"quote_volume_24h":qvol,
      "data_source":f"{exchange_id} {market_type.upper()} public market data","data_timestamp":ticker.get("retrieved_at"),
      "data_reliability":"VALIDATED_CLOSED_CANDLES_AND_LIVE_TICKER","connection_route":route,
      "outcome_verification_source":f"{exchange_id} {market_type.upper()} closed OHLCV candles",
      "estimated_fee_pct":fee_cfg.get("fee_rate_per_side",0.0004)*100,"estimated_slippage_pct":estimated_slippage_pct,
      "funding_rate":None,"funding_rate_interpretation":None,"contract_type":contract_type,
      "contract_symbol":resolved if market_type=="futures" else None,"suggested_leverage":None,"margin_mode":None,
      "estimated_liquidation_price":None,"position_size_guidance":None,
      "market_type":market_type,"signal_category":{"15m":"scalping","1h":"intraday","4h":"swing","1d":"swing","1w":"swing"}.get(timeframe,"intraday"),
      "exchange_time":None,"user_local_time":None,"created_at":created,"published_at":None,
      "entry_window":f"{int(TIMEFRAME_MS[timeframe]/60000)} minutes",
      "entry_deadline":deadline,"entry_expiration_time":deadline,
      "signal_expiration_time":deadline,"expected_target_achievement_window":None,
      "expected_trade_duration":f"up to {int(await store.setting('shadow_max_holding_bars',24))} bars",
      "last_update_time":created,"signal_status":"CANDIDATE / SHADOW",
      "last_closed_candle_at":datetime.fromtimestamp(candle_time/1000,timezone.utc).isoformat(),
      "historical_archive":archive_result,"lifecycle_state":"CANDIDATE","mode":"SHADOW","is_live_recommendation":False,
      "warnings":warnings,"news_event_risk_warning":None,
      "warnings_text_ar":"تحذير: بيانات بحثية وليست تنفيذاً فعلياً. لا تدخل صفقة اعتماداً على هذه الرسالة.",
      "warnings_text_en":"Research-only data; no real execution. Do not treat this message as an executable trade instruction.",
      "notice":"SHADOW research candidate only. Screening score is not a quality score or win probability."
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
        detail_level=int(await store.setting("signal_detail_level_vip_pro",3))
        message_text=_build_signal_message(cid or "UNSAVED",c,lang,"vip_pro",detail_level)
        await status.edit_text(message_text)
    except Exception as e:
        log.info("Scan rejected: %s",e)
        await status.edit_text(("لم يتم إنشاء مرشح: " if lang=="ar" else "Candidate not created: ") + html.escape(str(e)))

def _performance_rollup(rows):
    eligible=[r for r in rows if r.get("lifecycle_state") in {"TP_REACHED","SL_REACHED","TIME_EXIT"}
              and (r.get("market_type")=="spot" or (r.get("market_type")=="futures" and r.get("funding_coverage_complete") is True))]
    wins=sum(1 for r in eligible if r.get("outcome_label")=="WIN")
    losses=sum(1 for r in eligible if r.get("outcome_label")=="LOSS")
    returns=[float(r["net_return_pct"]) for r in eligible if r.get("net_return_pct") is not None]
    positive=sum(x for x in returns if x>0); negative=abs(sum(x for x in returns if x<0))
    return {"total":len(eligible),"wins":wins,"losses":losses,
            "win_rate":(100*wins/len(eligible)) if eligible else None,
            "avg":(sum(returns)/len(returns)) if returns else None,
            "pf":(positive/negative) if negative else (None if not positive else float("inf")),
            "net":sum(returns) if returns else None}

async def build_signal_performance_report(lang="ar", period="all"):
    labels=ADMIN_TEXT[lang]
    tz=ZoneInfo("America/New_York")
    local_now=datetime.now(tz)
    if period=="day":
        start_local=local_now.replace(hour=0,minute=0,second=0,microsecond=0); title=labels["daily_report"]
    elif period=="week":
        start_local=(local_now-timedelta(days=local_now.weekday())).replace(hour=0,minute=0,second=0,microsecond=0); title=labels["weekly_report"]
    elif period=="month":
        start_local=local_now.replace(day=1,hour=0,minute=0,second=0,microsecond=0); title=labels["monthly_report"]
    else: start_local=None; title=labels["performance_title"]
    params={"select":"id,exchange_id,market_type,symbol,direction,strategy_id,lifecycle_state,outcome_label,net_return_pct,quality_score,funding_coverage_complete,resolved_at,payload",
            "lifecycle_state":"in.(TP_REACHED,SL_REACHED,TIME_EXIT)","order":"resolved_at.desc","limit":"10000"}
    if start_local is not None: params["resolved_at"]="gte."+start_local.astimezone(timezone.utc).isoformat()
    if period=="all":
        global_rows=await store.get_rows("signal_performance_global",{"select":"*","limit":"1"})
        g=global_rows[0] if global_rows else {}
        stats={"total":int(g.get("resolved_signals") or 0),"wins":int(g.get("wins") or 0),
               "losses":int(g.get("losses") or 0),"win_rate":float(g["net_win_rate_pct"]) if g.get("net_win_rate_pct") is not None else None,
               "avg":float(g["mean_net_return_pct"]) if g.get("mean_net_return_pct") is not None else None,
               "pf":float(g["profit_factor"]) if g.get("profit_factor") is not None else None,
               "net":float(g["cumulative_net_return_pct"]) if g.get("cumulative_net_return_pct") is not None else None}
        dimensions=await store.get_rows("signal_performance_dimensions",{"select":"exchange_id,market_type,symbol,strategy_id,timeframe,resolved_signals,wins,losses,net_win_rate_pct,mean_net_return_pct,cumulative_net_return_pct,profit_factor","order":"resolved_signals.desc","limit":"5000"})
        bucket_rows=await store.get_rows("signals",{"select":"market_type,lifecycle_state,outcome_label,funding_coverage_complete,payload",
            "lifecycle_state":"in.(TP_REACHED,SL_REACHED,TIME_EXIT)","order":"resolved_at.desc","limit":"10000"})
        usable=[]
    else:
        rows=[]
        for offset in range(0,50000,1000):
            batch=await store.get_rows("signals",{**params,"limit":"1000","offset":str(offset)})
            rows.extend(batch)
            if len(batch)<1000: break
        usable=[r for r in rows if r.get("market_type")=="spot" or (r.get("market_type")=="futures" and r.get("funding_coverage_complete") is True)]
        stats=_performance_rollup(usable)
        dimensions=[]
        for field in ("symbol","exchange_id","market_type","strategy_id"):
            groups={}
            for row in usable: groups.setdefault(str(row.get(field) or "unknown"),[]).append(row)
            for name,group in groups.items():
                g=_performance_rollup(group)
                dimensions.append({"symbol":name if field=="symbol" else None,
                    "exchange_id":name if field=="exchange_id" else None,
                    "market_type":name if field=="market_type" else None,
                    "strategy_id":name if field=="strategy_id" else None,
                    "resolved_signals":g["total"],"wins":g["wins"],"losses":g["losses"],
                    "net_win_rate_pct":g["win_rate"],"mean_net_return_pct":g["avg"],"profit_factor":g["pf"]})
        tf_groups_period={}
        for row in usable:
            payload=row.get("payload") or {}
            tf=str(payload.get("timeframe") or "unknown") if isinstance(payload,dict) else "unknown"
            tf_groups_period.setdefault(tf,[]).append(row)
        for tf,group in tf_groups_period.items():
            g=_performance_rollup(group)
            dimensions.append({"timeframe":tf,"resolved_signals":g["total"],"wins":g["wins"],
                "net_win_rate_pct":g["win_rate"],"mean_net_return_pct":g["avg"],"profit_factor":g["pf"]})
    active_rows=await store.get_rows("signals",{"select":"id","lifecycle_state":"in.(CANDIDATE,ENTRY_TRIGGERED,PARTIALLY_COMPLETED)","limit":"5000"})
    gap_rows=await store.get_rows("signals",{"select":"id","lifecycle_state":"eq.DATA_GAP","limit":"5000"})
    today_start=local_now.replace(hour=0,minute=0,second=0,microsecond=0).astimezone(timezone.utc)
    issued_today=await store.get_rows("signals",{"select":"id","created_at":"gte."+today_start.isoformat(),"limit":"5000"})
    recent_rows=usable[:8] if period!="all" else await store.get_rows("signals",{
        "select":"id,exchange_id,market_type,symbol,strategy_id,outcome_label,net_return_pct,resolved_at",
        "lifecycle_state":"in.(TP_REACHED,SL_REACHED,TIME_EXIT)","order":"resolved_at.desc","limit":"8"})
    def pct(v,suffix="%"):
        return "N/A" if v is None else ("∞" if v==float("inf") else f"{float(v):.3f}{suffix}")
    period_text=(start_local.strftime("%Y-%m-%d %H:%M %Z")+" → "+local_now.strftime("%Y-%m-%d %H:%M %Z")) if start_local else "All recorded history"
    lines=[f"<b>{html.escape(title)}</b>",f"{labels['period']}: {html.escape(period_text)}",
           f"{labels['performance_sample']}: <b>{stats['total']}</b> | {labels['wins']}: {stats['wins']} | {labels['losses']}: {stats['losses']}",
           f"{labels['win_rate']}: <b>{pct(stats['win_rate'])}</b>",
           f"{labels['avg_return']}: <b>{pct(stats['avg'])}</b> | {labels['profit_factor']}: <b>{pct(stats['pf'],'')}</b>",
           f"{labels['active']}: {len(active_rows)} | {labels['data_gap']}: {len(gap_rows)} | {labels['issued_today']}: {len(issued_today)}"]
    if not stats["total"]: lines.append(labels["no_sample"])
    # Score buckets are screening/confluence scores, never success probabilities.
    if period=="all":
        score_buckets={"90+":{"total":0,"wins":0,"losses":0},"80-89":{"total":0,"wins":0,"losses":0},"70-79":{"total":0,"wins":0,"losses":0}}
        for row in bucket_rows:
            if row.get("market_type")=="futures" and row.get("funding_coverage_complete") is not True: continue
            payload=row.get("payload") or {}
            try: score=float(payload.get("experimental_confluence_score"))
            except (TypeError,ValueError): continue
            bucket="90+" if score>=90 else "80-89" if score>=80 else "70-79" if score>=70 else None
            if not bucket: continue
            score_buckets[bucket]["total"]+=1
            if row.get("outcome_label")=="WIN": score_buckets[bucket]["wins"]+=1
            elif row.get("outcome_label")=="LOSS": score_buckets[bucket]["losses"]+=1
        lines.append("\n<b>"+user_text(lang,"screening_buckets_title")+"</b>")
        for bucket,key in (("90+","history_90"),("80-89","history_80"),("70-79","history_70")):
            group=score_buckets[bucket]; resolved=group["wins"]+group["losses"]
            rate=100*group["wins"]/resolved if resolved else None
            lines.append(f"{user_text(lang,key)}: {group['total']} | {labels['wins']} {group['wins']} | {labels['losses']} {group['losses']} | {pct(rate)}")
    else:
        score_buckets={"90":[],"80":[],"70":[]}
        for row in usable:
            payload=row.get("payload") or {}
            raw=row.get("quality_score")
            if raw is None and isinstance(payload,dict): raw=payload.get("experimental_confluence_score")
            try: score=float(raw)
            except (TypeError,ValueError): continue
            if score>=90: score_buckets["90"].append(row)
            elif score>=80: score_buckets["80"].append(row)
            elif score>=70: score_buckets["70"].append(row)
        lines.append("\n<b>"+user_text(lang,"screening_buckets_title")+"</b>")
        for bucket,key in (("90","history_90"),("80","history_80"),("70","history_70")):
            group=score_buckets[bucket]
            wins=sum(1 for r in group if r.get("outcome_label")=="WIN")
            losses=sum(1 for r in group if r.get("outcome_label")=="LOSS")
            rate=100*wins/(wins+losses) if wins+losses else None
            lines.append(f"{user_text(lang,key)}: {len(group)} | {labels['wins']} {wins} | {labels['losses']} {losses} | {pct(rate)}")
    lines.append(user_text(lang,"history_note"))
    for field,key in (("symbol","by_symbol"),("exchange_id","by_exchange"),("market_type","by_market"),("strategy_id","by_strategy")):
        groups={}
        for row in dimensions:
            name=row.get(field)
            if not name: continue
            item=groups.setdefault(str(name),{"count":0,"wins":0,"weighted_return":0.0})
            count=int(row.get("resolved_signals") or 0)
            item["count"]+=count; item["wins"]+=int(row.get("wins") or 0)
            if row.get("mean_net_return_pct") is not None: item["weighted_return"]+=float(row["mean_net_return_pct"])*count
        top=[]
        for name,item in sorted(groups.items(),key=lambda kv:kv[1]["count"],reverse=True)[:5]:
            rate=100*item["wins"]/item["count"] if item["count"] else None
            avg=item["weighted_return"]/item["count"] if item["count"] else None
            top.append(f"{html.escape(name)}: {item['count']} | {pct(rate)} | {pct(avg)}")
        lines.append(f"\n<b>{labels[key]}</b>\n"+("\n".join(top) if top else labels["empty"]))
    tf_groups={}
    for row in dimensions:
        tf=row.get("timeframe")
        if not tf: continue
        item=tf_groups.setdefault(str(tf),{"count":0,"wins":0})
        item["count"]+=int(row.get("resolved_signals") or 0); item["wins"]+=int(row.get("wins") or 0)
    tf_lines=[f"{html.escape(name)}: {v['count']} | {pct(100*v['wins']/v['count'] if v['count'] else None)}"
              for name,v in sorted(tf_groups.items(),key=lambda kv:kv[1]["count"],reverse=True)[:5]]
    lines.append(f"\n<b>{labels['by_timeframe']}</b>\n"+("\n".join(tf_lines) if tf_lines else labels["empty"]))
    lines.append(f"\n<b>{labels['recent']}</b>")
    for row in recent_rows:
        ret=row.get("net_return_pct")
        lines.append(f"#{row['id']} {html.escape(str(row.get('symbol') or '?'))} · {html.escape(str(row.get('exchange_id') or '?'))} · {html.escape(str(row.get('strategy_id') or '?'))} · {row.get('outcome_label')} · {pct(float(ret)) if ret is not None else 'N/A'}")
    lines.append("\n<i>"+labels["report_note"]+"</i>")
    return "\n".join(lines)

@dp.message(Command("signal_center"))
async def signal_center_cmd(m:Message):
    if m.from_user.id!=ADMIN_ID:
        lang=await store.language(m.from_user.id); await m.answer(user_text(lang,"admin_only")); return
    lang=await store.language(m.from_user.id)
    if not rate_allowed(m.from_user.id,"signal_center",15):
        await m.answer(user_text(await store.language(m.from_user.id),"performance_wait")); return
    try: await m.answer(await build_signal_performance_report(lang,"all"))
    except Exception as e:
        log.exception("Signal performance center failed")
        await m.answer(admin_text(lang,"error")+"\n"+html.escape(str(e)))

@dp.message(Command("signal_report"))
async def signal_report_cmd(m:Message):
    if m.from_user.id!=ADMIN_ID:
        lang=await store.language(m.from_user.id); await m.answer(user_text(lang,"admin_only")); return
    lang=await store.language(m.from_user.id)
    parts=(m.text or "").split(maxsplit=1); period=parts[1].lower() if len(parts)>1 else "day"
    if period not in {"day","week","month"}:
        await m.answer(user_text(await store.language(m.from_user.id),"signal_report_usage")); return
    try: await m.answer(await build_signal_performance_report(lang,period))
    except Exception as e:
        log.exception("Signal report failed"); await m.answer(admin_text(lang,"error")+"\n"+html.escape(str(e)))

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
        await m.answer(user_text(await store.language(m.from_user.id),"signal_stats_unavailable")+" "+html.escape(str(e)))

async def build_public_signal_history(lang="ar",bucket="all"):
    rows=await store.get_rows("signals",{"select":"id,exchange_id,market_type,symbol,direction,lifecycle_state,outcome_label,net_return_pct,quality_score,payload,resolved_at",
        "lifecycle_state":"in.(TP_REACHED,SL_REACHED,TIME_EXIT)","order":"resolved_at.desc","limit":"500"})
    selected=[]
    for row in rows:
        payload=row.get("payload") or {}
        score=row.get("quality_score")
        if score is None: score=payload.get("experimental_confluence_score")
        try: score=float(score)
        except (TypeError,ValueError): continue
        if bucket=="90" and score<90: continue
        if bucket=="80" and not (80<=score<90): continue
        if bucket=="70" and not (70<=score<80): continue
        selected.append((row,score))
    wins=sum(1 for row,_ in selected if row.get("outcome_label")=="WIN")
    losses=sum(1 for row,_ in selected if row.get("outcome_label")=="LOSS")
    title_key={"90":"history_90","80":"history_80","70":"history_70","all":"history_all"}.get(bucket,"history_all")
    resolved=wins+losses
    win_rate=100*wins/resolved if resolved else None
    lines=[f"<b>{user_text(lang,'history_title')}</b>",user_text(lang,title_key),
           f"Sample: {len(selected)} · WIN: {wins} · LOSS: {losses} · Win rate: {win_rate:.2f}%" if win_rate is not None else f"Sample: {len(selected)} · WIN: {wins} · LOSS: {losses} · Win rate: N/A",
           user_text(lang,"history_note")]
    if not selected:
        lines.append(user_text(lang,"history_empty"))
    else:
        for row,score in selected[:12]:
            net=row.get("net_return_pct")
            net_text=(f"{float(net):+.4f}%" if net is not None else "N/A")
            lines.append(f"#{row['id']} · {html.escape(row['symbol'])} · {html.escape(row['exchange_id'])} · {html.escape(row['market_type'])} · {score:.0f}/100 · {row.get('outcome_label') or row['lifecycle_state']} · {net_text}")
    return "\n".join(lines)

def public_history_keyboard(lang):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=user_text(lang,"history_90"),callback_data="sighist:90"),
        InlineKeyboardButton(text=user_text(lang,"history_80"),callback_data="sighist:80")],
        [InlineKeyboardButton(text=user_text(lang,"history_70"),callback_data="sighist:70"),
         InlineKeyboardButton(text=user_text(lang,"history_all"),callback_data="sighist:all")]])

@dp.message(Command("signal_history"))
async def signal_history_cmd(m:Message):
    lang=await store.language(m.from_user.id)
    try:
        await m.answer(await build_public_signal_history(lang,"all"),reply_markup=public_history_keyboard(lang))
    except Exception as e:
        log.exception("Public signal history failed")
        await m.answer(user_text(lang,"unavailable")+": "+html.escape(str(e)))

@dp.callback_query(F.data.startswith("sighist:"))
async def signal_history_bucket_callback(c:CallbackQuery):
    lang=await store.language(c.from_user.id)
    bucket=c.data.split(":",1)[1]
    if bucket not in {"90","80","70","all"}:
        await c.answer(); return
    try:
        await c.message.edit_text(await build_public_signal_history(lang,bucket),reply_markup=public_history_keyboard(lang))
        await c.answer()
    except Exception:
        log.exception("Signal history bucket failed")
        await c.answer(user_text(lang,"unavailable"),show_alert=True)

@dp.message(Command("calibration_status"))
async def calibration_status_cmd(m:Message):
    if m.from_user.id != ADMIN_ID:
        lang=await store.language(m.from_user.id)
        await m.answer(TEXT[lang]["denied"])
        return
    if not rate_allowed(m.from_user.id,"calibration_status",30):
        await m.answer(user_text(await store.language(m.from_user.id),"calibration_wait"))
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
        await m.answer(user_text(await store.language(m.from_user.id),"calibration_unavailable")+" "+html.escape(str(e)))

@dp.message(Command("backtest"))
async def backtest_cmd(m:Message):
    if not rate_allowed(m.from_user.id,"backtest",60): await m.answer(user_text(await store.language(m.from_user.id),"backtest_wait")); return
    p=(m.text or "").split()
    if len(p)!=5:
        await m.answer(user_text(await store.language(m.from_user.id),"backtest_usage"))
        return
    _,symbol,exchange_id,market,timeframe=p
    if exchange_id.lower() not in EXCHANGE_IDS or market.lower() not in MARKET_TYPES or timeframe.lower() not in TIMEFRAME_MS:
        await m.answer(user_text(await store.language(m.from_user.id),"backtest_unsupported")); return
    status=await m.answer(user_text(await store.language(m.from_user.id),"backtest_running"))
    try:
        base=symbol.split("/")[0].upper()
        registry=await store.get_rows("market_registry",{"select":"enabled,spot_enabled,futures_enabled","symbol":f"eq.{base}","limit":"1"})
        if not registry or not registry[0]["enabled"] or not registry[0]["spot_enabled" if market.lower()=="spot" else "futures_enabled"]:
            raise ValueError("Asset/market disabled in registry")
        resolved,rows=await exchanges.candles(exchange_id.lower(),market.lower(),symbol.upper(),timeframe.lower(),limit=1000)
        rows=rows[:-1]
        min_agreement=int(await store.setting("min_strategy_agreement",2))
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
        await m.answer(user_text(await store.language(m.from_user.id),"walkforward_wait")); return
    p=(m.text or "").split()
    if len(p)!=5:
        await m.answer(user_text(await store.language(m.from_user.id),"walkforward_usage")); return
    _,symbol,exchange_id,market,timeframe=p
    if exchange_id.lower() not in EXCHANGE_IDS or market.lower() not in MARKET_TYPES or timeframe.lower() not in TIMEFRAME_MS:
        await m.answer(user_text(await store.language(m.from_user.id),"walkforward_unsupported")); return
    status=await m.answer(user_text(await store.language(m.from_user.id),"walkforward_running"))
    try:
        base=symbol.split("/")[0].upper()
        registry=await store.get_rows("market_registry",{"select":"enabled,spot_enabled,futures_enabled","symbol":f"eq.{base}","limit":"1"})
        if not registry or not registry[0]["enabled"] or not registry[0]["spot_enabled" if market.lower()=="spot" else "futures_enabled"]:
            raise ValueError("Asset/market disabled in registry")
        resolved,rows=await exchanges.candles(exchange_id.lower(),market.lower(),symbol.upper(),timeframe.lower(),limit=1000)
        rows=rows[:-1]
        min_agreement=int(await store.setting("min_strategy_agreement",2))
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
    await m.answer(user_text(await store.language(m.from_user.id),"payment_support"))

@dp.message(Command("refund"))
async def refund_stars(m:Message):
    if m.from_user.id!=ADMIN_ID: await m.answer(user_text(await store.language(m.from_user.id),"admin_only")); return
    parts=(m.text or "").split(maxsplit=1)
    if len(parts)!=2: await m.answer(user_text(await store.language(m.from_user.id),"refund_usage")); return
    charge=parts[1].strip()
    try:
        rows=await store.get_rows("payment_orders",{"select":"telegram_id,payload,status","telegram_payment_charge_id":f"eq.{charge}","limit":"1"})
        if not rows or rows[0]["status"]!="paid": raise ValueError("Paid payment not found")
        await bot.refund_star_payment(user_id=int(rows[0]["telegram_id"]),telegram_payment_charge_id=charge)
        await store.rpc("mark_stars_refund",{"p_payload":rows[0]["payload"]})
        await m.answer(user_text(await store.language(m.from_user.id),"refund_success"))
    except Exception as e:
        log.exception("Stars refund failed"); await m.answer(user_text(await store.language(m.from_user.id),"refund_failed")+" "+html.escape(str(e)))

PLAN_PERIODS = {
    "daily": {"days": 1, "label": "period_daily", "suffix": "daily"},
    "weekly": {"days": 7, "label": "period_weekly", "suffix": "weekly"},
    "monthly": {"days": 30, "label": "period_monthly", "suffix": "monthly"},
    "yearly": {"days": 365, "label": "period_yearly", "suffix": "annual"},
}
PLAN_TIERS = {"vip": "vip", "vip_pro": "vip_pro"}

def plan_setting_keys(tier: str, period: str):
    if tier not in PLAN_TIERS or period not in PLAN_PERIODS:
        raise ValueError("Unknown subscription plan")
    prefix = "vip_pro" if tier == "vip_pro" else "vip"
    suffix = PLAN_PERIODS[period]["suffix"]
    price_key = f"{prefix}_{suffix}_price_stars"
    if period == "monthly":
        price_key = "vip_pro_price_stars" if tier == "vip_pro" else "vip_price_stars"
    duration_key = f"{prefix}_{suffix}_duration_days"
    if period == "monthly":
        duration_key = "vip_pro_duration_days" if tier == "vip_pro" else "vip_duration_days"
    points_key = f"points_cost_{prefix}_{period}"
    return price_key, duration_key, points_key

async def plan_values(tier: str, period: str):
    price_key, duration_key, points_key = plan_setting_keys(tier, period)
    default_price = 0 if period in ("daily","weekly") else (399 if tier == "vip" else 999)
    if period == "yearly": default_price *= 12
    price = int(await store.setting(price_key, default_price))
    days = int(await store.setting(duration_key, PLAN_PERIODS[period]["days"]))
    points = int(await store.setting(points_key, 0))
    return price, days, points

async def build_subscription_keyboard(lang: str):
    rows = []
    for tier in ("vip", "vip_pro"):
        title = user_text(lang, "plans_vip" if tier == "vip" else "plans_vip_pro")
        rows.append([InlineKeyboardButton(text=title, callback_data="noop")])
        buttons = []
        for period in PLAN_PERIODS:
            price, days, points = await plan_values(tier, period)
            label = user_text(lang, PLAN_PERIODS[period]["label"])
            if price > 0 and days > 0:
                buttons.append(InlineKeyboardButton(text=f"{label} ⭐{price}", callback_data=f"buyplan:{tier}:{period}"))
            else:
                buttons.append(InlineKeyboardButton(text=f"{label} —", callback_data="noop"))
        rows.extend([buttons[:2], buttons[2:]])
        point_buttons = []
        for period in ("daily", "weekly", "monthly"):
            _, _, points = await plan_values(tier, period)
            label = user_text(lang, PLAN_PERIODS[period]["label"])
            if points > 0:
                point_buttons.append(InlineKeyboardButton(text=f"{label} · {points} pts", callback_data=f"redeemplan:{tier}:{period}"))
        if point_buttons:
            rows.append(point_buttons)
    rows.append([InlineKeyboardButton(text=user_text(lang, "reward_menu"), callback_data="rewards")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

async def build_plans_text(lang: str):
    custom = await store.setting(f"subscription_message_{lang}", None)
    intro = str(custom).strip() if custom else user_text(lang, "plans_custom_default")
    lines = [f"<b>{user_text(lang,'plans_intro')}</b>", html.escape(intro)]
    benefit_keys = (("free_benefits", "plans_free"), ("vip_benefits", "plans_vip"), ("vip_pro_benefits", "plans_vip_pro"))
    benefit_translations = {
        "ar": {
            "Market overview": "ملخص السوق", "Up to 2 qualifying signals/day": "حتى إشارتين مستوفيتين للشروط يومياً",
            "Basic alerts and portfolio": "تنبيهات ومحفظة أساسية", "Higher signal and alert limits": "حدود أعلى للإشارات والتنبيهات",
            "Detailed technical analysis": "تحليل فني مفصل", "Extended history and statistics": "سجل وإحصاءات موسعة",
            "Advanced liquidity and strategy analysis": "تحليل متقدم للسيولة والاستراتيجيات", "Advanced risk tools": "أدوات متقدمة لإدارة المخاطر",
            "Extended market data when available": "بيانات سوق موسعة عند توفرها"},
        "en": {},
        "hi": {
            "Market overview": "बाज़ार सारांश", "Up to 2 qualifying signals/day": "प्रतिदिन अधिकतम 2 योग्य सिग्नल",
            "Basic alerts and portfolio": "बुनियादी अलर्ट और पोर्टफोलियो", "Higher signal and alert limits": "अधिक सिग्नल और अलर्ट सीमाएँ",
            "Detailed technical analysis": "विस्तृत तकनीकी विश्लेषण", "Extended history and statistics": "विस्तृत इतिहास और आँकड़े",
            "Advanced liquidity and strategy analysis": "उन्नत लिक्विडिटी और रणनीति विश्लेषण", "Advanced risk tools": "उन्नत जोखिम उपकरण",
            "Extended market data when available": "उपलब्ध होने पर विस्तृत बाज़ार डेटा"}}
    for setting_key, title_key in benefit_keys:
        items = await store.setting(setting_key, [])
        if not isinstance(items, list): items = []
        localized = [benefit_translations.get(lang, {}).get(str(item), str(item)) for item in items]
        lines.append("\n<b>" + user_text(lang, title_key) + "</b>")
        lines.extend("• " + html.escape(str(item)) for item in localized)
    lines.append("\n" + user_text(lang, "telegram_stars") + " · " + user_text(lang, "redeem_points"))
    return "\n".join(lines)

@dp.message(Command("plans"))
async def plans_cmd(m:Message):
    lang = await store.language(m.from_user.id)
    await m.answer(await build_plans_text(lang), reply_markup=await build_subscription_keyboard(lang))

@dp.message(Command("membership"))
async def membership(m:Message):
    lang = await store.language(m.from_user.id)
    sub = await store.active_subscription(m.from_user.id)
    points = await store.points_balance(m.from_user.id)
    expiry = sub.get("expires_at") or "—"
    await m.answer(f"{user_text(lang,'subscription_tier')}: <b>{html.escape(str(sub['tier']).upper())}</b>\n"
                   f"{user_text(lang,'subscription_expiry')}: <code>{html.escape(str(expiry))}</code>\n"
                   f"{user_text(lang,'points_text').format(balance=points)}",
                   reply_markup=await build_subscription_keyboard(lang))

async def create_stars_invoice(chat_id: int, uid: int, tier: str, period: str):
    price, days, _ = await plan_values(tier, period)
    if price <= 0 or days <= 0:
        raise ValueError("This plan is currently unavailable")
    payload = f"vtx:{tier}:{period}:{uid}:{uuid.uuid4().hex}"
    await store.insert("payment_orders", {
        "payload": payload, "telegram_id": uid, "tier": tier, "amount_stars": price,
        "duration_days": days,
        "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()
    })
    lang = await store.language(uid)
    title = f"VANTEX {tier.upper()}"
    description = f"{days} days of {tier.upper()} membership"
    await bot.send_invoice(chat_id=chat_id, title=title[:32], description=description[:255],
        payload=payload, provider_token="", currency="XTR",
        prices=[LabeledPrice(label=f"{tier.upper()} — {days} days", amount=price)])

@dp.message(Command("buy"))
async def buy_plan(m:Message):
    parts = (m.text or "").split()
    aliases = {"vip":("vip","monthly"), "vip_pro":("vip_pro","monthly"),
               "vip_day":("vip","daily"), "vip_week":("vip","weekly"),
               "vip_year":("vip","yearly"), "vip_pro_day":("vip_pro","daily"),
               "vip_pro_week":("vip_pro","weekly"), "vip_pro_year":("vip_pro","yearly")}
    if len(parts) != 2 or parts[1] not in aliases:
        lang = await store.language(m.from_user.id)
        await m.answer(user_text(lang,"plans_custom_default"), reply_markup=await build_subscription_keyboard(lang)); return
    try:
        tier, period = aliases[parts[1]]
        await create_stars_invoice(m.chat.id, m.from_user.id, tier, period)
    except Exception as exc:
        lang = await store.language(m.from_user.id)
        await m.answer(user_text(lang,"unavailable") + ": " + html.escape(str(exc)))

@dp.callback_query(F.data.startswith("buyplan:"))
async def buy_plan_button(c: CallbackQuery):
    try:
        _, tier, period = c.data.split(":", 2)
        await create_stars_invoice(c.message.chat.id, c.from_user.id, tier, period)
        await c.answer()
    except Exception as exc:
        lang = await store.language(c.from_user.id)
        await c.answer(user_text(lang,"unavailable") + ": " + str(exc)[:100], show_alert=True)

@dp.callback_query(F.data == "noop")
async def noop_callback(c: CallbackQuery):
    await c.answer()

@dp.pre_checkout_query()
async def pre_checkout(q:PreCheckoutQuery):
    try:
        rows = await store.get_rows("payment_orders", {"select":"telegram_id,amount_stars,status,expires_at",
            "payload":f"eq.{q.invoice_payload}", "limit":"1"})
        ok = bool(rows and int(rows[0]["telegram_id"]) == q.from_user.id
                  and int(rows[0]["amount_stars"]) == q.total_amount
                  and rows[0]["status"] == "pending"
                  and rows[0]["expires_at"] > datetime.now(timezone.utc).isoformat()
                  and q.currency == "XTR")
        lang=await store.language(q.from_user.id)
        await q.answer(ok=ok, error_message=None if ok else user_text(lang,"payment_invalid"))
    except Exception:
        log.exception("Pre-checkout validation failed")
        lang=await store.language(q.from_user.id)
        await q.answer(ok=False, error_message=user_text(lang,"payment_invalid"))

@dp.message(F.successful_payment)
async def successful_payment(m:Message):
    payment=m.successful_payment
    lang=await store.language(m.from_user.id)
    try:
        result=await store.rpc("complete_stars_payment",{
            "p_payload":payment.invoice_payload,"p_telegram_id":m.from_user.id,
            "p_total_amount":payment.total_amount,"p_currency":payment.currency,
            "p_charge_id":payment.telegram_payment_charge_id,
            "p_provider_charge_id":payment.provider_payment_charge_id})
        tier=result.get("tier") if isinstance(result,dict) else None
        expiry=result.get("expires_at") if isinstance(result,dict) else None
        if not expiry:
            try:
                sub=await store.active_subscription(m.from_user.id)
                tier=tier or sub.get("tier")
                expiry=sub.get("expires_at")
            except Exception:
                log.exception("Subscription confirmation lookup failed after successful payment")
        await m.answer(f"<b>{user_text(lang,'subscription_active')}</b>\n"
            f"{user_text(lang,'subscription_tier')}: <b>{html.escape(str(tier or 'VIP').upper())}</b>\n"
            f"{user_text(lang,'subscription_expiry')}: <code>{html.escape(str(expiry or '—'))}</code>")
    except Exception:
        log.exception("Stars payment fulfillment failed")
        await m.answer(user_text(lang,"payment_failed"))

@dp.message(Command("redeem"))
async def redeem_cmd(m:Message):
    lang = await store.language(m.from_user.id)
    parts = (m.text or "").split()
    if len(parts) != 3 or parts[1] not in ("vip", "vip_pro") or parts[2] not in ("daily", "weekly", "monthly"):
        await m.answer(user_text(lang,"redeem_usage"), reply_markup=await build_subscription_keyboard(lang)); return
    tier, period = parts[1], parts[2]
    try:
        _, days, points = await plan_values(tier, period)
        if points <= 0:
            raise ValueError(user_text(lang,"unavailable"))
        result = await store.rpc("redeem_points_for_plan", {
            "p_telegram_id": m.from_user.id, "p_tier": tier, "p_days": days,
            "p_points": points, "p_plan_key": f"{tier}_{period}",
            "p_request_id": f"tgmsg:{m.chat.id}:{m.message_id}"})
        await m.answer(f"<b>{user_text(lang,'redeem_success')}</b>\n"
                       f"{user_text(lang,'subscription_tier')}: {html.escape(tier.upper())}\n"
                       f"{user_text(lang,'subscription_expiry')}: <code>{html.escape(str(result.get('expires_at','—')))}</code>\n"
                       f"{user_text(lang,'points_balance')}: <b>{result.get('remaining_points',0)}</b>")
    except Exception as exc:
        message = user_text(lang,"insufficient_points") if "Insufficient points" in str(exc) else str(exc)
        await m.answer(user_text(lang,"redeem_failed") + " " + html.escape(message))

@dp.callback_query(F.data.startswith("redeemplan:"))
async def redeem_plan_button(c: CallbackQuery):
    try:
        _, tier, period = c.data.split(":", 2)
        _, days, points = await plan_values(tier, period)
        lang = await store.language(c.from_user.id)
        if points <= 0:
            await c.answer(user_text(lang,"unavailable"), show_alert=True); return
        result = await store.rpc("redeem_points_for_plan", {
            "p_telegram_id": c.from_user.id, "p_tier": tier, "p_days": days,
            "p_points": points, "p_plan_key": f"{tier}_{period}",
            "p_request_id": uuid.uuid4().hex})
        await c.message.answer(f"<b>{user_text(lang,'redeem_success')}</b>\n"
            f"{user_text(lang,'subscription_tier')}: {html.escape(tier.upper())}\n"
            f"{user_text(lang,'subscription_expiry')}: <code>{html.escape(str(result.get('expires_at','—')))}</code>\n"
            f"{user_text(lang,'points_balance')}: <b>{result.get('remaining_points',0)}</b>")
        await c.answer()
    except Exception as exc:
        lang = await store.language(c.from_user.id)
        message = user_text(lang,"insufficient_points") if "Insufficient points" in str(exc) else str(exc)
        await c.answer(html.escape(message)[:180], show_alert=True)

CHANNEL_MEMBERSHIP_CACHE={}
CHANNEL_CACHE_TTL_SECONDS=300

async def verify_required_channels(user_id:int, force:bool=False):
    if int(user_id)==ADMIN_ID:
        return []
    cached=CHANNEL_MEMBERSHIP_CACHE.get(int(user_id))
    now_mono=time.monotonic()
    if not force and cached and now_mono-cached[0]<CHANNEL_CACHE_TTL_SECONDS:
        return list(cached[1])
    channels=await store.setting("mandatory_channels",["https://t.me/VANTEX_Trading1","https://t.me/VANTEX_Trading2"])
    if not isinstance(channels,list):
        channels=[x.strip() for x in str(channels).split(",") if x.strip()]
    missing=[]
    for channel in channels:
        raw=str(channel).strip()
        try:
            if raw.startswith("@") or raw.lstrip("-").isdigit():
                chat_ref=int(raw) if raw.lstrip("-").isdigit() else raw
            else:
                match=re.search(r"(?:https?://)?t\.me/([A-Za-z0-9_]+)",raw)
                if not match:
                    raise ValueError("Use a public @username or t.me/<channel> link")
                chat_ref="@"+match.group(1)
            member=await bot.get_chat_member(chat_ref,user_id)
            if member.status not in ("member","administrator","creator") and not (
                member.status=="restricted" and getattr(member,"is_member",False)):
                missing.append(raw)
        except Exception:
            missing.append(raw)
    CHANNEL_MEMBERSHIP_CACHE[int(user_id)]=(now_mono,list(missing))
    return missing

def mandatory_channels_keyboard(channels, lang):
    rows=[]
    for index,link in enumerate(channels,1):
        target=str(link)
        if target.startswith("@"):
            target="https://t.me/"+target[1:]
        if target.startswith("https://t.me/"):
            rows.append([InlineKeyboardButton(text=f"{index}. {user_text(lang,'join_channel')}",url=target)])
    rows.append([InlineKeyboardButton(text=user_text(lang,"verify_channels"),callback_data="verify_channels_now")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

async def send_channel_gate(chat_id:int, missing, lang):
    channels=await store.setting("mandatory_channels",["https://t.me/VANTEX_Trading1","https://t.me/VANTEX_Trading2"])
    if not isinstance(channels,list): channels=[x.strip() for x in str(channels).split(",") if x.strip()]
    links=[x for x in channels if x in missing] or channels
    points=max(0,int(await store.setting("channel_points",20)))
    vip_cost=max(0,int(await store.setting("points_cost_vip_monthly",0)))
    offer=user_text(lang,"channel_reward_offer").format(points=points,cost=(vip_cost if vip_cost>0 else "لم يحدده الأدمن بعد" if lang=="ar" else "not configured" if lang=="en" else "अभी निर्धारित नहीं"))
    await bot.send_message(chat_id,user_text(lang,"channel_required")+"\n\n"+offer,
        reply_markup=mandatory_channels_keyboard(links,lang))

@dp.message(Command("verifychannels"))
async def verify_channels(m:Message):
    if m.from_user.id==ADMIN_ID:
        await m.answer(user_text(await store.language(m.from_user.id),"channels_ok")); return
    missing=await verify_required_channels(m.from_user.id,force=True)
    lang=await store.language(m.from_user.id)
    if missing:
        await send_channel_gate(m.chat.id,missing,lang)
        await m.answer(user_text(lang,"channel_missing")); return
    try:
        result=await store.rpc("claim_first100",{"p_telegram_id":m.from_user.id})
        reward_points=max(0,int(await store.setting("channel_points",20)))
        points_awarded=await store.rpc("award_points",{"p_telegram_id":m.from_user.id,"p_points":reward_points,"p_task_key":"channel_subscription","p_reference_id":"verified_once","p_details":{}})
        balance=await store.points_balance(m.from_user.id)
        if result.get("awarded"):
            await m.answer(f"{user_text(lang,'channels_ok')}\nVIP مجاني لمدة {int(await store.setting('first100_reward_days',30))} يوماً.\n{user_text(lang,'channel_reward_success').format(points=(reward_points if points_awarded else 0),balance=balance)}")
        else:
            await m.answer(user_text(lang,'channel_reward_success').format(points=(reward_points if points_awarded else 0),balance=balance))
    except Exception as e:
        log.exception("Campaign claim failed")
        await m.answer(user_text(lang,"unavailable")+": "+html.escape(str(e)))

class MandatoryChannelGateMiddleware(BaseMiddleware):
    ALLOWED_MESSAGE_COMMANDS={"/start","/verifychannels","/language","/help"}
    async def __call__(self, handler, event, data):
        user=getattr(event,"from_user",None)
        if not user or int(user.id)==ADMIN_ID:
            return await handler(event,data)
        if isinstance(event,Message):
            text=(event.text or "").strip()
            command=text.split(maxsplit=1)[0].split("@",1)[0] if text.startswith("/") else ""
            if command in self.ALLOWED_MESSAGE_COMMANDS:
                return await handler(event,data)
            chat_id=event.chat.id
        elif isinstance(event,CallbackQuery):
            if event.data in {"language","verify_channels_now"} or (event.data or "").startswith("lang:"):
                return await handler(event,data)
            chat_id=event.message.chat.id if event.message else user.id
        else:
            return await handler(event,data)
        try:
            missing=await verify_required_channels(user.id)
        except Exception:
            log.exception("Mandatory channel verification failed closed for user %s",user.id)
            missing=["configured channels"]
        if missing:
            lang=await store.language(user.id)
            if isinstance(event,CallbackQuery):
                await event.answer(user_text(lang,"channel_missing"),show_alert=True)
            await send_channel_gate(chat_id,missing,lang)
            return None
        return await handler(event,data)

# Owner is deliberately exempt from mandatory-channel checks.
dp.message.outer_middleware(MandatoryChannelGateMiddleware())
dp.callback_query.outer_middleware(MandatoryChannelGateMiddleware())

@dp.callback_query(F.data=="verify_channels_now")
async def verify_channels_button(c:CallbackQuery):
    lang=await store.language(c.from_user.id)
    missing=await verify_required_channels(c.from_user.id,force=True)
    if missing:
        await c.answer(user_text(lang,"channel_missing"),show_alert=True)
        return
    try:
        await store.rpc("claim_first100",{"p_telegram_id":c.from_user.id})
        reward_points=max(0,int(await store.setting("channel_points",20)))
        points_awarded=await store.rpc("award_points",{"p_telegram_id":c.from_user.id,"p_points":reward_points,
            "p_task_key":"channel_subscription","p_reference_id":"verified_once","p_details":{}})
        balance=await store.points_balance(c.from_user.id)
        await c.message.answer(user_text(lang,'channel_reward_success').format(points=(reward_points if points_awarded else 0),balance=balance),reply_markup=keyboard(lang,False))
        await c.answer(user_text(lang,"channels_ok"))
    except Exception:
        log.exception("Channel verification callback failed")
        await c.answer(user_text(lang,"unavailable"),show_alert=True)

@dp.message(Command("profile"))
async def profile_cmd(m:Message):
    rows=await store.get_rows("users",{"select":"onboarding_complete,language,created_at","telegram_id":f"eq.{m.from_user.id}","limit":"1"})
    if rows and not rows[0].get("onboarding_complete"):
        await store.patch("users",{"telegram_id":f"eq.{m.from_user.id}"},{"onboarding_complete":True,"updated_at":datetime.now(timezone.utc).isoformat()})
        await store.rpc("award_points",{"p_telegram_id":m.from_user.id,"p_points":int(await store.setting("profile_points",15)),"p_task_key":"profile_setup","p_reference_id":"completed","p_details":{}})
    await m.answer(user_text(await store.language(m.from_user.id),"profile_complete"))

@dp.message(Command("checkin"))
async def checkin_cmd(m:Message):
    try:
        result=await store.rpc("record_daily_checkin",{"p_telegram_id":m.from_user.id,"p_points_3d":int(await store.setting("activity_3d_points",20)),"p_points_7d":int(await store.setting("activity_7d_points",40)),"p_points_30d":int(await store.setting("activity_30d_points",100))})
        lang=await store.language(m.from_user.id)
        if result.get("already_checked_in"): await m.answer(user_text(lang,"checkin_already"))
        else: await m.answer(user_text(lang,"checkin_success").format(d3=result.get('checkins_3d',0),d7=result.get('checkins_7d',0),d30=result.get('checkins_30d',0),points=result.get('points_awarded',0)))
    except Exception as e: await m.answer(user_text(await store.language(m.from_user.id),"checkin_error")+" "+html.escape(str(e)))

@dp.message(Command("points"))
async def points_cmd(m:Message):
    lang=await store.language(m.from_user.id)
    balance=await store.points_balance(m.from_user.id)
    await m.answer(user_text(lang,"points_text").format(balance=balance),reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=user_text(lang,"reward_menu"),callback_data="rewards")],
        [InlineKeyboardButton(text=user_text(lang,"plans_vip"),callback_data="plans")]]))

@dp.message(Command("referrals"))
async def referrals_cmd(m:Message):
    rows=await store.get_rows("referral_events",{"select":"referred_id","referrer_id":f"eq.{m.from_user.id}"})
    me=await bot.get_me()
    lang=await store.language(m.from_user.id)
    await m.answer(f"{user_text(lang,'referral_link')}:\nhttps://t.me/{me.username}?start=ref_{m.from_user.id}\n{user_text(lang,'referral_count').format(count=len(rows))}")

@dp.callback_query(F.data=="request_ad")
async def request_ad_callback(c:CallbackQuery):
    lang=await store.language(c.from_user.id)
    await c.answer(user_text(lang,"ad_optin"),show_alert=True)
    await adsgram_ad(c.message, user_id=c.from_user.id)

@dp.message(Command("ad"))
async def adsgram_ad(m:Message, user_id: int | None = None):
    uid = int(user_id or m.from_user.id)
    chat_id = m.chat.id
    lang = await store.language(uid)
    if not (ADSGRAM_TOKEN and ADSGRAM_BLOCK_ID and ADSGRAM_REWARD_SECRET):
        await m.answer(user_text(lang,"ads_disabled")); return
    if int(await store.setting("adsgram_reward_points",ADSGRAM_REWARD_POINTS))<=0:
        await m.answer(user_text(lang,"ad_reward_not_configured")); return
    try:
        await store.patch("adsgram_sessions",{"telegram_id":f"eq.{uid}","status":"eq.pending","created_at":"lt."+(datetime.now(timezone.utc)-__import__('datetime').timedelta(hours=1)).isoformat()},{"status":"expired"})
        pending=await store.get_rows("adsgram_sessions",{"select":"id","telegram_id":f"eq.{uid}","status":"eq.pending","created_at":"gt."+(datetime.now(timezone.utc)-__import__('datetime').timedelta(hours=1)).isoformat(),"limit":"1"})
        if pending:
            await m.answer(user_text(lang,"ad_pending")); return
        await store.insert("adsgram_sessions",{"telegram_id":uid,"status":"pending"})
        lang=await store.language(uid)
        r=await store.http.get("https://api.adsgram.ai/advbot",params={"tgid":uid,"blockid":ADSGRAM_BLOCK_ID,"language":lang,"token":ADSGRAM_TOKEN},timeout=15)
        if r.status_code==204:
            await store.patch("adsgram_sessions",{"telegram_id":f"eq.{uid}","status":"eq.pending"},{"status":"expired"})
            await m.answer(user_text(lang,"ad_unavailable")); return
        r.raise_for_status(); ad=r.json()
        click=ad.get("click_url"); reward=ad.get("reward_url"); body=ad.get("text_html")
        if not click or not reward or not body: raise ValueError("AdsGram response missing required fields")
        kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=str(ad.get("button_name") or "Open ad"),url=click)], [InlineKeyboardButton(text=str(ad.get("button_reward_name") or "Claim reward"),url=reward)]])
        if ad.get("image_url"):
            await bot.send_photo(chat_id,photo=ad["image_url"],caption=(body[:1024] if len(body)<=1024 else "Sponsored message"),reply_markup=kb,protect_content=True)
            if len(body)>1024: await bot.send_message(chat_id,body[:4000],protect_content=True)
        else:
            await bot.send_message(chat_id,body[:4000],reply_markup=kb,protect_content=True)
    except Exception as e:
        log.exception("AdsGram ad request failed")
        try: await store.patch("adsgram_sessions",{"telegram_id":f"eq.{uid}","status":"eq.pending"},{"status":"expired"})
        except Exception: log.exception("Could not expire failed AdsGram session")
        await m.answer(user_text(lang,"ad_unavailable"))

@dp.message(Command("coins"))
async def coins_cmd(m:Message):
    rows=await store.get_rows("market_registry",{"select":"symbol,enabled,spot_enabled,futures_enabled","order":"symbol.asc"})
    enabled=[x["symbol"] for x in rows if x["enabled"]]
    lang=await store.language(m.from_user.id)
    await m.answer(user_text(lang,"coins_list_title")+":\n"+", ".join(enabled)+"\n"+user_text(lang,"coins_count").format(enabled=len(enabled),total=len(rows)))

@dp.message(Command("coin_toggle"))
async def coin_toggle(m:Message):
    if m.from_user.id!=ADMIN_ID: await m.answer(user_text(await store.language(m.from_user.id),"admin_only")); return
    p=(m.text or "").split()
    if len(p)!=3 or p[2].lower() not in ("on","off"):
        await m.answer(user_text(await store.language(m.from_user.id),"coin_toggle_usage")); return
    sym=p[1].upper()
    try:
        result=await store.patch("market_registry",{"symbol":f"eq.{sym}"},{"enabled":p[2].lower()=="on","updated_at":datetime.now(timezone.utc).isoformat()})
        if not result: raise ValueError("Unknown symbol")
        await store.audit(m.from_user.id,"market_registry_toggle:"+sym)
        await m.answer(f"{sym} enabled={p[2].lower()=='on'}")
    except Exception as e: await m.answer(user_text(await store.language(m.from_user.id),"coin_update_failed")+" "+html.escape(str(e)))

@dp.message(Command("coin_market"))
async def coin_market(m:Message):
    if m.from_user.id!=ADMIN_ID: await m.answer(user_text(await store.language(m.from_user.id),"admin_only")); return
    p=(m.text or "").split()
    if len(p)!=4 or p[2].lower() not in ("spot","futures") or p[3].lower() not in ("on","off"):
        await m.answer(user_text(await store.language(m.from_user.id),"coin_market_usage")); return
    column="spot_enabled" if p[2].lower()=="spot" else "futures_enabled"
    try:
        result=await store.patch("market_registry",{"symbol":f"eq.{p[1].upper()}"},{column:p[3].lower()=="on","updated_at":datetime.now(timezone.utc).isoformat()})
        if not result: raise ValueError("Unknown asset")
        await m.answer(f"{p[1].upper()} {p[2].upper()}={p[3].upper()}")
    except Exception as e: await m.answer(user_text(await store.language(m.from_user.id),"coin_market_failed")+" "+html.escape(str(e)))

@dp.message(Command("coin_add"))
async def coin_add(m:Message):
    if m.from_user.id!=ADMIN_ID: await m.answer(user_text(await store.language(m.from_user.id),"admin_only")); return
    p=(m.text or "").split()
    if len(p)!=2 or not p[1].isalnum(): await m.answer(user_text(await store.language(m.from_user.id),"coin_add_usage")); return
    sym=p[1].upper()
    try:
        await store.insert("market_registry",{"symbol":sym,"enabled":True,"spot_enabled":True,"futures_enabled":True},"resolution=merge-duplicates,return=minimal")
        await m.answer(f"{sym} added to the registry. Actual availability is checked independently on each exchange.")
    except Exception as e: await m.answer(user_text(await store.language(m.from_user.id),"coin_add_failed")+" "+html.escape(str(e)))

@dp.message(Command("coin_remove"))
async def coin_remove(m:Message):
    if m.from_user.id!=ADMIN_ID: await m.answer(user_text(await store.language(m.from_user.id),"admin_only")); return
    p=(m.text or "").split()
    if len(p)!=2: await m.answer(user_text(await store.language(m.from_user.id),"coin_remove_usage")); return
    try:
        r=await store.http.delete("/market_registry",params={"symbol":f"eq.{p[1].upper()}"})
        r.raise_for_status(); await m.answer(user_text(await store.language(m.from_user.id),"asset_removed"))
    except Exception as e: await m.answer(user_text(await store.language(m.from_user.id),"coin_remove_failed")+" "+html.escape(str(e)))

OVERVIEW_CACHE={}
@dp.message(Command("overview"))
async def overview_cmd(m:Message):
    p=(m.text or "").split(); exchange_id=p[1].lower() if len(p)>1 else "binance"
    lang=await store.language(m.from_user.id)
    if exchange_id not in EXCHANGE_IDS: await m.answer(user_text(lang,"overview_usage")); return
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
    body=f"<b>{user_text(lang,'overview_title').format(exchange=exchange_id.upper())}</b>\n"+"\n".join(f"{x['symbol']}: <code>{x['last']}</code> | 24h <code>{float(x.get('change_pct') or 0):+.2f}%</code>" for x in rows)
    body+="\n\n"+user_text(lang,"overview_note")
    OVERVIEW_CACHE[key]=(now,body)
    await m.answer(body if rows else user_text(lang,"overview_empty"))

@dp.message(Command("alert"))
async def alert_cmd(m:Message):
    p=(m.text or "").split(); lang=await store.language(m.from_user.id)
    if len(p)!=6 or p[1].lower() not in EXCHANGE_IDS or p[2].lower() not in MARKET_TYPES or p[5].lower() not in ("above","below"):
        await m.answer(user_text(lang,"alert_usage")); return
    try:
        existing=await store.get_rows("price_alerts",{"select":"id","telegram_id":f"eq.{m.from_user.id}","active":"eq.true"})
        sub=await store.active_subscription(m.from_user.id)
        tier=sub.get("tier","free")
        limit_key={"vip_pro":"vip_pro_price_alert_limit","vip":"vip_price_alert_limit"}.get(tier,"free_price_alert_limit")
        limit=int(await store.setting(limit_key,await store.setting("price_alert_limit",10)))
        if len(existing)>=limit: raise ValueError(user_text(lang,"alert_limit").format(limit=limit))
        symbol=p[3].upper()
        if not re.fullmatch(r"[A-Z0-9]{2,20}/USDT(?::USDT)?",symbol): raise ValueError(user_text(lang,"alert_symbol"))
        if p[2].lower()=="spot" and ":" in symbol: raise ValueError(user_text(lang,"alert_spot"))
        price=float(p[4])
        if price<=0: raise ValueError(user_text(lang,"alert_price"))
        await store.insert("price_alerts",{"telegram_id":m.from_user.id,"exchange_id":p[1].lower(),"market_type":p[2].lower(),"symbol":symbol,"target_price":price,"condition":p[5].lower()})
        await m.answer(user_text(lang,"alert_saved"))
    except Exception as e: await m.answer(user_text(lang,"alert_failed")+" "+html.escape(str(e)))

@dp.message(Command("alerts"))
async def alerts_cmd(m:Message):
    rows=await store.get_rows("price_alerts",{"select":"id,exchange_id,market_type,symbol,target_price,condition,active","telegram_id":f"eq.{m.from_user.id}","active":"eq.true","order":"created_at.desc","limit":"20"})
    lang=await store.language(m.from_user.id)
    await m.answer(user_text(lang,"alerts_title")+":\n"+("\n".join(f"#{x['id']} {x['exchange_id']} {x['market_type']} {x['symbol']} {x['condition']} {x['target_price']}" for x in rows) if rows else user_text(lang,"alerts_empty")))

@dp.message(Command("holding"))
async def holding_cmd(m:Message):
    p=(m.text or "").split()
    if len(p)==5 and p[1].lower()=="add":
        try:
            asset=p[2].upper(); qty=float(p[3]); entry=float(p[4])
            lang=await store.language(m.from_user.id)
            if not re.fullmatch(r"[A-Z0-9]{2,20}",asset): raise ValueError(user_text(lang,"holding_asset"))
            if qty<=0 or entry<=0: raise ValueError(user_text(lang,"holding_positive"))
            await store.insert("portfolio_holdings",{"telegram_id":m.from_user.id,"asset":asset,"quantity":qty,"average_entry":entry},"resolution=merge-duplicates,return=minimal")
            await m.answer(user_text(lang,"holding_saved"))
        except Exception as e: await m.answer(user_text(await store.language(m.from_user.id),"holding_failed")+" "+html.escape(str(e)))
    elif len(p)==3 and p[1].lower()=="remove":
        r=await store.http.delete("/portfolio_holdings",params={"telegram_id":f"eq.{m.from_user.id}","asset":f"eq.{p[2].upper()}"})
        r.raise_for_status(); await m.answer(user_text(await store.language(m.from_user.id),"holding_removed"))
    else:
        rows=await store.get_rows("portfolio_holdings",{"select":"asset,quantity,average_entry","telegram_id":f"eq.{m.from_user.id}","order":"asset.asc"})
        lang=await store.language(m.from_user.id)
        await m.answer(user_text(lang,"portfolio_title")+":\n"+("\n".join(f"{html.escape(x['asset'])}: {x['quantity']} @ {x['average_entry']}" for x in rows) if rows else user_text(lang,"portfolio_empty")))

@dp.message(Command("portfolio"))
async def portfolio_cmd(m:Message):
    p=(m.text or "").split(); venue=p[1].lower() if len(p)>1 else "binance"; lang=await store.language(m.from_user.id)
    if venue not in EXCHANGE_IDS: await m.answer(user_text(lang,"portfolio_usage")); return
    holdings=await store.get_rows("portfolio_holdings",{"select":"asset,quantity,average_entry","telegram_id":f"eq.{m.from_user.id}","order":"asset.asc"})
    if not holdings: await m.answer(user_text(lang,"portfolio_empty")); return
    total_value=total_cost=0.0; lines=[]
    for h in holdings:
        try:
            ticker=await exchanges.ticker(venue,"spot",h["asset"]+"/USDT")
            last=float(ticker["last"]); qty=float(h["quantity"]); entry=float(h["average_entry"])
            value=last*qty; cost=entry*qty; pnl=value-cost
            total_value+=value; total_cost+=cost
            lines.append(f"{html.escape(h['asset'])}: value {value:.4f} USDT | P/L {pnl:+.4f} USDT")
        except Exception: lines.append(f"{h['asset']}: current price unavailable on {venue}")
    await m.answer("<b>"+user_text(lang,"portfolio_title")+"</b>\n"+"\n".join(lines)+f"\n\n{user_text(lang,'portfolio_value')}: {total_value:.4f} USDT\n{user_text(lang,'portfolio_pnl')}: {total_value-total_cost:+.4f} USDT\n"+user_text(lang,"portfolio_note").format(exchange=venue.upper()))

@dp.message(Command("timezone"))
async def timezone_cmd(m:Message):
    parts=(m.text or "").split(maxsplit=1)
    lang=await store.language(m.from_user.id)
    if len(parts)!=2:
        await m.answer(user_text(lang,"timezone_usage"))
        return
    zone=parts[1].strip()
    try:
        ZoneInfo(zone)
        await store.insert("notification_preferences",{"telegram_id":m.from_user.id,"timezone_name":zone},
                           "resolution=merge-duplicates,return=minimal")
        await m.answer(user_text(lang,"timezone_saved").format(zone=html.escape(zone)))
    except ZoneInfoNotFoundError:
        await m.answer(user_text(lang,"timezone_invalid"))
    except Exception as e:
        await m.answer(user_text(lang,"timezone_failed")+" "+html.escape(str(e)))

NOTIFICATION_CATEGORIES={
    "signals":"Signals", "entry":"Entry", "entry_expiring":"Entry window ending",
    "take_profit":"Take profit", "stop_loss":"Stop loss", "results":"Results",
    "price_alerts":"Price alerts", "market_overview":"Market overview", "news":"News",
    "funding_rate":"Funding rate", "open_interest":"Open interest", "rewards":"Rewards",
    "campaigns":"Campaigns", "marketing":"Marketing", "game":"Daily prediction game",
}

def notification_keyboard(preferences, lang="ar"):
    overrides=preferences.get("category_preferences") or {}
    legacy={"signals":preferences.get("signals",True),"price_alerts":preferences.get("price_alerts",True),
            "market_overview":preferences.get("market_updates",False),"marketing":preferences.get("marketing",False),
            "game":preferences.get("game",True)}
    rows=[]; items=list(NOTIFICATION_CATEGORIES.items())
    for i in range(0,len(items),2):
        row=[]
        for key,label in items[i:i+2]:
            enabled=bool(overrides.get(key,legacy.get(key,False)))
            localized=user_text(lang,"notification_"+key)
            row.append(InlineKeyboardButton(text=f"{user_text(lang,'on' if enabled else 'off')} · {localized}",callback_data=f"pref:{key}"))
        rows.append(row)
    return InlineKeyboardMarkup(inline_keyboard=rows)

@dp.message(Command("notifications"))
async def notifications_cmd(m:Message):
    rows=await store.get_rows("notification_preferences",{"select":"*","telegram_id":f"eq.{m.from_user.id}","limit":"1"})
    if not rows:
        await store.insert("notification_preferences",{"telegram_id":m.from_user.id})
        rows=await store.get_rows("notification_preferences",{"select":"*","telegram_id":f"eq.{m.from_user.id}","limit":"1"})
    row=rows[0]; lang=await store.language(m.from_user.id)
    await m.answer(f"<b>{user_text(lang,'notification_title')}</b>\n{user_text(lang,'critical_notifications')}\n"
                   f"{user_text(lang,'timezone')}: {html.escape(row.get('timezone_name') or 'UTC')}\n"
                   f"{user_text(lang,'quiet_hours')}: {row.get('quiet_start') or user_text(lang,'off')} – {row.get('quiet_end') or user_text(lang,'off')}\n"
                   + user_text(lang,"notification_help"),
                   reply_markup=notification_keyboard(row,lang))

@dp.message(Command("quiet"))
async def quiet_hours_cmd(m:Message):
    parts=(m.text or "").split(); lang=await store.language(m.from_user.id)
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
            await m.answer(user_text(lang,"quiet_usage"))
            return
        await store.insert("notification_preferences",{"telegram_id":m.from_user.id,**values},
                           "resolution=merge-duplicates,return=minimal")
        await m.answer(user_text(lang,"quiet_saved"))
    except Exception as e:
        await m.answer(user_text(lang,"quiet_invalid")+" "+html.escape(str(e)))

@dp.callback_query(F.data.startswith("pref:"))
async def preference_toggle(c:CallbackQuery):
    key=c.data.split(":",1)[1]
    lang=await store.language(c.from_user.id)
    if key not in NOTIFICATION_CATEGORIES:
        await c.answer(user_text(lang,"unknown_category"),show_alert=True); return
    rows=await store.get_rows("notification_preferences",{"select":"*","telegram_id":f"eq.{c.from_user.id}","limit":"1"})
    row=rows[0] if rows else {"category_preferences":{},"signals":True,"price_alerts":True}
    overrides=row.get("category_preferences") or {}
    legacy={"signals":row.get("signals",True),"price_alerts":row.get("price_alerts",True),
            "market_overview":row.get("market_updates",False),"marketing":row.get("marketing",False),
            "game":row.get("game",True)}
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
    await c.answer(user_text(lang,"updated"))
    await c.message.edit_reply_markup(reply_markup=notification_keyboard(rows[0],lang))

@dp.message(Command("exchanges"))
async def exchanges_cmd(m:Message):
    rows=await store.get_rows("affiliate_links",{"select":"id,exchange_name,description,disclosure","enabled":"eq.true","order":"sort_order.asc"})
    lang=await store.language(m.from_user.id)
    message=await store.setting(f"exchange_links_message_{lang}",user_text(lang,"exchanges_title"))
    message=str(message or user_text(lang,"exchanges_title"))
    if not rows:
        await m.answer(html.escape(message)+"\n\n"+html.escape(user_text(lang,"exchanges_none")))
        return
    kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=x["exchange_name"],callback_data=f"aff:{x['id']}")] for x in rows])
    await m.answer(html.escape(message),reply_markup=kb)

@dp.callback_query(F.data.startswith("aff:"))
async def affiliate_click(c:CallbackQuery):
    try:
        link_id=int(c.data.split(":",1)[1])
        rows=await store.get_rows("affiliate_links",{"select":"url,exchange_name,description,disclosure","id":f"eq.{link_id}","enabled":"eq.true","limit":"1"})
        if not rows: await c.answer(user_text(await store.language(c.from_user.id),"link_unavailable"),show_alert=True); return
        x=rows[0]
        await store.insert("affiliate_clicks",{"link_id":link_id,"telegram_id":c.from_user.id},"return=minimal")
        lang=await store.language(c.from_user.id)
        kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=user_text(lang,"visit"),url=x["url"])]] )
        await c.message.answer(f"<b>{html.escape(x['exchange_name'])}</b>\n{html.escape(x['description'])}\n<i>{html.escape(x['disclosure'])}</i>",reply_markup=kb)
        await c.answer()
    except Exception: log.exception("Affiliate click failed"); await c.answer(user_text(await store.language(c.from_user.id),"unavailable_short"),show_alert=True)

@dp.message(Command("archive_status"))
async def archive_status_cmd(m:Message):
    if m.from_user.id!=ADMIN_ID:
        await m.answer(user_text(await store.language(m.from_user.id),"admin_only")); return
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
        await m.answer(user_text(await store.language(m.from_user.id),"admin_only")); return
    try:
        queue=await store.get_rows("notification_outbox",{"select":"status","limit":"500"})
        counts={state:sum(1 for x in queue if x.get("status")==state) for state in ("pending","sending","sent","failed")}
    except Exception:
        counts={"unavailable":"could not read notification queue"}
    health=[]
    for name,h in exchanges.health.items():
        health.append(f"{name}: {h['status']} | route={h.get('route','NONE')} | calls={h['calls']} | last={h['last_success'] or 'never'} | error={h['last_error'] or '—'}")
    runtime=RUNTIME_MONITOR.snapshot(active_workers=WORKER_STATES)
    warnings=validate_environment()
    runtime_text=(f"Uptime: {runtime['uptime_seconds']}s\n"
        f"RSS: {runtime['memory_rss_bytes']} bytes\n"
        f"Peak RSS: {runtime['memory_peak_rss_bytes']} bytes\n"
        f"CPU: {runtime['process_cpu_percent_one_core']}% of one core (since previous sample)\n"
        f"Active threads: {threading.active_count()} | workers: {runtime['worker_count']}\n"
        f"Workers: {html.escape(json.dumps(runtime['active_workers']))}\n"
        f"Configuration warnings: {html.escape(', '.join(warnings) if warnings else 'none detected')}\n")
    await m.answer("<b>VANTEX Runtime Status — 1.1.0</b>\n"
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
                    "lifecycle_state":"in.(CANDIDATE,ENTRY_TRIGGERED,PARTIALLY_COMPLETED)","order":"created_at.asc","limit":"80"})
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
                        # A candidate is not observable until its Telegram publication is persisted.
                        # This prevents the SHADOW tracker from entering on candles that closed
                        # between candidate creation and actual publication.
                        if signal.get("lifecycle_state")=="CANDIDATE" and not payload.get("published_at"):
                            continue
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
                        if signal["market_type"]=="futures" and signal["lifecycle_state"] in {"ENTRY_TRIGGERED","PARTIALLY_COMPLETED"}:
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
                            if signal["market_type"]=="futures" and signal["lifecycle_state"] in {"ENTRY_TRIGGERED","PARTIALLY_COMPLETED"}:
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
                    "market_overview":"market_updates","marketing":"marketing","game":"game"}
    while True:
        try:
            batch=await store.rpc("claim_notification_batch",{"p_limit":20})
            for item in batch or []:
                try:
                    category=item.get("category")
                    dedupe_key=str(item.get("dedupe_key") or "")
                    if category=="signals" and dedupe_key.startswith("shadow-signal:"):
                        try:
                            signal_id=int(dedupe_key.split(":",2)[1])
                            signal_rows=await store.get_rows("signals",{"select":"lifecycle_state,payload","id":f"eq.{signal_id}","limit":"1"})
                            if not signal_rows:
                                await store.rpc("finish_notification",{"p_id":item["id"],"p_success":True,"p_error":"signal_record_missing"})
                                continue
                            signal_payload=signal_rows[0].get("payload") or {}
                            deadline=datetime.fromisoformat(str(signal_payload.get("entry_deadline")).replace("Z","+00:00"))
                            if deadline.tzinfo is None: deadline=deadline.replace(tzinfo=timezone.utc)
                            if (datetime.now(timezone.utc)>=deadline or
                                signal_rows[0].get("lifecycle_state") not in {"CANDIDATE","ENTRY_TRIGGERED","PARTIALLY_COMPLETED"}):
                                await store.rpc("finish_notification",{"p_id":item["id"],"p_success":True,"p_error":"signal_expired_before_delivery"})
                                continue
                        except Exception:
                            log.warning("Could not validate signal before notification delivery",exc_info=True)
                            await store.rpc("finish_notification",{"p_id":item["id"],"p_success":False,"p_error":"signal_expiry_validation_failed"})
                            continue
                    if int(item["telegram_id"]) == ADMIN_ID:
                        reply_markup = InlineKeyboardMarkup.model_validate(item["reply_markup"]) if item.get("reply_markup") else None
                        await bot.send_message(int(item["telegram_id"]),item["message"],reply_markup=reply_markup)
                        await store.rpc("finish_notification",{"p_id":item["id"],"p_success":True,"p_error":None})
                        continue
                    prefs_rows=await store.get_rows("notification_preferences",{
                        "select":"signals,price_alerts,market_updates,marketing,game,quiet_start,quiet_end,timezone_name,category_preferences",
                        "telegram_id":f"eq.{item['telegram_id']}","limit":"1"})
                    prefs=prefs_rows[0] if prefs_rows else {}
                    category=item["category"]
                    overrides=prefs.get("category_preferences") or {}
                    enabled=overrides.get(category)
                    if enabled is None:
                        legacy=legacy_columns.get(category)
                        enabled=bool(prefs.get(legacy, category in ("signals","price_alerts","game"))) if legacy else False
                    decision=notification_decision(category,bool(enabled),datetime.now(timezone.utc),
                        prefs.get("quiet_start"),prefs.get("quiet_end"),prefs.get("timezone_name") or "UTC")
                    if not decision.allowed:
                        if decision.reason=="quiet_hours":
                            await store.rpc("defer_notification",{"p_id":item["id"],"p_seconds":300})
                        else:
                            await store.rpc("finish_notification",{"p_id":item["id"],"p_success":True,"p_error":decision.reason})
                        continue
                    reply_markup = InlineKeyboardMarkup.model_validate(item["reply_markup"]) if item.get("reply_markup") else None
                    await bot.send_message(int(item["telegram_id"]),item["message"],reply_markup=reply_markup)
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



# ============================================================================
# VANTEX PHASE 3 — automated SHADOW signal discovery/distribution + daily game
# ============================================================================
# Signal candidates remain explicitly SHADOW research until independently
# validated. The scanner never places orders and never claims a win probability.
GAME_TZ_NAME = "America/New_York"  # US Eastern time; DST is handled by zoneinfo.
GAME_TZ = ZoneInfo(GAME_TZ_NAME)
BTC_SPOT_SYMBOL = "BTC/USDT"
AUTO_SCAN_DEFAULTS = {"auto_signal_enabled": True, "auto_signal_interval_seconds": 120,
    "auto_signal_batch_size": 8, "auto_signal_exchanges": list(EXCHANGE_IDS),
    "auto_signal_markets": ["spot", "futures"],
    "auto_signal_timeframes": ["15m", "1h", "4h", "1d"]}

async def setting_int(key, default=0):
    value=await store.setting(key,default)
    try: return max(0,int(value))
    except (TypeError,ValueError): return int(default)

async def all_registered_users():
    users=[]; page=1000
    for offset in range(0,100000,page):
        batch=await store.get_rows("users",{"select":"telegram_id,language","order":"telegram_id.asc","limit":str(page),"offset":str(offset)})
        users.extend(batch)
        if len(batch)<page: break
    return users

async def enqueue_to_all(category,dedupe_prefix,message):
    users=await all_registered_users(); queued=0
    for user in users:
        try:
            await store.rpc("enqueue_notification",{"p_telegram_id":int(user["telegram_id"]),"p_category":category,
                "p_dedupe_key":f"{dedupe_prefix}:{user['telegram_id']}","p_message":message})
            queued+=1
        except Exception: log.warning("Could not enqueue %s notification for %s",category,user.get("telegram_id"),exc_info=True)
    return queued

async def game_spot_price_at(target_utc:datetime, source="OKX_SPOT_BTCUSDT"):
    """Read the scheduled BTC/USDT Spot 1m candle from the source fixed for this round."""
    target_utc=target_utc.astimezone(timezone.utc).replace(second=0,microsecond=0)
    exchange_id="binance" if str(source).upper().startswith("BINANCE") else "okx"
    now=datetime.now(timezone.utc)
    since=int(target_utc.timestamp()*1000)
    _,rows=await exchanges.candles(exchange_id,"spot",BTC_SPOT_SYMBOL,"1m",limit=3,since=since)
    candle=next((row for row in rows if int(row[0])==since),None)
    if not candle and abs((now-target_utc).total_seconds())<=25:
        ticker=await exchanges.ticker(exchange_id,"spot",BTC_SPOT_SYMBOL)
        price=float(ticker.get("last") or 0)
        if price>0 and math.isfinite(price): return price,now.isoformat()
    if not candle:
        raise RuntimeError(f"{exchange_id.upper()} Spot scheduled 1m candle unavailable for {target_utc.isoformat()}")
    price=float(candle[1])
    if price<=0 or not math.isfinite(price): raise RuntimeError(f"Invalid BTC/USDT Spot reference price from {exchange_id.upper()}")
    return price,target_utc.isoformat()

async def get_open_game_round():
    now=datetime.now(timezone.utc).isoformat()
    rows=await store.get_rows("daily_prediction_rounds",{"select":"*","status":"eq.open",
        "baseline_price":"not.is.null","closes_at":"gt."+now,"order":"opens_at.desc","limit":"1"})
    return rows[0] if rows else None

async def submit_game_prediction(uid,round_id,direction=None,exact_price=None):
    return await store.rpc("submit_daily_prediction",{"p_round_id":int(round_id),"p_telegram_id":int(uid),
        "p_direction":direction,"p_exact_price":exact_price})

async def enqueue_game_round_notice(round_row, kind):
    round_id=int(round_row["id"])
    users=await all_registered_users()
    failures=0
    for user in users:
        uid=int(user["telegram_id"])
        try:
            if uid!=ADMIN_ID and await verify_required_channels(uid):
                continue
            lang=user.get("language") if user.get("language") in USER_TEXT else "ar"
            if kind=="preopen":
                message=user_text(lang,"game_preopen")
                dedupe=f"game-preopen:{round_id}:{uid}"
            else:
                message=user_text(lang,"game_baseline_locked").format(price=float(round_row["baseline_price"]))
                dedupe=f"game-baseline:{round_id}:{uid}"
            await store.rpc("enqueue_notification_with_markup",{
                "p_telegram_id":uid,"p_category":"game","p_dedupe_key":dedupe,
                "p_message":message,"p_reply_markup":game_round_keyboard(lang,round_id).model_dump(mode="json")})
        except Exception:
            failures+=1
            log.warning("Could not enqueue %s notice for user %s",kind,uid,exc_info=True)
    if failures:
        log.warning("Game %s notice round=%s has %s enqueue failures; it will retry",kind,round_id,failures)
        return False
    field="preopen_broadcasted_at" if kind=="preopen" else "baseline_broadcasted_at"
    await store.patch("daily_prediction_rounds",{"id":f"eq.{round_id}"},{field:datetime.now(timezone.utc).isoformat()})
    return True

async def create_today_game_round(now_et=None):
    """Open voting after fixing the OKX Spot target price at 07:55 ET."""
    now_et=now_et or datetime.now(GAME_TZ)
    if now_et.timetz().replace(tzinfo=None)<_datetime_time(7,55):
        return None
    day=now_et.date()
    existing=await store.get_rows("daily_prediction_rounds",{"select":"*","round_date":f"eq.{day.isoformat()}","limit":"1"})
    if existing:
        round_row=existing[0]
    else:
        opens=datetime.combine(day,_datetime_time(7,55),tzinfo=GAME_TZ)
        # The target threshold is fixed at the same moment voting opens.
        baseline_at=opens
        closes=datetime.combine(day+timedelta(days=1),_datetime_time(7,59),tzinfo=GAME_TZ)
        settles=datetime.combine(day+timedelta(days=1),_datetime_time(8,0),tzinfo=GAME_TZ)
        payload={"round_date":day.isoformat(),"opens_at":opens.astimezone(timezone.utc).isoformat(),
            "baseline_at":baseline_at.astimezone(timezone.utc).isoformat(),
            "closes_at":closes.astimezone(timezone.utc).isoformat(),
            "settles_at":settles.astimezone(timezone.utc).isoformat(),
            "baseline_source":"OKX_SPOT_BTCUSDT","status":"preopen"}
        inserted=await store.insert("daily_prediction_rounds",payload,"resolution=ignore-duplicates,return=representation")
        if inserted:
            round_row=inserted[0]
        else:
            rows=await store.get_rows("daily_prediction_rounds",{"select":"*","round_date":f"eq.{day.isoformat()}","limit":"1"})
            if not rows: raise RuntimeError("Could not create or retrieve today's prediction round")
            round_row=rows[0]
    # Older unpriced rounds can safely move to the new OKX threshold source.
    if round_row.get("status")=="preopen" and round_row.get("baseline_price") is None:
        opens=datetime.combine(day,_datetime_time(7,55),tzinfo=GAME_TZ)
        await store.patch("daily_prediction_rounds",{"id":f"eq.{round_row['id']}"},{
            "baseline_at":opens.astimezone(timezone.utc).isoformat(),
            "baseline_source":"OKX_SPOT_BTCUSDT"})
        round_row={**round_row,"baseline_at":opens.astimezone(timezone.utc).isoformat(),
                   "baseline_source":"OKX_SPOT_BTCUSDT"}
    return round_row

async def activate_due_game_round(r):
    if r.get("status")!="preopen" or r.get("baseline_price") is not None:
        return False
    baseline_at=datetime.fromisoformat(r["baseline_at"].replace("Z","+00:00"))
    if datetime.now(timezone.utc)<baseline_at:
        return False
    # The active game specification uses OKX Spot as its reference venue.
    # Older database rows may still carry BINANCE_SPOT_BTCUSDT; normalize only
    # unpriced preopen rounds. Never rewrite the source of a locked baseline.
    source=str(r.get("baseline_source") or "").upper()
    if source != "OKX_SPOT_BTCUSDT":
        await store.patch("daily_prediction_rounds",{"id":f"eq.{r['id']}"},{
            "baseline_source":"OKX_SPOT_BTCUSDT"})
        log.warning("Normalized unpriced prediction round %s source %s -> OKX_SPOT_BTCUSDT",
                    r.get("id"), source or "(empty)")
    price,price_at=await game_spot_price_at(baseline_at,"OKX_SPOT_BTCUSDT")
    result=await store.rpc("activate_daily_prediction_round",{
        "p_round_id":int(r["id"]),"p_baseline_price":price,"p_baseline_price_at":price_at})
    if not result or not result.get("ok"):
        return False
    rows=await store.get_rows("daily_prediction_rounds",{"select":"*","id":f"eq.{r['id']}","limit":"1"})
    current=rows[0] if rows else {**r,"status":"open","baseline_price":price}
    if not current.get("baseline_broadcasted_at"):
        await enqueue_game_round_notice(current,"baseline")
    log.info("Locked BTC baseline for round %s at %s",r["id"],price)
    return True

async def enqueue_settled_game_results(round_row):
    round_id=int(round_row["id"])
    if round_row.get("results_enqueued_at"):
        return True
    if round_row.get("status")!="settled" or round_row.get("baseline_price") is None or round_row.get("settle_price") is None:
        return False
    baseline=float(round_row["baseline_price"]); price=float(round_row["settle_price"])
    outcome=round_row.get("outcome") or ("UP" if price>baseline else "DOWN" if price<baseline else "UNCHANGED")
    preds=[]
    for offset in range(0,100000,1000):
        batch=await store.get_rows("daily_predictions",{"select":"telegram_id,direction,exact_price",
            "round_id":f"eq.{round_id}","order":"telegram_id.asc","limit":"1000","offset":str(offset)})
        preds.extend(batch)
        if len(batch)<1000: break
    failures=0
    for pred in preds:
        uid=int(pred["telegram_id"])
        try:
            lang=await store.language(uid)
            exact_line=""; reward=0
            if pred.get("exact_price") is not None:
                diff=abs(float(pred["exact_price"])-price)/price*100
                if diff==0:
                    reward=await setting_int("game_reward_exact")
                    exact_line="\n"+user_text(lang,"exact_king")
                elif diff<0.1:
                    reward=await setting_int("game_reward_very_close")
                    exact_line=f"\n{user_text(lang,'price_difference')}: {diff:.4f}% — {user_text(lang,'very_close')}"
                elif diff<0.5:
                    reward=await setting_int("game_reward_close")
                    exact_line=f"\n{user_text(lang,'price_difference')}: {diff:.4f}% — {user_text(lang,'close_prediction')}"
                elif diff<1:
                    reward=await setting_int("game_reward_encouragement")
                    exact_line=f"\n{user_text(lang,'price_difference')}: {diff:.4f}% — {user_text(lang,'encouragement')}"
                else:
                    exact_line=f"\n{user_text(lang,'price_difference')}: {diff:.3f}%"
            correct=bool(pred.get("direction") and pred["direction"]==outcome)
            direction_points=await setting_int("game_points_correct" if correct else "game_points_participation") if pred.get("direction") else 0
            balance=await store.points_balance(uid)
            msg=(f"<b>{user_text(lang,'game_result_title')}</b>\n{user_text(lang,'reference_price')}: <code>{baseline:,.8g}</code>\n"
                f"{user_text(lang,'final_price')}: <code>{price:,.8g}</code>\n{user_text(lang,'result')}: <b>{outcome}</b>\n"
                f"{user_text(lang,'your_prediction')}: <b>{html.escape(str(pred.get('direction') or user_text(lang,'not_selected')))}</b>\n"
                f"{user_text(lang,'direction_points')}: {direction_points} | {user_text(lang,'exact_reward')}: {reward}\n{user_text(lang,'your_balance')}: {balance}{exact_line}")
            await store.rpc("enqueue_notification",{"p_telegram_id":uid,"p_category":"game",
                "p_dedupe_key":f"game-result:{round_id}:{uid}","p_message":msg})
        except Exception:
            failures+=1
            log.warning("Personal game result enqueue failed uid=%s round=%s",uid,round_id,exc_info=True)
    users=await all_registered_users()
    for user in users:
        uid=int(user["telegram_id"])
        try:
            lang=user.get("language") if user.get("language") in USER_TEXT else "ar"
            await store.rpc("enqueue_notification",{"p_telegram_id":uid,"p_category":"game",
                "p_dedupe_key":f"game-summary:{round_id}:{uid}",
                "p_message":user_text(lang,"game_summary").format(baseline=baseline,price=price,outcome=outcome)})
        except Exception:
            failures+=1
            log.warning("Game summary enqueue failed uid=%s round=%s",uid,round_id,exc_info=True)
    if failures:
        log.warning("Game results round=%s have %s enqueue failures; retrying",round_id,failures)
        return False
    await store.patch("daily_prediction_rounds",{"id":f"eq.{round_id}"},{"results_enqueued_at":datetime.now(timezone.utc).isoformat()})
    return True

def game_round_keyboard(lang, round_id):
    labels={"ar":("🟢 فوق السعر المحدد","🔴 تحت السعر المحدد"),
            "en":("🟢 ABOVE target","🔴 BELOW target"),
            "hi":("🟢 लक्ष्य से ऊपर","🔴 लक्ष्य से नीचे")}
    up,down=labels.get(lang,labels["ar"])
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=up,callback_data=f"gamepick:up:{round_id}"),
        InlineKeyboardButton(text=down,callback_data=f"gamepick:down:{round_id}")]])

async def settle_due_game_round(r):
    if r.get("status")=="settled":
        return await enqueue_settled_game_results(r)
    settle_at=datetime.fromisoformat(r["settles_at"].replace("Z","+00:00"))
    price,price_at=await game_spot_price_at(settle_at,r.get("baseline_source") or "OKX_SPOT_BTCUSDT")
    await store.rpc("settle_daily_prediction_round",{"p_round_id":int(r["id"]),
        "p_settle_price":price,"p_settle_price_at":price_at})
    rows=await store.get_rows("daily_prediction_rounds",{"select":"*","id":f"eq.{r['id']}","limit":"1"})
    if not rows:
        raise RuntimeError("Settled game round could not be reloaded")
    return await enqueue_settled_game_results(rows[0])

async def award_previous_weekly_prizes(now_et=None):
    now_et=now_et or datetime.now(GAME_TZ)
    if now_et.weekday()!=0 or now_et.timetz().replace(tzinfo=None)<_datetime_time(8,0): return
    monday=now_et.date()-timedelta(days=now_et.weekday()); prev=monday-timedelta(days=7)
    start=datetime.combine(prev,_datetime_time(0,0),tzinfo=GAME_TZ).astimezone(timezone.utc)
    end=datetime.combine(monday,_datetime_time(0,0),tzinfo=GAME_TZ).astimezone(timezone.utc)
    totals={}
    for offset in range(0,100000,1000):
        rows=await store.get_rows("points_ledger",{"select":"telegram_id,points,task_key,created_at",
            "created_at":"gte."+start.isoformat(),"and":f"(created_at.lt.{end.isoformat()},points.gt.0)",
            "order":"created_at.asc","limit":"1000","offset":str(offset)})
        for row in rows:
            if not str(row.get("task_key","")).startswith("weekly_prize_"):
                uid=int(row["telegram_id"]); totals[uid]=totals.get(uid,0)+int(row["points"])
        if len(rows)<1000: break
    ranking=sorted(totals.items(),key=lambda x:(-x[1],x[0]))[:10]
    p1=await setting_int("game_weekly_prize_1"); p23=await setting_int("game_weekly_prize_2_3"); p410=await setting_int("game_weekly_prize_4_10")
    entries=[]
    for rank,(uid,_) in enumerate(ranking,1):
        prize=p1 if rank==1 else p23 if rank<=3 else p410
        if prize>0: entries.append({"telegram_id":uid,"rank":rank,"points":prize})
    await store.rpc("award_weekly_prediction_prizes",{"p_week_start":prev.isoformat(),"p_entries":entries})
    if ranking:
        ids=",".join(str(uid) for uid,_ in ranking)
        profiles=await store.get_rows("users",{"select":"telegram_id,username","telegram_id":f"in.({ids})","limit":"20"})
        usernames={int(x["telegram_id"]):x.get("username") for x in profiles}
        lines=[]
        for rank,(uid,pts) in enumerate(ranking,1):
            label=("@"+usernames[uid]) if usernames.get(uid) else f"Participant {rank}"
            lines.append(f"{rank}. {html.escape(label)} — {pts} points")
        users=await all_registered_users()
        for user in users:
            uid=int(user["telegram_id"])
            lang=user.get("language") if user.get("language") in USER_TEXT else "ar"
            localized_lines=[]
            for rank,(rank_uid,pts) in enumerate(ranking,1):
                username=usernames.get(rank_uid)
                label=("@"+username) if username else f"{rank}."
                localized_lines.append(f"{rank}. {html.escape(label)} — {pts} {user_text(lang,'weekly_points_label')}")
            try:
                await store.rpc("enqueue_notification",{"p_telegram_id":uid,"p_category":"game",
                    "p_dedupe_key":f"weekly-leaderboard:{prev.isoformat()}:{uid}",
                    "p_message":"<b>"+user_text(lang,"weekly_leaderboard_title")+"</b>\n"+"\n".join(localized_lines)})
            except Exception:
                log.warning("Weekly leaderboard enqueue failed for %s",uid,exc_info=True)

async def daily_prediction_game_worker():
    while True:
        try:
            now=datetime.now(timezone.utc)
            local=now.astimezone(GAME_TZ)
            if local.timetz().replace(tzinfo=None)>=_datetime_time(7,55):
                try:
                    await create_today_game_round(local)
                except Exception:
                    log.exception("Early prediction round creation failed")
            preopen=await store.get_rows("daily_prediction_rounds",{"select":"*","status":"eq.preopen",
                "baseline_at":"lte."+now.isoformat(),"order":"baseline_at.asc","limit":"20"})
            for r in preopen:
                try: await activate_due_game_round(r)
                except Exception: log.exception("Game baseline activation failed id=%s",r.get("id"))
            baseline_pending=await store.get_rows("daily_prediction_rounds",{"select":"*","status":"eq.open",
                "baseline_broadcasted_at":"is.null","baseline_price":"not.is.null","order":"baseline_at.asc","limit":"20"})
            for r in baseline_pending:
                try: await enqueue_game_round_notice(r,"baseline")
                except Exception: log.exception("Game baseline broadcast recovery failed id=%s",r.get("id"))
            due=await store.get_rows("daily_prediction_rounds",{"select":"*","status":"eq.open",
                "settles_at":"lte."+now.isoformat(),"order":"settles_at.asc","limit":"20"})
            for r in due:
                try: await settle_due_game_round(r)
                except Exception: log.exception("Game round settlement failed id=%s",r.get("id"))
            settled_pending=await store.get_rows("daily_prediction_rounds",{"select":"*","status":"eq.settled",
                "results_enqueued_at":"is.null","order":"settled_at.asc","limit":"20"})
            for r in settled_pending:
                try: await enqueue_settled_game_results(r)
                except Exception: log.exception("Game result broadcast recovery failed id=%s",r.get("id"))
            if local.timetz().replace(tzinfo=None)>=_datetime_time(8,0):
                try: await award_previous_weekly_prizes(local)
                except Exception: log.exception("Weekly prize processing failed")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Daily prediction scheduler failed")
        await asyncio.sleep(10)

@dp.callback_query(F.data.startswith("gamepick:"))
async def game_pick_callback(c:CallbackQuery):
    try:
        _,direction,round_id=c.data.split(":",2)
        if direction not in ("up","down"): raise ValueError("Invalid direction")
        result=await submit_game_prediction(c.from_user.id,int(round_id),direction.upper(),None)
        if not result or not result.get("ok"): raise ValueError((result or {}).get("reason","Round closed"))
        lang=await store.language(c.from_user.id)
        await c.answer(user_text(lang,"prediction_saved"))
    except Exception as exc: await c.answer(str(exc)[:180],show_alert=True)

@dp.message(Command("predict_price"))
async def predict_price_cmd(m:Message):
    lang=await store.language(m.from_user.id)
    parts=(m.text or "").split()
    if len(parts)!=2: await m.answer(user_text(lang,"prediction_usage")); return
    try:
        value=float(parts[1].replace(",",""))
        if not math.isfinite(value) or value<=0: raise ValueError(user_text(lang,"prediction_positive"))
        r=await get_open_game_round()
        if not r: raise ValueError(user_text(lang,"prediction_no_round"))
        result=await submit_game_prediction(m.from_user.id,int(r["id"]),None,value)
        if not result or not result.get("ok"): raise ValueError((result or {}).get("reason",user_text(lang,"prediction_failed")))
        await m.answer(user_text(lang,"prediction_exact_saved"))
    except Exception as exc: await m.answer(user_text(lang,"prediction_failed")+" "+html.escape(str(exc)))

async def user_matches_signal_preferences(uid,candidate):
    prefs=await load_signal_preferences(uid)
    if candidate["market"] not in prefs.get("market_types",["spot","futures"]): return False
    style={"15m":"day","1h":"day","4h":"swing","1d":"long_term"}.get(candidate["timeframe"])
    if style and style not in prefs.get("signal_styles",["day","swing","long_term"]): return False
    coin=candidate["symbol"].split("/")[0].upper(); mode=prefs.get("coin_mode","all")
    if mode=="selected" and coin not in prefs.get("selected_coins",[]): return False
    if mode=="mute" and coin in prefs.get("muted_coins",[]): return False
    return int(candidate.get("experimental_confluence_score") or 0)>=int(prefs.get("min_quality",65))

async def distribute_shadow_candidate(signal_id,candidate):
    if not candidate.get("published_at"):
        if not isinstance(candidate.get("take_profit_targets"),list) or len(candidate.get("take_profit_targets"))!=4 or not candidate.get("entry_deadline"):
            reason="Legacy candidate does not contain the required four-target signal specification; it was not published"
            try:
                await store.rpc("transition_signal",{"p_signal_id":int(signal_id),"p_new_state":"CANCELLED",
                    "p_reason":reason,"p_event_payload":{"cancelled_at":datetime.now(timezone.utc).isoformat(),"reason_code":"LEGACY_SIGNAL_SCHEMA"}})
                await store.patch("signal_distribution_jobs",{"signal_id":f"eq.{signal_id}"},{"status":"done","last_error":reason,"updated_at":datetime.now(timezone.utc).isoformat()})
            except Exception:
                log.warning("Could not retire legacy signal distribution job %s",signal_id,exc_info=True)
            return {"status":"cancelled","reason":"legacy_signal_schema"}
        now_utc=datetime.now(timezone.utc)
        try:
            deadline=datetime.fromisoformat(str(candidate.get("entry_deadline")).replace("Z","+00:00"))
            if deadline.tzinfo is None: deadline=deadline.replace(tzinfo=timezone.utc)
            if now_utc>=deadline:
                reason="Entry window expired before publication; candidate was not distributed"
                await store.rpc("transition_signal",{"p_signal_id":int(signal_id),"p_new_state":"EXPIRED_WITHOUT_ENTRY",
                    "p_reason":reason,"p_event_payload":{"expired_at":now_utc.isoformat(),"entry_deadline":deadline.isoformat()}})
                await store.patch("signal_distribution_jobs",{"signal_id":f"eq.{signal_id}"},{"status":"done","last_error":reason,"updated_at":now_utc.isoformat()})
                return {"status":"expired_before_publication","reason":reason}
            fresh=await exchanges.ticker(candidate["exchange"],candidate["market"],candidate["symbol"])
            deviation=abs(_pct_change(fresh.get("last"),candidate.get("recommended_entry_price")))
            max_deviation=float(candidate.get("maximum_entry_deviation_pct") or 0)
            if deviation is None or not math.isfinite(deviation) or deviation>max_deviation:
                reason="Market price moved beyond the allowed entry deviation before publication; candidate expired"
                await store.rpc("transition_signal",{"p_signal_id":int(signal_id),"p_new_state":"EXPIRED_WITHOUT_ENTRY",
                    "p_reason":reason,"p_event_payload":{"expired_at":now_utc.isoformat(),"fresh_price":fresh.get("last"),
                        "reference_entry":candidate.get("recommended_entry_price"),"deviation_pct":deviation,
                        "maximum_deviation_pct":max_deviation}})
                await store.patch("signal_distribution_jobs",{"signal_id":f"eq.{signal_id}"},{"status":"done","last_error":reason,"updated_at":now_utc.isoformat()})
                return {"status":"expired_price_deviation","reason":reason,
                        "deviation_pct":deviation,"maximum_deviation_pct":max_deviation}
            candidate["publication_price_check"]={"price":fresh.get("last"),"retrieved_at":fresh.get("retrieved_at"),
                "deviation_pct":deviation,"status":"PASSED"}
        except Exception as publication_check_error:
            log.warning("Signal %s publication validation deferred: %s",signal_id,redact_secrets(publication_check_error))
            raise
        candidate["published_at"]=now_utc.isoformat()
        candidate["last_update_time"]=now_utc.isoformat()
        candidate["signal_status"]="PUBLISHED"
        try:
            # issued_at is the publication timestamp, not the earlier candidate-creation time.
            await store.patch("signals",{"id":f"eq.{signal_id}"},{"payload":candidate,"issued_at":now_utc.isoformat()})
        except Exception:
            log.exception("Could not persist signal publication timestamp for %s; distribution will be retried",signal_id)
            raise
    else:
        # Retries must not deliver a stale signal to users missed during the first fan-out.
        rows=await store.get_rows("signals",{"select":"lifecycle_state","id":f"eq.{signal_id}","limit":"1"})
        current_state=rows[0].get("lifecycle_state") if rows else None
        if current_state!="CANDIDATE":
            reason=f"Signal is no longer awaiting entry (state={current_state or 'missing'}); remaining deliveries stopped"
            await store.patch("signal_distribution_jobs",{"signal_id":f"eq.{signal_id}"},{
                "status":"done","last_error":reason,"updated_at":datetime.now(timezone.utc).isoformat()})
            return {"status":"stopped_non_candidate","reason":reason}
        now_utc=datetime.now(timezone.utc)
        deadline=datetime.fromisoformat(str(candidate.get("entry_deadline")).replace("Z","+00:00"))
        if deadline.tzinfo is None: deadline=deadline.replace(tzinfo=timezone.utc)
        if now_utc>=deadline:
            reason="Entry window expired during distribution retry; remaining deliveries stopped"
            await store.rpc("transition_signal",{"p_signal_id":int(signal_id),"p_new_state":"EXPIRED_WITHOUT_ENTRY",
                "p_reason":reason,"p_event_payload":{"expired_at":now_utc.isoformat(),"entry_deadline":deadline.isoformat()}})
            await store.patch("signal_distribution_jobs",{"signal_id":f"eq.{signal_id}"},{
                "status":"done","last_error":reason,"updated_at":now_utc.isoformat()})
            return {"status":"expired_during_retry","reason":reason}
        fresh=await exchanges.ticker(candidate["exchange"],candidate["market"],candidate["symbol"])
        deviation=abs(_pct_change(fresh.get("last"),candidate.get("recommended_entry_price")))
        max_deviation=float(candidate.get("maximum_entry_deviation_pct") or 0)
        if deviation is None or not math.isfinite(deviation) or deviation>max_deviation:
            reason="Entry price moved beyond the allowed deviation during distribution retry; remaining deliveries stopped"
            await store.rpc("transition_signal",{"p_signal_id":int(signal_id),"p_new_state":"EXPIRED_WITHOUT_ENTRY",
                "p_reason":reason,"p_event_payload":{"expired_at":now_utc.isoformat(),"fresh_price":fresh.get("last"),
                    "reference_entry":candidate.get("recommended_entry_price"),"deviation_pct":deviation,
                    "maximum_deviation_pct":max_deviation}})
            await store.patch("signal_distribution_jobs",{"signal_id":f"eq.{signal_id}"},{
                "status":"done","last_error":reason,"updated_at":now_utc.isoformat()})
            return {"status":"expired_during_retry","reason":reason}
        candidate["publication_retry_price_check"]={"price":fresh.get("last"),"retrieved_at":fresh.get("retrieved_at"),
            "deviation_pct":deviation,"status":"PASSED"}
    # Persist one auditable publication event even when the first delivery attempt is retried.
    publication_events=await store.get_rows("signal_events",{"select":"id","signal_id":f"eq.{signal_id}",
        "new_state":"eq.SIGNAL_PUBLISHED","limit":"1"})
    if not publication_events:
        await store.insert("signal_events",{"signal_id":int(signal_id),"previous_state":"CANDIDATE",
            "new_state":"SIGNAL_PUBLISHED","reason":"Signal publication timestamp persisted before user delivery",
            "event_payload":{"published_at":candidate.get("published_at"),
                "entry_deadline":candidate.get("entry_deadline"),"publication_price_check":candidate.get("publication_price_check")}})
    users=await all_registered_users()
    # Always include the configured owner in scanner validation, even if the owner
    # has not completed the public /start registration flow yet.
    if not any(int(user.get("telegram_id",0))==ADMIN_ID for user in users):
        users.append({"telegram_id":ADMIN_ID,"language":await store.language(ADMIN_ID)})
    # Limit fan-out so a single candidate cannot overwhelm a small Render instance.
    semaphore=asyncio.Semaphore(3)
    async def deliver_one(user):
        uid=int(user["telegram_id"])
        async with semaphore:
            try:
                if uid!=ADMIN_ID:
                    if await verify_required_channels(uid): return "skipped_channel_membership"
                    if not await user_matches_signal_preferences(uid,candidate): return "skipped_user_preferences"
                lang=user.get("language") if user.get("language") in USER_TEXT else "ar"
                tier=(await store.active_subscription(uid)).get("tier","free") if uid!=ADMIN_ID else "vip_pro"
                detail_key=f"signal_detail_level_{tier}"
                detail_default={"free":1,"vip":2,"vip_pro":3}.get(tier,1)
                detail_level=int(await store.setting(detail_key,detail_default))
                message=_build_signal_message(signal_id,candidate,lang,tier,detail_level)
                if uid==ADMIN_ID:
                    await store.rpc("enqueue_notification",{"p_telegram_id":uid,"p_category":"signals",
                        "p_dedupe_key":f"shadow-signal:{signal_id}:{uid}","p_message":message})
                    return "sent"
                key="free_daily_signal_limit" if tier=="free" else "vip_daily_signal_limit" if tier=="vip" else "vip_pro_daily_signal_limit"
                default=2 if tier=="free" else 20 if tier=="vip" else 50
                claim=await store.rpc("claim_signal_delivery",{"p_telegram_id":uid,"p_signal_id":int(signal_id),
                    "p_daily_limit":await setting_int(key,default)})
                if not claim or not claim.get("ok"):
                    return "skipped_daily_limit_or_duplicate"
                try:
                    await store.rpc("enqueue_notification",{"p_telegram_id":uid,"p_category":"signals",
                        "p_dedupe_key":f"shadow-signal:{signal_id}:{uid}","p_message":message})
                    return "sent"
                except Exception:
                    await store.rpc("release_signal_delivery",{"p_signal_id":int(signal_id),"p_telegram_id":uid})
                    raise
            except Exception:
                log.warning("Signal distribution failed signal=%s user=%s",signal_id,uid,exc_info=True)
                return "failed"
    results=await asyncio.gather(*(deliver_one(user) for user in users))
    sent=results.count("sent"); failed=results.count("failed")
    try:
        jobs=await store.get_rows("signal_distribution_jobs",{"select":"attempts","signal_id":f"eq.{signal_id}","limit":"1"})
        attempts=int(jobs[0].get("attempts",0))+1 if jobs else 1
        await store.patch("signal_distribution_jobs",{"signal_id":f"eq.{signal_id}"},
            {"status":"pending" if failed else "done","last_error":f"{failed} user delivery errors" if failed else None,
             "attempts":attempts,"updated_at":datetime.now(timezone.utc).isoformat()})
    except Exception:
        log.warning("Could not update signal distribution job %s",signal_id,exc_info=True)
    skipped=sum(1 for result in results if str(result).startswith("skipped_"))
    skipped_by_reason={}
    for result in results:
        if str(result).startswith("skipped_"):
            skipped_by_reason[result]=skipped_by_reason.get(result,0)+1
    outcome={"status":"enqueued" if sent>0 else "no_recipients_enqueued",
             "users_total":len(users),"enqueued":sent,"failed":failed,"skipped":skipped,
             "skipped_by_reason":skipped_by_reason}
    log.info("SHADOW candidate %s distribution=%s",signal_id,outcome)
    return outcome

async def process_pending_signal_distributions():
    jobs=await store.get_rows("signal_distribution_jobs",{"select":"signal_id","status":"eq.pending",
        "order":"created_at.asc","limit":"3"})
    for job in jobs:
        try:
            rows=await store.get_rows("signals",{"select":"id,payload","id":f"eq.{job['signal_id']}","limit":"1"})
            if rows and isinstance(rows[0].get("payload"),dict):
                await distribute_shadow_candidate(int(job["signal_id"]),rows[0]["payload"])
            else:
                await store.patch("signal_distribution_jobs",{"signal_id":f"eq.{job['signal_id']}"},
                    {"status":"failed","last_error":"signal payload missing"})
        except Exception: log.warning("Pending signal distribution retry failed id=%s",job.get("signal_id"),exc_info=True)


async def signal_distribution_worker():
    """Retry pending SHADOW distributions independently from market scanning."""
    while True:
        try:
            await process_pending_signal_distributions()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Signal distribution retry worker failed")
        await asyncio.sleep(15)


async def signal_lifecycle_notification_worker():
    """Fan out immutable lifecycle events to users who received each signal."""
    cursor=None
    relevant={"ENTRY_TRIGGERED","TP1_HIT","TP2_HIT","TP3_HIT","TP4_HIT","SL_REACHED",
              "TP_REACHED","TIME_EXIT","EXPIRED_WITHOUT_ENTRY","DATA_GAP","BREAK_EVEN_ACTIVATED",
              "TRAILING_STOP_ACTIVATED","STOP_LOSS_UPDATED","SIGNAL_CANCELLED","SIGNAL_EXPIRED"}
    while True:
        try:
            if cursor is None:
                saved=await store.get_rows("app_settings",{"select":"setting_value","setting_key":"eq.signal_event_notification_cursor","limit":"1"})
                if saved:
                    raw=saved[0].get("setting_value")
                    try: cursor=int(raw)
                    except (TypeError,ValueError): cursor=int(str(raw).strip('"') or 0)
                else:
                    cutoff=(datetime.now(timezone.utc)-timedelta(minutes=5)).isoformat()
                    latest=await store.get_rows("signal_events",{"select":"id","created_at":"lt."+cutoff,"order":"id.desc","limit":"1"})
                    cursor=int(latest[0]["id"]) if latest else 0
                    await store.upsert_setting("signal_event_notification_cursor",cursor,ADMIN_ID)
                    store.invalidate_setting("signal_event_notification_cursor")
            events=await store.get_rows("signal_events",{"select":"id,signal_id,previous_state,new_state,reason,event_payload,created_at",
                "id":"gt."+str(cursor),"order":"id.asc","limit":"100"})
            if not events:
                await asyncio.sleep(12); continue
            for event in events:
                event_id=int(event["id"])
                try:
                    if event.get("new_state") in relevant:
                        sigrows=await store.get_rows("signals",{"select":"id,exchange_id,market_type,symbol,direction,payload,lifecycle_state,outcome_label,net_return_pct,exit_price",
                            "id":f"eq.{event['signal_id']}","limit":"1"})
                        if sigrows:
                            signal=sigrows[0]; payload=signal.get("payload") or {}; ep=event.get("event_payload") or {}
                            recipients=await store.get_rows("signal_delivery_log",{"select":"telegram_id","signal_id":f"eq.{event['signal_id']}","limit":"10000"})
                            ids={int(x["telegram_id"]) for x in recipients}; ids.add(ADMIN_ID)
                            target=ep.get("target_number")
                            title=(f"TP{target} HIT" if target else event.get("new_state"))
                            for uid in ids:
                                try:
                                    lang=await store.language(uid); ar=lang=="ar"
                                    if ar:
                                        msg=(f"<b>🔔 تحديث إشارة VANTEX #{signal['id']}</b>\n"
                                             f"الحالة: <code>{html.escape(str(title))}</code>\n"
                                             f"الزوج: <code>{html.escape(signal['symbol'])}</code> | المنصة: <code>{html.escape(signal['exchange_id'])}</code>\n"
                                             f"السعر المسجل: <code>{html.escape(str(ep.get('price') or ep.get('entry_price') or signal.get('exit_price') or 'غير متاح'))}</code>\n"
                                             f"الوقت UTC: <code>{html.escape(str(event.get('created_at')))}</code>\n"
                                             f"السبب: {html.escape(str(event.get('reason') or 'تحديث دورة حياة الإشارة'))}\n"
                                             f"الحالة الحالية: <code>{html.escape(str(signal.get('lifecycle_state')))}</code>\n"
                                             + (f"النتيجة البحثية: <code>{html.escape(str(signal.get('outcome_label')))}</code> | صافي العائد: <code>{float(signal.get('net_return_pct')):+.4f}%</code>\n" if signal.get("net_return_pct") is not None else "")
                                             + "نتيجة متابعة SHADOW بحثية وليست صفقة منفذة فعلياً.")
                                    else:
                                        msg=(f"<b>🔔 VANTEX signal update #{signal['id']}</b>\n"
                                             f"Event: <code>{html.escape(str(title))}</code>\n"
                                             f"Pair: <code>{html.escape(signal['symbol'])}</code> | Exchange: <code>{html.escape(signal['exchange_id'])}</code>\n"
                                             f"Recorded price: <code>{html.escape(str(ep.get('price') or ep.get('entry_price') or signal.get('exit_price') or 'N/A'))}</code>\n"
                                             f"UTC: <code>{html.escape(str(event.get('created_at')))}</code>\n"
                                             f"Reason: {html.escape(str(event.get('reason') or 'Signal lifecycle update'))}\n"
                                             f"Current state: <code>{html.escape(str(signal.get('lifecycle_state')))}</code>\n"
                                             + (f"Observed result: <code>{html.escape(str(signal.get('outcome_label')))}</code> | Net return: <code>{float(signal.get('net_return_pct')):+.4f}%</code>\n" if signal.get("net_return_pct") is not None else "")
                                             + "SHADOW observation only; no real trade was executed.")
                                    await store.rpc("enqueue_notification",{"p_telegram_id":uid,"p_category":"signals",
                                        "p_dedupe_key":f"signal-event:{event_id}:{uid}","p_message":msg})
                                except Exception:
                                    log.warning("Signal lifecycle event delivery failed event=%s user=%s",event_id,uid,exc_info=True)
                    cursor=event_id
                    await store.upsert_setting("signal_event_notification_cursor",cursor,ADMIN_ID)
                    store.invalidate_setting("signal_event_notification_cursor")
                except Exception:
                    log.warning("Signal lifecycle event processing failed event=%s; will retry",event_id,exc_info=True)
                    break
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Signal lifecycle notification worker failed")
        await asyncio.sleep(12)

async def record_scanner_diagnostic(exchange_id,market,symbol,timeframe,status,reason=None,details=None,diagnostic_id=None):
    try:
        if diagnostic_id is None:
            rows=await store.insert("scanner_diagnostics",{
                "exchange_id":exchange_id,"market_type":market,"symbol":symbol,
                "timeframe":timeframe,"status":status,"reason":(str(reason)[:1000] if reason else None),
                "details":details or {},"finished_at":datetime.now(timezone.utc).isoformat() if status!="started" else None})
            if isinstance(rows,list) and rows and isinstance(rows[0],dict): return int(rows[0]["id"])
            if isinstance(rows,dict) and rows.get("id") is not None: return int(rows["id"])
            return None
        await store.patch("scanner_diagnostics",{"id":f"eq.{diagnostic_id}"},{
            "status":status,"reason":(str(reason)[:1000] if reason else None),"details":details or {},
            "finished_at":datetime.now(timezone.utc).isoformat()})
    except Exception:
        log.warning("Could not persist scanner diagnostic",exc_info=True)
    return diagnostic_id

async def build_auto_scan_universe(exchanges_cfg,markets_cfg,timeframes_cfg):
    """Discover every active linear stablecoin-settled Futures and ordinary Spot base
    asset on each configured exchange. Explicitly disabled registry entries remain excluded.
    Spot margin/loan products and inverse Futures are filtered by market_allowed()."""
    registry_rows=await store.get_rows("market_registry",{"select":"symbol,enabled,spot_enabled,futures_enabled","limit":"5000"})
    registry={str(row.get("symbol") or "").upper():row for row in registry_rows}
    jobs=[]; symbol_count=0; venue_counts={}
    catalogue_sem=asyncio.Semaphore(2)
    async def one_catalogue(exid,market):
        nonlocal symbol_count
        async with catalogue_sem:
            try:
                ex=await asyncio.wait_for(exchanges.get(exid,market),timeout=35)
                symbols=set(); bases=set()
                supported_timeframes=set((ex.timeframes or {}).keys()) if isinstance(getattr(ex,"timeframes",None),dict) else set()
                active_timeframes=[tf for tf in timeframes_cfg if not supported_timeframes or tf in supported_timeframes]
                for market_obj in (ex.markets or {}).values():
                    try:
                        if not exchanges.allowed(market_obj,market): continue
                        if market_obj.get("active") is False: continue
                        quote=str(market_obj.get("quote") or "").upper()
                        if quote not in {"USDT","USDC","USD"}: continue
                        if market=="futures":
                            settle=str(market_obj.get("settle") or quote).upper()
                            if market_obj.get("inverse") is True or market_obj.get("linear") is False or settle not in {"USDT","USDC","USD"}: continue
                        base=str(market_obj.get("base") or "").upper()
                        symbol=str(market_obj.get("symbol") or "").strip()
                        if not base or base==quote or not symbol: continue
                        override=registry.get(base)
                        if override:
                            if not override.get("enabled") or not override.get("spot_enabled" if market=="spot" else "futures_enabled"):
                                continue
                        bases.add(base)
                        symbols.add(symbol)
                    except Exception:
                        continue
                symbol_count+=len(bases)
                venue_counts[f"{exid}:{market}"]=len(symbols)
                for symbol in sorted(symbols):
                    for tf in active_timeframes:
                        jobs.append((exid,market,symbol,tf))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                SCANNER_RUNTIME_COUNTS["catalogue_failures"]+=1
                await record_scanner_diagnostic(exid,market,"*",",".join(timeframes_cfg),"error",
                    "Market catalogue unavailable: "+redact_secrets(exc),{"phase":"market_catalogue"})
    await asyncio.gather(*(one_catalogue(exid,market) for exid in exchanges_cfg for market in markets_cfg))
    # Interleave venues so a large catalogue from one exchange cannot monopolize each batch.
    grouped={}
    for job in jobs: grouped.setdefault(job[0],[]).append(job)
    interleaved=[]
    while any(grouped.values()):
        for exid in exchanges_cfg:
            if grouped.get(exid): interleaved.append(grouped[exid].pop(0))
    SCANNER_RUNTIME_COUNTS["universe_jobs"]=len(interleaved)
    SCANNER_RUNTIME_COUNTS["universe_symbols"]=symbol_count
    SCANNER_RUNTIME_COUNTS["universe_by_venue_market"]=venue_counts
    return interleaved


async def automatic_signal_discovery_worker():
    cursor=0; interval=120; local_scan_seen={}; jobs_cache=[]; cache_until=0.0
    # Concurrency is bounded to protect exchange rate limits; override via Render env vars.
    def _bounded_concurrency(name, default, maximum):
        try: value=int(os.getenv(name, str(default)))
        except (TypeError, ValueError): value=default
        return max(1, min(maximum, value))
    # Hard caps intentionally prevent stale Render environment variables from
    # restoring the previous high-load settings (24 global / 3 per venue).
    global_sem=asyncio.Semaphore(_bounded_concurrency("AUTO_SCAN_GLOBAL_CONCURRENCY",2,2))
    per_exchange_limit=_bounded_concurrency("AUTO_SCAN_PER_EXCHANGE_CONCURRENCY",1,1)
    exchange_sems={name:asyncio.Semaphore(per_exchange_limit) for name in EXCHANGE_IDS}
    while True:
        cycle_started=time.monotonic()
        try:
            enabled=await store.setting("auto_signal_enabled",True)
            if enabled is True or str(enabled).lower() in ("true","1","yes"):
                exchanges_cfg=await store.setting("auto_signal_exchanges",list(EXCHANGE_IDS))
                markets_cfg=await store.setting("auto_signal_markets",["spot","futures"])
                timeframes_cfg=await store.setting("auto_signal_timeframes",["15m","1h","4h","1d"])
                if not isinstance(exchanges_cfg,list): exchanges_cfg=list(EXCHANGE_IDS)
                if not isinstance(markets_cfg,list): markets_cfg=["spot","futures"]
                if not isinstance(timeframes_cfg,list): timeframes_cfg=["15m","1h","4h","1d"]
                exchanges_cfg=[x for x in dict.fromkeys(exchanges_cfg) if x in EXCHANGE_IDS]
                markets_cfg=[x for x in dict.fromkeys(markets_cfg) if x in MARKET_TYPES]
                timeframes_cfg=[x for x in dict.fromkeys(timeframes_cfg) if x in {"15m","1h","4h","1d"}]
                if not timeframes_cfg:
                    timeframes_cfg=["15m","1h","4h","1d"]
                batch_size=max(1,min(8,await setting_int("auto_signal_batch_size",8)))
                interval=max(120,min(900,await setting_int("auto_signal_interval_seconds",120)))
                if not jobs_cache or time.monotonic()>=cache_until:
                    jobs_cache=await build_auto_scan_universe(exchanges_cfg,markets_cfg,timeframes_cfg)
                    cache_until=time.monotonic()+900
                    cursor=0
                eligible=[]; now_ms=int(datetime.now(timezone.utc).timestamp()*1000)
                if jobs_cache:
                    for offset in range(len(jobs_cache)):
                        job=jobs_cache[(cursor+offset)%len(jobs_cache)]
                        exid,market,symbol,tf=job
                        tf_ms=TIMEFRAME_MS[tf]
                        candle_open_ms=(now_ms//tf_ms)*tf_ms-tf_ms
                        attempt_key=f"{exid}|{market}|{symbol}|{tf}|{candle_open_ms}"
                        now_epoch=time.time()
                        if attempt_key in local_scan_seen:
                            continue
                        eligible.append((job,attempt_key,candle_open_ms))
                        if len(eligible)>=batch_size: break
                    if eligible:
                        cursor=(cursor+max(1,len(eligible)))%len(jobs_cache)
                if len(local_scan_seen)>50000:
                    cutoff=time.time()-9*86400
                    local_scan_seen={key:stamp for key,stamp in local_scan_seen.items() if stamp>=cutoff}
                async def process_one(item):
                    (exid,market,symbol,tf),attempt_key,candle_open_ms=item
                    diag_id=None; claimed=False; claim_started=False
                    # Per-exchange throttling is acquired before the global slot so a busy
                    # venue cannot occupy all global worker slots while waiting.
                    async with exchange_sems[exid]:
                        async with global_sem:
                            try:
                                if exchanges.is_cooling_down(exid,market):
                                    SCANNER_RUNTIME_COUNTS["cooldown_skipped"]+=1
                                    local_scan_seen[attempt_key]=time.time()
                                    return
                                claim_started=True
                                claimed_result=await store.rpc("claim_auto_signal_scan_attempt",{"p_dedupe_key":attempt_key})
                                claimed=bool(claimed_result)
                                if not claimed:
                                    SCANNER_RUNTIME_COUNTS["duplicate_attempt"]+=1
                                    local_scan_seen[attempt_key]=time.time()
                                    return
                                local_scan_seen[attempt_key]=time.time()
                                diag_id=await record_scanner_diagnostic(exid,market,symbol,tf,"started",details={"scan_key":attempt_key})
                                candidate=await asyncio.wait_for(analyze_candidate(exid,market,symbol,tf),timeout=75)
                                sid=await store.rpc("create_auto_signal_candidate",{"p_signal":{
                                    "exchange_id":candidate["exchange"],"market_type":candidate["market"],"symbol":candidate["symbol"],
                                    "direction":candidate["direction"],"strategy_id":candidate["strategy"],"model_version":"vantex-shadow-adaptive-3.0",
                                    "payload":candidate,"issued_at":candidate["created_at"]},
                                    "p_dedupe_key":f"{candidate['exchange']}|{candidate['market']}|{candidate['symbol']}|{tf}|{candidate['last_closed_candle_at']}"})
                                await store.rpc("complete_auto_signal_scan_attempt",{"p_dedupe_key":attempt_key})
                                if sid:
                                    # create_auto_signal_candidate atomically inserts a durable
                                    # signal_distribution_jobs row. Fan-out is handled by its
                                    # own worker so user delivery can never hold scanner slots.
                                    details={"signal_id":int(sid),"confluence_score":candidate["experimental_confluence_score"],
                                        "market_regime":candidate.get("market_regime"),"strategy_votes":candidate.get("strategy_votes"),
                                        "strategy_weights":candidate.get("strategy_weights"),"timeframe":tf,
                                        "data_source":candidate.get("data_source"),"route":candidate.get("connection_route"),
                                        "distribution":{"status":"queued_for_background_delivery"}}
                                    await record_scanner_diagnostic(exid,market,symbol,tf,"candidate_created",None,details,diag_id)
                                else:
                                    await record_scanner_diagnostic(exid,market,symbol,tf,"duplicate_candidate",
                                        "Candidate already exists for this closed candle",{"scan_key":attempt_key},diag_id)
                            except ValueError as exc:
                                if claimed:
                                    try: await store.rpc("complete_auto_signal_scan_attempt",{"p_dedupe_key":attempt_key})
                                    except Exception: log.exception("Could not complete rejected scan attempt")
                                await record_scanner_diagnostic(exid,market,symbol,tf,"rejected",str(exc),
                                    {"phase":"candidate_analysis","scan_key":attempt_key},diag_id)
                            except asyncio.CancelledError:
                                if claimed or claim_started:
                                    try:
                                        await asyncio.shield(asyncio.wait_for(
                                            store.rpc("release_auto_signal_scan_attempt",{"p_dedupe_key":attempt_key}),
                                            timeout=5))
                                    except Exception:
                                        log.warning("Could not release cancelled scan claim %s",attempt_key,exc_info=True)
                                raise
                            except Exception as exc:
                                local_scan_seen.pop(attempt_key,None)
                                if claimed:
                                    try: await store.rpc("release_auto_signal_scan_attempt",{"p_dedupe_key":attempt_key})
                                    except Exception: log.exception("Could not release failed scan attempt")
                                await record_scanner_diagnostic(exid,market,symbol,tf,"error",redact_secrets(exc),
                                    {"phase":"candidate_pipeline","scan_key":attempt_key},diag_id)
                                log.warning("Auto scan error %s %s %s %s: %s",exid,market,symbol,tf,str(exc)[:180])
                if eligible:
                    await asyncio.gather(*(process_one(item) for item in eligible))
                SCANNER_RUNTIME_COUNTS["last_cycle_at"]=datetime.now(timezone.utc).isoformat()
                SCANNER_RUNTIME_COUNTS["last_cycle_seconds"]=round(time.monotonic()-cycle_started,2)
            else:
                interval=60
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Automatic signal discovery worker failed")
        await asyncio.sleep(max(15,min(interval,900)))

@dp.message(Command("market_data_status"))
async def market_data_status_cmd(m:Message):
    if m.from_user.id!=ADMIN_ID:
        await m.answer(user_text(await store.language(m.from_user.id),"admin_only")); return
    lang=await store.language(m.from_user.id)
    configured=await store.setting("auto_signal_exchanges",list(EXCHANGE_IDS))
    configured=configured if isinstance(configured,list) else ["okx"]
    lines=[]
    for exchange_id in configured:
        for market in ("spot","futures"):
            try:
                await asyncio.wait_for(exchanges.get(exchange_id,market,force_probe=True),timeout=35)
                quote=await asyncio.wait_for(exchanges.ticker(exchange_id,market,"BTC/USDT"),timeout=35)
                price=quote.get("last")
                if not price or not math.isfinite(float(price)) or float(price)<=0:
                    raise RuntimeError("No valid last price returned")
                lines.append(f"{exchange_id.upper()} {market}: OK ({quote.get('route_used','DIRECT')}) · {quote['symbol']} · {float(price):.8g}")
            except Exception as exc:
                await exchanges._handle_failure(exchange_id,market,exc)
                lines.append(f"{exchange_id.upper()} {market}: FAILED · {redact_secrets(exc)[:220]}")
    await m.answer("<b>Market data connectivity</b>\nConfigured: "+html.escape(json.dumps(configured))+"\n"+"\n".join(html.escape(x) for x in lines))

@dp.message(Command("scanner_status"))
async def scanner_status_cmd(m:Message):
    if m.from_user.id!=ADMIN_ID:
        await m.answer(user_text(await store.language(m.from_user.id),"admin_only")); return
    lang=await store.language(m.from_user.id)
    try:
        rows=await store.get_rows("scanner_diagnostics",{"select":"exchange_id,market_type,symbol,timeframe,status,reason,details,created_at",
            "order":"created_at.desc","limit":"500"})
        if not rows:
            await m.answer(user_text(lang,"scanner_no_data")); return
        counts={}; rejection_reasons={}; distribution_counts={}
        for row in rows:
            counts[row["status"]]=counts.get(row["status"],0)+1
            if row["status"]=="rejected":
                reason=(row.get("reason") or "unspecified")[:150]
                rejection_reasons[reason]=rejection_reasons.get(reason,0)+1
            distribution=(row.get("details") or {}).get("distribution") or {}
            if distribution.get("status"):
                key=distribution["status"]
                distribution_counts[key]=distribution_counts.get(key,0)+1
        recent=rows[:25]
        lines=[]
        for r in recent:
            distribution=(r.get("details") or {}).get("distribution") or {}
            lines.append(f"{r['exchange_id']} {r['market_type']} {r['symbol']} {r['timeframe']} — {r['status']}: {str(r.get('reason') or '')[:160]} | distribution={json.dumps(distribution,ensure_ascii=False)[:180]}")
        configured=await store.setting("auto_signal_exchanges",list(EXCHANGE_IDS))
        queue_rows=await store.get_rows("signal_distribution_jobs",{"select":"status","order":"created_at.desc","limit":"500"})
        queue_counts={}
        for row in queue_rows: queue_counts[row.get("status","unknown")]=queue_counts.get(row.get("status","unknown"),0)+1
        outbox_rows=await store.get_rows("notification_outbox",{"select":"status","order":"created_at.desc","limit":"500"})
        outbox_counts={}
        for row in outbox_rows: outbox_counts[row.get("status","unknown")]=outbox_counts.get(row.get("status","unknown"),0)+1
        health={k:{"status":v.get("status"),"last_error":v.get("last_error")} for k,v in exchanges.health.items()}
        await m.answer(f"<b>{user_text(lang,'scanner_title')}</b>\nConfigured exchanges: <code>{html.escape(json.dumps(configured,ensure_ascii=False))}</code>\nConfigured markets: Spot + supported linear Futures\nTimeframes: 15m, 1h, 4h, 1d\nScheduler: <code>{html.escape(json.dumps(SCANNER_RUNTIME_COUNTS,ensure_ascii=False))}</code>\nLast 500 attempts: <code>{html.escape(json.dumps(counts,ensure_ascii=False))}</code>\nRejection reasons: <code>{html.escape(json.dumps(rejection_reasons,ensure_ascii=False))}</code>\nDistribution jobs: <code>{html.escape(json.dumps(queue_counts,ensure_ascii=False))}</code>\nTelegram outbox: <code>{html.escape(json.dumps(outbox_counts,ensure_ascii=False))}</code>\nExchange health: <code>{html.escape(json.dumps(health,ensure_ascii=False))}</code>\n\n"+"\n".join(html.escape(x) for x in lines))
    except Exception as exc:
        log.exception("Scanner status failed")
        await m.answer(user_text(lang,"unavailable")+": "+html.escape(str(exc)))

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
    if ADSGRAM_REWARD_SECRET and len(ADSGRAM_REWARD_SECRET)<32:
        raise RuntimeError("ADSGRAM_REWARD_SECRET must contain at least 32 characters")
    if ADSGRAM_REWARD_POINTS<0 or ADSGRAM_DAILY_LIMIT<=0:
        raise RuntimeError("ADSGRAM_REWARD_POINTS must be non-negative and ADSGRAM_DAILY_LIMIT must be positive")
    if ARCHIVE_MAX_ROWS<1 or ARCHIVE_MAX_ROWS>5000 or ARCHIVE_MAX_COMPRESSED_BYTES<1024 or ARCHIVE_MAX_COMPRESSED_BYTES>2_000_000:
        raise RuntimeError("Invalid historical archive size limits")
    if HISTORICAL_ARCHIVE_ENABLED and not SUPABASE_URL.startswith("https://"):
        raise RuntimeError("Historical archive requires an HTTPS Supabase URL")
    for warning in validate_environment():
        log.warning("Runtime configuration warning: %s", warning)

async def admin_signal_report_worker():
    """Send daily/weekly/monthly private SHADOW performance reports to the admin."""
    tz=ZoneInfo("America/New_York")
    while True:
        try:
            enabled=await store.setting("admin_signal_reports_enabled",True)
            if enabled is True or str(enabled).lower() in {"true","1","yes"}:
                now=datetime.now(tz)
                if now.hour>=20:
                    due=[("day",now.date())]
                    if now.weekday()==6: due.append(("week",now.date()))
                    if now.day==calendar.monthrange(now.year,now.month)[1]: due.append(("month",now.date()))
                    for kind,day in due:
                        report_key=f"{kind}:{day.isoformat()}"
                        try:
                            claimed=await store.rpc("claim_admin_signal_report",{
                                "p_report_key":report_key,"p_report_type":kind,"p_report_date":day.isoformat()})
                            if not claimed: continue
                            lang=await store.language(ADMIN_ID)
                            report=await build_signal_performance_report(lang,kind)
                            await bot.send_message(ADMIN_ID,report)
                            await store.patch("admin_signal_report_runs",{"report_key":f"eq.{report_key}"},
                                              {"status":"sent","sent_at":datetime.now(timezone.utc).isoformat(),"last_error":None})
                        except Exception as report_error:
                            log.exception("Admin signal report failed: %s",report_key)
                            try:
                                await store.patch("admin_signal_report_runs",{"report_key":f"eq.{report_key}"},
                                                  {"status":"failed","last_error":str(report_error)[:1000]})
                            except Exception: log.exception("Could not mark report as failed")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Admin signal report worker failed")
        await asyncio.sleep(60)


async def validate_database_schema():
    required_checks=[
        ("app_settings",{"select":"setting_key","limit":"1"}),
        ("vantex_service_leases",{"select":"service_name,owner_id,expires_at","limit":"1"}),
        ("vantex_runtime_sessions",{"select":"session_id,status,started_at,last_heartbeat_at,uptime_seconds","limit":"1"}),
        ("signals",{"select":"id,quality_score,payload,lifecycle_state","limit":"1"}),
        ("signal_events",{"select":"id,signal_id,new_state,event_payload,created_at","limit":"1"}),
        ("signal_delivery_log",{"select":"signal_id,telegram_id,created_at","limit":"1"}),
        ("market_registry",{"select":"symbol,enabled,spot_enabled,futures_enabled","limit":"1"}),
        ("scanner_diagnostics",{"select":"id,status,reason,created_at","limit":"1"}),
        ("subscription_redemptions",{"select":"request_id,telegram_id,points_spent","limit":"1"}),
        ("daily_prediction_rounds",{"select":"baseline_at,preopen_broadcasted_at,baseline_broadcasted_at,results_enqueued_at","limit":"1"}),
        ("notification_outbox",{"select":"reply_markup","limit":"1"}),
        ("signal_performance_dimensions",{"select":"exchange_id,market_type,symbol","limit":"1"}),
        ("signal_score_bucket_performance",{"select":"score_bucket,total,wins,losses,win_rate_pct","limit":"1"}),
    ]
    last_error=None
    for attempt in range(6):
        try:
            for table,params in required_checks:
                await store.get_rows(table,params)
            return
        except Exception as exc:
            last_error=exc
            if attempt<5:
                await asyncio.sleep(2)
    raise RuntimeError("Supabase schema is not ready. Run the consolidated VANTEX_database.sql in Supabase SQL Editor, wait for PostgREST schema reload, then redeploy. Details: "+redact_secrets(last_error))

@asynccontextmanager
async def lifespan(app):
    """Own every background task and external client for the full ASGI lifespan."""
    lease_acquired=False
    runtime_session_started=False
    tasks={}
    worker_task_keys={}

    def start_worker(name, worker_factory, state_key, *, restart=True):
        async def _runner():
            while True:
                try:
                    await worker_factory()
                    log.error("Background worker %s returned unexpectedly",name)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception("Background worker %s crashed",name)
                if not restart:
                    return
                await asyncio.sleep(5)

        task=asyncio.create_task(_runner(),name=name)
        tasks[name]=task
        worker_task_keys[name]=state_key
        WORKER_STATES[state_key]=True
        def _finished(done_task):
            WORKER_STATES[state_key]=False
            if done_task.cancelled():
                return
            try:
                error=done_task.exception()
            except asyncio.CancelledError:
                return
            if error is not None:
                log.error("Background task supervisor %s terminated",name,
                          exc_info=(type(error),error,error.__traceback__))
            else:
                log.error("Background task supervisor %s stopped",name)
        task.add_done_callback(_finished)
        return task

    async def _close_resource(label, closer):
        try:
            await closer()
        except Exception:
            log.exception("Failed to close %s during VANTEX shutdown",label)

    try:
        validate_runtime_config()
        me=await asyncio.wait_for(bot.get_me(),timeout=15)
        log.info("Telegram bot authenticated as @%s",me.username)
        await validate_database_schema()
        lease_result=await store.rpc("acquire_vantex_instance_lease",{
            "p_owner":INSTANCE_OWNER_ID,"p_ttl_seconds":INSTANCE_LEASE_TTL_SECONDS})
        if lease_result is not True:
            raise RuntimeError("Another VANTEX instance already owns the Telegram bot lease. Stop the duplicate service or set its instance count to 1.")
        lease_acquired=True
        log.info("VANTEX singleton service lease acquired")
        await begin_runtime_session()
        runtime_session_started=True

        try:
            owner_rows=await store.get_rows("users",{"select":"telegram_id","telegram_id":f"eq.{ADMIN_ID}","limit":"1"})
            if not owner_rows:
                admin_chat=await bot.get_chat(ADMIN_ID)
                await store.user(admin_chat,"ar")
        except Exception:
            log.info("Owner chat is not available yet; owner must press /start once")

        start_worker("vantex-runtime-heartbeat",runtime_heartbeat_worker,"runtime_heartbeat")
        start_worker("price-alert-worker",price_alert_worker,"price_alerts")
        start_worker("notification-delivery-worker",notification_delivery_worker,"notifications")
        start_worker("shadow-signal-outcome-worker",shadow_signal_outcome_worker,"shadow_tracker")
        start_worker("automatic-signal-discovery-worker",automatic_signal_discovery_worker,"auto_signal_discovery")
        start_worker("signal-distribution-worker",signal_distribution_worker,"signal_distribution")
        start_worker("daily-prediction-game-worker",daily_prediction_game_worker,"prediction_game")
        start_worker("admin-signal-report-worker",admin_signal_report_worker,"signal_reports")
        start_worker("signal-lifecycle-notification-worker",signal_lifecycle_notification_worker,"signal_events")

        if BOT_MODE=="webhook":
            await asyncio.wait_for(bot.set_webhook(PUBLIC_BASE_URL+WEBHOOK_PATH,secret_token=WEBHOOK_SECRET,
                allowed_updates=dp.resolve_used_update_types()),timeout=15)
            log.info("Telegram webhook configured")
        else:
            await asyncio.wait_for(bot.delete_webhook(drop_pending_updates=False),timeout=15)
            start_worker("telegram-long-polling",
                lambda:dp.start_polling(bot,allowed_updates=dp.resolve_used_update_types(),handle_signals=False),
                "telegram_polling",restart=True)
            log.info("Telegram long polling started")

        async def lease_heartbeat():
            failures=0
            while True:
                await asyncio.sleep(INSTANCE_LEASE_HEARTBEAT_SECONDS)
                try:
                    renewed=await asyncio.wait_for(store.rpc("renew_vantex_instance_lease",{
                        "p_owner":INSTANCE_OWNER_ID,"p_ttl_seconds":INSTANCE_LEASE_TTL_SECONDS}),timeout=10)
                    if renewed is True:
                        failures=0
                        continue
                    failures+=1
                except asyncio.CancelledError:
                    raise
                except Exception:
                    failures+=1
                    log.exception("VANTEX singleton lease heartbeat failed")
                if failures>=3:
                    log.critical("VANTEX singleton lease was lost; cancelling all workers to prevent duplicate bot processes")
                    current_task=asyncio.current_task()
                    for worker in tasks.values():
                        if worker is not current_task and not worker.done():
                            worker.cancel()
                    return

        start_worker("vantex-instance-lease-heartbeat",lease_heartbeat,"lease_heartbeat",restart=False)
        yield
    finally:
        # Cancel all owned tasks first, then await all of them. This avoids orphaned
        # workers and ensures no worker continues using clients after they are closed.
        for task in tasks.values():
            if not task.done():
                task.cancel()
        if tasks:
            try:
                results=await asyncio.wait_for(
                    asyncio.gather(*tasks.values(),return_exceptions=True),timeout=20)
                for name,result in zip(tasks.keys(),results):
                    if isinstance(result,BaseException) and not isinstance(result,asyncio.CancelledError):
                        log.error("Background task %s exited with an error during shutdown: %s",name,result)
            except asyncio.TimeoutError:
                log.error("Some VANTEX background tasks did not stop within 20 seconds")
        for state_key in set(worker_task_keys.values()):
            WORKER_STATES[state_key]=False

        if BOT_MODE=="webhook":
            await _close_resource("Telegram webhook",lambda:bot.delete_webhook(drop_pending_updates=False))
        if runtime_session_started:
            await _close_resource("runtime session",finish_runtime_session)
        if lease_acquired:
            await _close_resource("singleton lease",lambda:store.rpc("release_vantex_instance_lease",{"p_owner":INSTANCE_OWNER_ID}))
        await _close_resource("exchange clients",exchanges.close)
        await _close_resource("historical archive",history_archive.close)
        await _close_resource("Supabase HTTP client",store.close)
        await _close_resource("Telegram HTTP session",bot.session.close)

app=FastAPI(title=BOT_NAME,version="1.3.2",lifespan=lifespan)

@app.get("/")
async def root():
    return {"service":BOT_NAME,"version":"1.3.2-low-load","status":"online","mode":DEFAULT_MODE,
            "bot_mode":BOT_MODE,"live_signals":False,"automatic_execution":False,
            "auto_signal_discovery":WORKER_STATES.get("auto_signal_discovery",False),
            "signal_distribution":WORKER_STATES.get("signal_distribution",False),
            "prediction_game":WORKER_STATES.get("prediction_game",False),
            "shadow_outcome_tracking":WORKER_STATES.get("shadow_tracker",False),
            "admin_signal_reports":WORKER_STATES.get("signal_reports",False),
            "signal_lifecycle_notifications":WORKER_STATES.get("signal_events",False),
            "active_workers":dict(WORKER_STATES),
            "hosting_target":"Current configured hosting provider"}

@app.get("/health")
async def health():
    return {"status":"ok","time":datetime.now(timezone.utc).isoformat(),
            "bot_mode":BOT_MODE,"signal_mode":DEFAULT_MODE,
            "active_workers":dict(WORKER_STATES),
            "worker_count":sum(bool(v) for v in WORKER_STATES.values())}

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
        reward_points=int(await store.setting("adsgram_reward_points",ADSGRAM_REWARD_POINTS))
        daily_limit=int(await store.setting("adsgram_daily_limit",ADSGRAM_DAILY_LIMIT))
        if reward_points<=0:
            return {"ok":False,"reason":"ad_rewards_disabled"}
        result=await store.rpc("claim_adsgram_reward",{"p_telegram_id":userid,"p_points":reward_points,"p_daily_limit":daily_limit})
        if result.get("ok"):
            lang=await store.language(userid)
            await bot.send_message(userid,user_text(lang,"ad_rewarded").format(points=reward_points))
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

# ===== VANTEX interactive usability patch =====
# User preferences are persisted in public.user_signal_preferences (see companion SQL).
SIGNAL_PREF_DEFAULTS = {
    "market_types": ["spot", "futures"],
    "signal_styles": ["day", "swing", "long_term"],
    "coin_mode": "all",
    "selected_coins": [],
    "muted_coins": [],
    "min_quality": 65,
}

def signal_pref_keyboard(prefs, lang="ar"):
    markets = prefs.get("market_types") or []
    labels={"ar":{"spot":"سبوت","futures":"فيوتشرز","day":"يومي","swing":"متوسط المدى","long_term":"طويل المدى","all":"كل العملات","selected":"المحددة فقط","mute":"قائمة الكتم","quality":"أقل درجة فحص"},
            "en":{"spot":"Spot","futures":"Futures","day":"Day","swing":"Swing","long_term":"Long-term","all":"All coins","selected":"Selected only","mute":"Mute list","quality":"Min research score"},
            "hi":{"spot":"स्पॉट","futures":"फ्यूचर्स","day":"डे ट्रेड","swing":"स्विंग","long_term":"लॉन्ग-टर्म","all":"सभी कॉइन","selected":"केवल चुने हुए","mute":"म्यूट सूची","quality":"न्यूनतम शोध स्कोर"}}
    t=labels.get(lang,labels["ar"])
    styles = prefs.get("signal_styles") or []
    mode = prefs.get("coin_mode", "all")
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=("✓ " if "spot" in markets else "○ ")+t["spot"],
                              callback_data="spref:market:spot"),
         InlineKeyboardButton(text=("✓ " if "futures" in markets else "○ ")+t["futures"],
                              callback_data="spref:market:futures")],
        [InlineKeyboardButton(text=("✓ " if "day" in styles else "○ ")+t["day"],
                              callback_data="spref:style:day"),
         InlineKeyboardButton(text=("✓ " if "swing" in styles else "○ ")+t["swing"],
                              callback_data="spref:style:swing"),
         InlineKeyboardButton(text=("✓ " if "long_term" in styles else "○ ")+t["long_term"],
                              callback_data="spref:style:long_term")],
        [InlineKeyboardButton(text=("✓ " if mode=="all" else "○ ")+t["all"],
                              callback_data="spref:mode:all"),
         InlineKeyboardButton(text=("✓ " if mode=="selected" else "○ ")+t["selected"],
                              callback_data="spref:mode:selected"),
         InlineKeyboardButton(text=("✓ " if mode=="mute" else "○ ")+t["mute"],
                              callback_data="spref:mode:mute")],
        [InlineKeyboardButton(text=f"{t['quality']}: {n}"+(" ✓" if int(prefs.get("min_quality",65))==n else ""),callback_data=f"spref:quality:{n}") for n in (65,75,85)],
    ])

async def load_signal_preferences(uid):
    rows=await store.get_rows("user_signal_preferences",{"select":"preferences","telegram_id":f"eq.{uid}","limit":"1"})
    prefs=dict(SIGNAL_PREF_DEFAULTS)
    if rows and isinstance(rows[0].get("preferences"),dict):
        prefs.update(rows[0]["preferences"])
    return prefs

async def save_signal_preferences(uid,prefs):
    await store.insert("user_signal_preferences",{
        "telegram_id":uid,"preferences":prefs,"updated_at":datetime.now(timezone.utc).isoformat()
    },"resolution=merge-duplicates,return=minimal")

def signal_preferences_text(prefs,lang):
    mode=prefs.get("coin_mode","all")
    mode_key={"all":"coin_mode_all","selected":"coin_mode_only","mute":"coin_mode_mute"}.get(mode,"coin_mode_all")
    style_keys={"day":"style_day","swing":"style_swing","long_term":"style_long_term"}
    styles=", ".join(user_text(lang,style_keys[x]) for x in prefs.get("signal_styles",[]) if x in style_keys)
    return (f"<b>{user_text(lang,'prefs_title')}</b>\n"
        f"{user_text(lang,'coin_mode')}: {user_text(lang,mode_key)}\n"
        f"{user_text(lang,'markets')}: {', '.join(user_text(lang,x) for x in prefs.get('market_types',[]))}\n"
        f"{user_text(lang,'styles')}: {styles}\n"
        f"{user_text(lang,'pref_quality')}: {prefs.get('min_quality',65)}/100\n{user_text(lang,'coin_management')}")

def signal_preferences_keyboard(prefs,lang):
    return InlineKeyboardMarkup(inline_keyboard=signal_pref_keyboard(prefs,lang).inline_keyboard + [
        [InlineKeyboardButton(text=user_text(lang,'coin_choose'),callback_data="coinprefs:page:0")]])

@dp.callback_query(F.data=="sigprefs")
async def signal_preferences_menu(c:CallbackQuery):
    prefs=await load_signal_preferences(c.from_user.id)
    lang=await store.language(c.from_user.id)
    await c.message.answer(signal_preferences_text(prefs,lang),reply_markup=signal_preferences_keyboard(prefs,lang))
    await c.answer()

@dp.callback_query(F.data.startswith("spref:"))
async def signal_preference_toggle(c:CallbackQuery):
    try:
        _,kind,value=c.data.split(":",2)
        prefs=await load_signal_preferences(c.from_user.id)
        if kind=="market":
            values=set(prefs.get("market_types",[]))
            if value in values: values.remove(value)
            else: values.add(value)
            if not values: raise ValueError(user_text(await store.language(c.from_user.id),"pref_keep_market"))
            prefs["market_types"]=sorted(values)
        elif kind=="style":
            values=set(prefs.get("signal_styles",[]))
            if value in values: values.remove(value)
            else: values.add(value)
            if not values: raise ValueError(user_text(await store.language(c.from_user.id),"pref_keep_style"))
            prefs["signal_styles"]=sorted(values)
        elif kind=="mode" and value in ("all","selected","mute"):
            prefs["coin_mode"]=value
        elif kind=="quality" and value in ("70","80","90"):
            prefs["min_quality"]=int(value)
        else:
            raise ValueError(user_text(await store.language(c.from_user.id),"pref_invalid"))
        await save_signal_preferences(c.from_user.id,prefs)
        lang=await store.language(c.from_user.id)
        await c.message.edit_text(signal_preferences_text(prefs,lang),reply_markup=signal_preferences_keyboard(prefs,lang))
        await c.answer(user_text(lang,"saved_short"))
    except Exception as exc:
        await c.answer(str(exc)[:180],show_alert=True)

async def coin_picker_markup(uid,lang,page=0):
    prefs=await load_signal_preferences(uid)
    rows=await store.get_rows("market_registry",{"select":"symbol,enabled","enabled":"eq.true","order":"symbol.asc","limit":"1000"})
    symbols=[x["symbol"] for x in rows]
    start=max(0,page)*20; chunk=symbols[start:start+20]
    keyboard_rows=[]
    selected=set(prefs.get("muted_coins",[]) if prefs.get("coin_mode")=="mute" else prefs.get("selected_coins",[]))
    for i in range(0,len(chunk),2):
        row=[]
        for symbol in chunk[i:i+2]:
            checked=symbol in selected
            row.append(InlineKeyboardButton(text=("✓ " if checked else "○ ")+symbol,callback_data=f"coinprefs:toggle:{symbol}"))
        keyboard_rows.append(row)
    modes=[("all","coin_mode_all"),("selected","coin_mode_only"),("mute","coin_mode_mute")]
    keyboard_rows.append([InlineKeyboardButton(text=user_text(lang,key),callback_data=f"coinprefs:mode:{mode}") for mode,key in modes])
    keyboard_rows.append([InlineKeyboardButton(text=user_text(lang,"back_settings"),callback_data="coinprefs:back")])
    nav=[]
    if page>0: nav.append(InlineKeyboardButton(text="‹",callback_data=f"coinprefs:page:{page-1}"))
    if start+20<len(symbols): nav.append(InlineKeyboardButton(text="›",callback_data=f"coinprefs:page:{page+1}"))
    if nav: keyboard_rows.append(nav)
    return InlineKeyboardMarkup(inline_keyboard=keyboard_rows)

@dp.callback_query(F.data.startswith("coinprefs:"))
async def coin_preferences_callback(c:CallbackQuery):
    lang=await store.language(c.from_user.id)
    parts=c.data.split(":",2)
    prefs=await load_signal_preferences(c.from_user.id)
    try:
        if parts[1]=="back":
            await c.message.edit_text(signal_preferences_text(prefs,lang),reply_markup=signal_preferences_keyboard(prefs,lang))
            await c.answer()
            return
        elif parts[1]=="page":
            page=max(0,int(parts[2]))
        elif parts[1]=="toggle":
            symbol=parts[2].upper()
            if not re.fullmatch(r"[A-Z0-9]{2,20}",symbol): raise ValueError(user_text(lang,"pref_invalid"))
            if prefs.get("coin_mode")=="mute":
                muted=set(prefs.get("muted_coins",[]))
                if symbol in muted: muted.remove(symbol)
                else: muted.add(symbol)
                prefs["muted_coins"]=sorted(muted)
            else:
                selected=set(prefs.get("selected_coins",[]))
                if symbol in selected: selected.remove(symbol)
                else: selected.add(symbol)
                prefs["selected_coins"]=sorted(selected)
                prefs["coin_mode"]="selected"
            await save_signal_preferences(c.from_user.id,prefs)
            page=0
        elif parts[1]=="mode" and parts[2] in ("all","selected","mute"):
            prefs["coin_mode"]=parts[2]
            await save_signal_preferences(c.from_user.id,prefs)
            page=0
        else: raise ValueError(user_text(lang,"pref_invalid"))
        await c.message.edit_reply_markup(reply_markup=await coin_picker_markup(c.from_user.id,lang,page))
        await c.answer(user_text(lang,"saved_short"))
    except Exception as exc:
        await c.answer(str(exc)[:180],show_alert=True)

@dp.message(Command("mycoins"))
async def my_coins_command(m:Message):
    parts=(m.text or "").split(maxsplit=1)
    lang=await store.language(m.from_user.id)
    if len(parts)<2:
        await m.answer(user_text(lang,"mycoins_usage")); return
    args=parts[1].split(maxsplit=1)
    mode=args[0].lower()
    if mode not in ("all","only","mute"):
        await m.answer(user_text(lang,"mycoins_mode_error")); return
    prefs=await load_signal_preferences(m.from_user.id)
    if mode=="all":
        prefs["coin_mode"]="all"
        prefs["selected_coins"]=[]
        prefs["muted_coins"]=[]
    else:
        if len(args)!=2:
            await m.answer(user_text(lang,"mycoins_symbols_required")); return
        coins=sorted({x.strip().upper() for x in args[1].split(",") if x.strip()})
        if not coins or any(not re.fullmatch(r"[A-Z0-9]{2,20}",x) for x in coins):
            await m.answer(user_text(lang,"mycoins_invalid")); return
        prefs["coin_mode"]="selected" if mode=="only" else "mute"
        if mode=="only": prefs["selected_coins"]=coins
        else: prefs["muted_coins"]=coins
    await save_signal_preferences(m.from_user.id,prefs)
    await m.answer(user_text(lang,"mycoins_saved"))

@dp.callback_query(F.data=="game")
async def prediction_game_menu(c:CallbackQuery):
    lang=await store.language(c.from_user.id)
    try:
        r=await get_open_game_round()
        if not r:
            await c.message.answer(user_text(lang,"game_wait")); await c.answer(); return
        if r.get("baseline_price") is None:
            message=user_text(lang,"game_preopen")
        else:
            message=(f"<b>{user_text(lang,'game_title')}</b>\n"
                f"{user_text(lang,'game_reference')}: <code>{float(r['baseline_price']):,.8g}</code> USDT\n"
                f"{user_text(lang,'game_closes')}: <code>{html.escape(r['closes_at'])}</code>\n"
                f"{user_text(lang,'game_instructions')} <code>/predict_price 105000</code>")
        await c.message.answer(message,reply_markup=game_round_keyboard(lang,int(r['id'])))
    except Exception:
        log.exception("Prediction game menu failed")
        await c.message.answer(user_text(lang,"game_error"))
    await c.answer()

@dp.callback_query(F.data=="plans")
async def plans_button(c:CallbackQuery):
    lang=await store.language(c.from_user.id)
    await c.message.answer(await build_plans_text(lang),reply_markup=await build_subscription_keyboard(lang))
    await c.answer()

@dp.callback_query(F.data=="rewards")
async def rewards_button(c:CallbackQuery):
    lang=await store.language(c.from_user.id)
    bal=await store.points_balance(c.from_user.id)
    profile=await store.get_rows("user_game_profiles",{"select":"title","telegram_id":f"eq.{c.from_user.id}","limit":"1"})
    title=(profile[0].get("title") if profile else None)
    title_line=(f"\n🏆 {user_text(lang,'points_title')}: <b>{html.escape(title)}</b>" if title else "")
    ad_points=int(await store.setting("adsgram_reward_points",0))
    referral_points=int(await store.setting("referral_points",0))
    game_invite_points=int(await store.setting("game_points_invite",0))
    rows=[]
    for tier in ("vip","vip_pro"):
        plan_title=user_text(lang,"plans_vip" if tier=="vip" else "plans_vip_pro")
        rows.append([InlineKeyboardButton(text=plan_title,callback_data="noop")])
        buttons=[]
        for period in ("daily","weekly","monthly"):
            _,_,cost=await plan_values(tier,period)
            label=user_text(lang,PLAN_PERIODS[period]["label"])
            buttons.append(InlineKeyboardButton(text=f"{label} · {cost} pts" if cost>0 else f"{label} —",
                callback_data=f"redeemplan:{tier}:{period}" if cost>0 else "noop"))
        rows.append(buttons[:2]); rows.append(buttons[2:])
    rows.append([InlineKeyboardButton(text=user_text(lang,"referral_link"),callback_data="open_referrals")])
    rows.append([InlineKeyboardButton(text=f"🎬 AdsGram · {ad_points} pts",callback_data="request_ad" if ad_points>0 else "noop")])
    kb=InlineKeyboardMarkup(inline_keyboard=rows)
    details=(user_text(lang,"ad_reward_rate").format(points=ad_points)+"\n"+
        user_text(lang,"referral_reward_rate").format(points=referral_points,game_points=game_invite_points))
    await c.message.answer(f"<b>{user_text(lang,'reward_menu')}</b>\n{user_text(lang,'points_text').format(balance=bal)}{title_line}\n{details}\n{user_text(lang,'redeem_usage')}",reply_markup=kb)
    await c.answer()

@dp.callback_query(F.data=="open_referrals")
async def open_referrals_callback(c:CallbackQuery):
    lang=await store.language(c.from_user.id)
    try:
        me=await bot.get_me()
        rows=await store.get_rows("referral_events",{"select":"id","referrer_id":f"eq.{c.from_user.id}","limit":"10000"})
        await c.message.answer(f"{user_text(lang,'referral_link')}:\nhttps://t.me/{me.username}?start=ref_{c.from_user.id}\n{user_text(lang,'referral_count').format(count=len(rows))}")
        await c.answer()
    except Exception:
        log.exception("Referral page failed")
        await c.answer(user_text(lang,"unavailable_short"),show_alert=True)

@dp.callback_query(F.data=="settings")
async def settings_button(c:CallbackQuery):
    l=await store.language(c.from_user.id)
    kb=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=user_text(l,"settings_notifications"),callback_data="open_notifications")],
        [InlineKeyboardButton(text=user_text(l,"settings_signals"),callback_data="sigprefs")],
        [InlineKeyboardButton(text=user_text(l,"settings_language"),callback_data="language")],
    ])
    await c.message.answer(user_text(l,"menu"),reply_markup=kb)
    await c.answer()

@dp.callback_query(F.data=="open_notifications")
async def open_notifications_button(c:CallbackQuery):
    rows=await store.get_rows("notification_preferences",{"select":"*","telegram_id":f"eq.{c.from_user.id}","limit":"1"})
    if not rows:
        await store.insert("notification_preferences",{"telegram_id":c.from_user.id})
        rows=await store.get_rows("notification_preferences",{"select":"*","telegram_id":f"eq.{c.from_user.id}","limit":"1"})
    row=rows[0]
    lang=await store.language(c.from_user.id)
    await c.message.answer(user_text(lang,"notification_title"),reply_markup=notification_keyboard(row,lang))
    await c.answer()