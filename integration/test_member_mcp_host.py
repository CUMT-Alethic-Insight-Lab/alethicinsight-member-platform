"""Optional installed-wheel test. The SDK is a host dependency, never a CLI dependency."""

import asyncio
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server" / "tests"))
from live_member import call, live_org

SCOPES = ["profile:read:self", "projects:read", "knowledge:read",
          "applications:read:self", "applications:create"]


@pytest.fixture
def installed_bin():
    selected = os.environ.get("MEMBER_PLATFORM_TEST_BIN_DIR")
    if not selected or not Path(selected).is_absolute():
        pytest.fail("Set MEMBER_PLATFORM_TEST_BIN_DIR to the absolute bin/Scripts path of the test venv")
    suffix = ".exe" if os.name == "nt" else ""
    tools = {name: Path(selected) / (name + suffix)
             for name in ("python", "alethicinsight-cli", "alethicinsight-mcp")}
    assert all(path.is_file() for path in tools.values())
    return tools


def exchange(executable, env, work, request_id, code):
    # Only the synthetic one-time code crosses the pipe. The installed CLI
    # performs the HTTP exchange, permission checks and credential storage.
    script = """
import sys, uuid
from unittest.mock import patch
from alethicinsight_cli import cli
args = ["auth", "login", "--json"]
for scope in sys.argv[2:]:
    args.extend(["--scope", scope])
with (patch.object(cli.uuid, "uuid4", return_value=uuid.UUID(sys.argv[1])),
      patch.object(cli.sys.stdin, "isatty", return_value=True),
      patch.object(cli.webbrowser, "open", return_value=True),
      patch.object(cli.getpass, "getpass", side_effect=lambda *a, **kw: sys.stdin.readline())):
    sys.exit(cli.main(args))
"""
    result = subprocess.run([executable, "-I", "-X", "utf8", "-c", script, request_id, *SCOPES],
                            input=code + "\n", env=env, cwd=work,
                            capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert code not in result.stdout + result.stderr
    assert "org_cli_" not in result.stdout + result.stderr
    assert result.returncode == 0 and json.loads(result.stdout)["authenticated"]


@pytest.fixture
def client(live_org, installed_bin):
    base, tokens, work = live_org
    status, project, _ = call(base, "POST", "/api/v1/projects", tokens["admin"],
                              {"slug": "sdk", "title": "本地合成项目", "recruiting": True})
    assert status == 201
    config = {"ALETHICINSIGHT_API_BASE_URL": base,
              "ALETHICINSIGHT_CONFIG_DIR": str(work / "成员 CLI"), "PYTHONUTF8": "1"}
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "PATH", "SYSTEMROOT", "WINDIR", "USERPROFILE", "LOCALAPPDATA", "HOME", "TEMP", "TMP"}}
    env.update(config)

    def cli(*args):
        result = subprocess.run([installed_bin["alethicinsight-cli"], *args, "--json", "--non-interactive"],
                                env=env, cwd=work, capture_output=True, text=True, encoding="utf-8", timeout=30)
        assert "org_cli_" not in result.stdout + result.stderr
        assert result.returncode == 0
        return json.loads(result.stdout)

    return cli, config, env, project


def test_installed_member_mcp(live_org, installed_bin, client):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    base, tokens, work = live_org
    cli, config, env, project = client
    request_id = secrets.token_hex(16)
    status, approval, _ = call(base, "POST", "/api/v1/auth/cli/authorization-requests",
                               tokens["member"], {"request_id": request_id, "scopes": SCOPES})
    assert status == 200
    exchange(installed_bin["python"], env, work, request_id, approval["code"])

    async def exercise():
        server = StdioServerParameters(command=str(installed_bin["alethicinsight-mcp"]), env=config, cwd=work)
        async with stdio_client(server) as (reader, writer), ClientSession(reader, writer) as session:
            info = await session.initialize()
            assert info.serverInfo.name == "alethicinsight-mcp"
            listed = await session.list_tools()
            assert {t.name for t in listed.tools} == {
                "org_capabilities", "org_search_knowledge", "org_list_projects", "org_get_project",
                "org_get_form_schema", "org_list_my_applications", "org_prepare_application"}

            async def run(name, args=None):
                result = await session.call_tool(name, args or {}, meta={"progressToken": "test"})
                assert not result.isError
                assert "org_cli_" not in result.content[0].text
                return json.loads(result.content[0].text)

            assert (await run("org_capabilities"))["auth_type"] == "cli"
            assert (await run("org_search_knowledge", {"query": "成员"}))["items"][0]["id"] == "doc-live"
            found = (await run("org_list_projects", {"recruiting": True}))["items"][0]
            assert found["id"] == project["id"]
            assert (await run("org_get_project", {"id": found["id"]}))["title"] == "本地合成项目"
            schema = await run("org_get_form_schema")
            result = await run("org_prepare_application", {
                "form_revision": schema["revision"],
                "fields": {"project_id": found["id"], "motivation": "验证客户端可以保存中文草稿", "weekly_hours": 3}})
            assert result["submitted"] is False
            item = (await run("org_list_my_applications"))["items"][0]
            assert item["id"] == result["draft"]["id"] and item["status"] == "draft"
            assert cli("applications", "get", item["id"])["status"] == "draft"
            assert cli("auth", "logout")["server_revoked"] is True
            denied = await session.call_tool("org_capabilities", {})
            assert denied.isError and json.loads(denied.content[0].text)["error"]["code"] == "AUTH_REQUIRED"

    assert cli("auth", "status")["authenticated"]
    asyncio.run(asyncio.wait_for(exercise(), timeout=60))
    status, grants, _ = call(base, "GET", "/api/v1/auth/cli/grants", tokens["member"])
    assert status == 200 and len(grants["items"]) == 1 and grants["items"][0]["revoked_at"]


