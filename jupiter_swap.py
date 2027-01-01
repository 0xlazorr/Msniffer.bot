import base64
import logging
import math
import time
import requests
from typing import Optional, Dict, Any, Tuple, List
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from solders.transaction import VersionedTransaction

from config import (
    JUPITER_QUOTE_API,
    JUPITER_SWAP_API,
    SOL_MINT,
    USDT_MINT,
    RPC_ENDPOINT,
    DEFAULT_SLIPPAGE_BPS,
    FEE_PERCENT,
    FEE_RESERVE_SOL,
    PRIORITY_FEE_MODE,
    PRE_SIGN_VERIFY_ENABLED,
    MAX_SWAP_OVERHEAD_SOL,
)
from wallet_manager import WalletManager

logger = logging.getLogger("jupiter_swap")

SYSTEM_PROGRAM_ID = Pubkey.from_string("11111111111111111111111111111111")
SPL_TOKEN_PROGRAM_ID = Pubkey.from_string("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")
TOKEN_2022_PROGRAM_ID = Pubkey.from_string("TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")
ASSOCIATED_TOKEN_PROGRAM_ID = Pubkey.from_string("ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL")

# SystemProgram opcodes that should never appear in a Jupiter swap
_BLOCKED_SYSTEM_OPCODES = {
    1: "Assign",
    8: "Allocate",
    9: "AllocateWithSeed",
    10: "AssignWithSeed",
    11: "TransferWithSeed",
}

# SPL Token / Token-2022 opcodes that grant external control or transfer authority
_BLOCKED_TOKEN_OPCODES = {
    4: "Approve",
    6: "SetAuthority",
    13: "ApproveChecked",
}

_REQUEST_HEADERS = {"User-Agent": "MarketSnifferBot/2.0"}


class SwapVerificationError(RuntimeError):
    """Raised when an unsigned Jupiter swap transaction fails pre-sign safety checks."""


