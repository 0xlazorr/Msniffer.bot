import os
import json
import time
import shutil
import fcntl
import threading
import requests
from collections import deque
from enum import Enum
from typing import Optional, Dict, Any, List, Tuple
from solders.keypair import Keypair
from solders.pubkey import Pubkey

from config import (
    SETTINGS_PATH,
    RPC_ENDPOINT,
    DEFAULT_SLIPPAGE_BPS,
    SOL_MINT,
    USDT_MINT,
    USDC_MINT,
    FEE_RESERVE_SOL,
)
from wallet_manager import WalletManager
from jupiter_swap import JupiterSwapEngine


class TradingMode(str, Enum):
    """Explicit finite state machine for user trading modes."""
    MANUAL = "MANUAL"
    COPY = "COPY"
    AI = "AI"


VALID_TRADING_MODES = {m.value for m in TradingMode}


class SettingsManager:
    """Manages encrypted user modes and settings (Copy Trading & AI Autopilot) atomically"""
    _lock = threading.RLock()

    @classmethod
    def _load_all(cls) -> Dict[str, dict]:
        if not SETTINGS_PATH.exists():
            return {}
        try:
            cipher = WalletManager._get_cipher()
            enc = SETTINGS_PATH.read_bytes()
            if not enc:
                return {}
            dec = cipher.decrypt(enc)
            return json.loads(dec.decode("utf-8"))
        except Exception as e:
            backup_corrupt = SETTINGS_PATH.with_suffix(f".corrupt_{int(time.time())}.bak")
            try:
                shutil.copy2(SETTINGS_PATH, backup_corrupt)
                os.chmod(backup_corrupt, 0o600)
                print(f"CRITICAL: Settings decrypt error: {e}. Preserved backup at {backup_corrupt}")
            except Exception:
                pass
            raise RuntimeError(f"Failed to decrypt settings file! Existing file preserved: {e}")

    @classmethod
    def _save_all(cls, data: Dict[str, dict]):
        with cls._lock:
            cipher = WalletManager._get_cipher()
            raw = json.dumps(data, indent=2).encode("utf-8")
            enc = cipher.encrypt(raw)

            # Preserve previous backup before overwriting
            if SETTINGS_PATH.exists():
                try:
                    bak_path = SETTINGS_PATH.with_suffix(".bak")
                    shutil.copy2(SETTINGS_PATH, bak_path)
                    os.chmod(bak_path, 0o600)
                except Exception:
                    pass

            WalletManager._write_secure_atomic(SETTINGS_PATH, enc)

    @classmethod
    def get_user_settings(cls, user_id: int) -> dict:
        uid = str(user_id)
        try:
            all_data = cls._load_all()
        except Exception as e:
            print(f"Error loading settings: {e}")
            all_data = {}
        default_settings = {
            "mode": "MANUAL",  # "MANUAL", "COPY", "AI"
            "target_wallet": "",
            "copy_buy_amount_sol": 0.1,
            "copy_sells": True,
            "slippage_bps": DEFAULT_SLIPPAGE_BPS,
            "ai_strategy": "BALANCED",  # "CONSERVATIVE", "BALANCED", "DEGEN"
            "ai_trade_amount_sol": 0.1,
            "ai_take_profit_pct": 30.0,
            "ai_stop_loss_pct": 15.0,
            "entry_prices": {},
            "last_seen_sig": "",
            "processed_sigs": [],
        }
        user_settings = all_data.get(uid, {})
        # Merge defaults
        for k, v in default_settings.items():
            if k not in user_settings:
                user_settings[k] = v
        return user_settings

    @classmethod
    def update_user_settings(cls, user_id: int, updates: dict):
        uid = str(user_id)
        with cls._lock:
            all_data = cls._load_all()
            current = cls._default_settings()
            current.update(all_data.get(uid, {}))
            if "mode" in updates:
                mode_val = updates["mode"].value if isinstance(updates["mode"], TradingMode) else str(updates["mode"]).upper()
                if mode_val not in VALID_TRADING_MODES:
                    raise ValueError(f"Invalid trading mode: {updates['mode']!r}")
                updates = {**updates, "mode": mode_val}
            current.update(updates)
            # Limit processed_sigs to last 50 to prevent file bloat
            if len(current.get("processed_sigs", [])) > 50:
                current["processed_sigs"] = current["processed_sigs"][-50:]
            all_data[uid] = current
            cls._save_all(all_data)

    @staticmethod
    def _default_settings() -> dict:
        return {
            "mode": TradingMode.MANUAL.value,
            "target_wallet": "",
            "copy_buy_amount_sol": 0.1,
            "copy_sells": True,
            "slippage_bps": DEFAULT_SLIPPAGE_BPS,
            "ai_strategy": "BALANCED",
            "ai_trade_amount_sol": 0.1,
            "ai_take_profit_pct": 30.0,
            "ai_stop_loss_pct": 15.0,
            "entry_prices": {},
            "last_seen_sig": "",
            "processed_sigs": [],
        }

    @classmethod
    def get_active_copy_traders(cls) -> List[Tuple[int, dict]]:
        """Returns list of (user_id, settings) where mode == 'COPY' and target_wallet is set"""
        try:
            all_data = cls._load_all()
        except Exception:
            return []
        active = []
        for uid_str, s in all_data.items():
            if not isinstance(s, dict) or not str(uid_str).lstrip("-").isdigit():
                continue
            if s.get("mode") == "COPY" and s.get("target_wallet"):
                active.append((int(uid_str), s))
        return active

    @classmethod
    def get_active_ai_traders(cls) -> List[Tuple[int, dict]]:
        """Returns list of (user_id, settings) where mode == 'AI' for standalone AI Autopilot."""
        try:
            all_data = cls._load_all()
        except Exception:
            return []
        active = []
        for uid_str, s in all_data.items():
            if not isinstance(s, dict) or not str(uid_str).lstrip("-").isdigit():
                continue
            if s.get("mode") == "AI":
                active.append((int(uid_str), s))
        return active


