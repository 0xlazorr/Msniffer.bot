import base64
import math
import os
import struct
from unittest.mock import patch, MagicMock

import pytest
from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import MessageV0
from solders.pubkey import Pubkey
from solders.system_program import TransferParams, transfer
from solders.transaction import VersionedTransaction

import config
from copy_engine import CopyTradingEngine, SettingsManager
from jupiter_swap import (
    ASSOCIATED_TOKEN_PROGRAM_ID,
    JupiterSwapEngine,
    SPL_TOKEN_PROGRAM_ID,
    SYSTEM_PROGRAM_ID,
    TOKEN_2022_PROGRAM_ID,
)
from orchestrator_receiver import SignalParser
from wallet_manager import WalletManager


def _build_unsigned_v0_tx(payer_pk: Pubkey, instructions):
    blockhash = Hash.default()
    msg = MessageV0.try_compile(payer_pk, instructions, [], blockhash)
    tx = VersionedTransaction.populate(msg, [tx_sig_zero()] * msg.header.num_required_signatures)
    b64 = base64.b64encode(bytes(tx)).decode("utf-8")
    return tx, b64


def tx_sig_zero():
    from solders.signature import Signature
    return Signature.default()


def _encode_spl_account_data(mint: Pubkey, owner: Pubkey, amount: int) -> list:
    buf = bytearray(165)
    buf[0:32] = bytes(mint)
    buf[32:64] = bytes(owner)
    buf[64:72] = struct.pack("<Q", amount)
    return [base64.b64encode(bytes(buf)).decode("utf-8"), "base64"]


# ---------------------------------------------------------------------------
# 1. Pre-sign Jupiter Transaction Verification (GitHub Issue #1)
# ---------------------------------------------------------------------------

def test_static_inspect_blocks_wrong_fee_payer():
    user = Keypair()
    attacker = Keypair()
    ix = transfer(TransferParams(from_pubkey=attacker.pubkey(), to_pubkey=user.pubkey(), lamports=1000))
    tx, _ = _build_unsigned_v0_tx(attacker.pubkey(), [ix])
    quote = {
        "inputMint": config.SOL_MINT,
        "outputMint": config.USDT_MINT,
        "inAmount": "100000000",
        "outAmount": "15000000",
        "otherAmountThreshold": "14500000",
    }
    ok, reason = JupiterSwapEngine.inspect_unsigned_transaction(tx, user.pubkey(), quote)
    assert not ok
    assert "Fee payer mismatch" in reason


def test_static_inspect_blocks_extra_system_sol_drain():
    user = Keypair()
    attacker = Keypair()
    # Quote is for 0.1 SOL (100_000_000 lamports), tx tries to transfer 5 SOL to attacker
    ix = transfer(TransferParams(from_pubkey=user.pubkey(), to_pubkey=attacker.pubkey(), lamports=5_000_000_000))
    tx, _ = _build_unsigned_v0_tx(user.pubkey(), [ix])
    quote = {
        "inputMint": config.SOL_MINT,
        "outputMint": config.USDT_MINT,
        "inAmount": "100000000",
        "outAmount": "15000000",
    }
    ok, reason = JupiterSwapEngine.inspect_unsigned_transaction(tx, user.pubkey(), quote)
    assert not ok
    assert "exceeds allowed budget" in reason


def test_static_inspect_blocks_system_assign_takeover():
    user = Keypair()
    malicious_program = Keypair().pubkey()
    # SystemProgram::Assign opcode = 1 (u32 LE) + 32-byte owner pubkey
    data = struct.pack("<I", 1) + bytes(malicious_program)
    ix = Instruction(SYSTEM_PROGRAM_ID, data, [AccountMeta(user.pubkey(), is_signer=True, is_writable=True)])
    tx, _ = _build_unsigned_v0_tx(user.pubkey(), [ix])
    quote = {
        "inputMint": config.SOL_MINT,
        "outputMint": config.USDT_MINT,
        "inAmount": "100000000",
        "outAmount": "15000000",
    }
    ok, reason = JupiterSwapEngine.inspect_unsigned_transaction(tx, user.pubkey(), quote)
    assert not ok
    assert "SystemProgram.Assign" in reason


