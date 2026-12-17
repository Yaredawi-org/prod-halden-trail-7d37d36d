import json
from pathlib import Path
from typing import Dict, Any
from halden_bot.main import Policy


def load_policy_from_file(path: str) -> Policy:
    with open(path, 'r') as f:
        data = json.load(f)
    return Policy.from_dict(data)


def save_policy_to_file(policy: Policy, path: str):
    with open(path, 'w') as f:
        json.dump(policy.to_dict(), f, indent=2)


def get_default_policy_path() -> Path:
    return Path(__file__).parent / "policy.json"


DEFAULT_POLICY_JSON = {
    "test_mode_only": True,
    "idempotency_required": True,
    "standard_window_days": 14,
    "window_days": 14,
    "late_window_days": 60,
    "defect_window_days": 365,
    "approval_limit_usd": 300.0,
    "fee_usd": 0.0,
    "label_fee_usd": 0.0,
    "incomplete_deduction_pct": 0.0,
    "deduction_pct": 0.0,
    "late_credit_bonus_pct": 0.0,
    "bonus_pct": 0.0,
    "max_history_count": 3,
    "approval_channel": "#it-ops",
    "reply_signature": "\u2014 Automated Refund Bot",
    "loan_max_duration_days": 14,
    "hardware_approval_amount_usd": 300,
    "use_idempotency_key": True,
    "schedule_overdue_check": "daily",
    "virtual_now": "2026-12-15T11:00:00Z",
    "refund_amount_limit_usd": None,
    "refund_product_categories_excluded": [],
    "refund_time_window_days": None,
    "escalation_channels": ["#it-ops"]
}
