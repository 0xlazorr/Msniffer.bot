import os
import sys
import html
import time
import socket
import logging
from typing import Dict, Any, Optional

# Prefer IPv4 resolution when family is unspecified to avoid broken IPv6 route timeouts on Linux,
# while preserving explicit AF_INET6 requests and falling back cleanly if IPv4 lookup fails.
orig_getaddrinfo = socket.getaddrinfo
def getaddrinfo_ipv4(host, port, family=0, type=0, proto=0, flags=0):
    if family == 0 and isinstance(host, str) and ":" not in host:
        try:
            return orig_getaddrinfo(host, port, socket.AF_INET, type, proto, flags)
        except socket.gaierror:
            pass
    return orig_getaddrinfo(host, port, family, type, proto, flags)
socket.getaddrinfo = getaddrinfo_ipv4

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.constants import ParseMode
from telegram.request import HTTPXRequest
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

import asyncio
import math

from config import BASE_DIR, BOT_TOKEN, FEE_RESERVE_SOL, ADMIN_USER_ID, USDT_MINT, DEFAULT_SLIPPAGE_BPS
from wallet_manager import WalletManager
from sniffer import MarketSniffer, format_currency
from jupiter_swap import JupiterSwapEngine
from copy_engine import SettingsManager, CopyTradingEngine
from ai_engine import AITradingEngine
from orchestrator_receiver import (
    orchestrator_command_handler,
    try_process_group_signal,
    start_orchestrator_http_server,
    stop_orchestrator_http_server,
)

# Logging configuration
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

from enum import Enum

# State tracking for user inputs (custom buy, withdraw, custom swap, import wallet, etc.)
class UserInteractionState(str, Enum):
    """Explicit state machine for interactive Telegram conversational flows."""
    IDLE = "idle"
    IMPORT_WALLET = "import_wallet"
    SET_TARGET_WALLET = "set_target_wallet"
    SET_COPY_AMOUNT = "set_copy_amount"
    SET_COPY_SLIPPAGE = "set_copy_slippage"
    SET_AI_AMOUNT = "set_ai_amount"
    SET_AI_TPSL = "set_ai_tpsl"
    CUSTOM_SOL_TO_USDT = "custom_sol_to_usdt"
    CUSTOM_USDT_TO_SOL = "custom_usdt_to_sol"
    WITHDRAW = "withdraw"
    CUSTOM_BUY = "custom_buy"
    ALPHA_WITHDRAW = "alpha_withdraw"


class UserStateMachine:
    """Explicit, bounded, TTL-enforced FSM for per-user interactive prompts."""

    def __init__(self, ttl_seconds: float = 300.0, max_entries: int = 5000):
        self._ttl = ttl_seconds
        self._max_entries = max_entries
        self._states: Dict[int, Dict[str, Any]] = {}

    def _prune(self, now: float) -> None:
        expired = [uid for uid, st in self._states.items() if (now - st.get("_ts", 0.0)) > self._ttl]
        for uid in expired:
            self._states.pop(uid, None)
        while len(self._states) >= self._max_entries:
            self._states.pop(next(iter(self._states)), None)

    def transition(self, user_id: int, state: UserInteractionState, **payload: Any) -> None:
        if not isinstance(state, UserInteractionState):
            raise ValueError(f"Invalid UserInteractionState: {state!r}")
        if state == UserInteractionState.IDLE:
            self._states.pop(user_id, None)
            return
        now = time.time()
        if len(self._states) >= self._max_entries:
            self._prune(now)
        self._states[user_id] = {"type": state, "_ts": now, **payload}

    def get(self, user_id: int) -> Optional[Dict[str, Any]]:
        st = self._states.get(user_id)
        if not st:
            return None
        if (time.time() - st.get("_ts", 0.0)) > self._ttl:
            self._states.pop(user_id, None)
            return None
        return st

    def clear(self, user_id: int) -> None:
        self._states.pop(user_id, None)


USER_STATE_MACHINE = UserStateMachine()

# Active admin ID
ACTIVE_ADMIN_ID = ADMIN_USER_ID

USER_ACTIVE_TRADES: Dict[int, float] = {}
_BACKGROUND_TASKS: set = set()


def _track_task(coro) -> asyncio.Task:
    """Schedules an asyncio background task with a strong reference until completion."""
    task = asyncio.create_task(coro)
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)
    return task


class UserTradeLock:
    """Async context manager to prevent concurrent/spam trade execution per user with 45s stale auto-release"""
    def __init__(self, user_id: int):
        self.user_id = user_id
        self.acquired = False

    async def __aenter__(self):
        now = time.time()
        # Prune stale locks periodically if map grows
        if len(USER_ACTIVE_TRADES) > 100:
            stale_uids = [uid for uid, ts in USER_ACTIVE_TRADES.items() if (now - ts) > 45.0]
            for uid in stale_uids:
                USER_ACTIVE_TRADES.pop(uid, None)
        # Auto-clear stale locks older than 45 seconds
        if self.user_id in USER_ACTIVE_TRADES:
            if (now - USER_ACTIVE_TRADES[self.user_id]) > 45.0:
                USER_ACTIVE_TRADES.pop(self.user_id, None)
            else:
                return False
        USER_ACTIVE_TRADES[self.user_id] = now
        self.acquired = True
        return True

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self.acquired:
            USER_ACTIVE_TRADES.pop(self.user_id, None)


def parse_positive_float(val: str, max_val: float = 1_000_000.0) -> Optional[float]:
    """Strictly parses positive floats, rejecting NaN, Inf, zero, negatives, and overflow"""
    try:
        amt = float(val.strip().replace(",", ""))
        if math.isnan(amt) or math.isinf(amt) or amt <= 0.0 or amt > max_val:
            return None
        return amt
    except Exception:
        return None


async def format_main_menu(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """Builds clean, simple introduction and main dashboard with active mode badge"""
    pubkey, _ = WalletManager.get_or_create_wallet(user_id)
    sol_bal = await asyncio.to_thread(WalletManager.get_sol_balance, pubkey)
    usdt_bal = await asyncio.to_thread(WalletManager.get_usdt_balance, pubkey)

    settings = SettingsManager.get_user_settings(user_id)
    mode = settings.get("mode", "MANUAL")

    if mode == "COPY":
        target = settings.get("target_wallet", "")
        target_display = f"<code>{target[:6]}...{target[-4:]}</code>" if target else "<i>(target not set)</i>"
        mode_badge = f"🎯 <b>Copy Trading</b> ({target_display})"
    elif mode == "AI":
        strat = settings.get("ai_strategy", "BALANCED")
        mode_badge = f"🤖 <b>AI Autopilot</b> (<code>{html.escape(str(strat))}</code>)"
    else:
        mode_badge = "⚡ <b>Manual Sniper Mode</b>"

    text = (
        "🐕🔎 <b>Market Sniffer</b>\n"
        "<i>Standalone Solana Sniper, Copy Trader &amp; AI Autopilot</i>\n\n"
        "Paste any <b>Token Contract Address (CA)</b> to audit safety and trade instantly.\n\n"
        "📬 <b>Your Trading Wallet:</b>\n"
        f"<code>{pubkey}</code> <i>(tap to copy)</i>\n\n"
        f"💰 <b>Balance:</b> <code>{sol_bal:.4f} SOL</code> | <code>{usdt_bal:.2f} USDT</code>\n"
        f"🎮 <b>Active Engine:</b> {mode_badge}\n"
    )

    markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🎯 Copy Trading", callback_data="copy_menu"),
            InlineKeyboardButton("🤖 AI Autopilot", callback_data="ai_menu"),
        ],
        [
            InlineKeyboardButton("⚡ Swap SOL ⇄ USDT", callback_data="swap_menu"),
            InlineKeyboardButton("🎒 My Positions", callback_data="positions_menu"),
        ],
        [
            InlineKeyboardButton("💳 Wallet & Funds", callback_data="wallet_menu"),
            InlineKeyboardButton("❓ Help", callback_data="help_menu"),
            InlineKeyboardButton("🔄 Refresh", callback_data="refresh_balance"),
        ]
    ])
    return text, markup


async def format_swap_menu(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """Builds the SOL <-> USDT quick swap interface asynchronously"""
    pubkey = await asyncio.to_thread(WalletManager.get_public_key, user_id)
    if not pubkey:
        pubkey, _ = await asyncio.to_thread(WalletManager.get_or_create_wallet, user_id)
    sol_bal = await asyncio.to_thread(WalletManager.get_sol_balance, pubkey)
    usdt_bal = await asyncio.to_thread(WalletManager.get_usdt_balance, pubkey)

    text = (
        "⚡ <b>Quick Swap (SOL ⇄ USDT)</b>\n\n"
        f"💰 <b>SOL Balance:</b> <code>{sol_bal:.4f} SOL</code>\n"
        f"💵 <b>USDT Balance:</b> <code>{usdt_bal:.2f} USDT</code>\n\n"
        "Choose your swap direction below:"
    )

    markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔄 Swap SOL ➡️ USDT", callback_data="swap_sol_to_usdt_menu"),
        ],
        [
            InlineKeyboardButton("🔄 Swap USDT ➡️ SOL", callback_data="swap_usdt_to_sol_menu"),
        ],
        [
            InlineKeyboardButton("🔙 Back to Home", callback_data="home_menu"),
        ]
    ])
    return text, markup


def format_copy_menu(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """Builds Copy Trading Dashboard"""
    settings = SettingsManager.get_user_settings(user_id)
    mode = settings.get("mode", "MANUAL")
    is_active = (mode == "COPY")
    target = settings.get("target_wallet", "")
    target_str = f"<code>{target}</code>" if target else "<i>None (Tap button below to set)</i>"
    amount = settings.get("copy_buy_amount_sol", 0.1)
    copy_sells = settings.get("copy_sells", True)
    slippage = settings.get("slippage_bps", 300) / 100.0

    status_str = "🟢 <b>ACTIVE (Copying Target)</b>" if is_active else "⏸️ <b>PAUSED (Manual Mode)</b>"

    text = (
        "🎯 <b>COPY TRADING DASHBOARD</b>\n"
        "<i>Automatically mirror on-chain whale & insider trades</i>\n\n"
        f"📊 <b>Engine Status:</b> {status_str}\n"
        f"👤 <b>Target Wallet to Copy:</b>\n{target_str}\n\n"
        f"💸 <b>Copied Buy Size:</b> <code>{amount:.2f} SOL</code>\n"
        f"🔴 <b>Mirror Target Sells:</b> {'🟢 Yes (Auto-Sell 100%)' if copy_sells else '⚪ No (Manual Sell)'}\n"
        f"⚡ <b>Slippage Tolerance:</b> <code>{slippage:.1f}%</code>\n\n"
        "💡 <i>When active, the bot detects new swap transactions by the target wallet on Raydium, Pump.fun, or Jupiter and automatically executes the mirrored trade for you.</i>"
    )

    toggle_btn_text = "⏸️ Pause Copy Mode" if is_active else "▶️ Activate Copy Mode"
    toggle_sells_text = "🔴 Auto-Sells: ON" if copy_sells else "⚪ Auto-Sells: OFF"

    markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(toggle_btn_text, callback_data="toggle_copy_mode"),
        ],
        [
            InlineKeyboardButton("👤 Set Target Wallet", callback_data="prompt_set_target_wallet"),
            InlineKeyboardButton("💸 Set Buy Amount", callback_data="prompt_set_copy_amount"),
        ],
        [
            InlineKeyboardButton(toggle_sells_text, callback_data="toggle_copy_sells"),
            InlineKeyboardButton("⚡ Slippage", callback_data="prompt_copy_slippage"),
        ],
        [
            InlineKeyboardButton("🔙 Back to Home", callback_data="home_menu"),
        ]
    ])
    return text, markup