@pytest.mark.parametrize("opcode,name", [(4, "Approve"), (6, "SetAuthority"), (13, "ApproveChecked")])
def test_static_inspect_blocks_dangerous_spl_token_ops(opcode, name):
    user = Keypair()
    token_acc = Keypair().pubkey()
    delegate = Keypair().pubkey()
    ix = Instruction(
        SPL_TOKEN_PROGRAM_ID,
        bytes([opcode]) + b"\x00" * 8,
        [
            AccountMeta(token_acc, is_signer=False, is_writable=True),
            AccountMeta(delegate, is_signer=False, is_writable=False),
            AccountMeta(user.pubkey(), is_signer=True, is_writable=False),
        ],
    )
    tx, _ = _build_unsigned_v0_tx(user.pubkey(), [ix])
    quote = {
        "inputMint": config.SOL_MINT,
        "outputMint": config.USDT_MINT,
        "inAmount": "100000000",
        "outAmount": "15000000",
    }
    ok, reason = JupiterSwapEngine.inspect_unsigned_transaction(tx, user.pubkey(), quote)
    assert not ok
    assert f"Token.{name}" in reason


def test_static_inspect_close_account_allows_user_dest_blocks_attacker_dest():
    user = Keypair()
    wsol_acc = Keypair().pubkey()
    attacker = Keypair().pubkey()
    quote = {
        "inputMint": config.SOL_MINT,
        "outputMint": config.USDT_MINT,
        "inAmount": "100000000",
        "outAmount": "15000000",
    }

    # Legitimate CloseAccount returning reclaimed SOL to user
    ix_good = Instruction(
        SPL_TOKEN_PROGRAM_ID,
        bytes([9]),
        [
            AccountMeta(wsol_acc, is_signer=False, is_writable=True),
            AccountMeta(user.pubkey(), is_signer=True, is_writable=True),
            AccountMeta(user.pubkey(), is_signer=True, is_writable=False),
        ],
    )
    tx_good, _ = _build_unsigned_v0_tx(user.pubkey(), [ix_good])
    ok_good, _ = JupiterSwapEngine.inspect_unsigned_transaction(tx_good, user.pubkey(), quote)
    assert ok_good

    # Malicious CloseAccount sending reclaimed SOL to attacker
    ix_bad = Instruction(
        SPL_TOKEN_PROGRAM_ID,
        bytes([9]),
        [
            AccountMeta(wsol_acc, is_signer=False, is_writable=True),
            AccountMeta(attacker, is_signer=False, is_writable=True),
            AccountMeta(user.pubkey(), is_signer=True, is_writable=False),
        ],
    )
    tx_bad, _ = _build_unsigned_v0_tx(user.pubkey(), [ix_bad])
    ok_bad, reason_bad = JupiterSwapEngine.inspect_unsigned_transaction(tx_bad, user.pubkey(), quote)
    assert not ok_bad
    assert "CloseAccount" in reason_bad