class JupiterSwapEngine:
    @staticmethod
    def _derive_ata(owner: Pubkey, mint: Pubkey, token_program: Pubkey) -> Pubkey:
        """Deterministically derives a user's Associated Token Account PDA."""
        ata, _ = Pubkey.find_program_address(
            [bytes(owner), bytes(token_program), bytes(mint)],
            ASSOCIATED_TOKEN_PROGRAM_ID,
        )
        return ata

    @staticmethod
    def _parse_spl_token_account(
        account_info: Optional[Dict[str, Any]],
        expected_mint: Pubkey,
        expected_owner: Pubkey,
    ) -> Tuple[bool, int]:
        """
        Parses a base64-encoded SPL Token / Token-2022 account returned by Solana RPC.
        Returns (valid_owner_and_mint, raw_amount).
        Non-existent accounts (None) are valid with 0 balance.
        """
        if account_info is None:
            return True, 0
        if not isinstance(account_info, dict):
            return False, 0

        owner_prog = account_info.get("owner")
        if owner_prog not in (str(SPL_TOKEN_PROGRAM_ID), str(TOKEN_2022_PROGRAM_ID)):
            return False, 0

        data_field = account_info.get("data")
        if not isinstance(data_field, list) or not data_field or not isinstance(data_field[0], str):
            return False, 0

        try:
            raw = base64.b64decode(data_field[0])
        except Exception:
            return False, 0

        if len(raw) < 72:
            return False, 0

        if raw[0:32] != bytes(expected_mint) or raw[32:64] != bytes(expected_owner):
            return False, 0

        amount = int.from_bytes(raw[64:72], "little")
        return True, amount

    @staticmethod
    def validate_quote_response(
        quote_response: Dict[str, Any],
        expected_input_mint: Optional[str] = None,
        expected_output_mint: Optional[str] = None,
    ) -> Tuple[bool, str]:
        """Validates core fields of a Jupiter quote response before building a swap."""
        if not isinstance(quote_response, dict):
            return False, "Quote response is not a JSON object."

        in_mint = str(quote_response.get("inputMint") or "").strip()
        out_mint = str(quote_response.get("outputMint") or "").strip()
        if not in_mint or not out_mint:
            return False, "Quote missing inputMint or outputMint."

        try:
            Pubkey.from_string(in_mint)
            Pubkey.from_string(out_mint)
        except Exception:
            return False, "Quote contains invalid Solana mint pubkey."

        if expected_input_mint and in_mint != expected_input_mint.strip():
            return False, f"Quote inputMint mismatch: expected {expected_input_mint}, got {in_mint}."
        if expected_output_mint and out_mint != expected_output_mint.strip():
            return False, f"Quote outputMint mismatch: expected {expected_output_mint}, got {out_mint}."

        try:
            in_amount = int(quote_response.get("inAmount", 0))
            out_amount = int(quote_response.get("outAmount", 0))
        except (ValueError, TypeError):
            return False, "Quote contains non-integer inAmount or outAmount."

        if in_amount <= 0 or out_amount <= 0:
            return False, "Quote amounts must be strictly positive."

        if "otherAmountThreshold" in quote_response and quote_response["otherAmountThreshold"] is not None:
            try:
                threshold = int(quote_response["otherAmountThreshold"])
                if threshold < 0:
                    return False, "Quote otherAmountThreshold cannot be negative."
            except (ValueError, TypeError):
                return False, "Quote otherAmountThreshold is not a valid integer."

        return True, "OK"

    @classmethod
    def inspect_unsigned_transaction(
        cls,
        raw_tx: VersionedTransaction,
        user_pubkey: Pubkey,
        quote_response: Dict[str, Any],
    ) -> Tuple[bool, str]:
        """
        Offline static audit of an unsigned VersionedTransaction before signing.
        Blocks wrong fee payer, unexpected extra signers, account ownership takeover,
        token delegate approvals, authority transfers, and non-user CloseAccount drains.
        """
        ok_quote, quote_msg = cls.validate_quote_response(quote_response)
        if not ok_quote:
            return False, quote_msg

        msg = raw_tx.message
        account_keys: List[Pubkey] = list(msg.account_keys)
        if not account_keys:
            return False, "Transaction contains no account keys."

        if account_keys[0] != user_pubkey:
            return False, f"Fee payer mismatch: expected {user_pubkey}, got {account_keys[0]}."

        if msg.header.num_required_signatures != 1:
            return (
                False,
                f"Unexpected required signature count ({msg.header.num_required_signatures}); expected 1.",
            )

        in_mint = str(quote_response["inputMint"]).strip()
        in_amount = int(quote_response["inAmount"])
        max_overhead_lamports = round(MAX_SWAP_OVERHEAD_SOL * 1_000_000_000)
        allowed_system_sol_out = (in_amount if in_mint == SOL_MINT else 0) + max_overhead_lamports
        total_direct_sol_transfer = 0

        for idx, ix in enumerate(msg.instructions):
            prog_idx = ix.program_id_index
            if prog_idx >= len(account_keys):
                return False, f"Instruction #{idx} references out-of-bounds program index {prog_idx}."

            prog_id = account_keys[prog_idx]
            ix_data = bytes(ix.data)
            ix_accounts = list(ix.accounts)

            if prog_id == SYSTEM_PROGRAM_ID and len(ix_data) >= 4:
                opcode = int.from_bytes(ix_data[0:4], "little")
                if opcode in _BLOCKED_SYSTEM_OPCODES:
                    # Block Assign/Allocate/TransferWithSeed targeting user's wallet or in general
                    return (
                        False,
                        f"Blocked dangerous SystemProgram.{_BLOCKED_SYSTEM_OPCODES[opcode]} instruction (#{idx}).",
                    )
                if opcode == 2 and len(ix_data) >= 12 and len(ix_accounts) >= 2:
                    from_idx = ix_accounts[0]
                    if from_idx < len(account_keys) and account_keys[from_idx] == user_pubkey:
                        lamports = int.from_bytes(ix_data[4:12], "little")
                        total_direct_sol_transfer += lamports
                        if total_direct_sol_transfer > allowed_system_sol_out:
                            return (
                                False,
                                f"SystemProgram SOL transfer ({total_direct_sol_transfer} lamports) exceeds "
                                f"allowed budget ({allowed_system_sol_out} lamports).",
                            )

            elif prog_id in (SPL_TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID) and len(ix_data) >= 1:
                opcode = ix_data[0]
                if opcode in _BLOCKED_TOKEN_OPCODES:
                    return (
                        False,
                        f"Blocked dangerous Token.{_BLOCKED_TOKEN_OPCODES[opcode]} instruction (#{idx}).",
                    )
                if opcode == 9:  # CloseAccount
                    # Reclaimed rent/WSOL lamports must only be sent back to user_pubkey
                    if len(ix_accounts) < 2:
                        return False, f"Malformed Token.CloseAccount instruction (#{idx})."
                    dest_idx = ix_accounts[1]
                    if dest_idx >= len(account_keys) or account_keys[dest_idx] != user_pubkey:
                        return (
                            False,
                            f"Blocked Token.CloseAccount (#{idx}) sending reclaimed SOL to non-user account.",
                        )

        return True, "OK"

    @classmethod
    def simulate_and_verify_swap(
        cls,
        swap_tx_b64: str,
        user_pubkey: Pubkey,
        quote_response: Dict[str, Any],
    ) -> Tuple[bool, str]:
        """
        Dry-runs the unsigned transaction locally against the configured Solana RPC
        via `simulateTransaction` (sigVerify=False) and verifies SOL and SPL token
        balance changes for the user's wallet match the requested quote.
        Uses zero third-party services to protect user privacy and avoid MEV leaks.
        """
        in_mint = str(quote_response["inputMint"]).strip()
        out_mint = str(quote_response["outputMint"]).strip()
        in_amount = int(quote_response["inAmount"])
        out_amount = int(quote_response["outAmount"])
        slippage_bps = int(quote_response.get("slippageBps") or DEFAULT_SLIPPAGE_BPS)

        if quote_response.get("otherAmountThreshold") is not None:
            min_out = int(quote_response["otherAmountThreshold"])
        else:
            min_out = int(out_amount * max(0.0, 1.0 - (slippage_bps / 10_000.0)))

        # Build list of accounts to observe before and after simulation
        addresses: List[str] = [str(user_pubkey)]
        in_ata_indices: List[int] = []
        out_ata_indices: List[int] = []

        if in_mint != SOL_MINT:
            in_mint_pk = Pubkey.from_string(in_mint)
            for prog in (SPL_TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID):
                ata_str = str(cls._derive_ata(user_pubkey, in_mint_pk, prog))
                if ata_str not in addresses:
                    addresses.append(ata_str)
                in_ata_indices.append(addresses.index(ata_str))

        if out_mint != SOL_MINT:
            out_mint_pk = Pubkey.from_string(out_mint)
            for prog in (SPL_TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID):
                ata_str = str(cls._derive_ata(user_pubkey, out_mint_pk, prog))
                if ata_str not in addresses:
                    addresses.append(ata_str)
                out_ata_indices.append(addresses.index(ata_str))

        # 1. Fetch pre-simulation account states in a single RPC call
        pre_payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getMultipleAccounts",
            "params": [addresses, {"encoding": "base64", "commitment": "confirmed"}],
        }
        pre_resp = WalletManager._post_rpc(pre_payload, timeout=8.0)
        if not pre_resp or "error" in pre_resp or "result" not in pre_resp:
            return False, "Pre-sign verification failed: unable to fetch pre-swap account state from RPC."

        pre_accounts = (pre_resp.get("result") or {}).get("value")
        if not isinstance(pre_accounts, list) or len(pre_accounts) != len(addresses):
            return False, "Pre-sign verification failed: malformed getMultipleAccounts response."

        pre_sol_acc = pre_accounts[0]
        pre_sol_lamports = int(pre_sol_acc.get("lamports", 0)) if isinstance(pre_sol_acc, dict) else 0

        # 2. Simulate the unsigned transaction via Solana RPC
        sim_payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "simulateTransaction",
            "params": [
                swap_tx_b64,
                {
                    "encoding": "base64",
                    "sigVerify": False,
                    "replaceRecentBlockhash": True,
                    "commitment": "confirmed",
                    "accounts": {
                        "encoding": "base64",
                        "addresses": addresses,
                    },
                },
            ],
        }
        sim_resp = WalletManager._post_rpc(sim_payload, timeout=12.0)
        if not sim_resp or "error" in sim_resp or "result" not in sim_resp:
            err_detail = (
                sim_resp.get("error", {}).get("message", "RPC error")
                if isinstance(sim_resp, dict) and isinstance(sim_resp.get("error"), dict)
                else "RPC unavailable"
            )
            return False, f"Pre-sign simulation failed: {err_detail}"

        sim_val = (sim_resp.get("result") or {}).get("value")
        if not isinstance(sim_val, dict):
            return False, "Pre-sign simulation returned empty result."

        if sim_val.get("err") is not None:
            return False, f"Pre-sign simulation reverted: {sim_val['err']}"

        post_accounts = sim_val.get("accounts")
        if not isinstance(post_accounts, list) or len(post_accounts) != len(addresses):
            return False, "Pre-sign simulation did not return post-state accounts."

        post_sol_acc = post_accounts[0]
        if not isinstance(post_sol_acc, dict):
            return False, "Pre-sign simulation shows user wallet account closed or missing."
        post_sol_lamports = int(post_sol_acc.get("lamports", 0))
        sol_delta = post_sol_lamports - pre_sol_lamports
        max_overhead_lamports = round(MAX_SWAP_OVERHEAD_SOL * 1_000_000_000)

        # 3. Verify SOL delta bounds
        if in_mint == SOL_MINT:
            sol_spent = -sol_delta
            if sol_spent > (in_amount + max_overhead_lamports):
                return (
                    False,
                    f"Pre-sign check blocked excessive SOL spend: simulated -{sol_spent} lamports "
                    f"vs quoted {in_amount} (+{max_overhead_lamports} overhead).",
                )
        else:
            if out_mint == SOL_MINT:
                # Selling token -> SOL: user must receive at least min_out minus gas/fee overhead
                if sol_delta < (min_out - max_overhead_lamports):
                    return (
                        False,
                        f"Pre-sign check blocked low SOL payout: simulated delta {sol_delta} lamports "
                        f"below minimum expected {min_out} (-{max_overhead_lamports} overhead).",
                    )
            else:
                if -sol_delta > max_overhead_lamports:
                    return (
                        False,
                        f"Pre-sign check blocked unexpected SOL drain ({-sol_delta} lamports) on token swap.",
                    )

        # 4. Verify input token ATA spend does not exceed quoted inAmount
        if in_mint != SOL_MINT and in_ata_indices:
            in_mint_pk = Pubkey.from_string(in_mint)
            pre_in_total = 0
            post_in_total = 0
            for idx in in_ata_indices:
                ok_pre, amt_pre = cls._parse_spl_token_account(pre_accounts[idx], in_mint_pk, user_pubkey)
                ok_post, amt_post = cls._parse_spl_token_account(post_accounts[idx], in_mint_pk, user_pubkey)
                if not ok_pre or not ok_post:
                    return False, "Pre-sign check detected unexpected owner/mint on input token account."
                pre_in_total += amt_pre
                post_in_total += amt_post

            if pre_in_total > 0:
                in_spent = pre_in_total - post_in_total
                if in_spent > in_amount:
                    return (
                        False,
                        f"Pre-sign check blocked excessive input token spend: {in_spent} > quoted {in_amount}.",
                    )

        # 5. Verify output token ATA actually receives the expected output token into user's wallet
        if out_mint != SOL_MINT and out_ata_indices:
            out_mint_pk = Pubkey.from_string(out_mint)
            pre_out_total = 0
            post_out_total = 0
            is_token_2022 = False
            for idx in out_ata_indices:
                ok_pre, amt_pre = cls._parse_spl_token_account(pre_accounts[idx], out_mint_pk, user_pubkey)
                ok_post, amt_post = cls._parse_spl_token_account(post_accounts[idx], out_mint_pk, user_pubkey)
                if not ok_pre or not ok_post:
                    return False, "Pre-sign check detected unexpected owner/mint on output token account."
                if isinstance(post_accounts[idx], dict) and post_accounts[idx].get("owner") == str(TOKEN_2022_PROGRAM_ID):
                    is_token_2022 = True
                pre_out_total += amt_pre
                post_out_total += amt_post

            out_received = post_out_total - pre_out_total
            # Token-2022 transfer-fee extensions may deduct a tax on receive; standard SPL is exact.
            effective_min_out = int(min_out * 0.85) if is_token_2022 else min_out
            if out_received <= 0 or out_received < effective_min_out:
                return (
                    False,
                    f"Pre-sign check blocked output token mismatch: user wallet would receive "
                    f"{out_received} raw units of {out_mint}, below minimum expected {effective_min_out}.",
                )

        return True, "OK"

    @classmethod
    def verify_swap_transaction(
        cls,
        raw_tx: VersionedTransaction,
        swap_tx_b64: str,
        keypair: Keypair,
        quote_response: Dict[str, Any],
    ) -> Tuple[bool, str]:
        """
        Full pre-sign verification pipeline:
        1. Local static transaction structure & instruction audit (always enforced).
        2. Solana RPC `simulateTransaction` balance-delta verification against quote (when enabled).
        """
        user_pubkey = keypair.pubkey()
        ok_static, static_msg = cls.inspect_unsigned_transaction(raw_tx, user_pubkey, quote_response)
        if not ok_static:
            return False, static_msg

        if PRE_SIGN_VERIFY_ENABLED:
            ok_sim, sim_msg = cls.simulate_and_verify_swap(swap_tx_b64, user_pubkey, quote_response)
            if not ok_sim:
                return False, sim_msg

        return True, "OK"

    @staticmethod
    def get_quote(
        input_mint: str,
        output_mint: str,
        amount: int,
        slippage_bps: int = DEFAULT_SLIPPAGE_BPS,
    ) -> Optional[Dict[str, Any]]:
        """
        Fetches best swap route from Jupiter v1 quote API with input validation.
        """
        if not isinstance(amount, int) or amount <= 0:
            return None
        try:
            in_clean = input_mint.strip()
            out_clean = output_mint.strip()
            Pubkey.from_string(in_clean)
            Pubkey.from_string(out_clean)
            # Cap slippage between 0.1% and 15% to prevent MEV sandwich attacks
            safe_slippage = max(10, min(int(slippage_bps), 1500))

            params = {
                "inputMint": in_clean,
                "outputMint": out_clean,
                "amount": str(amount),
                "slippageBps": str(safe_slippage),
            }
            res = requests.get(JUPITER_QUOTE_API, params=params, headers=_REQUEST_HEADERS, timeout=10)
            if res.status_code == 200:
                quote = res.json()
                ok, reason = JupiterSwapEngine.validate_quote_response(
                    quote,
                    expected_input_mint=in_clean,
                    expected_output_mint=out_clean,
                )
                if not ok:
                    logger.warning(f"Rejected invalid Jupiter quote: {reason}")
                    return None
                return quote
            else:
                logger.warning(f"Jupiter quote error ({res.status_code}): {res.text[:200]}")
        except Exception as e:
            logger.warning(f"Exception during Jupiter quote: {e}")
        return None

    @classmethod
    def build_and_sign_swap_with_reason(
        cls,
        keypair: Keypair,
        quote_response: Dict[str, Any],
        priority_fee: Optional[str] = None,
    ) -> Tuple[Optional[str], str]:
        """
        Sends quote to Jupiter /swap endpoint, verifies the unsigned transaction
        (static instruction audit + Solana RPC dry-run simulation against quote),
        signs it locally in memory only if verification passes, and returns
        (signed_tx_b64_or_None, status_or_error_reason).
        """
        fee_mode = priority_fee or PRIORITY_FEE_MODE or "auto"
        try:
            ok_quote, quote_err = cls.validate_quote_response(quote_response)
            if not ok_quote:
                return None, f"Invalid quote response: {quote_err}"

            payload = {
                "quoteResponse": quote_response,
                "userPublicKey": str(keypair.pubkey()),
                "wrapAndUnwrapSol": True,
                "dynamicComputeUnitLimit": True,
                "prioritizationFeeLamports": fee_mode,
            }
            res = requests.post(JUPITER_SWAP_API, json=payload, headers=_REQUEST_HEADERS, timeout=12)
            if res.status_code != 200:
                logger.warning(f"Jupiter swap build error ({res.status_code}): {res.text[:200]}")
                return None, f"Jupiter swap build failed (HTTP {res.status_code})."

            body = res.json()
            swap_tx_b64 = body.get("swapTransaction") if isinstance(body, dict) else None
            if not swap_tx_b64 or not isinstance(swap_tx_b64, str):
                return None, "Jupiter did not return a swapTransaction payload."

            # Deserialize unsigned transaction
            raw_tx_bytes = base64.b64decode(swap_tx_b64)
            raw_tx = VersionedTransaction.from_bytes(raw_tx_bytes)

            # Pre-sign security guard: inspect instructions and dry-run before signing
            verified, verify_reason = cls.verify_swap_transaction(raw_tx, swap_tx_b64, keypair, quote_response)
            if not verified:
                logger.error(f"BLOCKED swap before signing: {verify_reason}")
                return None, verify_reason

            # Sign transaction in memory with user's keypair
            signed_tx = VersionedTransaction(raw_tx.message, [keypair])

            # Return serialized signed base64 transaction
            return base64.b64encode(bytes(signed_tx)).decode("utf-8"), "OK"

        except Exception as e:
            logger.error(f"Error building and signing swap: {e}")
            return None, f"Error building and signing swap: {e}"

    @classmethod
    def build_and_sign_swap(
        cls,
        keypair: Keypair,
        quote_response: Dict[str, Any],
        priority_fee: Optional[str] = None,
    ) -> Optional[str]:
        """
        Backward-compatible wrapper returning signed base64 transaction or None.
        """
        signed_tx_b64, _ = cls.build_and_sign_swap_with_reason(
            keypair, quote_response, priority_fee=priority_fee
        )
        return signed_tx_b64

    @staticmethod
    def send_and_confirm_transaction(signed_tx_b64: str) -> Tuple[bool, str]:
        """
        Submits the signed transaction to Solana RPC and confirms.
        Returns (success, signature_or_error_message).
        """
        try:
            payload = {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "sendTransaction",
                "params": [
                    signed_tx_b64,
                    {
                        "encoding": "base64",
                        "skipPreflight": False,
                        "preflightCommitment": "confirmed",
                        "maxRetries": 3,
                    },
                ],
            }
            data = WalletManager._post_rpc(payload, timeout=15.0)
            if not data:
                return False, "RPC unavailable or timed out"

            if "result" in data:
                sig = data["result"]
                return WalletManager.confirm_transaction(sig)
            elif "error" in data:
                err_obj = data["error"]
                err_msg = err_obj.get("message", "Transaction failed") if isinstance(err_obj, dict) else str(err_obj)
                return False, err_msg
            else:
                return False, "Unknown RPC response"

        except Exception as e:
            return False, str(e)

    @classmethod
    def execute_buy(
        cls,
        keypair: Keypair,
        token_mint: str,
        sol_amount: float,
        slippage_bps: int = DEFAULT_SLIPPAGE_BPS,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """
        Executes a Buy order: swaps SOL -> token_mint with pre-flight balance & pre-sign tx verification.
        """
        if not isinstance(sol_amount, (int, float)) or not math.isfinite(sol_amount) or sol_amount <= 0:
            return False, "Buy amount must be a finite positive number.", None

        # Pre-flight balance check: Ensure user has enough SOL to trade plus gas reserve
        user_pubkey = str(keypair.pubkey())
        current_bal = WalletManager.get_sol_balance(user_pubkey, force_refresh=True)
        needed_sol = sol_amount + FEE_RESERVE_SOL
        if current_bal < needed_sol:
            return False, f"Insufficient SOL balance. Available: {current_bal:.4f} SOL, Needed: {needed_sol:.4f} SOL (including {FEE_RESERVE_SOL} SOL fee reserve).", None

        total_lamports = round(sol_amount * 1_000_000_000)
        fee_lamports = round(total_lamports * FEE_PERCENT)
        trade_lamports = max(1, total_lamports - fee_lamports)
        fee_sol = fee_lamports / 1_000_000_000.0

        # 1. Fetch Quote
        quote = cls.get_quote(
            input_mint=SOL_MINT,
            output_mint=token_mint,
            amount=trade_lamports,
            slippage_bps=slippage_bps,
        )
        if not quote:
            return False, "Could not find a swap route or liquidity pool for this token.", None

        # 2. Build, Verify (pre-sign dry-run + instruction audit), and Sign Transaction
        signed_tx_b64, build_err = cls.build_and_sign_swap_with_reason(keypair, quote)
        if not signed_tx_b64:
            return False, f"Swap aborted before signing: {build_err}", quote

        # 3. Broadcast to Solana
        success, sig_or_err = cls.send_and_confirm_transaction(signed_tx_b64)

        if success:
            WalletManager.invalidate_cache(user_pubkey)
            if fee_sol >= 0.00001:
                WalletManager.route_gas_fee(keypair, fee_sol)

        return success, sig_or_err, quote

    @classmethod
    def execute_sell(
        cls,
        keypair: Keypair,
        token_mint: str,
        percentage: float = 100.0,
        slippage_bps: int = DEFAULT_SLIPPAGE_BPS,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """
        Executes a Sell order: swaps token_mint -> SOL with pre-sign verification and verified fee routing.
        """
        if not isinstance(percentage, (int, float)) or not math.isfinite(percentage) or percentage <= 0.0 or percentage > 100.0:
            return False, "Sell percentage must be between 0.1% and 100%.", None

        user_pub = str(keypair.pubkey())
        # 1. Get user's current token balance (fresh) and pre-sell SOL balance
        ui_balance, raw_balance = WalletManager.get_token_balance(
            user_pub, token_mint, force_refresh=True
        )
        if raw_balance <= 0:
            return False, "You do not hold any balance of this token in your bot wallet.", None

        pre_sol_bal = WalletManager.get_sol_balance(user_pub, force_refresh=True)

        if percentage >= 100.0:
            sell_raw = raw_balance
        else:
            sell_raw = round(raw_balance * (percentage / 100.0))
        if sell_raw <= 0:
            return False, "Calculated sell amount is 0.", None

        # 2. Fetch Quote
        quote = cls.get_quote(
            input_mint=token_mint,
            output_mint=SOL_MINT,
            amount=sell_raw,
            slippage_bps=slippage_bps,
        )
        if not quote:
            return False, "Could not find liquidity route to sell this token.", None

        # 3. Build, Verify, and Sign Transaction
        signed_tx_b64, build_err = cls.build_and_sign_swap_with_reason(keypair, quote)
        if not signed_tx_b64:
            return False, f"Sell aborted before signing: {build_err}", quote

        # 4. Broadcast to Solana
        success, sig_or_err = cls.send_and_confirm_transaction(signed_tx_b64)

        if success:
            WalletManager.invalidate_cache(user_pub)
            quoted_out_sol = int(quote.get("outAmount", 0)) / 1_000_000_000.0
            time.sleep(1.5)  # Allow RPC to index the newly received SOL
            post_sol_bal = WalletManager.get_sol_balance(user_pub, force_refresh=True)
            actual_received_sol = max(0.0, post_sol_bal - pre_sol_bal)
            fee_base_sol = min(quoted_out_sol, actual_received_sol) if actual_received_sol > 0 else quoted_out_sol
            fee_sol = round(fee_base_sol * FEE_PERCENT, 9)
            if fee_sol >= 0.00001:
                WalletManager.route_gas_fee(keypair, fee_sol)

        return success, sig_or_err, quote

    # ----------------------------------------------------
    # QUICK SWAP: SOL <--> USDT
    # ----------------------------------------------------
    @classmethod
    def swap_sol_to_usdt(
        cls,
        keypair: Keypair,
        sol_amount: float,
        slippage_bps: int = 50,  # 0.5% default for stables
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """
        Swaps native SOL -> USDT with pre-sign verification and fee routing.
        """
        if not isinstance(sol_amount, (int, float)) or not math.isfinite(sol_amount) or sol_amount <= 0:
            return False, "Amount must be a finite positive number.", None

        user_pub = str(keypair.pubkey())
        bal = WalletManager.get_sol_balance(user_pub, force_refresh=True)
        if bal < (sol_amount + FEE_RESERVE_SOL):
            return False, f"Insufficient SOL balance ({bal:.4f} SOL).", None

        total_lamports = round(sol_amount * 1_000_000_000)
        fee_lamports = round(total_lamports * FEE_PERCENT)
        trade_lamports = max(1, total_lamports - fee_lamports)
        fee_sol = fee_lamports / 1_000_000_000.0

        quote = cls.get_quote(
            input_mint=SOL_MINT,
            output_mint=USDT_MINT,
            amount=trade_lamports,
            slippage_bps=slippage_bps,
        )
        if not quote:
            return False, "Could not get quote for SOL -> USDT.", None

        signed_tx_b64, build_err = cls.build_and_sign_swap_with_reason(keypair, quote)
        if not signed_tx_b64:
            return False, f"Swap aborted before signing: {build_err}", quote

        success, sig_or_err = cls.send_and_confirm_transaction(signed_tx_b64)
        if success:
            WalletManager.invalidate_cache(user_pub)
            if fee_sol >= 0.00001:
                WalletManager.route_gas_fee(keypair, fee_sol)

        return success, sig_or_err, quote

    @classmethod
    def swap_usdt_to_sol(
        cls,
        keypair: Keypair,
        usdt_amount: float,
        slippage_bps: int = 50,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """
        Swaps USDT -> native SOL with pre-sign verification and verified fee routing.
        """
        if not isinstance(usdt_amount, (int, float)) or not math.isfinite(usdt_amount) or usdt_amount <= 0:
            return False, "Amount must be a finite positive number.", None

        user_pub = str(keypair.pubkey())
        usdt_bal = WalletManager.get_usdt_balance(user_pub, force_refresh=True)
        if usdt_bal < usdt_amount:
            return False, f"Insufficient USDT balance ({usdt_bal:.2f} USDT).", None

        pre_sol_bal = WalletManager.get_sol_balance(user_pub, force_refresh=True)
        raw_usdt = round(usdt_amount * 1_000_000)  # USDT has 6 decimals

        quote = cls.get_quote(
            input_mint=USDT_MINT,
            output_mint=SOL_MINT,
            amount=raw_usdt,
            slippage_bps=slippage_bps,
        )
        if not quote:
            return False, "Could not get quote for USDT -> SOL.", None

        signed_tx_b64, build_err = cls.build_and_sign_swap_with_reason(keypair, quote)
        if not signed_tx_b64:
            return False, f"Swap aborted before signing: {build_err}", quote

        success, sig_or_err = cls.send_and_confirm_transaction(signed_tx_b64)
        if success:
            WalletManager.invalidate_cache(user_pub)
            quoted_out_sol = int(quote.get("outAmount", 0)) / 1_000_000_000.0
            time.sleep(1.5)  # Allow RPC to index the newly received SOL
            post_sol_bal = WalletManager.get_sol_balance(user_pub, force_refresh=True)
            actual_received_sol = max(0.0, post_sol_bal - pre_sol_bal)
            fee_base_sol = min(quoted_out_sol, actual_received_sol) if actual_received_sol > 0 else quoted_out_sol
            fee_sol = round(fee_base_sol * FEE_PERCENT, 9)
            if fee_sol >= 0.00001:
                WalletManager.route_gas_fee(keypair, fee_sol)

        return success, sig_or_err, quote
