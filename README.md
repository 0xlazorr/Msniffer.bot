# Msniffer.bot

Standalone Solana Telegram trading bot supporting manual swaps, copy trading, built-in AI trading mode, token risk auditing, and encrypted local wallet management.

## Security Model

- Pre-sign transaction verification in `jupiter_swap.py` performs static instruction checks (single fee payer/signer, blocks unauthorized `Assign`, `Approve`, `SetAuthority`, oversized SOL transfers, and redirected `CloseAccount`) and simulates unsigned transactions via Solana RPC (`simulateTransaction`) to verify balance deltas before signing.
- Encrypted wallet keystore with restrictive permissions and atomic writes.
- Optional HTTP orchestrator webhook is disabled by default (`ORCHESTRATOR_HTTP_ENABLED=false`).

## Setup

1. Install dependencies:
   ```bash
   python3 -m venv venv
   ./venv/bin/pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env` and fill in `TELEGRAM_BOT_TOKEN`, `SOLANA_RPC_URL`, `ADMIN_USER_ID`, and wallet encryption settings.

## Running

```bash
./start.sh
```

Or directly:
```bash
python3 bot.py
```

## Tests

```bash
PYTHONPATH=. pytest -q tests/test_security_and_fixes.py
```