async def format_ai_menu(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """Displays standalone AI Autopilot dashboard powered by Market Sniffer's built-in engine."""
    pubkey = await asyncio.to_thread(WalletManager.get_public_key, user_id)
    sol_bal = await asyncio.to_thread(WalletManager.get_sol_balance, pubkey) if pubkey else 0.0
    settings = SettingsManager.get_user_settings(user_id)
    is_active = (settings.get("mode") == "AI")
    strategy = settings.get("ai_strategy", "BALANCED")
    trade_amt = float(settings.get("ai_trade_amount_sol", 0.1))
    tp_pct = float(settings.get("ai_take_profit_pct", 30.0))
    sl_pct = float(settings.get("ai_stop_loss_pct", 15.0))
    ai_status = AITradingEngine.get_status()

    status_str = "🟢 <b>ACTIVE (Scanning Breakouts &amp; TP/SL)</b>" if is_active else "⏸️ <b>PAUSED (Manual Mode)</b>"
    toggle_btn_text = "⏸️ Pause AI Autopilot" if is_active else "▶️ Activate AI Autopilot"

    text = (
        "🤖 <b>STANDALONE AI AUTOPILOT</b>\n"
        "───────────────────────────────\n"
        f"📊 <b>Engine Status:</b> {status_str}\n"
        f"🧠 <b>Evaluator:</b> {html.escape(str(ai_status.get('description', 'Algorithmic Engine')))}\n"
        f"🎯 <b>Strategy:</b> <code>{html.escape(str(strategy))}</code>\n"
        f"💸 <b>Trade Size:</b> <code>{trade_amt:.2f} SOL</code>\n"
        f"📈 <b>Take Profit / Stop Loss:</b> <code>+{tp_pct:.0f}% / -{sl_pct:.0f}%</code>\n"
        f"💳 <b>Trading Wallet:</b> <code>{sol_bal:.4f} SOL</code>\n"
        "───────────────────────────────\n"
        "🛡️ <i>Hard safety gates enforce revoked mint/freeze authorities, liquidity floors, "
        "and local pre-sign transaction verification before any automated swap.</i>"
    )

    markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(toggle_btn_text, callback_data="toggle_ai_mode"),
        ],
        [
            InlineKeyboardButton("🛡️ Conservative", callback_data="set_ai_strat:CONSERVATIVE"),
            InlineKeyboardButton("⚖️ Balanced", callback_data="set_ai_strat:BALANCED"),
            InlineKeyboardButton("🔥 Degen", callback_data="set_ai_strat:DEGEN"),
        ],
        [
            InlineKeyboardButton("💸 Set Trade Size", callback_data="prompt_set_ai_amount"),
            InlineKeyboardButton("📈 Set TP / SL", callback_data="prompt_set_ai_tpsl"),
        ],
        [
            InlineKeyboardButton("🎒 My Positions", callback_data="positions_menu"),
            InlineKeyboardButton("🔙 Back to Home", callback_data="home_menu"),
        ],
    ])
    return text, markup


async def format_positions_menu(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """Builds portfolio and token positions dashboard asynchronously without blocking the event loop"""
    pubkey = await asyncio.to_thread(WalletManager.get_public_key, user_id)
    if not pubkey:
        pubkey, _ = await asyncio.to_thread(WalletManager.get_or_create_wallet, user_id)

    sol_bal = await asyncio.to_thread(WalletManager.get_sol_balance, pubkey)
    all_positions = await asyncio.to_thread(WalletManager.get_all_positions, pubkey)

    # Filter out dust (ui_amount < 0.000001)
    active_positions = [p for p in all_positions if p.get("ui_amount", 0.0) > 0.000001]

    lines = [
        "🎒 <b>MY PORTFOLIO & POSITIONS</b>\n",
        f"📬 <b>Wallet:</b> <code>{pubkey}</code>",
        f"💰 <b>SOL Balance:</b> <code>{sol_bal:.4f} SOL</code>\n",
    ]

    keyboard = []

    if not active_positions:
        lines.append("<i>You currently hold no open SPL token positions.</i>")
        lines.append("\n💡 <i>Paste any Token CA or DexScreener link to sniff and buy!</i>")
    else:
        lines.append("📊 <b>Open Token Holdings:</b>")
        async def fetch_pos_market_info(pos):
            mint = pos["mint"]
            info = await asyncio.to_thread(MarketSniffer.get_market_data, mint)
            return pos, info

        results = await asyncio.gather(*[fetch_pos_market_info(p) for p in active_positions[:6]], return_exceptions=True)
        for item in results:
            if isinstance(item, Exception):
                continue
            pos, market_info = item
            mint = pos["mint"]
            ui_amt = pos["ui_amount"]
            symbol = market_info.get("symbol", "TOKEN") if market_info else "TOKEN"
            price_usd = market_info.get("price_usd", 0.0) if market_info else 0.0
            val_usd = ui_amt * price_usd

            sym_esc = html.escape(symbol)
            val_str = f" (~${val_usd:,.2f})" if val_usd > 0 else ""
            lines.append(
                f"• <b>${sym_esc}</b>: <code>{ui_amt:,.4f}</code>{val_str}\n  <code>{mint}</code>"
            )

            keyboard.append([
                InlineKeyboardButton(f"🔴 Sell 50% ${sym_esc}", callback_data=f"sell:{mint}:50"),
                InlineKeyboardButton(f"🔴 Sell 100% ${sym_esc}", callback_data=f"sell:{mint}:100"),
            ])
            keyboard.append([
                InlineKeyboardButton(f"🔎 Sniff ${sym_esc}", callback_data=f"refresh:{mint}"),
            ])

    keyboard.append([
        InlineKeyboardButton("🔄 Refresh Positions", callback_data="positions_menu"),
        InlineKeyboardButton("🔙 Back to Home", callback_data="home_menu"),
    ])

    full_text = "\n".join(lines)
    if len(full_text) > 4000:
        full_text = full_text[:3950] + "\n\n<i>[Positions list truncated...]</i>"
    return full_text, InlineKeyboardMarkup(keyboard)


def build_audit_markup(
    mint: str,
    pair_url: str,
    has_token_balance: bool = False
) -> InlineKeyboardMarkup:
    """Builds interactive buy/sell buttons for a token audit"""
    keyboard = [
        [
            InlineKeyboardButton("⚡ Buy 0.1 SOL", callback_data=f"buy:{mint}:0.1"),
            InlineKeyboardButton("⚡ Buy 0.25 SOL", callback_data=f"buy:{mint}:0.25"),
        ],
        [
            InlineKeyboardButton("⚡ Buy 0.5 SOL", callback_data=f"buy:{mint}:0.5"),
            InlineKeyboardButton("⚡ Buy 1.0 SOL", callback_data=f"buy:{mint}:1.0"),
        ],
        [
            InlineKeyboardButton("✏️ Custom Buy", callback_data=f"custom_buy:{mint}"),
            InlineKeyboardButton("🤖 AI Scan", callback_data=f"ai_scan:{mint}"),
            InlineKeyboardButton("🔄 Refresh", callback_data=f"refresh:{mint}"),
        ],
    ]

    if has_token_balance:
        keyboard.append([
            InlineKeyboardButton("🔴 Sell 25%", callback_data=f"sell:{mint}:25"),
            InlineKeyboardButton("🔴 Sell 50%", callback_data=f"sell:{mint}:50"),
            InlineKeyboardButton("🔴 Sell 100%", callback_data=f"sell:{mint}:100"),
        ])

    safe_url = pair_url if isinstance(pair_url, str) and pair_url.startswith("https://") else f"https://dexscreener.com/solana/{mint}"
    keyboard.append([
        InlineKeyboardButton("📈 DexScreener", url=safe_url),
        InlineKeyboardButton("❌ Close", callback_data="close"),
    ])

    return InlineKeyboardMarkup(keyboard)


def format_audit_message(
    report: dict,
    sol_balance: float,
    token_balance: float = 0.0,
    show_balances: bool = True,
) -> str:
    """Formats comprehensive market and safety audit card with 4000-character safety limit"""
    mint = report.get("mint", "")
    market = report.get("market") or {}
    sec = report.get("security") or {}

    name_esc = html.escape(str(market.get("name", "Unknown Token")))
    symbol_esc = html.escape(str(market.get("symbol", "TOKEN")))

    freeze_status = sec.get("freeze_authority")
    if freeze_status == "REVOKED":
        freeze_str = "🟢 REVOKED (Safe)"
    elif freeze_status == "ACTIVE":
        freeze_str = "🚨 ACTIVE (DANGER: Can freeze wallet!)"
    else:
        freeze_str = "⚠️ UNKNOWN (Unverified)"

    mint_status = sec.get("mint_authority")
    if mint_status == "REVOKED":
        mint_str = "🟢 REVOKED (Safe)"
    elif mint_status == "ACTIVE":
        mint_str = "🚨 ACTIVE (DANGER: Infinite mint!)"
    else:
        mint_str = "⚠️ UNKNOWN (Unverified)"

    dex_esc = html.escape(str(market.get("dex", "DEX")))
    risk_esc = html.escape(str(sec.get("risk_level", "UNKNOWN")))
    price_native = float(market.get("price_native") or 0.0)
    m5 = float(market.get("m5") or 0.0)
    h1 = float(market.get("h1") or 0.0)
    h24 = float(market.get("h24") or 0.0)
    top10_pct = float(sec.get("top10_pct") or 0.0)

    lines = [
        "🐕🔎 <b>MARKET SNIFFER AUDIT</b>\n",
        f"🪙 <b>{name_esc}</b> (<code>${symbol_esc}</code>)",
        f"📝 <code>{mint}</code>\n",
        "📊 <b>Market Metrics:</b>",
        f"• <b>Price:</b> {format_currency(market.get('price_usd'))} ({price_native:.8f} SOL)",
        f"• <b>Market Cap:</b> {format_currency(market.get('fdv'))}",
        f"• <b>Liquidity:</b> {format_currency(market.get('liquidity_usd'))} ({dex_esc})",
        f"• <b>Changes:</b> 5m: <code>{m5:+.1f}%</code> | 1h: <code>{h1:+.1f}%</code> | 24h: <code>{h24:+.1f}%</code>\n",
        "🛡️ <b>Security & Honeypot Sniffer:</b>",
        f"• <b>Freeze Authority:</b> {freeze_str}",
        f"• <b>Mint Authority:</b> {mint_str}",
        f"• <b>Top 10 Concentration:</b> {top10_pct:.1f}%",
        f"• <b>Safety Rating:</b> <b>{risk_esc}</b>",
    ]

    warnings = sec.get("warnings") or []
    if warnings:
        lines.append("\n⚠️ <b>Detected Warnings:</b>")
        for w in warnings[:6]:  # Limit to top 6 warnings to prevent message overflow
            lines.append(f"• {html.escape(str(w))}")
        if len(warnings) > 6:
            lines.append(f"<i>...and {len(warnings) - 6} more warnings</i>")

    if show_balances:
        lines.append(f"\n💳 <b>Your SOL Balance:</b> <code>{sol_balance:.4f} SOL</code>")
        if token_balance > 0:
            lines.append(f"🎒 <b>You Own:</b> <code>{token_balance:,.2f} ${symbol_esc}</code>")

    lines.append("\n<i>Tap a button below to execute instant swap:</i>")
    msg_str = "\n".join(lines)
    if len(msg_str) > 4000:
        msg_str = msg_str[:3950] + "\n\n<i>[Audit report truncated for length...]</i>"
    return msg_str


# ----------------------------------------------------
# COMMAND HANDLERS
# ----------------------------------------------------
async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles /start command"""
    if update.effective_chat.type != "private":
        await update.message.reply_text("🔒 For your privacy, please open a direct private chat with me to view your wallet and trading dashboard.")
        return
    user_id = update.effective_user.id
    USER_STATE_MACHINE.clear(user_id)
    text, markup = await format_main_menu(user_id)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def swap_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles /swap command"""
    if update.effective_chat.type != "private":
        await update.message.reply_text("🔒 For your privacy, quick swaps are only available in a direct private chat with the bot.")
        return
    user_id = update.effective_user.id
    USER_STATE_MACHINE.clear(user_id)
    text, markup = await format_swap_menu(user_id)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def positions_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles /positions command"""
    if update.effective_chat.type != "private":
        await update.message.reply_text("🔒 For your privacy, portfolio positions are only shown in a direct private chat with the bot.")
        return
    user_id = update.effective_user.id
    USER_STATE_MACHINE.clear(user_id)
    text, markup = await format_positions_menu(user_id)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True)


async def cancel_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles /cancel command"""
    user_id = update.effective_user.id
    USER_STATE_MACHINE.clear(user_id)
    if update.effective_chat.type != "private":
        await update.message.reply_text("❌ Action cancelled.")
        return
    text, markup = await format_main_menu(user_id)
    await update.message.reply_text("❌ Action cancelled.\n\n" + text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles /help command and displays interactive feature overview"""
    user_id = update.effective_user.id
    USER_STATE_MACHINE.clear(user_id)
    help_text = (
        "🐕🔎 <b>Market Sniffer Bot — Quick Guide & Commands</b>\n\n"
        "<b>Available Commands:</b>\n"
        "• /start — Open the interactive main dashboard\n"
        "• /wallet — View your address, balance, withdraw, export & import\n"
        "• /swap — Instant SOL ⇄ USDT quick swap\n"
        "• /positions — View your active token holdings and P&L\n"
        "• /copy — Set up & manage on-chain Copy Trading\n"
        "• /ai — Configure Autonomous AI Autopilot & TP/SL\n"
        "• /import — Connect an existing Phantom/Solflare wallet\n"
        "• /signal — Execute AI Multi-Agent consensus trade signal\n"
        "• /execute — Alias for /signal (JSON or compact format)\n"
        "• /cancel — Cancel any active input prompt\n"
        "• /help — Show this help manual\n\n"
        "<b>Multi-Agent AI Orchestrator Integration:</b>\n"
        "Post consensus signals to your designated group chat or use:\n"
        "<code>/signal BUY &lt;mint&gt; &lt;amount_sol&gt; [slippage_bps]</code>\n"
        "or send JSON: <code>{\"action\": \"BUY\", \"mint\": \"...\", \"amount\": 0.2}</code>\n\n"
        "<b>How to Sniff & Trade any Token:</b>\n"
        "Simply paste any Solana Contract Address (CA), DexScreener URL, or Pump.fun link directly into this chat. "
        "The bot will immediately analyze liquidity, honeypot safety, mint/freeze authorities, and provide 1-tap instant buy/sell buttons!\n\n"
        "🔒 <b>Security:</b> All private keys are stored on-server with AES-256 encryption."
    )
    markup = None
    if update.effective_chat and update.effective_chat.type == "private":
        _, markup = await format_main_menu(user_id)
    if update.callback_query:
        await update.callback_query.message.reply_text(help_text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True)
    else:
        await update.message.reply_text(help_text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True)


async def copy_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles /copy command"""
    if update.effective_chat.type != "private":
        await update.message.reply_text("🔒 For your privacy, copy-trading settings can only be managed in a direct private chat with the bot.")
        return
    user_id = update.effective_user.id
    USER_STATE_MACHINE.clear(user_id)
    text, markup = format_copy_menu(user_id)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def ai_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles /ai command"""
    if update.effective_chat.type != "private":
        await update.message.reply_text("🔒 For your privacy, wallet balances and AI status are only shown in a direct private chat with the bot.")
        return
    user_id = update.effective_user.id
    USER_STATE_MACHINE.clear(user_id)
    text, markup = await format_ai_menu(user_id)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def import_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles /import command"""
    if update.effective_chat.type != "private":
        await update.message.reply_text("⚠️ For your security, wallet import can only be done in a direct private 1-on-1 chat with the bot.")
        return
    user_id = update.effective_user.id
    USER_STATE_MACHINE.transition(user_id, UserInteractionState.IMPORT_WALLET)
    prompt_text = (
        "📥 <b>IMPORT EXISTING WALLET</b>\n\n"
        "Reply with your Phantom or Solflare <b>Base58 Private Key</b> (or JSON byte array):\n\n"
        "🔒 <b>Security Notice:</b>\n"
        "• Your key is encrypted with AES-256 Fernet immediately upon receipt.\n"
        "• The bot will automatically attempt to delete your message from Telegram.\n"
        "• Type /cancel anytime to abort."
    )
    await update.message.reply_text(prompt_text, parse_mode=ParseMode.HTML)


async def wallet_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Displays user wallet details, balance, export PK, and withdraw options"""
    if update.effective_chat.type != "private":
        await update.message.reply_text("⚠️ For your security, wallet details and keys can only be managed in direct private chat with the bot.")
        return

    user_id = update.effective_user.id
    USER_STATE_MACHINE.clear(user_id)
    pubkey, _ = await asyncio.to_thread(WalletManager.get_or_create_wallet, user_id)
    sol_bal = await asyncio.to_thread(WalletManager.get_sol_balance, pubkey)
    usdt_bal = await asyncio.to_thread(WalletManager.get_usdt_balance, pubkey)

    msg_text = (
        "💳 <b>Market Sniffer Wallet</b>\n\n"
        "📬 <b>Your Public Address:</b>\n"
        f"<code>{pubkey}</code> <i>(tap to copy)</i>\n\n"
        f"💰 <b>SOL Balance:</b> <code>{sol_bal:.4f} SOL</code>\n"
        f"💵 <b>USDT Balance:</b> <code>{usdt_bal:.2f} USDT</code>\n\n"
        "📥 <b>Deposit:</b> Send SOL or USDT directly to the address above.\n"
        "📤 <b>Withdraw:</b> Tap <b>Withdraw SOL</b> to send funds to any wallet.\n"
        "🔑 <b>Import:</b> Tap <b>Import Wallet</b> to connect an existing Phantom key.\n"
        "🔐 <b>Export:</b> Tap <b>Export Private Key</b> to backup your wallet."
    )

    markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔄 Refresh", callback_data="refresh_balance"),
            InlineKeyboardButton("💸 Withdraw SOL", callback_data="withdraw_prompt"),
        ],
        [
            InlineKeyboardButton("📥 Import Wallet (Phantom / Solflare)", callback_data="import_wallet_prompt"),
        ],
        [
            InlineKeyboardButton("🔑 Export Private Key", callback_data="export_pk_confirm"),
            InlineKeyboardButton("🔄 Generate New Wallet", callback_data="reset_wallet_prompt"),
        ],
        [
            InlineKeyboardButton("🔙 Back to Home", callback_data="home_menu"),
        ]
    ])

    if update.callback_query:
        await update.callback_query.edit_message_text(msg_text, parse_mode=ParseMode.HTML, reply_markup=markup)
    else:
        await update.message.reply_text(msg_text, parse_mode=ParseMode.HTML, reply_markup=markup)


async def alpha_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Exclusive Admin Command: View & Manage the permanent Alpha Wallet
    Collects automatic gas fee deposits from bot trades.
    """
    global ACTIVE_ADMIN_ID
    # Strictly disallow running /alpha in group chats
    if update.effective_chat.type != "private":
        return

    user_id = update.effective_user.id

    # Require ADMIN_USER_ID to be explicitly configured in .env
    if ACTIVE_ADMIN_ID == 0:
        await update.message.reply_text(
            "⛔ <b>Alpha Treasury is locked.</b>\n\n"
            "Please configure <code>ADMIN_USER_ID=&lt;your_telegram_id&gt;</code> in <code>.env</code> to activate.",
            parse_mode=ParseMode.HTML
        )
        return

    if user_id != ACTIVE_ADMIN_ID:
        # Silently ignore unauthorized users
        return

    USER_STATE_MACHINE.clear(user_id)
    alpha_data = await asyncio.to_thread(WalletManager.get_or_create_alpha_wallet)
    alpha_pub = alpha_data["public_key"]
    balance = await asyncio.to_thread(WalletManager.get_sol_balance, alpha_pub)

    text = (
        "👑 <b>ALPHA WALLET DASHBOARD</b>\n"
        "<i>Permanent fee accumulator wallet</i>\n\n"
        "📬 <b>Alpha Address:</b>\n"
        f"<code>{alpha_pub}</code> <i>(tap to copy)</i>\n\n"
        f"💰 <b>Accumulated Gas Fee Deposits:</b> <code>{balance:.5f} SOL</code>\n\n"
        "🔒 This wallet receives the automatic gas fee percentage on all trades. "
        "It is completely isolated from user trading wallets."
    )

    markup = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🔄 Refresh Balance", callback_data="alpha_refresh"),
            InlineKeyboardButton("💸 Withdraw to Personal Phantom", callback_data="alpha_withdraw_prompt"),
        ],
        [
            InlineKeyboardButton("🔑 Export Alpha Key", callback_data="alpha_export_pk"),
            InlineKeyboardButton("❌ Close", callback_data="close"),
        ]
    ])

    if update.callback_query:
        await update.callback_query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
    else:
        await update.message.reply_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)


