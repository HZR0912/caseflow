"""Exact receipt-derived read scope during a partially completed role transfer."""

# Aliases s/a are a personnel_resource_scopes row and its source approval.
# A stopped or uncertain worker never supplies authority by itself: only the
# still-live member instance from the committed, independently approved grant does.
PROVEN_SCOPE = """(a.status='succeeded' OR EXISTS (
    SELECT 1 FROM personnel_requests p WHERE p.tenant=s.tenant AND p.person_id=s.person_id
      AND p.parent_execution_id=a.id AND p.status='completed'
      AND p.preparation->>'no_external_effects'='true'
      AND jsonb_array_length(p.preparation->'projection_receipts')>0
) OR EXISTS (
    SELECT 1 FROM onboarding_temporary_grants g
    JOIN mockcorp_asset_effects e ON e.tenant=g.tenant AND e.receipt_key=g.source_receipt_key
    JOIN mockcorp_resource_versions mv ON mv.tenant=g.tenant AND mv.collection='members'
      AND mv.resource_id=g.member_binding->>'member_id'
    JOIN mockcorp_state ms ON ms.tenant=g.tenant
    WHERE g.tenant=s.tenant AND g.person_id=s.person_id AND g.request_id=a.id
      AND g.system=s.system AND g.resource_id=s.resource_id AND g.status='active'
      AND g.expires_at>now() AND e.operation='code.grant_member'
      AND NOT mv.deleted AND mv.generation=(g.member_binding->>'generation')::bigint
      AND mv.version=(g.member_binding->>'version')::integer
      AND ms.state->'members'->mv.resource_id=g.member_binding->'state'
      AND a.snapshot->'lifecycle'->'personnel'->>'id' IS NOT NULL
      AND a.snapshot->'lifecycle'->'role_change_templates'->'templates'->1->>'repo_id'
          =s.resource_id
      AND a.snapshot->'lifecycle'->'role_change_templates'->'templates'->1->>'department_id'
          =s.department_id
))"""