class CopyTradingEngine:
    """Detects on-chain swaps for target wallets and mirrors orders with strict FIFO deduplication"""

    # FIFO cache of recent signatures to prevent duplicate trade executions
    _seen_signatures_set = set()
    _seen_signatures_order = deque(maxlen=600)
    _lock = threading.RLock()

    @classmethod
    def parse_target_swap(cls, target_wallet: str, tx_data: dict) -> Optional[dict]:
        """
        Analyzes preTokenBalances vs postTokenBalances for the target_wallet.
        Detects whether target bought or sold an SPL token.
        """
        meta = tx_data.get("meta")
        if not meta or meta.get("err") is not None:
            return None  # Transaction failed on-chain

        pre_balances = meta.get("preTokenBalances", [])
        post_balances = meta.get("postTokenBalances", [])

        # Map mint -> uiAmount for target_wallet
        pre_map: Dict[str, float] = {}
        post_map: Dict[str, float] = {}

        for b in pre_balances:
            if b.get("owner") == target_wallet:
                mint = b.get("mint")
                ui_amt = float(b.get("uiTokenAmount", {}).get("uiAmount") or 0.0)
                if mint:
                    pre_map[mint] = pre_map.get(mint, 0.0) + ui_amt

        for b in post_balances:
            if b.get("owner") == target_wallet:
                mint = b.get("mint")
                ui_amt = float(b.get("uiTokenAmount", {}).get("uiAmount") or 0.0)
                if mint:
                    post_map[mint] = post_map.get(mint, 0.0) + ui_amt

        # Detect whether target actually spent base currency (SOL / WSOL / USDC / USDT)
        # Prevents unsolicited spam/honeypot airdrops to a whale from triggering copy BUYs
        spent_base_asset = False
        for base_mint in (SOL_MINT, USDT_MINT, USDC_MINT):
            if (post_map.get(base_mint, 0.0) - pre_map.get(base_mint, 0.0)) < -0.000001:
                spent_base_asset = True
                break

        if not spent_base_asset:
            tx_msg = (tx_data.get("transaction") or {}).get("message") or {}
            acc_keys = tx_msg.get("accountKeys") or []
            pre_lamports_list = meta.get("preBalances") or []
            post_lamports_list = meta.get("postBalances") or []
            tx_fee = int(meta.get("fee") or 0)
            for idx, key_entry in enumerate(acc_keys):
                pubkey_str = key_entry.get("pubkey") if isinstance(key_entry, dict) else str(key_entry)
                if pubkey_str == target_wallet and idx < len(pre_lamports_list) and idx < len(post_lamports_list):
                    sol_spent_lamports = int(pre_lamports_list[idx]) - int(post_lamports_list[idx])
                    # Must exceed plain tx fee + small dust margin (0.0001 SOL) to count as a purchase
                    if sol_spent_lamports > (tx_fee + 100_000):
                        spent_base_asset = True
                    break

        # Check all unique mints (excluding base SOL, USDT, and USDC to avoid stablecoin copy buys)
        all_mints = set(pre_map.keys()) | set(post_map.keys())
        all_mints.discard(SOL_MINT)
        all_mints.discard(USDT_MINT)
        all_mints.discard(USDC_MINT)

        for mint in all_mints:
            pre_amt = pre_map.get(mint, 0.0)
            post_amt = post_map.get(mint, 0.0)
            diff = post_amt - pre_amt

            if diff > 0.000001:
                if not spent_base_asset:
                    # Target received tokens without spending SOL/WSOL/USDC/USDT -> airdrop/transfer, skip
                    continue
                # Target BOUGHT this token
                return {
                    "action": "BUY",
                    "mint": mint,
                    "target_wallet": target_wallet,
                    "amount_change": diff,
                }
            elif diff < -0.000001:
                # Target SOLD this token
                sell_ratio = (abs(diff) / pre_amt * 100.0) if pre_amt > 0 else 100.0
                return {
                    "action": "SELL",
                    "mint": mint,
                    "target_wallet": target_wallet,
                    "amount_change": abs(diff),
                    "sell_pct": min(100.0, max(1.0, sell_ratio)),
                }

        return None

    @classmethod
    def get_latest_signature(cls, target_wallet: str) -> Optional[str]:
        """Returns the most recent confirmed signature for target_wallet without fetching full transactions."""
        try:
            payload = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "getSignaturesForAddress",
                "params": [target_wallet, {"limit": 1}],
            }
            res_data = WalletManager._post_rpc(payload, timeout=6.0)
            if not res_data or "result" not in res_data:
                return None
            items = res_data.get("result") or []
            if items and isinstance(items[0], dict):
                return items[0].get("signature")
        except Exception as e:
            print(f"Error fetching latest signature for {target_wallet}: {e}")
        return None

    @classmethod
    def get_recent_swaps(
        cls,
        target_wallet: str,
        last_seen_sig: str = "",
        user_id: Optional[int] = None,
    ) -> List[Tuple[str, dict]]:
        """
        Polls recent signatures for target_wallet and parses any executed swaps with FIFO deduplication.
        Only inspects signatures strictly newer than `last_seen_sig` and scopes deduplication per user.
        Returns list of (sig, swap_info).
        """
        swaps = []
        try:
            payload = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "getSignaturesForAddress",
                "params": [
                    target_wallet,
                    {"limit": 4},
                ],
            }
            res_data = WalletManager._post_rpc(payload, timeout=8.0)
            if not res_data or "result" not in res_data:
                return []

            sigs = [s["signature"] for s in (res_data.get("result") or []) if isinstance(s, dict) and s.get("signature")]
            # Only take signatures strictly newer than last_seen_sig (sigs is newest-first)
            new_sigs = []
            for s in sigs:
                if last_seen_sig and s == last_seen_sig:
                    break
                new_sigs.append(s)

            for sig in reversed(new_sigs):  # Process chronologically (oldest new -> newest)
                dedup_key = (user_id, sig) if user_id is not None else sig
                with cls._lock:
                    if dedup_key in cls._seen_signatures_set:
                        continue

                    # Strict FIFO eviction ensures recently seen transactions are NEVER prematurely evicted
                    if len(cls._seen_signatures_order) >= 600:
                        oldest = cls._seen_signatures_order.popleft()
                        cls._seen_signatures_set.discard(oldest)

                    cls._seen_signatures_set.add(dedup_key)
                    cls._seen_signatures_order.append(dedup_key)

                # Fetch parsed transaction
                tx_payload = {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "getTransaction",
                    "params": [
                        sig,
                        {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0},
                    ],
                }
                tx_json = WalletManager._post_rpc(tx_payload, timeout=8.0)
                if tx_json and "result" in tx_json:
                    tx_data = tx_json.get("result")
                    if tx_data:
                        swap_info = cls.parse_target_swap(target_wallet, tx_data)
                        if swap_info:
                            swaps.append((sig, swap_info))

        except Exception as e:
            print(f"Error checking target {target_wallet}: {e}")

        return swaps

    @classmethod
    def execute_mirrored_trade(
        cls,
        user_id: int,
        swap_info: dict,
        settings: dict,
    ) -> Optional[dict]:
        """
        Executes mirrored buy or sell for user using Jupiter Swap Engine.
        Accurately records entry prices in SettingsManager.
        """
        action = swap_info["action"]
        mint = swap_info["mint"]
        keypair = WalletManager.get_keypair(user_id)
        if not keypair:
            return {"success": False, "error": "User wallet key not found"}

        if action == "BUY":
            amount_sol = float(settings.get("copy_buy_amount_sol", 0.1))
            slippage = int(settings.get("slippage_bps", DEFAULT_SLIPPAGE_BPS))

            # Honeypot gate: block confirmed active freeze authority before mirroring a buy
            try:
                from sniffer import MarketSniffer
                sec_audit = MarketSniffer.get_security_audit(mint)
                if sec_audit.get("freeze_authority") == "ACTIVE":
                    return {
                        "success": False,
                        "action": "BUY",
                        "mint": mint,
                        "error": "Blocked honeypot: token has active freeze authority.",
                    }
            except Exception:
                pass

            pubkey = str(keypair.pubkey())
            user_sol = WalletManager.get_sol_balance(pubkey, force_refresh=True)
            needed = amount_sol + FEE_RESERVE_SOL
            if user_sol < needed:
                return {
                    "success": False,
                    "action": "BUY",
                    "mint": mint,
                    "error": f"Insufficient SOL ({user_sol:.4f} SOL available, need {needed:.4f} SOL)",
                }

            success, sig_or_err, quote = JupiterSwapEngine.execute_buy(
                keypair, mint, amount_sol, slippage_bps=slippage
            )
            if success:
                try:
                    from sniffer import MarketSniffer
                    m_data = MarketSniffer.get_market_data(mint)
                    if m_data and m_data.get("price_usd"):
                        u_settings = SettingsManager.get_user_settings(user_id)
                        e_prices = u_settings.get("entry_prices", {})
                        e_prices[mint] = m_data["price_usd"]
                        SettingsManager.update_user_settings(user_id, {"entry_prices": e_prices})
                except Exception as e:
                    print(f"Failed to record copy-trade entry price for user {user_id}: {e}")

            return {
                "success": success,
                "action": "BUY",
                "mint": mint,
                "amount_sol": amount_sol,
                "sig": sig_or_err if success else "",
                "error": sig_or_err if not success else "",
            }

        elif action == "SELL":
            if not settings.get("copy_sells", True):
                return None  # User disabled auto-sells

            pubkey = str(keypair.pubkey())
            ui_bal, raw_bal = WalletManager.get_token_balance(pubkey, mint)
            if raw_bal <= 0:
                return None  # User holds none of this token

            slippage = int(settings.get("slippage_bps", DEFAULT_SLIPPAGE_BPS))
            sell_pct = float(swap_info.get("sell_pct", 100.0))
            success, sig_or_err, quote = JupiterSwapEngine.execute_sell(
                keypair, mint, percentage=sell_pct, slippage_bps=slippage
            )
            if success:
                if sell_pct >= 99.0:
                    try:
                        u_settings = SettingsManager.get_user_settings(user_id)
                        e_prices = u_settings.get("entry_prices", {})
                        if mint in e_prices:
                            del e_prices[mint]
                            SettingsManager.update_user_settings(user_id, {"entry_prices": e_prices})
                    except Exception as e:
                        print(f"Failed to clear entry price on copy sell for user {user_id}: {e}")

            return {
                "success": success,
                "action": "SELL",
                "mint": mint,
                "sell_pct": sell_pct,
                "sig": sig_or_err if success else "",
                "error": sig_or_err if not success else "",
            }

        return None