# ----------------------------------------------------
# MESSAGE & TEXT HANDLER
# ----------------------------------------------------
async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Processes incoming text: Solana CAs, cancel commands, pending state inputs, or AI signals"""
    if not update.effective_user or not update.message or not update.message.text:
        return
    user_id = update.effective_user.id
    text = update.message.text.strip()
    is_private = (update.effective_chat is not None and update.effective_chat.type == "private")

    # 0. Intercept Multi-Agent AI Orchestrator group chat consensus signals
    if await try_process_group_signal(update, context):
        return

    # 1. Handle explicit cancel
    if is_private and text.lower() in ("/cancel", "cancel", "stop", "exit"):
        USER_STATE_MACHINE.clear(user_id)
        text_out, markup_out = await format_main_menu(user_id)
        await update.message.reply_text("❌ Action cancelled.\n\n" + text_out, parse_mode=ParseMode.HTML, reply_markup=markup_out)
        return

    # 2. Extract potential Solana address
    extracted_ca = MarketSniffer.extract_solana_address(text)

    # 3. State machine (waiting for user inputs — strictly isolated to private chats)
    state = USER_STATE_MACHINE.get(user_id) if is_private else None
    if state:
        state_type = state.get("type")

        # If user was in a numeric prompt but pasted a new CA, discard prompt and sniff CA
        if extracted_ca and state_type in (
            UserInteractionState.CUSTOM_BUY,
            UserInteractionState.CUSTOM_SOL_TO_USDT,
            UserInteractionState.CUSTOM_USDT_TO_SOL,
        ):
            USER_STATE_MACHINE.clear(user_id)
            state = None
        elif state_type == UserInteractionState.CUSTOM_BUY:
            mint = state["mint"]
            USER_STATE_MACHINE.clear(user_id)
            amount = parse_positive_float(text, max_val=500.0)
            if amount is None:
                await update.message.reply_text("❌ Please enter a valid SOL amount (e.g. 0.35). Type /cancel to abort.")
                return
            await execute_buy_action(update, context, user_id, mint, amount)
            return

        # Withdraw
        elif state_type == UserInteractionState.WITHDRAW:
            USER_STATE_MACHINE.clear(user_id)
            parts = text.split()
            if len(parts) < 1:
                await update.message.reply_text("Usage: <code>&lt;destination_address&gt; [amount_or_all]</code>", parse_mode=ParseMode.HTML)
                return

            dest_addr = parts[0].strip()
            if not MarketSniffer.is_valid_solana_address(dest_addr):
                await update.message.reply_text("❌ Invalid destination Solana address.")
                return

            async with UserTradeLock(user_id) as acquired:
                if not acquired:
                    await update.message.reply_text("⏳ <b>Transaction in progress:</b> Please wait for your previous transaction to complete.", parse_mode=ParseMode.HTML)
                    return

                pubkey = await asyncio.to_thread(WalletManager.get_public_key, user_id)
                balance = await asyncio.to_thread(WalletManager.get_sol_balance, pubkey, True)
                if balance <= FEE_RESERVE_SOL:
                    await update.message.reply_text(f"❌ Insufficient balance to cover gas fee reserve ({balance:.4f} SOL).")
                    return

                if len(parts) >= 2 and parts[1].lower() != "all":
                    withdraw_amount = parse_positive_float(parts[1], max_val=balance)
                    if withdraw_amount is None:
                        await update.message.reply_text("❌ Invalid withdrawal amount.")
                        return
                else:
                    withdraw_amount = balance - FEE_RESERVE_SOL

                if withdraw_amount <= 0 or withdraw_amount > (balance - FEE_RESERVE_SOL):
                    await update.message.reply_text(f"❌ Max withdrawable amount is {balance - FEE_RESERVE_SOL:.4f} SOL.")
                    return

                kp = await asyncio.to_thread(WalletManager.get_keypair, user_id)
                if not kp:
                    await update.message.reply_text("❌ Error loading wallet keys. Please check /wallet.")
                    return

                status_msg = await update.message.reply_text(f"⏳ <i>Withdrawing {withdraw_amount:.4f} SOL to {dest_addr[:6]}...{dest_addr[-4:]}...</i>", parse_mode=ParseMode.HTML)
                success, sig_or_err = await asyncio.to_thread(WalletManager.transfer_sol, kp, dest_addr, withdraw_amount)

                if success:
                    await status_msg.edit_text(
                        f"✅ <b>Withdrawal Successful!</b>\n\n"
                        f"💸 Sent <code>{withdraw_amount:.4f} SOL</code>\n"
                        f"📬 To: <code>{dest_addr}</code>\n\n"
                        f"🔗 <a href='https://solscan.io/tx/{sig_or_err}'>View on Solscan</a>",
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                    )
                else:
                    await status_msg.edit_text(f"❌ Withdrawal failed: {html.escape(sig_or_err)}")
            return

        # Alpha Wallet Withdraw
        elif state_type == UserInteractionState.ALPHA_WITHDRAW:
            USER_STATE_MACHINE.clear(user_id)
            if not ACTIVE_ADMIN_ID or user_id != ACTIVE_ADMIN_ID:
                return

            parts = text.split()
            if not parts:
                await update.message.reply_text("❌ Invalid Solana address.")
                return
            dest_addr = parts[0].strip()
            if not MarketSniffer.is_valid_solana_address(dest_addr):
                await update.message.reply_text("❌ Invalid Solana address.")
                return

            async with UserTradeLock(user_id) as acquired:
                if not acquired:
                    await update.message.reply_text("⏳ <b>Transaction in progress:</b> Please wait for your previous transaction to complete.", parse_mode=ParseMode.HTML)
                    return

                alpha_data = await asyncio.to_thread(WalletManager.get_or_create_alpha_wallet)
                balance = await asyncio.to_thread(WalletManager.get_sol_balance, alpha_data["public_key"], True)
                max_sendable = max(0.0, balance - FEE_RESERVE_SOL)
                if max_sendable <= 0.0001:
                    await update.message.reply_text(f"❌ Insufficient Alpha balance ({balance:.4f} SOL). Need reserve for gas.")
                    return

                withdraw_amount = max_sendable
                if len(parts) >= 2 and parts[1].lower() != "all":
                    amt_parsed = parse_positive_float(parts[1], max_val=max_sendable)
                    if amt_parsed is not None and amt_parsed <= max_sendable:
                        withdraw_amount = amt_parsed
                    else:
                        await update.message.reply_text(f"❌ Requested amount exceeds maximum sendable ({max_sendable:.4f} SOL).")
                        return

                kp = await asyncio.to_thread(WalletManager.get_alpha_keypair)
                status_msg = await update.message.reply_text(f"⏳ <i>Sending {withdraw_amount:.4f} SOL from Alpha wallet...</i>", parse_mode=ParseMode.HTML)
                success, sig_or_err = await asyncio.to_thread(WalletManager.transfer_sol, kp, dest_addr, withdraw_amount)
                if success:
                    await status_msg.edit_text(
                        f"👑 <b>Alpha Funds Withdrawn!</b>\n\n"
                        f"💸 Sent <code>{withdraw_amount:.4f} SOL</code>\n"
                        f"📬 To: <code>{dest_addr}</code>\n\n"
                        f"🔗 <a href='https://solscan.io/tx/{sig_or_err}'>View on Solscan</a>",
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                    )
                else:
                    await status_msg.edit_text(f"❌ Alpha withdrawal failed: {html.escape(sig_or_err)}")
            return

        # Custom SOL to USDT
        elif state_type == UserInteractionState.CUSTOM_SOL_TO_USDT:
            USER_STATE_MACHINE.clear(user_id)
            amt = parse_positive_float(text, max_val=500.0)
            if amt is None:
                await update.message.reply_text("❌ Please enter a valid positive SOL amount.")
                return
            await execute_sol_to_usdt_action(update, context, user_id, amt)
            return

        # Custom USDT to SOL
        elif state_type == UserInteractionState.CUSTOM_USDT_TO_SOL:
            USER_STATE_MACHINE.clear(user_id)
            amt = parse_positive_float(text, max_val=50000.0)
            if amt is None:
                await update.message.reply_text("❌ Please enter a valid positive USDT amount.")
                return
            await execute_usdt_to_sol_action(update, context, user_id, amt)
            return

        # Import Existing Wallet
        elif state_type == UserInteractionState.IMPORT_WALLET:
            USER_STATE_MACHINE.clear(user_id)
            delete_failed = False
            try:
                # Security: Delete raw private key message from chat immediately
                await update.message.delete()
            except Exception:
                delete_failed = True

            success, pubkey_imported, msg = WalletManager.import_wallet(user_id, text)
            if success:
                sol_bal = await asyncio.to_thread(WalletManager.get_sol_balance, pubkey_imported)
                usdt_bal = await asyncio.to_thread(WalletManager.get_usdt_balance, pubkey_imported)
                warning_notice = ""
                if delete_failed:
                    warning_notice = "\n\n⚠️ <b>SECURITY ALERT:</b> <i>Could not automatically delete your message containing the private key. Please manually delete it from this chat immediately for security!</i>"
                else:
                    warning_notice = "\n\n🔒 <i>Your message containing the key was deleted automatically from this chat.</i>"
                succ_text = (
                    "🎉 <b>WALLET IMPORTED SUCCESSFULLY!</b>\n\n"
                    "📬 <b>Connected Address:</b>\n"
                    f"<code>{pubkey_imported}</code> <i>(tap to copy)</i>\n\n"
                    f"💰 <b>Balance:</b> <code>{sol_bal:.4f} SOL</code> | <code>{usdt_bal:.2f} USDT</code>\n\n"
                    f"🔒 <i>Your private key is secured with AES-256 encryption.</i>{warning_notice}"
                )
                _, markup = await format_main_menu(user_id)
                await update.effective_chat.send_message(succ_text, parse_mode=ParseMode.HTML, reply_markup=markup)
            else:
                warning_notice = ""
                if delete_failed:
                    warning_notice = "\n\n⚠️ <b>SECURITY ALERT:</b> <i>Please manually delete your message containing the private key immediately!</i>"
                await update.effective_chat.send_message(f"❌ <b>Import Failed:</b> {html.escape(msg)}{warning_notice}\n\nTry again via /import or type /cancel to abort.", parse_mode=ParseMode.HTML)
            return

        # Set Target Wallet for Copy Trading
        elif state_type == UserInteractionState.SET_TARGET_WALLET:
            USER_STATE_MACHINE.clear(user_id)
            target_addr = MarketSniffer.extract_solana_address(text) or text.strip()
            if not MarketSniffer.is_valid_solana_address(target_addr):
                await update.message.reply_text("❌ Invalid Solana wallet address. Please provide a valid Base58 address.")
                return

            SettingsManager.update_user_settings(user_id, {"target_wallet": target_addr, "last_seen_sig": ""})
            await update.message.reply_text(f"✅ <b>Target Wallet Set!</b>\n<code>{target_addr}</code>\n\nReturning to Copy Trading menu...", parse_mode=ParseMode.HTML)
            text_out, markup_out = format_copy_menu(user_id)
            await update.message.reply_text(text_out, parse_mode=ParseMode.HTML, reply_markup=markup_out)
            return

        # Set Copy Buy Amount
        elif state_type == UserInteractionState.SET_COPY_AMOUNT:
            USER_STATE_MACHINE.clear(user_id)
            amt = parse_positive_float(text, max_val=100.0)
            if amt is None:
                await update.message.reply_text("❌ Please enter a valid SOL amount (e.g. <code>0.2</code>).")
                return

            SettingsManager.update_user_settings(user_id, {"copy_buy_amount_sol": amt})
            await update.message.reply_text(f"✅ <b>Copy Buy Size set to {amt} SOL!</b>", parse_mode=ParseMode.HTML)
            text_out, markup_out = format_copy_menu(user_id)
            await update.message.reply_text(text_out, parse_mode=ParseMode.HTML, reply_markup=markup_out)
            return

        # Set Copy Slippage
        elif state_type == UserInteractionState.SET_COPY_SLIPPAGE:
            USER_STATE_MACHINE.clear(user_id)
            pct = parse_positive_float(text, max_val=15.0)
            if pct is None or pct < 0.1:
                await update.message.reply_text("❌ Please enter a valid slippage percentage between <code>0.1</code> and <code>15.0</code> (e.g. <code>3.5</code>).", parse_mode=ParseMode.HTML)
                return

            bps = max(10, min(int(round(pct * 100)), 1500))
            SettingsManager.update_user_settings(user_id, {"slippage_bps": bps})
            await update.message.reply_text(f"✅ <b>Slippage set to {bps / 100:.1f}% ({bps} BPS)!</b>", parse_mode=ParseMode.HTML)
            text_out, markup_out = format_copy_menu(user_id)
            await update.message.reply_text(text_out, parse_mode=ParseMode.HTML, reply_markup=markup_out)
            return

        # Set AI Trade Amount
        elif state_type == UserInteractionState.SET_AI_AMOUNT:
            USER_STATE_MACHINE.clear(user_id)
            amt = parse_positive_float(text, max_val=100.0)
            if amt is None:
                await update.message.reply_text("❌ Please enter a valid SOL amount (e.g. <code>0.1</code>).")
                return

            SettingsManager.update_user_settings(user_id, {"ai_trade_amount_sol": amt})
            await update.message.reply_text(f"✅ <b>AI Trade Size set to {amt} SOL!</b>", parse_mode=ParseMode.HTML)
            text_out, markup_out = await format_ai_menu(user_id)
            await update.message.reply_text(text_out, parse_mode=ParseMode.HTML, reply_markup=markup_out)
            return

        # Set AI TP / SL
        elif state_type == UserInteractionState.SET_AI_TPSL:
            USER_STATE_MACHINE.clear(user_id)
            parts = text.split()
            if len(parts) < 2:
                await update.message.reply_text("Usage: <code>&lt;take_profit_pct&gt; &lt;stop_loss_pct&gt;</code> (e.g. <code>40 15</code>)", parse_mode=ParseMode.HTML)
                return

            tp = parse_positive_float(parts[0], max_val=1000.0)
            sl = parse_positive_float(parts[1], max_val=99.0)
            if tp is None or sl is None:
                await update.message.reply_text("❌ Invalid TP or SL percentages.")
                return

            SettingsManager.update_user_settings(user_id, {"ai_take_profit_pct": tp, "ai_stop_loss_pct": sl})
            await update.message.reply_text(f"✅ <b>AI Take Profit set to +{tp:.0f}%, Stop Loss set to -{sl:.0f}%!</b>", parse_mode=ParseMode.HTML)
            text_out, markup_out = await format_ai_menu(user_id)
            await update.message.reply_text(text_out, parse_mode=ParseMode.HTML, reply_markup=markup_out)
            return

    # 4. Check if text contains a valid Solana CA (direct CA, "CA: ...", DexScreener/Pump URLs)
    if extracted_ca:
        mint = extracted_ca
        status_msg = await update.message.reply_text(
            f"🔎 <i>Sniffing token security and market metrics for:</i>\n<code>{mint}</code>...",
            parse_mode=ParseMode.HTML
        )

        try:
            report = await asyncio.to_thread(MarketSniffer.sniff, mint)
            if is_private:
                pubkey, _ = await asyncio.to_thread(WalletManager.get_or_create_wallet, user_id)
                sol_bal = await asyncio.to_thread(WalletManager.get_sol_balance, pubkey)
                token_bal, _ = await asyncio.to_thread(WalletManager.get_token_balance, pubkey, mint)
            else:
                sol_bal = 0.0
                token_bal = 0.0

            msg_text = format_audit_message(report, sol_bal, token_bal, show_balances=is_private)
            pair_url = (report.get("market") or {}).get("pair_url", f"https://dexscreener.com/solana/{mint}")
            markup = build_audit_markup(mint, pair_url, has_token_balance=(is_private and token_bal > 0))

            await status_msg.edit_text(msg_text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True)
        except Exception as e:
            logger.error(f"Error sniffing token {mint}: {e}", exc_info=True)
            await status_msg.edit_text(
                f"❌ <b>Failed to sniff token:</b>\n<code>{mint}</code>\n\n"
                f"<i>Error: {html.escape(str(e))}</i>\n"
                "Please verify this is an active Solana token mint address and try again.",
                parse_mode=ParseMode.HTML
            )
        return

    # Fallback (private chat only — never spam group chats or leak wallet info publicly)
    if not is_private:
        return
    text_out, markup_out = await format_main_menu(user_id)
    await update.message.reply_text(text_out, parse_mode=ParseMode.HTML, reply_markup=markup_out)


# ----------------------------------------------------
# SWAP EXECUTION ACTIONS
# ----------------------------------------------------
async def execute_buy_action(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    mint: str,
    amount_sol: float,
    callback_query = None
):
    """Executes a buy order via Jupiter Swap and reports transaction result"""
    async with UserTradeLock(user_id) as acquired:
        if not acquired:
            warn_msg = "⏳ <b>Trade in progress:</b> Please wait for your previous transaction to complete before placing another order."
            if callback_query:
                await callback_query.message.reply_text(warn_msg, parse_mode=ParseMode.HTML)
            else:
                await update.message.reply_text(warn_msg, parse_mode=ParseMode.HTML)
            return

        pubkey = await asyncio.to_thread(WalletManager.get_public_key, user_id)
        balance = await asyncio.to_thread(WalletManager.get_sol_balance, pubkey)

        needed_sol = amount_sol + FEE_RESERVE_SOL
        if balance < needed_sol:
            err_msg = (
                f"❌ <b>Insufficient SOL Balance!</b>\n\n"
                f"You need at least <code>{needed_sol:.4f} SOL</code> (including network fee reserve).\n"
                f"Current Balance: <code>{balance:.4f} SOL</code>\n\n"
                f"Deposit SOL to: <code>{pubkey}</code>"
            )
            if callback_query:
                await callback_query.message.reply_text(err_msg, parse_mode=ParseMode.HTML)
            else:
                await update.message.reply_text(err_msg, parse_mode=ParseMode.HTML)
            return

        progress_text = (
            f"⏳ <b>Executing Buy Order...</b>\n\n"
            f"🪙 Token: <code>{mint}</code>\n"
            f"💸 Amount: <code>{amount_sol:.4f} SOL</code>\n"
            "🛡️ <i>Routing via Jupiter Aggregator with priority fee...</i>"
        )

        if callback_query:
            status_msg = await callback_query.message.reply_text(progress_text, parse_mode=ParseMode.HTML)
        else:
            status_msg = await update.message.reply_text(progress_text, parse_mode=ParseMode.HTML)

        keypair = await asyncio.to_thread(WalletManager.get_keypair, user_id)
        if not keypair:
            await status_msg.edit_text("❌ Error loading wallet keys. Please check /wallet.")
            return

        u_cfg = SettingsManager.get_user_settings(user_id)
        user_slippage = int(u_cfg.get("slippage_bps", DEFAULT_SLIPPAGE_BPS))
        success, sig_or_err, quote = await asyncio.to_thread(
            JupiterSwapEngine.execute_buy, keypair, mint, amount_sol, slippage_bps=user_slippage
        )

        if success:
            try:
                m_data = await asyncio.to_thread(MarketSniffer.get_market_data, mint)
                if m_data and m_data.get("price_usd"):
                    u_settings = SettingsManager.get_user_settings(user_id)
                    e_prices = u_settings.get("entry_prices", {})
                    e_prices[mint] = m_data["price_usd"]
                    SettingsManager.update_user_settings(user_id, {"entry_prices": e_prices})
            except Exception:
                pass

            success_msg = (
                "🎉 <b>BUY SUCCESSFUL!</b>\n\n"
                f"💸 <b>Spent:</b> <code>{amount_sol:.4f} SOL</code>\n"
                f"🪙 <b>Token:</b> <code>{mint}</code>\n"
                f"🔗 <a href='https://solscan.io/tx/{sig_or_err}'>View on Solscan</a>\n\n"
                "<i>Manage your position below:</i>"
            )
            sell_markup = InlineKeyboardMarkup([
                [
                    InlineKeyboardButton("🔴 Sell 25%", callback_data=f"sell:{mint}:25"),
                    InlineKeyboardButton("🔴 Sell 50%", callback_data=f"sell:{mint}:50"),
                    InlineKeyboardButton("🔴 Sell 100%", callback_data=f"sell:{mint}:100"),
                ],
                [
                    InlineKeyboardButton("🎒 My Positions", callback_data="positions_menu"),
                    InlineKeyboardButton("🔎 Resniff Token", callback_data=f"refresh:{mint}"),
                ],
                [
                    InlineKeyboardButton("💳 Wallet", callback_data="wallet_menu"),
                    InlineKeyboardButton("🔙 Home", callback_data="home_menu"),
                ]
            ])
            await status_msg.edit_text(success_msg, parse_mode=ParseMode.HTML, reply_markup=sell_markup, disable_web_page_preview=True)
        else:
            await status_msg.edit_text(
                f"❌ <b>Buy Failed:</b>\n\n"
                f"<i>{html.escape(str(sig_or_err))}</i>\n\n"
                "💡 Try checking if the pool has sufficient liquidity.",
                parse_mode=ParseMode.HTML
            )


async def execute_sol_to_usdt_action(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    amount_sol: float,
    callback_query = None
):
    """Swaps SOL to USDT"""
    async with UserTradeLock(user_id) as acquired:
        if not acquired:
            warn_msg = "⏳ <b>Trade in progress:</b> Please wait for your previous transaction to complete."
            if callback_query:
                await callback_query.message.reply_text(warn_msg, parse_mode=ParseMode.HTML)
            else:
                await update.message.reply_text(warn_msg, parse_mode=ParseMode.HTML)
            return

        pubkey = await asyncio.to_thread(WalletManager.get_public_key, user_id)
        balance = await asyncio.to_thread(WalletManager.get_sol_balance, pubkey)

        needed_sol = amount_sol + FEE_RESERVE_SOL
        if balance < needed_sol:
            err_msg = f"❌ Insufficient SOL balance ({balance:.4f} SOL available)."
            if callback_query:
                await callback_query.message.reply_text(err_msg)
            else:
                await update.message.reply_text(err_msg)
            return

        status_text = f"⏳ <i>Swapping {amount_sol:.4f} SOL ➡️ USDT via Jupiter...</i>"
        if callback_query:
            status_msg = await callback_query.message.reply_text(status_text, parse_mode=ParseMode.HTML)
        else:
            status_msg = await update.message.reply_text(status_text, parse_mode=ParseMode.HTML)

        keypair = WalletManager.get_keypair(user_id)
        if not keypair:
            await status_msg.edit_text("❌ Error loading wallet keys. Please check /wallet.")
            return
        success, sig_or_err, quote = await asyncio.to_thread(
            JupiterSwapEngine.swap_sol_to_usdt, keypair, amount_sol
        )

        if success:
            out_usdt = int(quote.get("outAmount", 0)) / 1_000_000.0 if quote else 0.0
            await status_msg.edit_text(
                "🎉 <b>SWAP SUCCESSFUL!</b>\n\n"
                f"💸 Swapped <code>{amount_sol:.4f} SOL</code>\n"
                f"💵 Received <code>~{out_usdt:.2f} USDT</code>\n\n"
                f"🔗 <a href='https://solscan.io/tx/{sig_or_err}'>View on Solscan</a>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⚡ Back to Swap Menu", callback_data="swap_menu")]])
            )
        else:
            await status_msg.edit_text(f"❌ Swap failed: {html.escape(str(sig_or_err))}")


async def execute_usdt_to_sol_action(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    amount_usdt: float,
    callback_query = None
):
    """Swaps USDT to SOL"""
    async with UserTradeLock(user_id) as acquired:
        if not acquired:
            warn_msg = "⏳ <b>Trade in progress:</b> Please wait for your previous transaction to complete."
            if callback_query:
                await callback_query.message.reply_text(warn_msg, parse_mode=ParseMode.HTML)
            else:
                await update.message.reply_text(warn_msg, parse_mode=ParseMode.HTML)
            return

        pubkey = await asyncio.to_thread(WalletManager.get_public_key, user_id)
        usdt_bal = await asyncio.to_thread(WalletManager.get_usdt_balance, pubkey)

        if usdt_bal < amount_usdt:
            err_msg = f"❌ Insufficient USDT balance ({usdt_bal:.2f} USDT available)."
            if callback_query:
                await callback_query.message.reply_text(err_msg)
            else:
                await update.message.reply_text(err_msg)
            return

        status_text = f"⏳ <i>Swapping {amount_usdt:.2f} USDT ➡️ SOL via Jupiter...</i>"
        if callback_query:
            status_msg = await callback_query.message.reply_text(status_text, parse_mode=ParseMode.HTML)
        else:
            status_msg = await update.message.reply_text(status_text, parse_mode=ParseMode.HTML)

        keypair = WalletManager.get_keypair(user_id)
        if not keypair:
            await status_msg.edit_text("❌ Error loading wallet keys. Please check /wallet.")
            return
        success, sig_or_err, quote = await asyncio.to_thread(
            JupiterSwapEngine.swap_usdt_to_sol, keypair, amount_usdt
        )

        if success:
            out_sol = int(quote.get("outAmount", 0)) / 1_000_000_000.0 if quote else 0.0
            await status_msg.edit_text(
                "🎉 <b>SWAP SUCCESSFUL!</b>\n\n"
                f"💵 Swapped <code>{amount_usdt:.2f} USDT</code>\n"
                f"💸 Received <code>~{out_sol:.4f} SOL</code>\n\n"
                f"🔗 <a href='https://solscan.io/tx/{sig_or_err}'>View on Solscan</a>",
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⚡ Back to Swap Menu", callback_data="swap_menu")]])
            )
        else:
            await status_msg.edit_text(f"❌ Swap failed: {html.escape(str(sig_or_err))}")


async def safe_answer(query: Any, text: Optional[str] = None, show_alert: bool = False):
    """Safely answers a callback query, silently suppressing expired/duplicate errors"""
    try:
        if text:
            await query.answer(text=text, show_alert=show_alert)
        else:
            await query.answer()
    except Exception as e:
        logger.debug(f"Callback answer note: {e}")


async def auto_hide_message(message: Any, delay: int = 60):
    """Automatically obscures sensitive credentials after a delay to prevent chat log exposure"""
    try:
        await asyncio.sleep(delay)
        await message.edit_text(
            "🔒 <b>Private key hidden automatically for security.</b>\n\n"
            "If you need to view it again, use /wallet in direct private chat.",
            parse_mode=ParseMode.HTML
        )
    except Exception:
        pass


# ----------------------------------------------------
# CALLBACK QUERY HANDLER
# ----------------------------------------------------
async def handle_callback_query(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Handles button clicks"""
    query = update.callback_query
    data = query.data
    user_id = update.effective_user.id

    # 1. Close
    if data == "close":
        await safe_answer(query)
        try:
            await query.message.delete()
        except Exception:
            pass
        return

    # 2. Navigation (private-chat guarded to prevent exposing personal wallet info in groups)
    is_private_chat = (update.effective_chat is not None and update.effective_chat.type == "private")
    if data in ("home_menu", "swap_menu", "wallet_menu", "refresh_balance", "positions_menu", "copy_menu", "ai_menu"):
        if not is_private_chat:
            await safe_answer(query, "🔒 Please open a direct private chat with the bot to view your wallet and settings.", show_alert=True)
            return

    if data == "home_menu":
        await safe_answer(query)
        text, markup = await format_main_menu(user_id)
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if data == "swap_menu":
        await safe_answer(query)
        text, markup = await format_swap_menu(user_id)
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if data == "wallet_menu":
        await safe_answer(query)
        await wallet_command(update, context)
        return

    if data == "refresh_balance":
        pubkey = await asyncio.to_thread(WalletManager.get_public_key, user_id)
        balance = await asyncio.to_thread(WalletManager.get_sol_balance, pubkey, True)
        await safe_answer(query, f"Balance: {balance:.4f} SOL", show_alert=True)
        text, markup = await format_main_menu(user_id)
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if data == "positions_menu":
        await safe_answer(query)
        text, markup = await format_positions_menu(user_id)
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True)
        return

    if data == "help_menu":
        await safe_answer(query)
        await help_command(update, context)
        return

    # 3. Copy Trading Callbacks
    if data == "copy_menu":
        await safe_answer(query)
        text, markup = format_copy_menu(user_id)
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if data == "toggle_copy_mode":
        s = SettingsManager.get_user_settings(user_id)
        new_mode = "MANUAL" if s.get("mode") == "COPY" else "COPY"
        if new_mode == "COPY" and not s.get("target_wallet"):
            await safe_answer(query, "Please set a Target Wallet first!", show_alert=True)
            USER_STATE_MACHINE.transition(user_id, UserInteractionState.SET_TARGET_WALLET)
            await query.message.reply_text("👤 <b>Set Target Wallet:</b>\nReply with the Solana wallet address you want to copy trade:", parse_mode=ParseMode.HTML)
            return
        SettingsManager.update_user_settings(user_id, {"mode": new_mode})
        await safe_answer(query, f"Copy Trading {'Activated!' if new_mode == 'COPY' else 'Paused.'}", show_alert=True)
        text, markup = format_copy_menu(user_id)
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if data == "toggle_copy_sells":
        await safe_answer(query)
        s = SettingsManager.get_user_settings(user_id)
        new_val = not s.get("copy_sells", True)
        SettingsManager.update_user_settings(user_id, {"copy_sells": new_val})
        text, markup = format_copy_menu(user_id)
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if data == "prompt_set_target_wallet":
        await safe_answer(query)
        USER_STATE_MACHINE.transition(user_id, UserInteractionState.SET_TARGET_WALLET)
        await query.message.reply_text("👤 <b>Set Target Wallet:</b>\nReply with the Solana wallet address you wish to copy trade:", parse_mode=ParseMode.HTML)
        return

    if data == "prompt_set_copy_amount":
        await safe_answer(query)
        USER_STATE_MACHINE.transition(user_id, UserInteractionState.SET_COPY_AMOUNT)
        await query.message.reply_text("💸 <b>Set Copy Buy Size:</b>\nReply with the SOL amount to spend per trade (e.g. <code>0.2</code>):", parse_mode=ParseMode.HTML)
        return

    if data == "prompt_copy_slippage":
        await safe_answer(query)
        USER_STATE_MACHINE.transition(user_id, UserInteractionState.SET_COPY_SLIPPAGE)
        await query.message.reply_text("⚡ <b>Set Slippage:</b>\nReply with your slippage tolerance percentage (e.g. <code>3.0</code>):", parse_mode=ParseMode.HTML)
        return

    # 4. Standalone AI Trading Callbacks (private chat only)
    if data == "ai_menu":
        await safe_answer(query)
        text, markup = await format_ai_menu(user_id)
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if data == "toggle_ai_mode":
        if not is_private_chat:
            await safe_answer(query, "🔒 AI Autopilot can only be configured in private chat.", show_alert=True)
            return
        s = SettingsManager.get_user_settings(user_id)
        new_mode = "MANUAL" if s.get("mode") == "AI" else "AI"
        SettingsManager.update_user_settings(user_id, {"mode": new_mode})
        await safe_answer(query, f"AI Autopilot {'Activated!' if new_mode == 'AI' else 'Paused.'}", show_alert=True)
        text, markup = await format_ai_menu(user_id)
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if data.startswith("set_ai_strat:"):
        if not is_private_chat:
            await safe_answer(query, "🔒 AI Autopilot can only be configured in private chat.", show_alert=True)
            return
        strat = data.split(":", 1)[1].strip().upper()
        if strat not in ("CONSERVATIVE", "BALANCED", "DEGEN"):
            await safe_answer(query, "Invalid strategy.", show_alert=True)
            return
        SettingsManager.update_user_settings(user_id, {"ai_strategy": strat})
        await safe_answer(query, f"Strategy set to {strat}!", show_alert=True)
        text, markup = await format_ai_menu(user_id)
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if data == "prompt_set_ai_amount":
        if not is_private_chat:
            await safe_answer(query, "🔒 AI Autopilot can only be configured in private chat.", show_alert=True)
            return
        await safe_answer(query)
        USER_STATE_MACHINE.transition(user_id, UserInteractionState.SET_AI_AMOUNT)
        await query.message.reply_text("💸 <b>Set AI Trade Size:</b>\nReply with the SOL amount per automated trade (e.g. <code>0.1</code>):", parse_mode=ParseMode.HTML)
        return

    if data == "prompt_set_ai_tpsl":
        if not is_private_chat:
            await safe_answer(query, "🔒 AI Autopilot can only be configured in private chat.", show_alert=True)
            return
        await safe_answer(query)
        USER_STATE_MACHINE.transition(user_id, UserInteractionState.SET_AI_TPSL)
        await query.message.reply_text("📈 <b>Set Take Profit &amp; Stop Loss:</b>\nReply with <code>&lt;take_profit_pct&gt; &lt;stop_loss_pct&gt;</code> (e.g. <code>40 15</code>):", parse_mode=ParseMode.HTML)
        return

    # 5. Import Wallet Prompt Callback
    if data == "import_wallet_prompt":
        if update.effective_chat.type != "private":
            await safe_answer(query, "⚠️ Security Alert: Wallet import can only be accessed in private chat with the bot.", show_alert=True)
            return
        await safe_answer(query)
        USER_STATE_MACHINE.transition(user_id, UserInteractionState.IMPORT_WALLET)
        prompt_text = (
            "📥 <b>IMPORT EXISTING WALLET</b>\n\n"
            "Reply with your Phantom or Solflare <b>Base58 Private Key</b> (or JSON byte array):\n\n"
            "🔒 <b>Security Notice:</b>\n"
            "• Your key is encrypted with AES-256 Fernet immediately upon receipt.\n"
            "• The bot will automatically delete your message from Telegram.\n"
            "• Type /cancel anytime to abort."
        )
        await query.message.reply_text(prompt_text, parse_mode=ParseMode.HTML)
        return

    # 3. Swap SOL -> USDT sub-menu
    if data == "swap_sol_to_usdt_menu":
        if not is_private_chat:
            await safe_answer(query, "🔒 Swaps menu is only available in private chat.", show_alert=True)
            return
        await safe_answer(query)
        pubkey = await asyncio.to_thread(WalletManager.get_public_key, user_id)
        sol_bal = await asyncio.to_thread(WalletManager.get_sol_balance, pubkey)
        text = (
            "🔄 <b>Swap SOL ➡️ USDT</b>\n\n"
            f"💰 Available: <code>{sol_bal:.4f} SOL</code>\n\n"
            "Select amount to swap:"
        )
        markup = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("0.1 SOL", callback_data="do_swap_sol_usdt:0.1"),
                InlineKeyboardButton("0.25 SOL", callback_data="do_swap_sol_usdt:0.25"),
                InlineKeyboardButton("0.5 SOL", callback_data="do_swap_sol_usdt:0.5"),
            ],
            [
                InlineKeyboardButton("1.0 SOL", callback_data="do_swap_sol_usdt:1.0"),
                InlineKeyboardButton("✏️ Custom Amount", callback_data="prompt_custom_sol_usdt"),
            ],
            [
                InlineKeyboardButton("🔙 Back", callback_data="swap_menu"),
            ]
        ])
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    # 4. Swap USDT -> SOL sub-menu
    if data == "swap_usdt_to_sol_menu":
        if not is_private_chat:
            await safe_answer(query, "🔒 Swaps menu is only available in private chat.", show_alert=True)
            return
        await safe_answer(query)
        pubkey = await asyncio.to_thread(WalletManager.get_public_key, user_id)
        usdt_bal = await asyncio.to_thread(WalletManager.get_usdt_balance, pubkey)
        text = (
            "🔄 <b>Swap USDT ➡️ SOL</b>\n\n"
            f"💵 Available: <code>{usdt_bal:.2f} USDT</code>\n\n"
            "Select amount to swap:"
        )
        markup = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("25%", callback_data="do_swap_usdt_sol:25pct"),
                InlineKeyboardButton("50%", callback_data="do_swap_usdt_sol:50pct"),
                InlineKeyboardButton("100%", callback_data="do_swap_usdt_sol:100pct"),
            ],
            [
                InlineKeyboardButton("✏️ Custom USDT", callback_data="prompt_custom_usdt_sol"),
            ],
            [
                InlineKeyboardButton("🔙 Back", callback_data="swap_menu"),
            ]
        ])
        await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    # Execute quick SOL -> USDT
    if data.startswith("do_swap_sol_usdt:"):
        await safe_answer(query)
        try:
            amt = float(data.split(":", 1)[1])
            if math.isnan(amt) or math.isinf(amt) or amt <= 0.0 or amt > 10_000.0:
                raise ValueError()
        except Exception:
            await query.message.reply_text("❌ Invalid swap amount.", parse_mode=ParseMode.HTML)
            return
        await execute_sol_to_usdt_action(update, context, user_id, amt, callback_query=query)
        return

    # Execute quick USDT -> SOL
    if data.startswith("do_swap_usdt_sol:"):
        code = data.split(":", 1)[1]
        pubkey = await asyncio.to_thread(WalletManager.get_public_key, user_id)
        usdt_bal = await asyncio.to_thread(WalletManager.get_usdt_balance, pubkey)
        if code == "25pct":
            amt = usdt_bal * 0.25
        elif code == "50pct":
            amt = usdt_bal * 0.5
        elif code == "100pct":
            amt = usdt_bal
        else:
            try:
                amt = float(code)
                if math.isnan(amt) or math.isinf(amt) or amt <= 0.0 or amt > 1_000_000.0:
                    raise ValueError()
            except Exception:
                await safe_answer(query, "Invalid USDT amount.", show_alert=True)
                return

        if amt <= 0:
            await safe_answer(query, "USDT balance is 0.", show_alert=True)
            return

        await safe_answer(query)
        await execute_usdt_to_sol_action(update, context, user_id, amt, callback_query=query)
        return

    if data == "prompt_custom_sol_usdt":
        await safe_answer(query)
        USER_STATE_MACHINE.transition(user_id, UserInteractionState.CUSTOM_SOL_TO_USDT)
        await query.message.reply_text("✏️ Reply with the amount of SOL to swap to USDT (e.g. <code>0.45</code>):", parse_mode=ParseMode.HTML)
        return

    if data == "prompt_custom_usdt_sol":
        await safe_answer(query)
        USER_STATE_MACHINE.transition(user_id, UserInteractionState.CUSTOM_USDT_TO_SOL)
        await query.message.reply_text("✏️ Reply with the amount of USDT to swap to SOL (e.g. <code>25.0</code>):", parse_mode=ParseMode.HTML)
        return

    # 5. Export Private Key
    if data == "export_pk_confirm":
        if update.effective_chat.type != "private":
            await safe_answer(query, "⚠️ Security Alert: Private keys can only be revealed in direct private chat with the bot.", show_alert=True)
            return
        await safe_answer(query)

        warning_text = (
            "⚠️ <b>CRITICAL SECURITY WARNING</b>\n\n"
            "Never share your private key with anyone!\n"
            "Anyone who gains access to this key will have complete control over all funds in this wallet.\n\n"
            "Are you sure you want to reveal your Phantom-compatible private key?"
        )
        markup = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ Yes, Reveal Key", callback_data="reveal_pk_now"),
                InlineKeyboardButton("❌ Cancel", callback_data="wallet_menu"),
            ]
        ])
        await query.edit_message_text(warning_text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if data == "reveal_pk_now":
        if update.effective_chat.type != "private":
            await safe_answer(query, "⚠️ Security Alert: Private keys can only be revealed in direct private chat with the bot.", show_alert=True)
            return
        await safe_answer(query)
        b58_key = await asyncio.to_thread(WalletManager.export_private_key_b58, user_id)
        if not b58_key:
            await query.edit_message_text("❌ No wallet found. Use /wallet to initialize one.", parse_mode=ParseMode.HTML)
            return
        reveal_text = (
            "🔑 <b>Your Phantom / Solflare Import Key:</b>\n\n"
            f"<code>{b58_key}</code> <i>(tap to copy)</i>\n\n"
            "<b>How to Import into Phantom:</b>\n"
            "1. Open Phantom app/extension\n"
            "2. Click Menu → <b>Add / Connect Wallet</b>\n"
            "3. Select <b>Import Private Key</b>\n"
            "4. Paste the key above and confirm.\n\n"
            "⚠️ <i>For your protection, this message will automatically hide in 60 seconds.</i>"
        )
        markup = InlineKeyboardMarkup([[InlineKeyboardButton("🔒 Hide / Back to Wallet", callback_data="wallet_menu")]])
        sent_msg = await query.edit_message_text(reveal_text, parse_mode=ParseMode.HTML, reply_markup=markup)
        _track_task(auto_hide_message(sent_msg, 60))
        return

    # 6. Withdraw Prompt
    if data == "withdraw_prompt":
        if update.effective_chat.type != "private":
            await safe_answer(query, "⚠️ Withdrawals can only be initiated in private chat.", show_alert=True)
            return
        await safe_answer(query)
        USER_STATE_MACHINE.transition(user_id, UserInteractionState.WITHDRAW)
        await query.message.reply_text(
            "💸 <b>Withdraw SOL</b>\n\n"
            "Please reply with your destination Solana address and amount:\n"
            "Example:\n"
            "<code>&lt;YOUR_PHANTOM_ADDRESS&gt; all</code>\n"
            "or\n"
            "<code>&lt;YOUR_PHANTOM_ADDRESS&gt; 0.5</code>",
            parse_mode=ParseMode.HTML
        )
        return

    # 7. Reset Wallet
    if data == "reset_wallet_prompt":
        if update.effective_chat.type != "private":
            await safe_answer(query, "⚠️ Wallet reset can only be performed in direct private chat.", show_alert=True)
            return
        await safe_answer(query)
        reset_text = (
            "⚠️ <b>RESET WALLET:</b>\n"
            "Generating a new wallet will overwrite your current active key.\n"
            "Ensure you have exported your private key before resetting!"
        )
        markup = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("💥 Yes, Generate New Wallet", callback_data="do_reset_wallet"),
                InlineKeyboardButton("❌ Cancel", callback_data="wallet_menu"),
            ]
        ])
        await query.edit_message_text(reset_text, parse_mode=ParseMode.HTML, reply_markup=markup)
        return

    if data == "do_reset_wallet":
        if update.effective_chat.type != "private":
            await safe_answer(query, "⚠️ Wallet reset can only be performed in direct private chat.", show_alert=True)
            return
        new_pub = await asyncio.to_thread(WalletManager.reset_wallet, user_id)
        await safe_answer(query, "New wallet generated!", show_alert=True)
        await wallet_command(update, context)
        return

    # 8. Token Refresh
    if data.startswith("refresh:"):
        await safe_answer(query)
        mint = data.split(":", 1)[1]
        if not MarketSniffer.is_valid_solana_address(mint):
            await query.message.reply_text("❌ Invalid token address.", parse_mode=ParseMode.HTML)
            return
        report = await asyncio.to_thread(MarketSniffer.sniff, mint)
        if is_private_chat:
            pubkey = await asyncio.to_thread(WalletManager.get_public_key, user_id)
            sol_bal = await asyncio.to_thread(WalletManager.get_sol_balance, pubkey)
            token_bal, _ = await asyncio.to_thread(WalletManager.get_token_balance, pubkey, mint)
        else:
            sol_bal = 0.0
            token_bal = 0.0

        msg_text = format_audit_message(report, sol_bal, token_bal, show_balances=is_private_chat)
        markup = build_audit_markup(mint, report["market"]["pair_url"], has_token_balance=(is_private_chat and token_bal > 0))
        await query.edit_message_text(msg_text, parse_mode=ParseMode.HTML, reply_markup=markup, disable_web_page_preview=True)
        return

    # 8.5 AI Scan Callback
    if data.startswith("ai_scan:"):
        await safe_answer(query)
        mint = data.split(":", 1)[1]
        if not MarketSniffer.is_valid_solana_address(mint):
            await query.message.reply_text("❌ Invalid token address.", parse_mode=ParseMode.HTML)
            return
        settings = SettingsManager.get_user_settings(user_id)
        strategy = settings.get("ai_strategy", "BALANCED")
        eval_res = await asyncio.to_thread(AITradingEngine.evaluate_token, mint, strategy=strategy)
        decision = eval_res.get("decision", "SKIP")
        confidence = eval_res.get("confidence", 0.0) * 100
        reason = eval_res.get("reason", "N/A")
        badge = "🟢 BUY RECOMMENDED" if decision == "BUY" else "🔴 PASS / CAUTION"
        ai_text = (
            f"⚡ <b>TOKEN PATTERN & SAFETY ANALYSIS ({html.escape(str(strategy))})</b>\n\n"
            f"🪙 <b>Token:</b> <code>{mint}</code>\n"
            f"🎯 <b>Recommendation:</b> <b>{badge}</b>\n"
            f"📊 <b>Confidence:</b> <code>{confidence:.0f}%</code>\n"
            f"💬 <b>Reasoning:</b> <i>{html.escape(reason)}</i>"
        )
        await query.message.reply_text(ai_text, parse_mode=ParseMode.HTML)
        return

    # 9. Custom Buy
    if data.startswith("custom_buy:"):
        await safe_answer(query)
        mint = data.split(":", 1)[1]
        if not MarketSniffer.is_valid_solana_address(mint):
            await query.message.reply_text("❌ Invalid token address.", parse_mode=ParseMode.HTML)
            return
        USER_STATE_MACHINE.transition(user_id, UserInteractionState.CUSTOM_BUY, mint=mint)
        await query.message.reply_text("✏️ <b>Custom Buy:</b> Reply with the amount of SOL to spend (e.g. <code>0.35</code>):", parse_mode=ParseMode.HTML)
        return

    # 10. Buy Execution
    if data.startswith("buy:"):
        await safe_answer(query)
        try:
            _, mint, amount_str = data.split(":", 2)
            if not MarketSniffer.is_valid_solana_address(mint):
                raise ValueError()
            amount = float(amount_str)
            if math.isnan(amount) or math.isinf(amount) or amount <= 0.0 or amount > 1000.0:
                raise ValueError()
        except Exception:
            await query.message.reply_text("❌ Invalid buy parameters.", parse_mode=ParseMode.HTML)
            return
        await execute_buy_action(update, context, user_id, mint, amount, callback_query=query)
        return

    # 11. Sell Execution
    if data.startswith("sell:"):
        await safe_answer(query)
        try:
            _, mint, pct_str = data.split(":", 2)
            if not MarketSniffer.is_valid_solana_address(mint):
                raise ValueError()
            pct = float(pct_str)
            if math.isnan(pct) or math.isinf(pct) or pct <= 0.0 or pct > 100.0:
                raise ValueError()
        except Exception:
            await query.message.reply_text("❌ Invalid sell percentage.", parse_mode=ParseMode.HTML)
            return

        async with UserTradeLock(user_id) as acquired:
            if not acquired:
                await query.message.reply_text("⏳ <b>Trade in progress:</b> Please wait for your previous transaction to complete.", parse_mode=ParseMode.HTML)
                return

            status_msg = await query.message.reply_text(
                f"⏳ <b>Executing Sell Order ({pct:.0f}%)...</b>\n"
                "🛡️ <i>Routing via Jupiter Aggregator back to native SOL...</i>",
                parse_mode=ParseMode.HTML
            )

            keypair = await asyncio.to_thread(WalletManager.get_keypair, user_id)
            if not keypair:
                await status_msg.edit_text("❌ Error loading wallet keys. Please check /wallet.")
                return
            u_cfg = SettingsManager.get_user_settings(user_id)
            user_slippage = int(u_cfg.get("slippage_bps", DEFAULT_SLIPPAGE_BPS))
            success, sig_or_err, quote = await asyncio.to_thread(
                JupiterSwapEngine.execute_sell, keypair, mint, percentage=pct, slippage_bps=user_slippage
            )

            if success:
                if pct >= 100:
                    try:
                        u_settings = SettingsManager.get_user_settings(user_id)
                        e_prices = u_settings.get("entry_prices", {})
                        if mint in e_prices:
                            del e_prices[mint]
                            SettingsManager.update_user_settings(user_id, {"entry_prices": e_prices})
                    except Exception:
                        pass

                out_sol = int(quote.get("outAmount", 0)) / 1_000_000_000.0 if quote else 0.0
                await status_msg.edit_text(
                    "🎉 <b>SELL SUCCESSFUL!</b>\n\n"
                    f"💰 <b>Received:</b> <code>~{out_sol:.4f} SOL</code>\n"
                    f"🔗 <a href='https://solscan.io/tx/{sig_or_err}'>View on Solscan</a>",
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
            else:
                await status_msg.edit_text(f"❌ <b>Sell Failed:</b>\n\n<i>{html.escape(str(sig_or_err))}</i>", parse_mode=ParseMode.HTML)
        return

    # 12. ALPHA WALLET CALLBACKS (Admin only)
    if data.startswith("alpha_"):
        global ACTIVE_ADMIN_ID
        if not ACTIVE_ADMIN_ID or user_id != ACTIVE_ADMIN_ID:
            await safe_answer(query, "⛔ Unauthorized admin access.", show_alert=True)
            return

        if data == "alpha_refresh":
            await safe_answer(query)
            await alpha_command(update, context)
            return

        if data == "alpha_export_pk":
            if update.effective_chat.type != "private":
                await safe_answer(query, "⚠️ Admin actions are only available in direct private chat with the bot.", show_alert=True)
                return
            await safe_answer(query)
            alpha_data = await asyncio.to_thread(WalletManager.get_or_create_alpha_wallet)
            pk = alpha_data["private_key_b58"]
            text = (
                "👑 <b>Alpha Wallet Private Key (Phantom Import):</b>\n\n"
                f"<code>{pk}</code> <i>(tap to copy)</i>\n\n"
                "⚠️ <i>Keep this secret! Import into Phantom to access accumulated fees anytime.\n"
                "For your security, this message will automatically hide in 60 seconds.</i>"
            )
            markup = InlineKeyboardMarkup([[InlineKeyboardButton("Back to Alpha", callback_data="alpha_refresh")]])
            sent_msg = await query.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=markup)
            _track_task(auto_hide_message(sent_msg, 60))
            return

        if data == "alpha_withdraw_prompt":
            if update.effective_chat.type != "private":
                await safe_answer(query, "⚠️ Admin actions are only available in direct private chat with the bot.", show_alert=True)
                return
            await safe_answer(query)
            USER_STATE_MACHINE.transition(user_id, UserInteractionState.ALPHA_WITHDRAW)
            await query.message.reply_text(
                "💸 <b>Withdraw Alpha Earnings</b>\n\n"
                "Reply with your personal Solana address:\n"
                "<code>&lt;YOUR_PHANTOM_ADDRESS&gt; all</code>",
                parse_mode=ParseMode.HTML
            )
            return


