from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlglot import exp

from semantic_layer.compiler.cte_builder import GrainSubPlan
from semantic_layer.compiler.dialect import BindContext
from semantic_layer.domain.dsl_schema import DSLValidationError, SelfHealingError
from semantic_layer.domain.ir import DomainIR, EntityIR
from semantic_layer.domain.yaml_schema import RLSPolicy


def _raise_rls_error(error_code: str, message: str, details: dict[str, Any]) -> None:
    raise DSLValidationError(
        SelfHealingError(
            error_code=error_code,
            http_status=403,
            retryable_by_agent=False,
            message=message,
            details=details,
            suggested_fix="Provide an authorized caller context with the required claims.",
        )
    )


def _claim(context: Any, key: str) -> Any:
    if isinstance(context, Mapping):
        return context.get(key)
    return getattr(context, key, None)


def _roles(context: Any) -> tuple[Any, ...]:
    value = _claim(context, "roles")
    if value is None or isinstance(value, str):
        return (value,) if value else ()
    if isinstance(value, Sequence):
        return tuple(value)
    return ()


def _is_empty_claim(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return len(value) == 0
    return False


_SUPPORTED_SCALARS = (str, bytes, bytearray, bool, int, float, Decimal, date, datetime, time, UUID)


def _validate_claim_shape(value: Any, *, policy: RLSPolicy | None, entity_key: str) -> None:
    """Reject values that cannot safely be passed to the configured driver."""
    if isinstance(value, _SUPPORTED_SCALARS):
        return
    if isinstance(value, (tuple, list)):
        if not value:
            return
        for item in value:
            _validate_claim_shape(item, policy=policy, entity_key=entity_key)
        return
    _raise_rls_error(
        "RLS_CONTEXT_INVALID",
        "RLS claim has an unsupported value shape.",
        {
            "entity": entity_key,
            "policy": policy.name if policy is not None else None,
            "context_key": policy.context_key if policy is not None else "tenant_id",
            "value_type": type(value).__name__,
        },
    )


def _scalar_claim(value: Any, policy: RLSPolicy, entity_key: str) -> Any:
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        if len(value) != 1:
            _raise_rls_error(
                "RLS_POLICY_MISCONFIGURED",
                f"RLS policy '{policy.name}' requires one scalar claim value for eq.",
                {"entity": entity_key, "policy": policy.name, "operator": policy.operator},
            )
        return value[0]
    return value


def _in_claim(value: Any) -> tuple[Any, ...]:
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        return tuple(value)
    return (value,)


class RLSInjector:
    """Inject fail-closed, scan-level RLS predicates into grain sub-plans."""

    def inject(
        self,
        *,
        grain_plans: Sequence[GrainSubPlan],
        domain_ir: DomainIR,
        bind_ctx: BindContext,
        caller_context: Any | None = None,
        audit_metadata: list[dict[str, str]] | None = None,
    ) -> Sequence[GrainSubPlan]:
        touched: list[tuple[GrainSubPlan, str, EntityIR, str | None]] = []
        for grain in grain_plans:
            root_key = grain.join_plan.root.entity_key
            root_entity = grain.join_plan.root.entity
            touched.append((grain, root_key, root_entity, grain.join_plan.root_alias))
            for node in grain.join_plan.joins:
                touched.append((grain, node.entity_key, node.entity, node.alias))

        if domain_ir.allowed_tenants:
            if caller_context is None:
                _raise_rls_error(
                    "RLS_CONTEXT_MISSING",
                    "Authenticated caller context is required for tenant-restricted domains.",
                    {"domain": domain_ir.domain},
                )
            tenant_id = _claim(caller_context, "tenant_id")
            if _is_empty_claim(tenant_id):
                _raise_rls_error(
                    "RLS_CONTEXT_MISSING",
                    "A non-empty tenant_id is required for tenant-restricted domains.",
                    {"domain": domain_ir.domain},
                )
            _validate_claim_shape(tenant_id, policy=None, entity_key="<domain>")
            if not isinstance(tenant_id, (str, bytes, bytearray, int, float, bool, Decimal, date, datetime, time, UUID)):
                _raise_rls_error(
                    "RLS_CONTEXT_INVALID",
                    "tenant_id must be a scalar value for tenant authorization.",
                    {"domain": domain_ir.domain, "value_type": type(tenant_id).__name__},
                )
            if tenant_id not in domain_ir.allowed_tenants:
                _raise_rls_error(
                    "TENANT_FORBIDDEN",
                    f"Tenant '{tenant_id}' is not authorized for domain '{domain_ir.domain}'.",
                    {"domain": domain_ir.domain},
                )

        if any(entity.rls_policies for _, _, entity, _ in touched) and caller_context is None:
            _raise_rls_error(
                "RLS_CONTEXT_MISSING",
                "Authenticated caller context is required for RLS-protected entities.",
                {"domain": domain_ir.domain},
            )

        output: dict[int, GrainSubPlan] = {}
        for grain, entity_key, entity, alias in touched:
            if not entity.rls_policies or id(grain) in output:
                continue
            output[id(grain)] = self._copy_plan(grain)

        for grain, entity_key, entity, alias in touched:
            for policy in entity.rls_policies:
                if set(_roles(caller_context)) & set(policy.bypass_roles):
                    if audit_metadata is not None:
                        audit_metadata.append(
                            {"entity": entity_key, "policy": policy.name, "action": "bypassed"}
                        )
                    continue
                value = _claim(caller_context, policy.context_key)
                if _is_empty_claim(value):
                    _raise_rls_error(
                        "RLS_CONTEXT_MISSING",
                        f"RLS claim '{policy.context_key}' is required by policy '{policy.name}'.",
                        {"entity": entity_key, "policy": policy.name, "context_key": policy.context_key},
                    )
                _validate_claim_shape(value, policy=policy, entity_key=entity_key)
                target = output.get(id(grain))
                if target is None:
                    target = self._copy_plan(grain)
                    output[id(grain)] = target
                predicate = self._predicate(policy, value, alias, entity_key, bind_ctx)
                if alias == grain.join_plan.root_alias:
                    target.where_predicates.append(exp.Paren(this=predicate))
                else:
                    target.join_rls_predicates.setdefault(alias or "", []).append(predicate)

        return [output.get(id(grain), self._copy_plan(grain)) for grain in grain_plans]

    @staticmethod
    def _copy_plan(grain: GrainSubPlan) -> GrainSubPlan:
        return deepcopy(grain)

    @staticmethod
    def _predicate(
        policy: RLSPolicy,
        value: Any,
        alias: str | None,
        entity_key: str,
        bind_ctx: BindContext,
    ) -> exp.Expression:
        column = exp.column(policy.column, table=alias)
        if policy.operator == "eq":
            return exp.EQ(this=column, expression=bind_ctx.add_param(_scalar_claim(value, policy, entity_key)))
        values = _in_claim(value)
        return exp.In(this=column, expressions=[bind_ctx.add_param(item) for item in values])