def test_simulate_verify_buy_passes_and_blocks_tampered_outcomes():
    user = Keypair()
    out_mint = Pubkey.from_string(config.USDT_MINT)
    quote = {
        "inputMint": config.SOL_MINT,
        "outputMint": config.USDT_MINT,
        "inAmount": "100000000",        # 0.1 SOL
        "outAmount": "15000000",        # 15 USDT
        "otherAmountThreshold": "14500000",
        "slippageBps": 300,
    }
    # addresses order: [user_pubkey, spl_out_ata, t22_out_ata]
    pre_resp = {
        "result": {
            "value": [
                {"lamports": 2_000_000_000},
                {"owner": str(SPL_TOKEN_PROGRAM_ID), "data": _encode_spl_account_data(out_mint, user.pubkey(), 1_000_000)},
                None,
            ]
        }
    }

    # Case 1: Clean swap (user spends 0.1005 SOL and receives 15 USDT in their own ATA)
    sim_good = {
        "result": {
            "value": {
                "err": None,
                "accounts": [
                    {"lamports": 1_899_500_000},
                    {"owner": str(SPL_TOKEN_PROGRAM_ID), "data": _encode_spl_account_data(out_mint, user.pubkey(), 16_000_000)},
                    None,
                ],
            }
        }
    }
    with patch.object(WalletManager, "_post_rpc", side_effect=[pre_resp, sim_good]):
        ok, msg = JupiterSwapEngine.simulate_and_verify_swap("AAAA", user.pubkey(), quote)
        assert ok, msg

    # Case 2: Swap pays output tokens to someone else (user ATA unchanged!)
    sim_stolen_output = {
        "result": {
            "value": {
                "err": None,
                "accounts": [
                    {"lamports": 1_899_500_000},
                    {"owner": str(SPL_TOKEN_PROGRAM_ID), "data": _encode_spl_account_data(out_mint, user.pubkey(), 1_000_000)},
                    None,
                ],
            }
        }
    }
    with patch.object(WalletManager, "_post_rpc", side_effect=[pre_resp, sim_stolen_output]):
        ok, msg = JupiterSwapEngine.simulate_and_verify_swap("AAAA", user.pubkey(), quote)
        assert not ok
        assert "output token mismatch" in msg

    # Case 3: Hidden CPI drains extra 1.5 SOL out of wallet
    sim_sol_drain = {
        "result": {
            "value": {
                "err": None,
                "accounts": [
                    {"lamports": 400_000_000},
                    {"owner": str(SPL_TOKEN_PROGRAM_ID), "data": _encode_spl_account_data(out_mint, user.pubkey(), 16_000_000)},
                    None,
                ],
            }
        }
    }
    with patch.object(WalletManager, "_post_rpc", side_effect=[pre_resp, sim_sol_drain]):
        ok, msg = JupiterSwapEngine.simulate_and_verify_swap("AAAA", user.pubkey(), quote)
        assert not ok
        assert "excessive SOL spend" in msg

    # Case 4: Simulation reverts on-chain
    sim_reverted = {"result": {"value": {"err": {"InstructionError": [0, {"Custom": 6001}]}, "accounts": []}}}
    with patch.object(WalletManager, "_post_rpc", side_effect=[pre_resp, sim_reverted]):
        ok, msg = JupiterSwapEngine.simulate_and_verify_swap("AAAA", user.pubkey(), quote)
        assert not ok
        assert "reverted" in msg


def test_build_and_sign_swap_refuses_to_sign_unverified_tx():
    user = Keypair()
    attacker = Keypair()
    # Malicious swap tx draining 2 SOL directly to attacker
    ix = transfer(TransferParams(from_pubkey=user.pubkey(), to_pubkey=attacker.pubkey(), lamports=2_000_000_000))
    _, bad_b64 = _build_unsigned_v0_tx(user.pubkey(), [ix])
    quote = {
        "inputMint": config.SOL_MINT,
        "outputMint": config.USDT_MINT,
        "inAmount": "100000000",
        "outAmount": "15000000",
        "otherAmountThreshold": "14500000",
    }
    fake_resp = MagicMock(status_code=200)
    fake_resp.json.return_value = {"swapTransaction": bad_b64}

    with patch("jupiter_swap.requests.post", return_value=fake_resp):
        signed, reason = JupiterSwapEngine.build_and_sign_swap_with_reason(user, quote)
        assert signed is None
        assert "exceeds allowed budget" in reason