async def background_trader_worker(application: Application):
    """
    Continuous background loop that monitors:
    1. Active copy-trading target wallets on-chain (sub-3s polling)
    2. Active AI positions for Take Profit / Stop Loss thresholds
    """
    logger.info("🚀 Background Copy Trading & AI Autopilot worker loop started.")
    initialized_targets = set()
    ai_last_scan: Dict[int, float] = {}

    while application.running:
        try:
            # --- 1. COPY TRADING MONITOR ---
            active_copy = SettingsManager.get_active_copy_traders()
            current_targets = {s.get("target_wallet", "").strip() for _, s in active_copy if s.get("target_wallet")}
            initialized_targets.intersection_update(current_targets)
            for user_id, settings in active_copy:
                if not application.running:
                    break
                target = settings.get("target_wallet", "").strip()
                if not target:
                    continue

                last_sig = settings.get("last_seen_sig", "")

                # If target was never initialized, record current head signature without trading
                if target not in initialized_targets and not last_sig:
                    try:
                        latest_sig = await asyncio.to_thread(CopyTradingEngine.get_latest_signature, target)
                        if latest_sig:
                            SettingsManager.update_user_settings(user_id, {"last_seen_sig": latest_sig})
                        initialized_targets.add(target)
                    except Exception as e:
                        logger.warning(f"Failed to initialize copy target {target}: {e}")
                    continue

                initialized_targets.add(target)

                # Fetch any new swaps since last_seen_sig
                try:
                    new_swaps = await asyncio.to_thread(
                        CopyTradingEngine.get_recent_swaps,
                        target,
                        last_seen_sig=last_sig,
                        user_id=user_id,
                    )
                except Exception as e:
                    logger.warning(f"Error querying swaps for target {target}: {e}")
                    new_swaps = []

                if new_swaps:
                    for sig, swap_info in new_swaps:
                        SettingsManager.update_user_settings(user_id, {"last_seen_sig": sig})

                        async with UserTradeLock(user_id) as acquired:
                            if not acquired:
                                logger.warning(f"Skipping copy trade for user {user_id}: trade already in progress")
                                continue
                            trade_res = await asyncio.to_thread(CopyTradingEngine.execute_mirrored_trade, user_id, swap_info, settings)
                        if trade_res:
                            action = trade_res.get("action", "SWAP")
                            mint = trade_res.get("mint", "")

                            if trade_res.get("success"):
                                tx_sig = trade_res.get("sig", "")
                                amt_info = f"<code>{trade_res.get('amount_sol', '')} SOL</code>" if action == "BUY" else f"<code>{trade_res.get('sell_pct', 100.0):.0f}%</code>"
                                alert_msg = (
                                    "🎯 <b>COPY TRADE EXECUTED!</b>\n\n"
                                    f"👤 <b>Target Wallet:</b> <code>{target[:6]}...{target[-4:]}</code>\n"
                                    f"⚡ <b>Action:</b> <b>{action}</b> {amt_info}\n"
                                    f"🪙 <b>Token:</b> <code>{mint}</code>\n"
                                    f"🔗 <a href='https://solscan.io/tx/{tx_sig}'>View on Solscan</a>"
                                )
                                try:
                                    await application.bot.send_message(
                                        chat_id=user_id,
                                        text=alert_msg,
                                        parse_mode=ParseMode.HTML,
                                        disable_web_page_preview=True
                                    )
                                except Exception as err:
                                    logger.error(f"Failed to send copy alert to {user_id}: {err}")
                            else:
                                err = trade_res.get("error", "Unknown error")
                                alert_msg = (
                                    "⚠️ <b>Copy Trade Skipped / Failed:</b>\n\n"
                                    f"👤 <b>Target:</b> <code>{target[:6]}...{target[-4:]}</code>\n"
                                    f"⚡ <b>Attempted:</b> {action} <code>{mint}</code>\n"
                                    f"❌ <b>Reason:</b> <i>{html.escape(str(err))}</i>"
                                )
                                try:
                                    await application.bot.send_message(
                                        chat_id=user_id,
                                        text=alert_msg,
                                        parse_mode=ParseMode.HTML
                                    )
                                except Exception:
                                    pass

            # --- 2. STANDALONE AI AUTOPILOT MONITOR ---
            active_ai = SettingsManager.get_active_ai_traders()
            now_ts = time.time()
            for user_id, settings in active_ai:
                if not application.running:
                    break
                # Throttle AI scan cycles to once every 30s per user to respect public API rate limits
                last_ai_ts = ai_last_scan.get(user_id, 0.0)
                if (now_ts - last_ai_ts) < 30.0:
                    continue
                ai_last_scan[user_id] = now_ts

                # 2a. Check open positions for TP/SL exits
                entry_prices = settings.get("entry_prices") or {}
                if entry_prices:
                    tp_pct = float(settings.get("ai_take_profit_pct", 30.0))
                    sl_pct = float(settings.get("ai_stop_loss_pct", 15.0))
                    async with UserTradeLock(user_id) as acquired:
                        if acquired:
                            exits = await asyncio.to_thread(
                                AITradingEngine.check_position_exits,
                                user_id,
                                entry_prices,
                                tp_pct,
                                sl_pct,
                            )
                            for ex in exits:
                                if ex.get("success"):
                                    e_prices = dict(SettingsManager.get_user_settings(user_id).get("entry_prices", {}))
                                    e_prices.pop(ex.get("mint"), None)
                                    SettingsManager.update_user_settings(user_id, {"entry_prices": e_prices})
                                    try:
                                        await application.bot.send_message(
                                            chat_id=user_id,
                                            text=(
                                                f"🤖 <b>AI AUTOPILOT {html.escape(str(ex.get('action', 'EXIT')))}!</b>\n\n"
                                                f"🪙 <b>Token:</b> ${html.escape(str(ex.get('symbol', 'TOKEN')))} (<code>{ex.get('mint')}</code>)\n"
                                                f"🔗 <a href='https://solscan.io/tx/{ex.get('sig', '')}'>View on Solscan</a>"
                                            ),
                                            parse_mode=ParseMode.HTML,
                                            disable_web_page_preview=True,
                                        )
                                    except Exception:
                                        pass

                # 2b. Scan for a new candidate if user has sufficient SOL balance
                pubkey = await asyncio.to_thread(WalletManager.get_public_key, user_id)
                if not pubkey:
                    continue
                trade_amt = float(settings.get("ai_trade_amount_sol", 0.1))
                sol_bal = await asyncio.to_thread(WalletManager.get_sol_balance, pubkey)
                if sol_bal < (trade_amt + FEE_RESERVE_SOL):
                    continue

                positions = await asyncio.to_thread(WalletManager.get_all_positions, pubkey)
                held_mints = [p["mint"] for p in positions if p.get("ui_amount", 0.0) > 0.0001]
                strategy = settings.get("ai_strategy", "BALANCED")
                candidate = await asyncio.to_thread(
                    AITradingEngine.scan_and_select_trade_candidate,
                    strategy=strategy,
                    user_positions=held_mints,
                )
                if candidate:
                    cand_mint = candidate["mint"]
                    async with UserTradeLock(user_id) as acquired:
                        if not acquired:
                            continue
                        kp = await asyncio.to_thread(WalletManager.get_keypair, user_id)
                        if not kp:
                            continue
                        user_slip = int(settings.get("slippage_bps", DEFAULT_SLIPPAGE_BPS))
                        ok_buy, sig_or_err, _ = await asyncio.to_thread(
                            JupiterSwapEngine.execute_buy, kp, cand_mint, trade_amt, slippage_bps=user_slip
                        )
                        if ok_buy:
                            price_usd = float((candidate.get("market") or {}).get("price_usd") or 0.0)
                            if price_usd > 0:
                                e_prices = dict(SettingsManager.get_user_settings(user_id).get("entry_prices", {}))
                                e_prices[cand_mint] = price_usd
                                SettingsManager.update_user_settings(user_id, {"entry_prices": e_prices})
                            try:
                                sym = html.escape(str((candidate.get("market") or {}).get("symbol", "TOKEN")))
                                await application.bot.send_message(
                                    chat_id=user_id,
                                    text=(
                                        f"🤖 <b>AI AUTOPILOT BUY EXECUTED!</b>\n\n"
                                        f"🪙 <b>Token:</b> ${sym} (<code>{cand_mint}</code>)\n"
                                        f"💸 <b>Spent:</b> <code>{trade_amt:.4f} SOL</code>\n"
                                        f"💬 <b>Reason:</b> <i>{html.escape(str(candidate.get('reason', '')))}</i>\n"
                                        f"🔗 <a href='https://solscan.io/tx/{sig_or_err}'>View on Solscan</a>"
                                    ),
                                    parse_mode=ParseMode.HTML,
                                    disable_web_page_preview=True,
                                )
                            except Exception:
                                pass

        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"Error in background trader worker: {e}", exc_info=True)

        try:
            await asyncio.sleep(2.5)
        except asyncio.CancelledError:
            break


