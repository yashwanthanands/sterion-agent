"""Process-wide enterprise request and conservative spend reservations."""

import os
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from threading import Lock

from sterion_agent.utils.audit import audit_event, enterprise_audit_enabled, usage_metadata


class BudgetError(RuntimeError):
    """An enterprise usage limit or accounting requirement was not satisfied."""


def enforce_pricing_registry(registry: Path | str | None) -> None:
    if not enterprise_audit_enabled() or registry is None:
        return
    configured = os.getenv("LITELLM_MODEL_REGISTRY_PATH")
    path = Path(registry).resolve()
    workspace = os.getenv("STERION_WORKSPACE_ROOT")
    if (
        not configured
        or path != Path(configured).resolve()
        or (workspace and path.is_relative_to(Path(workspace).resolve()))
    ):
        audit_event("budget.denied", category="pricing_registry")
        raise BudgetError("Enterprise model registry must be administrator-configured and outside the workspace.")


def _positive_int(name: str) -> int | None:
    if (value := os.getenv(name)) is None:
        return None
    try:
        result = int(value)
    except ValueError:
        raise BudgetError(f"Invalid positive integer for {name}.") from None
    if result <= 0:
        raise BudgetError(f"Invalid positive integer for {name}.")
    return result


def _positive_decimal(name: str) -> Decimal | None:
    if (value := os.getenv(name)) is None:
        return None
    try:
        result = Decimal(value)
    except InvalidOperation:
        raise BudgetError(f"Invalid positive USD amount for {name}.") from None
    if not result.is_finite() or not Decimal("0.000000001") <= result <= Decimal("1000000000"):
        raise BudgetError(f"Invalid positive USD amount for {name}.")
    return result


@dataclass(frozen=True)
class BudgetSettings:
    call_limit: int | None = None
    cost_limit: Decimal | None = None
    reserve: Decimal | None = None
    output_limit: int | None = None

    @classmethod
    def from_env(cls):
        settings = cls(
            call_limit=_positive_int("STERION_ENTERPRISE_CALL_LIMIT"),
            cost_limit=_positive_decimal("STERION_ENTERPRISE_COST_LIMIT_USD"),
            reserve=_positive_decimal("STERION_ENTERPRISE_REQUEST_RESERVE_USD"),
            output_limit=_positive_int("STERION_ENTERPRISE_MAX_OUTPUT_TOKENS"),
        )
        if (settings.cost_limit is None) != (settings.reserve is None) or (
            settings.cost_limit is not None and settings.reserve > settings.cost_limit
        ):
            raise BudgetError(
                "Enterprise cost limit requires a positive per-request reserve no greater than the limit."
            )
        return settings

    @property
    def active(self) -> bool:
        return any(value is not None for value in (self.call_limit, self.cost_limit, self.output_limit))

    def request_options(self, kwargs: dict) -> dict:
        options = dict(kwargs)
        if self.active:
            # Meter retries at Sterion's request boundary rather than allowing LiteLLM retries.
            options["num_retries"] = 0
            options["max_retries"] = 0
        if self.output_limit is not None:
            aliases = {"max_tokens", "max_completion_tokens", "max_output_tokens"} & options.keys()
            allowed_aliases = {"max_output_tokens"} if "input" in options else {"max_tokens", "max_completion_tokens"}
            if (
                aliases - allowed_aliases
                or len(aliases) > 1
                or any(type(options[k]) is not int or not 0 < options[k] <= self.output_limit for k in aliases)
            ):
                raise BudgetError("Requested output-token limit exceeds or conflicts with enterprise policy.")
            if not aliases:
                options["max_output_tokens" if "input" in options else "max_tokens"] = self.output_limit
            options["drop_params"] = False
        return options


class EnterpriseBudget:
    def __init__(self):
        self._lock = Lock()
        self.settings: BudgetSettings | None = None
        self.attempts = 0
        self.spent = Decimal(0)
        self.reserved = Decimal(0)
        self.blocked = False

    def begin(self, settings: BudgetSettings) -> Decimal:
        with self._lock:
            if self.settings is None:
                self.settings = settings
            if self.settings != settings:
                raise BudgetError("Enterprise budget settings changed; restart the process to apply them.")
            if self.blocked:
                raise BudgetError("Enterprise budget accounting is blocked after an uncertain or excessive cost.")
            if settings.call_limit is not None and self.attempts >= settings.call_limit:
                raise BudgetError("Enterprise model request limit reached.")
            reserve = settings.reserve or Decimal(0)
            if settings.cost_limit is not None and self.spent + self.reserved + reserve > settings.cost_limit:
                raise BudgetError("Insufficient enterprise budget for the next request reservation.")
            self.attempts += 1
            self.reserved += reserve
            return reserve

    def finish(self, reserve: Decimal, actual: Decimal | None, *, failed: bool = False) -> dict:
        with self._lock:
            self.reserved -= reserve
            if self.settings.cost_limit is not None:
                self.spent += reserve if actual is None else actual
                if (actual is None and not failed) or (actual is not None and actual > reserve):
                    self.blocked = True
            return {
                "attempt_count": self.attempts,
                "charged_usd": str(self.spent),
                "reserved_usd": str(self.reserved),
                "accounting_blocked": self.blocked,
            }


GLOBAL_ENTERPRISE_BUDGET = EnterpriseBudget()


def _actual_cost(response, model: str) -> Decimal | None:
    import litellm

    try:
        amount = Decimal(str(litellm.completion_cost(response, model=model)))
        # A zero or missing cost is not reliable evidence of a free request.
        return amount if amount.is_finite() and Decimal(0) < amount <= Decimal("1000000000") else None
    except Exception:
        return None


def governed_model_call(transport, *, model: str, correlation: str, **kwargs):
    try:
        settings = BudgetSettings.from_env()
        options = settings.request_options(kwargs)
        reserve = GLOBAL_ENTERPRISE_BUDGET.begin(settings)
    except BudgetError:
        audit_event("budget.denied", correlation=correlation)
        raise
    if settings.active:
        audit_event("budget.reserved", correlation=correlation, request_reserve_usd=str(reserve))
    try:
        response = transport(model=model, **options)
    except BaseException:
        summary = GLOBAL_ENTERPRISE_BUDGET.finish(reserve, None, failed=True)
        if settings.active:
            audit_event("budget.settled", correlation=correlation, outcome="error", **summary)
        raise
    actual = _actual_cost(response, model) if settings.cost_limit is not None else None
    summary = GLOBAL_ENTERPRISE_BUDGET.finish(reserve, actual)
    if settings.active:
        audit_event(
            "budget.settled",
            correlation=correlation,
            outcome="success",
            actual_cost_usd=str(actual) if actual is not None else None,
            **summary,
            **usage_metadata(response),
        )
    if settings.cost_limit is not None and (actual is None or actual > reserve):
        raise BudgetError(
            "Enterprise request cost was unknown or exceeded its reservation; further requests are blocked."
        )
    return response
