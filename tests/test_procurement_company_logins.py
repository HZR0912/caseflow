import os
import subprocess
from secrets import token_urlsafe

import pytest
from scripts import procurement_chat_demo as demo

LABELS = {
    "employee_01": "员工",
    "employee_02": "员工",
    "employee_03": "员工",
    "employee_04": "员工",
    "hr_01": "HR",
    "hr_02": "HR",
    "manager_01": "部门主管",
    "manager_02": "部门主管",
    "senior_manager_01": "上级主管",
    "finance_01": "共享财务",
}


def test_browser_checker_accepts_the_ten_person_sheet(tmp_path):
    directory = tmp_path / ("a" * 32)
    directory.mkdir()
    (directory / "api.port").write_text("62111")
    codes = {actor: token_urlsafe(24) for actor in LABELS}
    demo.publish_company_logins(directory, "http://127.0.0.1:62111/approvals#/assistant", codes)
    env = {key: value for key, value in os.environ.items() if key.upper() in demo.OS_KEYS}
    result = subprocess.run(
        [
            "node",
            "--input-type=module",
            "-e",
            """
            import { readFileSync } from 'node:fs';
            import { parseSheet, encodeEvidence }
              from './scripts/procurement_company_login_check.mjs';
            const text = readFileSync(0, 'utf8');
            const { codes } = parseSheet(text);
            if (codes.size !== 10) process.exit(1);
            const checks = [...codes.keys()].map(id => ({ id, identity: null, people: null,
              failure: 'relogin' }));
            const evidence = encodeEvidence({ ok: false, checks }, codes);
            if ([...codes.values()].some(code => evidence.includes(code))) process.exit(1);
        """,
        ],
        input=(tmp_path / "company-logins.md").read_bytes(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        cwd=demo.ROOT,
        check=False,
    )
    assert result.returncode == 0, "browser checker rejected the private sheet or safe evidence"


def test_published_login_sheet_tracks_one_ready_instance_and_only_its_human_codes(tmp_path):
    directory = tmp_path / ("a" * 32)
    directory.mkdir()
    (directory / "api.port").write_text("62111")
    url = "http://127.0.0.1:62111/approvals#/assistant"
    codes = {key: token_urlsafe(24) for key in LABELS}
    demo.publish_company_logins(directory, url, codes)
    sheet = tmp_path / "company-logins.md"
    text = sheet.read_text(encoding="utf-8")
    assert url in text and "林澈" in text and "顾远" in text
    for key, code in codes.items():
        assert f"| `{key}` | {LABELS[key]} |" in text
        if text.count(code) != 1:
            pytest.fail("login sheet did not contain exactly one copy of a code", pytrace=False)
    assert not any(label in text for label in ("申请人（", "同事（", "待开放"))
    for wrong_url, wrong_codes in (
        (url.replace("62111", "62112"), codes),
        (url, {**codes, "service": token_urlsafe(24)}),
        (url, {**codes, "manager_02": codes["manager_01"]}),
        (url, {**codes, "manager_02": "invalid|table"}),
    ):
        with pytest.raises(ValueError):
            demo.publish_company_logins(directory, wrong_url, wrong_codes)
        if sheet.read_text(encoding="utf-8") != text:
            pytest.fail("an invalid candidate replaced the previous sheet", pytrace=False)
    replacement = tmp_path / ("b" * 32)
    replacement.mkdir()
    (replacement / "api.port").write_text("62112")
    next_url = url.replace("62111", "62112")
    next_codes = {key: token_urlsafe(24) for key in LABELS}
    demo.publish_company_logins(replacement, next_url, next_codes)
    text = sheet.read_text(encoding="utf-8")
    assert next_url in text and url not in text
    if any(code in text for code in codes.values()):
        pytest.fail("the new login sheet retained an old code", pytrace=False)