BACKGROUND_WORKER_TASK = None


async def supervised_background_worker(application: Application):
    """Supervises the background trader worker and auto-restarts on unexpected crashes"""
    while application.running:
        try:
            await background_trader_worker(application)
        except asyncio.CancelledError:
            logger.info("Background trader worker cancelled.")
            break
        except Exception as e:
            if not application.running:
                break
            logger.critical(f"Fatal crash in background_trader_worker, restarting in 5s: {e}", exc_info=True)
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                break


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    """Global error handler"""
    logger.error("Exception handling update:", exc_info=context.error)


async def post_init(application: Application):
    """Executed once bot authenticates with Telegram"""
    global BACKGROUND_WORKER_TASK
    me = application.bot
    print(f"✅ Market Sniffer Bot is live! Logged in as: {me.first_name} (@{me.username})")
    BACKGROUND_WORKER_TASK = asyncio.create_task(supervised_background_worker(application))
    # Start the Multi-Agent AI Orchestrator HTTP Webhook server (if enabled)
    await start_orchestrator_http_server(application)


async def post_shutdown(application: Application):
    """Cleanly cancels and awaits background tasks on shutdown"""
    global BACKGROUND_WORKER_TASK
    await stop_orchestrator_http_server()
    if BACKGROUND_WORKER_TASK and not BACKGROUND_WORKER_TASK.done():
        BACKGROUND_WORKER_TASK.cancel()
        try:
            await BACKGROUND_WORKER_TASK
        except (asyncio.CancelledError, Exception):
            pass


