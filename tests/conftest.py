"""
Shared test setup.

The suite checks pure logic only: no network, no Telegram, no real database
writes. It runs before every deploy (scripts/auto_update.sh), so it must stay
fast (seconds) and must not depend on the server's .env.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Never touch the real bot: dummy credentials, throwaway database location.
os.environ.setdefault("BOT_TOKEN", "123456:TEST")
os.environ.setdefault("ADMIN_ID", "1")
os.environ["GOOGLE_SPEECH_KEY"] = ""

logging.disable(logging.CRITICAL)