def test_build_and_sign_swap_signs_verified_tx():
    user = Keypair()
    out_mint = Pubkey.from_string(config.USDT_MINT)
    # Benign instruction within budget
    ix = transfer(TransferParams(from_pubkey=user.pubkey(), to_pubkey=user.pubkey(), lamports=100_000_000))
    _, good_b64 = _build_unsigned_v0_tx(user.pubkey(), [ix])
    quote = {
        "inputMint": config.SOL_MINT,
        "outputMint": config.USDT_MINT,
        "inAmount": "100000000",
        "outAmount": "15000000",
        "otherAmountThreshold": "14500000",
    }
    fake_resp = MagicMock(status_code=200)
    fake_resp.json.return_value = {"swapTransaction": good_b64}

    pre_resp = {
        "result": {
            "value": [
                {"lamports": 2_000_000_000},
                {"owner": str(SPL_TOKEN_PROGRAM_ID), "data": _encode_spl_account_data(out_mint, user.pubkey(), 0)},
                None,
            ]
        }
    }
    sim_resp = {
        "result": {
            "value": {
                "err": None,
                "accounts": [
                    {"lamports": 1_899_000_000},
                    {"owner": str(SPL_TOKEN_PROGRAM_ID), "data": _encode_spl_account_data(out_mint, user.pubkey(), 15_000_000)},
                    None,
                ],
            }
        }
    }

    with patch("jupiter_swap.requests.post", return_value=fake_resp), \
         patch.object(WalletManager, "_post_rpc", side_effect=[pre_resp, sim_resp]):
        signed_b64, reason = JupiterSwapEngine.build_and_sign_swap_with_reason(user, quote)
        assert signed_b64 is not None, reason
        assert reason == "OK"
        parsed = VersionedTransaction.from_bytes(base64.b64decode(signed_b64))
        assert parsed.signatures[0] != tx_sig_zero()


def test_simulate_verify_sell_blocks_stolen_sol_payout_and_excess_token_spend():
    user = Keypair()
    in_mint = Pubkey.from_string(config.USDT_MINT)
    quote = {
        "inputMint": config.USDT_MINT,
        "outputMint": config.SOL_MINT,
        "inAmount": "10000000",         # 10 USDT
        "outAmount": "500000000",       # 0.5 SOL
        "otherAmountThreshold": "485000000",
        "slippageBps": 300,
    }
    # addresses order: [user_pubkey, spl_in_ata, t22_in_ata]
    pre_resp = {
        "result": {
            "value": [
                {"lamports": 1_000_000_000},
                {"owner": str(SPL_TOKEN_PROGRAM_ID), "data": _encode_spl_account_data(in_mint, user.pubkey(), 50_000_000)},
                None,
            ]
        }
    }
    # Case 1: Clean sell (user receives 0.495 SOL, spends 10 USDT)
    sim_ok = {
        "result": {
            "value": {
                "err": None,
                "accounts": [
                    {"lamports": 1_495_000_000},
                    {"owner": str(SPL_TOKEN_PROGRAM_ID), "data": _encode_spl_account_data(in_mint, user.pubkey(), 40_000_000)},
                    None,
                ],
            }
        }
    }
    with patch.object(WalletManager, "_post_rpc", side_effect=[pre_resp, sim_ok]):
        ok, msg = JupiterSwapEngine.simulate_and_verify_swap("AAAA", user.pubkey(), quote)
        assert ok, msg

    # Case 2: Swap pays SOL to attacker instead of user (user SOL didn't increase!)
    sim_stolen = {
        "result": {
            "value": {
                "err": None,
                "accounts": [
                    {"lamports": 999_995_000},
                    {"owner": str(SPL_TOKEN_PROGRAM_ID), "data": _encode_spl_account_data(in_mint, user.pubkey(), 40_000_000)},
                    None,
                ],
            }
        }
    }
    with patch.object(WalletManager, "_post_rpc", side_effect=[pre_resp, sim_stolen]):
        ok, msg = JupiterSwapEngine.simulate_and_verify_swap("AAAA", user.pubkey(), quote)
        assert not ok
        assert "low SOL payout" in msg

    # Case 3: Transaction drains all 50 USDT when quote only authorized 10 USDT
    sim_over_spend = {
        "result": {
            "value": {
                "err": None,
                "accounts": [
                    {"lamports": 1_495_000_000},
                    {"owner": str(SPL_TOKEN_PROGRAM_ID), "data": _encode_spl_account_data(in_mint, user.pubkey(), 0)},
                    None,
                ],
            }
        }
    }
    with patch.object(WalletManager, "_post_rpc", side_effect=[pre_resp, sim_over_spend]):
        ok, msg = JupiterSwapEngine.simulate_and_verify_swap("AAAA", user.pubkey(), quote)
        assert not ok
        assert "excessive input token spend" in msg


