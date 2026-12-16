import pytest
from sqlglot import exp

from semantic_layer.compiler.cte_builder import GrainSubPlan
from semantic_layer.compiler.dialect import BindContext, render_query
from semantic_layer.compiler.join_planner import JoinPathPlanner
from semantic_layer.compiler.rls_injector import RLSInjector
from semantic_layer.domain.dsl_schema import DSLValidationError
from semantic_layer.domain.ir import build_domain_ir
from semantic_layer.domain.yaml_schema import DomainBundle


def _ir(*, allowed_tenants=(), policies=()):
    bundle = DomainBundle.model_validate(
        {
            "version": "1",
            "domain": "d",
            "datasource": "db",
            "allowed_tenants": list(allowed_tenants),
            "entities": [
                {
                    "name": "orders", "primary_key": "id", "physical_source": {"table": "orders"},
                    "rls_policies": list(policies),
                    "measures": [{"name": "amount", "column": "amount", "type": "decimal"}],
                    "dimensions": [{"name": "customer_id", "column": "customer_id", "type": "integer"}],
                    "relationships": [{"name": "customer", "target_entity": "customers", "cardinality": "many_to_one", "join_on": "orders.customer_id = customers.id"}],
                },
                {
                    "name": "customers", "primary_key": "id", "physical_source": {"table": "customers"},
                    "rls_policies": [{"name": "customer_tenant", "column": "tenant_id", "context_key": "tenant_id"}],
                    "dimensions": [{"name": "name", "column": "name", "type": "string"}],
                },
            ],
        }
    )
    return build_domain_ir(bundle)


def _plan(ir):
    jp = JoinPathPlanner.plan_for_grain("orders", ["customer.name"], {}, ir)
    return GrainSubPlan(entity_key="orders", join_plan=jp)


def test_injects_root_and_join_policies_as_bound_predicates():
    ir = _ir(policies=[{"name": "tenant", "column": "tenant_id", "context_key": "tenant_id"}])
    plan = _plan(ir)
    ctx = BindContext()
    out = RLSInjector().inject(grain_plans=[plan], domain_ir=ir, bind_ctx=ctx, caller_context={"tenant_id": "T1"})
    assert out is not None and out[0] is not plan
    assert len(out[0].where_predicates) == 1
    assert len(out[0].join_rls_predicates[out[0].join_plan.joins[0].alias]) == 1
    assert ctx.params == ["T1", "T1"]
    sql, params, _ = render_query(exp.select("1").from_("orders"), ctx, "postgresql")
    assert params == []  # predicates are rendered by CTEBuilder; values remain bound in context
    assert "T1" not in sql


def test_allowed_tenants_requires_context_even_without_touched_rls_entities():
    ir = _ir(allowed_tenants=("Tenant-A",))
    with pytest.raises(DSLValidationError) as exc:
        RLSInjector().inject(
            grain_plans=[], domain_ir=ir, bind_ctx=BindContext(), caller_context=None
        )
    assert exc.value.error.error_code == "RLS_CONTEXT_MISSING"


def test_allowed_tenants_rejects_empty_tenant_id():
    ir = _ir(allowed_tenants=("Tenant-A",))
    with pytest.raises(DSLValidationError) as exc:
        RLSInjector().inject(
            grain_plans=[], domain_ir=ir, bind_ctx=BindContext(), caller_context={"tenant_id": ""}
        )
    assert exc.value.error.error_code == "RLS_CONTEXT_MISSING"


def test_bypass_audit_is_request_scoped_and_propagated():
    ir = _ir(
        policies=[
            {
                "name": "tenant",
                "column": "tenant_id",
                "context_key": "tenant_id",
                "bypass_roles": ["auditor"],
            }
        ]
    )
    audit: list[dict[str, str]] = []
    result = RLSInjector().inject(
        grain_plans=[_plan(ir)],
        domain_ir=ir,
        bind_ctx=BindContext(),
        caller_context={"tenant_id": "T1", "roles": ["auditor"]},
        audit_metadata=audit,
    )
    assert audit == [{"entity": "orders", "policy": "tenant", "action": "bypassed"}]
    assert result[0].where_predicates == []
    assert not hasattr(RLSInjector(), "audit_metadata")


