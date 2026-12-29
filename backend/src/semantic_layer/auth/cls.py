from __future__ import annotations

import hashlib
from typing import Any, Literal

from semantic_layer.auth.context import CallerContext

MaskStrategy = Literal["phone", "email", "id_card", "last4", "hash", "redact"]
CLSAccessAction = Literal["allow_raw", "mask", "deny"]

VALID_MASK_STRATEGIES: frozenset[str] = frozenset(
    {"phone", "email", "id_card", "last4", "hash", "redact"}
)

_SENSITIVITY_DEFAULT_STRATEGY: dict[str, MaskStrategy] = {
    "pii_mask": "redact",
    "pii": "redact",
    "phone": "phone",
    "mobile": "phone",
    "email": "email",
    "id_card": "id_card",
    "last4": "last4",
    "hash": "hash",
    "redact": "redact",
    "restricted": "redact",
    "confidential": "redact",
}


def resolve_cls_policy(
    *,
    sensitivity: str | None = None,
    cls_policy: Any = None,
) -> dict[str, Any] | None:
    """Normalize shorthand ``sensitivity`` + optional ``cls_policy`` into a dict."""
    if sensitivity is None and cls_policy is None:
        return None

    allowed_roles: tuple[str, ...] = ()
    deny_roles: tuple[str, ...] = ()
    mask_strategy: MaskStrategy | None = None
    allow_filter = False
    allow_group_by = False

    if cls_policy is not None:
        allowed_roles = tuple(str(r) for r in (getattr(cls_policy, "allowed_roles", None) or ()))
        deny_roles = tuple(str(r) for r in (getattr(cls_policy, "deny_roles", None) or ()))
        raw_strat = getattr(cls_policy, "mask_strategy", None)
        if isinstance(raw_strat, str) and raw_strat in VALID_MASK_STRATEGIES:
            mask_strategy = raw_strat  # type: ignore[assignment]
        allow_filter = bool(getattr(cls_policy, "allow_filter", False))
        allow_group_by = bool(getattr(cls_policy, "allow_group_by", False))

    if mask_strategy is None and sensitivity is not None:
        key = sensitivity.strip().lower()
        mask_strategy = _SENSITIVITY_DEFAULT_STRATEGY.get(key, "redact")

    return {
        "sensitivity": sensitivity,
        "mask_strategy": mask_strategy,
        "allowed_roles": allowed_roles,
        "deny_roles": deny_roles,
        "allow_filter": allow_filter,
        "allow_group_by": allow_group_by,
    }


def evaluate_cls_access(
    caller: CallerContext | None,
    *,
    sensitivity: str | None = None,
    cls_policy: Any = None,
) -> tuple[CLSAccessAction, MaskStrategy | None]:
    """Return ``(action, mask_strategy)`` for ``caller`` on a field definition."""
    policy = resolve_cls_policy(sensitivity=sensitivity, cls_policy=cls_policy)
    if policy is None:
        return "allow_raw", None

    caller_roles = set(caller.roles) if caller is not None else set()
    deny_roles = set(policy["deny_roles"])
    allowed_roles = set(policy["allowed_roles"])
    strategy: MaskStrategy | None = policy["mask_strategy"]

    if deny_roles and (caller_roles & deny_roles):
        return "deny", None
    if sensitivity and sensitivity.strip().lower() == "restricted":
        if allowed_roles and (caller_roles & allowed_roles):
            return "allow_raw", None
        return "deny", None
    if allowed_roles and (caller_roles & allowed_roles):
        return "allow_raw", None
    if strategy is not None:
        return "mask", strategy
    return "allow_raw", None


def mask_value(value: Any, strategy: MaskStrategy) -> Any:
    """Apply deterministic dialect-independent masking to a single cell value."""
    if value is None:
        return None
    text = str(value)
    if not text:
        return ""

    if strategy == "redact":
        return "[REDACTED]"
    if strategy == "hash":
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
        return f"sha256:{digest}"
    if strategy == "last4":
        if len(text) <= 4:
            return "****"
        return f"{'*' * (len(text) - 4)}{text[-4:]}"
    if strategy == "phone":
        digits = text
        if len(digits) >= 7:
            return f"{digits[:3]}****{digits[-4:]}"
        return "****"
    if strategy == "email":
        if "@" not in text:
            return "***"
        local, domain = text.split("@", 1)
        prefix = local[:1] if local else ""
        return f"{prefix}***@{domain}"
    if strategy == "id_card":
        if len(text) >= 8:
            return f"{text[:3]}{'*' * (len(text) - 7)}{text[-4:]}"
        return "****"
    return "[REDACTED]"


__all__ = [
    "VALID_MASK_STRATEGIES",
    "CLSAccessAction",
    "MaskStrategy",
    "evaluate_cls_access",
    "mask_value",
    "resolve_cls_policy",
]
