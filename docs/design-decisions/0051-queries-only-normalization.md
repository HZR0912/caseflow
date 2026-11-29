# ADR 0051: Queries-only normalization for mixed-step model responses

Date: 2026-11-13  
Status: Accepted  
Replaces: Partial relaxation of ADR 0046  

## Context

ADR 0046 establishes that query steps and conclusion steps are mutually exclusive: a `Decision` with non-empty `queries` must not contain any conclusion fields (`candidate`, `questions`, `facts`, `procurement_goal`, or `personnel_goal`). This strict separation ensures that the model cannot claim unobserved facts or bypass evidence validation.

In practice, the model occasionally produces responses that include both queries and a conclusion field in the same step. Under the current implementation, such responses are rejected entirely with `model_protocol_invalid`, even when the queries themselves are valid and could yield useful observations. This results in wasted model calls and forces users to retry.

## Decision

We introduce a **queries-only normalization** step that runs before strict validation:

1. Parse the model's JSON response.
2. If `queries` is a non-empty list **and** at least one conclusion field is present:
   - Construct a normalized payload: `{"intent": <original intent>, "queries": <original queries>}`
   - Attempt to validate the normalized payload with `Decision.model_validate()`
   - If validation succeeds:
     - Use the normalized decision
     - Record `protocol="validated_queries_only"` in the model response metadata
     - Record the dropped field names (but not their content) in a `dropped` array
3. If normalization does not apply or fails validation, proceed with the original strict validation path.

### What this does not change

- The server still **never adopts** any conclusion field from a mixed-step response. Dropped fields are logged by name only; their content is discarded.
- Queries in the normalized payload are still subject to all existing validation: tool whitelist, evidence rules, and budget limits.
- Steps that fail normalization (e.g., queries reference a non-whitelisted tool, or the payload is otherwise malformed) are still rejected with `model_protocol_invalid`.
- Responses marked `validated_queries_only` do **not** count as "fully valid" in evaluation contexts that require strict protocol adherence.

## Consequences

### Positive

- Mixed-step responses with valid queries are no longer entirely discarded. The model's query intent is preserved, and the investigation continues.
- User-facing failures become less frequent for a category of model errors that does not compromise safety or evidence integrity.

### Negative

- The model may "learn" that mixed-step outputs sometimes succeed, potentially increasing the frequency of such outputs if retrained on production data without filtering.
- Audit and evaluation logic that assumes `protocol="validated"` means "no normalization applied" must now check for `validated_queries_only` separately.

## Relation to ADR 0046

This ADR **relaxes but does not replace** ADR 0046:

- The rule "queries and conclusions are mutually exclusive" remains the canonical contract.
- Normalization is a **one-way, server-side correction** applied to model output before validation, not a change to the protocol definition itself.
- The Decision schema and its validators are unchanged.

Responses that pass normalization are explicitly marked as non-conforming (`validated_queries_only`) to preserve auditability.