@pytest.mark.parametrize("value", [{"tenant": "T1"}, object()])
def test_rejects_unsupported_claim_shapes_before_binding(value):
    ir = _ir(policies=[{"name": "tenant", "column": "tenant_id", "context_key": "tenant_id"}])
    ctx = BindContext()
    with pytest.raises(DSLValidationError) as exc:
        RLSInjector().inject(
            grain_plans=[_plan(ir)],
            domain_ir=ir,
            bind_ctx=ctx,
            caller_context={"tenant_id": value},
        )
    assert exc.value.error.error_code == "RLS_CONTEXT_INVALID"
    assert ctx.params == []


def test_copy_preserves_partition_predicates_and_does_not_alias_them():
    ir = _ir(policies=[{"name": "tenant", "column": "tenant_id", "context_key": "tenant_id"}])
    original = _plan(ir)
    original.partition_predicates = [exp.column("dt")]
    output = RLSInjector().inject(
        grain_plans=[original], domain_ir=ir, bind_ctx=BindContext(),
        caller_context={"tenant_id": "T1"},
    )[0]
    assert output.partition_predicates == original.partition_predicates
    assert output.partition_predicates is not original.partition_predicates
    assert output.partition_predicates[0] is not original.partition_predicates[0]


def test_copy_isolates_join_plan_and_leaves():
    ir = _ir(policies=[{"name": "tenant", "column": "tenant_id", "context_key": "tenant_id"}])
    original = _plan(ir)
    output = RLSInjector().inject(
        grain_plans=[original],
        domain_ir=ir,
        bind_ctx=BindContext(),
        caller_context={"tenant_id": "T1"},
    )[0]
    assert output.join_plan is not original.join_plan
    assert output.join_plan.root is not original.join_plan.root
    assert output.leaf_metrics is not original.leaf_metrics


def test_allowed_tenants_rejects_mismatched_case():
    ir = _ir(allowed_tenants=("Tenant-A",))
    with pytest.raises(DSLValidationError) as exc:
        RLSInjector().inject(grain_plans=[], domain_ir=ir, bind_ctx=BindContext(), caller_context={"tenant_id": "tenant-a"})
    assert exc.value.error.error_code == "TENANT_FORBIDDEN"
    assert exc.value.error.http_status == 403


@pytest.mark.parametrize("context", [None, {"tenant_id": ""}, {"tenant_id": ()}])
def test_missing_context_fails_closed(context):
    ir = _ir(policies=[{"name": "tenant", "column": "tenant_id", "context_key": "tenant_id"}])
    with pytest.raises(DSLValidationError) as exc:
        RLSInjector().inject(grain_plans=[_plan(ir)], domain_ir=ir, bind_ctx=BindContext(), caller_context=context)
    assert exc.value.error.error_code == "RLS_CONTEXT_MISSING"
    assert exc.value.error.http_status == 403


def test_eq_rejects_multivalue_and_in_coerces_scalar():
    ir = _ir(policies=[{"name": "scope", "column": "tenant_id", "context_key": "tenant_id", "operator": "eq"}])
    with pytest.raises(DSLValidationError) as exc:
        RLSInjector().inject(grain_plans=[_plan(ir)], domain_ir=ir, bind_ctx=BindContext(), caller_context={"tenant_id": ["a", "b"]})
    assert exc.value.error.error_code == "RLS_POLICY_MISCONFIGURED"

    ir = _ir(policies=[{"name": "scope", "column": "tenant_id", "context_key": "tenant_id", "operator": "in"}])
    ctx = BindContext()
    RLSInjector().inject(grain_plans=[_plan(ir)], domain_ir=ir, bind_ctx=ctx, caller_context={"tenant_id": "a"})
    assert ctx.params == ["a", "a"]
