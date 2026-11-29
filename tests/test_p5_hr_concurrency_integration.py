"""P5 HR/template CAS and frozen-fact checks with real API, PostgreSQL and OPA."""

import asyncio
from datetime import timedelta

import pytest

from tests.test_p0_p1_http_closure import auth, closed, opa_server
from tests.test_p5_onboarding_integration import (
    business_today,
    decide,
    p5_body,
    prepare_person,
    prepare_template,
    submit,
)

pytestmark = pytest.mark.integration
__all__ = ["closed", "opa_server"]


def personnel_body(**changes):
    return {
        "person_id": "emp",
        "display_name": "Confirmed first HR record",
        "username": "p5_first",
        "job_role": "engineer",
        "employment_start": (business_today() - timedelta(days=1)).isoformat(),
        "employment_end": (business_today() + timedelta(days=60)).isoformat(),
        "expected_version": 0,
        **changes,
    }


async def test_concurrent_first_hr_record_has_one_winner_and_one_version_conflict(closed):
    c = closed
    bodies = [
        personnel_body(),
        personnel_body(display_name="Competing HR record", username="p5_second"),
    ]
    responses = await asyncio.gather(
        *(c["client"].put("/v1/onboarding/personnel", headers=auth("hr"), json=b) for b in bodies)
    )
    assert sorted(r.status_code for r in responses) == [200, 409], [r.text for r in responses]
    winner = next(
        body for body, reply in zip(bodies, responses, strict=True) if reply.status_code == 200
    )
    loser = next(reply for reply in responses if reply.status_code == 409)
    assert loser.json()["detail"] == "hr_personnel_version_conflict"
    async with c["service"].connection() as conn:
        current = await (
            await conn.execute(
                "SELECT version,display_name,username,job_role,employment_start,employment_end,"
                "confirmed_by FROM hr_personnel_records WHERE tenant=%s AND person_id='emp'",
                (c["tenant"],),
            )
        ).fetchone()
    assert current["version"] == 1 and current["confirmed_by"] == "hr"
    for field in ("display_name", "username", "job_role"):
        assert current[field] == winner[field]
    for field in ("employment_start", "employment_end"):
        assert current[field].isoformat() == winner[field]
    directory = await c["client"].get("/v1/onboarding/personnel", headers=auth("emp"))
    assert directory.status_code == 200
    assert directory.json()["items"][0]["username"] == winner["username"]
    assert directory.json()["items"][0]["version"] == 1


async def test_concurrent_first_template_has_one_winner_and_one_version_conflict(closed):
    c = closed
    organization = await c["client"].get("/v1/memory/organization", headers=auth("admin"))
    assert organization.status_code == 200, organization.text
    directory = organization.json()
    directory["expected_version"] = directory.pop("version")
    directory["systems"].append(
        {
            "department_id": "front",
            "kind": "email_domain",
            "resource_id": "example.com",
            "owner_id": "lead",
        }
    )
    saved = await c["client"].put("/v1/memory/organization", headers=auth("admin"), json=directory)
    assert saved.status_code == 200, saved.text
    base = {
        "department_id": "front",
        "job_role": "engineer",
        "repo_id": c["refs"]["front", "repo_id"],
        "project_id": c["refs"]["front", "project_id"],
        "email_domain": "example.com",
        "expected_version": 0,
    }
    bodies = [{**base, "permission": "read"}, {**base, "permission": "write"}]
    responses = await asyncio.gather(
        *(c["client"].put("/v1/onboarding/templates", headers=auth("hr"), json=b) for b in bodies)
    )
    assert sorted(r.status_code for r in responses) == [200, 409], [r.text for r in responses]
    winner = next(
        body for body, reply in zip(bodies, responses, strict=True) if reply.status_code == 200
    )
    loser = next(reply for reply in responses if reply.status_code == 409)
    assert loser.json()["detail"] == "onboarding_template_version_conflict"
    async with c["service"].connection() as conn:
        current = await (
            await conn.execute(
                "SELECT version,repo_id,project_id,email_domain,permission "
                "FROM onboarding_templates "
                "WHERE tenant=%s AND department_id='front' AND job_role='engineer'",
                (c["tenant"],),
            )
        ).fetchone()
    assert current["version"] == 1
    assert {
        field: current[field] for field in ("repo_id", "project_id", "email_domain", "permission")
    } == {field: winner[field] for field in ("repo_id", "project_id", "email_domain", "permission")}


@pytest.mark.parametrize(
    "field", ["username", "employment_start", "employment_end", "confirmed_by"]
)
async def test_same_version_external_hr_mutation_blocks_before_first_effect(closed, field):
    c = closed
    body, _ = await p5_body(c)
    row = await submit(c, body)
    approved = await decide(c, row, "lead", "foundation")
    assert approved.status_code == 200, approved.text
    before = c["store"].snapshot(c["tenant"])
    # Deliberately simulate an external/corrupting import, not a normal API path.
    # A version alone must not substitute for the frozen authoritative facts.
    values = {
        "username": "externally_rebound",
        "employment_start": business_today() + timedelta(days=1),
        "employment_end": business_today() + timedelta(days=90),
        "confirmed_by": "peer",
    }
    async with c["service"].connection() as conn:
        from psycopg import sql

        await conn.execute(
            sql.SQL(
                "UPDATE hr_personnel_records SET {}=%s WHERE tenant=%s AND person_id='emp'"
            ).format(sql.Identifier(field)),
            (values[field], c["tenant"]),
        )
    await c["jobs"].run(row["id"])
    response = await c["client"].get(f"/v1/approval-requests/{row['id']}", headers=auth("emp"))
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "blocked", response.text
    assert c["store"].snapshot(c["tenant"]) == before
    assert (
        not before["users"]
        and not before["mailboxes"]
        and not before["members"]
        and not before["tickets"]
    )
    async with c["service"].connection() as conn:
        job = await (
            await conn.execute(
                "SELECT last_error FROM background_jobs WHERE request_id=%s", (row["id"],)
            )
        ).fetchone()
        journal = await (
            await conn.execute(
                "SELECT journal FROM execution_runs WHERE request_id=%s", (row["id"],)
            )
        ).fetchone()
    assert job["last_error"] == "onboarding_hr_authority_changed"
    assert not journal or all(step["status"] != "succeeded" for step in journal["journal"]["steps"])


async def test_new_p5_request_rejects_multiple_targets_before_shared_progress_exists(closed):
    c = closed
    await prepare_template(c)
    await prepare_person(c, "emp", username="p5_one")
    await prepare_person(c, "peer", username="p5_two")
    response = await c["client"].post(
        "/v1/plans/preview",
        headers=auth("hr"),
        json={
            "text": "请为两位可信人员代办入职",
            "today": business_today().isoformat(),
            "target_person_ids": ["emp", "peer"],
            "facts": {},
        },
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "onboarding_one_person_per_request"
    assert not c["store"].snapshot(c["tenant"])["users"]
