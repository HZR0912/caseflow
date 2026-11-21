"""Relational evidence checks; no model price or execution authority."""

from datetime import UTC, datetime

from core.assistant.evidence import EvidenceError, person_resolved


def validate_procurement(candidate, facts, user, sources, groups, parents, draft=None):
    def fail(actual, source=None):
        raise EvidenceError(
            "assistant_candidate_evidence_mismatch",
            path="candidate.lines",
            source=source,
            expected="same_item_quantity_scope_version",
            actual=actual,
        )

    def entity(ref, kind):
        item = sources.get(ref)
        if not item or item["kind"] != kind:
            fail("wrong_source_kind", ref)
        return item

    cited = [sources[r] for r in candidate.evidence if r in sources]
    cited_groups = [groups[r] for r in candidate.evidence if r in groups]
    if candidate.lines:
        lines = [line.model_dump() for line in candidate.lines]
    else:
        relevant = cited + [sources[f["source"]] for f in facts if f["source"] in sources]
        ids = {i["data"]["item_id"] for i in relevant if i["kind"] in {"item", "quote", "license"}}
        for group in cited_groups:
            if group["tool"] == "licenses":
                ids.add(entity(group.get("query", {}).get("ref"), "item")["data"]["item_id"])
        if draft:
            ids.update(draft["item_ids"])
        if len(ids) != 1:
            fail("unassigned_or_multiple_items")
        item_id = next(iter(ids))
        products = [
            i for i in sources.values() if i["kind"] == "item" and i["data"]["item_id"] == item_id
        ]
        if not products:
            fail("missing_catalog")
        quotes = {i["ref"]: i for i in relevant if i["kind"] == "quote"}
        licenses = {i["ref"]: i for i in relevant if i["kind"] == "license"}
        if len(quotes) > 1:
            fail("multiple_quotes_without_lines")
        quote = next(iter(quotes.values()), None)
        quantities = {f["value"] for f in facts if f["field"] == "quantity"}
        if user.get("facts", {}).get("quantity") is not None:
            quantities.add(user["facts"]["quantity"])
        if draft:
            quantities.add(draft["quantity"])
        if len(quantities) > 1:
            fail("quantity_conflict")
        quantity = next(iter(quantities), quote["data"]["quantity"] if quote else None)
        lines = [
            {
                "item": products[0]["ref"],
                "quantity": quantity,
                "quote": quote["ref"] if quote else None,
                "licenses": list(licenses),
                "people": list({i["ref"] for i in relevant if i["kind"] == "person"}),
            }
        ]
    output = []
    used_items, used_licenses, assigned = set(), set(), set()
    for line in lines:
        product = entity(line["item"], "item")
        item_id = product["data"]["item_id"]
        if item_id in used_items:
            fail("duplicate_item_line")
        used_items.add(item_id)
        assigned.add(line["item"])
        quantity = line["quantity"]
        if quantity is not None and (type(quantity) is not int or not 1 <= quantity <= 100):
            fail("invalid_quantity")
        people = [entity(r, "person") for r in line["people"]]
        person_ids = {p["data"]["person_id"] for p in people}
        if len(person_ids) != len(people) or (people and len(person_ids) != quantity):
            fail("assignee_quantity_mismatch")
        for person in people:
            if not person_resolved(person, parents.get(person["ref"]), user):
                fail("person_selection_unresolved")
        assigned.update(line["people"])
        reused, allocations = 0, []
        for ref in line["licenses"]:
            data = entity(ref, "license")["data"]
            target = entity(parents[ref].get("query", {}).get("ref"), "item")
            if data["item_id"] != item_id or target["data"]["item_id"] != item_id:
                fail("license_item_mismatch", ref)
            if data["order_id"] in used_licenses or data.get("available", 0) <= 0:
                fail("license_capacity_or_duplicate", ref)
            if not data.get("valid_until") or datetime.fromisoformat(
                data["valid_until"]
            ) <= datetime.now(UTC):
                fail("license_expired_or_unknown", ref)
            if any(p["data"].get("department_id") != data.get("department_id") for p in people):
                fail("license_assignee_scope_mismatch", ref)
            used_licenses.add(data["order_id"])
            reused += data["available"]
            allocations.append(
                {
                    "source": ref,
                    "available": data["available"],
                    "scope": data.get("department_id"),
                    "valid_until": data.get("valid_until"),
                }
            )
            assigned.add(ref)
        price = None
        if line["quote"]:
            ref = line["quote"]
            data = entity(ref, "quote")["data"]
            parent = parents[ref]
            target = entity(parent.get("query", {}).get("ref"), "item")
            if target["data"] != product["data"] or data["item_id"] != item_id:
                fail("quote_item_or_catalog_mismatch", ref)
            if parent.get("query", {}).get("quantity") != data["quantity"]:
                fail("quote_query_quantity_mismatch", ref)
            if not data.get("catalog_version") or data["currency"] != product["data"].get(
                "currency"
            ):
                fail("quote_currency_or_version_missing", ref)
            if data["unit_price_cents"] != product["data"].get("unit_price_cents"):
                fail("catalog_price_changed", ref)
            if data["quantity"] != quantity or reused:
                fail("quote_requirement_quantity_mismatch", ref)
            subtotal = data.get("subtotal_cents")
            if subtotal is None:
                subtotal = data["unit_price_cents"] * data["quantity"]
            if subtotal != data["unit_price_cents"] * data["quantity"] or data["total_cents"] != (
                subtotal
                + data.get("fees_cents", 0)
                + data.get("tax_cents", 0)
                - data.get("discount_cents", 0)
            ):
                fail("quote_cost_components_mismatch", ref)
            if data["available_seats"] < data["quantity"]:
                fail("quote_capacity_insufficient", ref)
            price = {
                k: data.get(k)
                for k in (
                    "quantity",
                    "currency",
                    "catalog_version",
                    "unit_price_cents",
                    "subtotal_cents",
                    "fees_cents",
                    "tax_cents",
                    "discount_cents",
                    "total_cents",
                    "valid_until",
                )
            }
            assigned.add(ref)
        if candidate.action == "prepare_procurement" and price is None:
            fail("quote_missing")
        if candidate.action == "reuse_license" and not allocations:
            fail("license_missing")
        if candidate.action == "request_quote":
            matching = [
                g
                for g in cited_groups
                if g["tool"] == "licenses"
                and g["complete"]
                and not g["items"]
                and entity(g.get("query", {}).get("ref"), "item")["data"]["item_id"] == item_id
            ]
            if not matching or allocations:
                fail("absence_for_different_item_or_incomplete")
        output.append(
            {
                "item_id": item_id,
                "quantity": quantity,
                "people": sorted(person_ids),
                "quote": price,
                "licenses": allocations,
                "coverage": "partial"
                if quantity and reused and reused < quantity
                else "quantity_unknown"
                if quantity is None
                else "observed",
                "requires_user_selection": not people,
            }
        )
    if draft and (
        set(draft["item_ids"]) != used_items
        or any(line["quantity"] != draft["quantity"] for line in output)
    ):
        fail("goal_line_mismatch")
    if user.get("facts", {}).get("quantity") is not None and any(
        line["quantity"] != user["facts"]["quantity"] for line in output
    ):
        fail("user_quantity_mismatch")
    if any(
        item["ref"] not in assigned
        for item in cited
        if item["kind"] in {"item", "quote", "license", "person"}
    ):
        fail("citation_without_matching_line")
    for fact in facts:
        if fact["field"] == "quantity" and any(
            line["quantity"] != fact["value"] for line in output
        ):
            fail("quantity_fact_without_matching_line")
        if (
            fact["field"] in {"item", "source_license", "quoted_total_cents", "person"}
            and fact["source"] not in assigned
        ):
            fail("fact_without_matching_line", fact["source"])
    return output