def test_installed_member_browser(live_org, installed_bin, client):
    """Drive two isolated browser contexts against disposable accounts, never a real profile."""
    from playwright.sync_api import expect, sync_playwright

    base, tokens, work = live_org
    cli, _, env, project = client

    def signed_in_page(browser, role):
        account = f"test-{role}"
        status, created, _ = call(base, "POST", "/api/admin/accounts", tokens["admin"],
                                  {"student_id": account, "nickname": account, "role": role})
        assert status == 201
        page = browser.new_page()
        page.set_default_timeout(10000)
        page.goto(base + "/login")
        page.fill("#student-id", account)
        page.fill("#password", created["temporary_password"])
        page.click("#login-form button")
        page.fill("#old-password", created["temporary_password"])
        password = secrets.token_urlsafe(24)
        page.fill("#new-password", password)
        page.fill("#repeat-password", password)
        page.click("#password-form button")
        expect(page.locator("#status")).to_contain_text("已登录")
        return page

    with sync_playwright() as pw:
        channel = os.environ.get("MEMBER_PLATFORM_TEST_BROWSER") or None
        browser = pw.chromium.launch(channel=channel, headless=True)
        try:
            member = signed_in_page(browser, "member")
            request_id = secrets.token_hex(16)
            query = urlencode({"cli_request": request_id, "scopes": ",".join(SCOPES)})
            member.goto(base + "/org?" + query)
            expect(member.locator("#cli-request")).to_have_value(request_id)
            expect(member.locator("#cli-scope")).to_have_value("apply")
            member.check("#cli-consent")
            member.click("#cli-form button")
            member.wait_for_selector("#cli-code-box")
            exchange(installed_bin["python"], env, work, request_id, member.inner_text("#cli-code"))
            member.click("#clear-code")
            assert cli("auth", "status")["identity"]["role"] == "member"
            form = {"kind": "project-join", "form_revision": cli("forms", "schema")["revision"],
                    "fields": {"project_id": project["id"], "motivation": "在浏览器内核对并确认提交草稿", "weekly_hours": 3}}
            path = work / "case.json"
            path.write_text(json.dumps(form, ensure_ascii=False), encoding="utf-8")
            assert cli("applications", "submit", "--file", str(path), "--dry-run")["valid"]
            result = cli("applications", "draft", "--file", str(path))
            draft = result["draft"]["id"]
            url = result["confirmation_url"]
            assert url.startswith(base + "/org?") and parse_qs(urlsplit(url).query) == {"draft_id": [draft]}
            member.goto(url)
            expect(member.locator("#draft-preview")).to_contain_text(form["fields"]["motivation"])
            expect(member.locator("#submit-application")).to_be_disabled()
            member.click("#save-draft")
            expect(member.locator("#confirm-check")).to_be_enabled()
            expect(member.locator("#submit-application")).to_be_disabled()
            member.check("#confirm-check")
            member.click("#submit-application")
            expect(member.locator("#draft-status")).to_contain_text("已正式提交")
            assert cli("applications", "get", draft)["status"] == "submitted"
            admin = signed_in_page(browser, "admin")
            admin.goto(base + "/org")
            card = admin.locator("#review-list article").filter(has_text=draft)
            card.get_by_text("查看内容和审批记录").click()
            expect(card.locator("pre")).to_contain_text(form["fields"]["motivation"])
            card.locator("textarea").fill("合成账号审批测试")
            card.locator("input[type=checkbox]").check()
            card.get_by_text("批准", exact=True).click()
            expect(admin.locator("#admin-status")).to_contain_text("审批决定已保存")
            assert cli("applications", "get", draft)["status"] == "approved"
            assert cli("auth", "logout")["server_revoked"] is True
        finally:
            browser.close()