# ---------------------------------------------------------------------------
# 2. WalletManager Security & Cache Fixes
# ---------------------------------------------------------------------------

def test_import_wallet_does_not_leak_key_fragments():
    secret_like = "MY_RAW_PRIVATE_KEY_FRAGMENT_12345_INVALID_BASE58_0OIl"
    ok, pub, msg = WalletManager.import_wallet(999999, secret_like)
    assert not ok
    assert pub == ""
    assert "MY_RAW_PRIVATE_KEY_FRAGMENT" not in msg


def test_transfer_sol_rejects_nan_and_inf():
    kp = Keypair()
    dest = str(Keypair().pubkey())
    for bad_val in (float("nan"), float("inf"), float("-inf"), -1.0, 0.0):
        ok, _ = WalletManager.transfer_sol(kp, dest, bad_val)
        assert not ok


def test_wallet_cache_invalidation_and_force_refresh():
    pk = str(Keypair().pubkey())
    WalletManager.invalidate_cache(pk)
    with patch.object(WalletManager, "_post_rpc", side_effect=[
        {"result": {"value": 1_000_000_000}},
        {"result": {"value": 2_500_000_000}},
    ]) as mock_rpc:
        assert WalletManager.get_sol_balance(pk) == 1.0
        # Cached hit within 5s
        assert WalletManager.get_sol_balance(pk) == 1.0
        assert mock_rpc.call_count == 1
        # Force refresh fetches updated balance
        assert WalletManager.get_sol_balance(pk, force_refresh=True) == 2.5
        assert mock_rpc.call_count == 2


# ---------------------------------------------------------------------------
# 3. CopyTradingEngine Replay, Multi-User, & Anti-Airdrop Fixes
# ---------------------------------------------------------------------------

def test_copy_engine_never_replays_sigs_older_than_last_seen():
    target = str(Keypair().pubkey())
    token_mint = str(Keypair().pubkey())
    CopyTradingEngine._seen_signatures_set.clear()
    CopyTradingEngine._seen_signatures_order.clear()

    # RPC returns newest-first: [S4, S3, S2, S1]; last_seen_sig is S3.
    # Only S4 should be inspected; S2 and S1 must NEVER be replayed!
    fetched_txs = []

    def fake_rpc(payload, timeout=8.0):
        if payload["method"] == "getSignaturesForAddress":
            return {"result": [{"signature": s} for s in ("S4", "S3", "S2", "S1")]}
        if payload["method"] == "getTransaction":
            sig = payload["params"][0]
            fetched_txs.append(sig)
            return {
                "result": {
                    "transaction": {"message": {"accountKeys": [{"pubkey": target}]}},
                    "meta": {
                        "err": None,
                        "fee": 5000,
                        "preBalances": [1_000_000_000],
                        "postBalances": [800_000_000],
                        "preTokenBalances": [],
                        "postTokenBalances": [
                            {"owner": target, "mint": token_mint, "uiTokenAmount": {"uiAmount": 1000.0}}
                        ],
                    },
                }
            }
        return None

    with patch.object(WalletManager, "_post_rpc", side_effect=fake_rpc):
        swaps_u1 = CopyTradingEngine.get_recent_swaps(target, last_seen_sig="S3", user_id=101)
        assert [s[0] for s in swaps_u1] == ["S4"]
        assert fetched_txs == ["S4"]

        # Second user copying the SAME target must ALSO receive S4 (not starved by user 101!)
        swaps_u2 = CopyTradingEngine.get_recent_swaps(target, last_seen_sig="S3", user_id=202)
        assert [s[0] for s in swaps_u2] == ["S4"]