def main():
    if not BOT_TOKEN:
        print("\n" + "=" * 60)
        print("❌ ERROR: BOT_TOKEN is not configured for Market Sniffer!")
        print(f"Please edit {BASE_DIR / '.env'} and set:")
        print("BOT_TOKEN=your_telegram_bot_token_here")
        print("=" * 60 + "\n")
        sys.exit(1)

    print("🚀 Initializing Market Sniffer Bot...")
    request = HTTPXRequest(
        connection_pool_size=16,
        connect_timeout=30.0,
        read_timeout=60.0,
        write_timeout=30.0,
        pool_timeout=30.0,
    )
    get_updates_request = HTTPXRequest(
        connection_pool_size=8,
        connect_timeout=15.0,
        read_timeout=35.0,
        write_timeout=15.0,
        pool_timeout=20.0,
    )
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .request(request)
        .get_updates_request(get_updates_request)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    # Handlers
    app.add_handler(CommandHandler("start", start_command))
    app.add_handler(CommandHandler("menu", start_command))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("wallet", wallet_command))
    app.add_handler(CommandHandler("swap", swap_command))
    app.add_handler(CommandHandler("positions", positions_command))
    app.add_handler(CommandHandler("copy", copy_command))
    app.add_handler(CommandHandler("ai", ai_command))
    app.add_handler(CommandHandler("import", import_command))
    app.add_handler(CommandHandler("cancel", cancel_command))
    app.add_handler(CommandHandler("alpha", alpha_command))

    # Multi-Agent AI Orchestrator Trigger Command Handlers
    app.add_handler(CommandHandler("signal", orchestrator_command_handler))
    app.add_handler(CommandHandler("execute", orchestrator_command_handler))
    app.add_handler(CommandHandler("trade", orchestrator_command_handler))
    app.add_handler(CommandHandler("agent_trade", orchestrator_command_handler))

    # Text message handler
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    # Callback query handler
    app.add_handler(CallbackQueryHandler(handle_callback_query))

    # Error handler
    app.add_error_handler(error_handler)

    print("📡 Connecting Market Sniffer to Telegram...")
    app.run_polling(
        drop_pending_updates=False,
        bootstrap_retries=-1,
        timeout=20,
        poll_interval=0.5,
    )


if __name__ == "__main__":
    main()