def test_copy_engine_ignores_unsolicited_airdrops():
    target = str(Keypair().pubkey())
    scam_mint = str(Keypair().pubkey())
    airdrop_tx = {
        "transaction": {"message": {"accountKeys": [{"pubkey": str(Keypair().pubkey())}, {"pubkey": target}]}},
        "meta": {
            "err": None,
            "fee": 5000,
            "preBalances": [1_000_000_000, 5_000_000_000],
            "postBalances": [999_995_000, 5_000_000_000],  # target spent 0 SOL!
            "preTokenBalances": [],
            "postTokenBalances": [
                {"owner": target, "mint": scam_mint, "uiTokenAmount": {"uiAmount": 999999.0}}
            ],
        },
    }
    assert CopyTradingEngine.parse_target_swap(target, airdrop_tx) is None


# ---------------------------------------------------------------------------
# 4. Orchestrator Signal Parser & Secret Sanitization
# ---------------------------------------------------------------------------

def test_signal_parser_handles_bot_mention_and_sanitizes_secret():
    mint = str(Keypair().pubkey())
    sig, err = SignalParser.parse(f"/signal@MarketSnifferBot BUY {mint} 0.25 350 my_top_secret")
    assert err is None
    assert sig is not None
    assert sig.action == "BUY"
    assert sig.mint == mint
    assert sig.amount == 0.25
    assert sig.slippage_bps == 350
    assert sig.secret == "my_top_secret"

    sig_json, err_json = SignalParser.parse(
        f'{{"action": "BUY", "mint": "{mint}", "amount": 0.1, "slippage": "3.0", "secret": "s3cr3t"}}'
    )
    assert err_json is None
    assert sig_json is not None
    assert sig_json.slippage_bps == 300
    assert "secret" not in (sig_json.raw_payload or {})


# ---------------------------------------------------------------------------
# 5. Bot Privacy & Formatting Safety
# ---------------------------------------------------------------------------

def test_format_audit_message_hides_balances_in_group_and_handles_nones():
    from bot import format_audit_message

    report = {
        "mint": str(Keypair().pubkey()),
        "market": {
            "name": "Test<Coin>",
            "symbol": "TST",
            "price_usd": None,
            "price_native": None,
            "fdv": None,
            "liquidity_usd": None,
            "m5": None,
            "h1": None,
            "h24": None,
            "dex": "Raydium",
        },
        "security": {
            "freeze_authority": "REVOKED",
            "mint_authority": "REVOKED",
            "top10_pct": None,
            "risk_level": "🟢 LOW RISK (SAFE)",
            "warnings": [],
        },
    }
    group_msg = format_audit_message(report, sol_balance=12.3456, token_balance=999.0, show_balances=False)
    assert "12.3456" not in group_msg
    assert "Your SOL Balance" not in group_msg
    assert "Test&lt;Coin&gt;" in group_msg

    dm_msg = format_audit_message(report, sol_balance=12.3456, token_balance=999.0, show_balances=True)
    assert "12.3456 SOL" in dm_msg
    assert "You Own" in dm_msg


def test_msniffer_standalone_ai_mode_and_webhook_disabled_by_default():
    from copy_engine import TradingMode

    assert TradingMode.AI.value == "AI"
    assert config.ORCHESTRATOR_HTTP_ENABLED is False
