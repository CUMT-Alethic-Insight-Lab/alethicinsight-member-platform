"""Loopback-only member server and synthetic identities for HTTP integration tests."""

import hashlib
import json
import os
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

ROOT = Path(__file__).resolve().parents[2]


def call(base, method, path, token=None, body=None, idempotency=None):
    headers = {}
    if token:
        headers["Authorization"] = "Bearer " + token
    if idempotency:
        headers["Idempotency-Key"] = idempotency
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    request = Request(base + path, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read()), dict(response.headers)
    except HTTPError as error:
        return error.code, json.loads(error.read()), dict(error.headers)


@pytest.fixture
def live_org(tmp_path):
    database = tmp_path / "live.db"
    port_socket = socket.socket()
    port_socket.bind(("127.0.0.1", 0))
    port = port_socket.getsockname()[1]
    port_socket.close()
    base = f"http://127.0.0.1:{port}"
    env = dict(os.environ)
    env.update({
        "MEMBER_PLATFORM_DB_PATH": str(database),
        "MEMBER_PLATFORM_DATA_DIR": str(tmp_path),
        "MEMBER_PLATFORM_ROLE": "authoritative",
        "MEMBER_PLATFORM_SECRET_KEY": "local-member-live-e2e-only-unique-key-2026",
        "MEMBER_PLATFORM_PUBLIC_PREFIX": "",
    })
    subprocess.run(
        [sys.executable, "-c", "from app import db; db.init_db()"],
        cwd=ROOT / "server", env=env, check=True, capture_output=True,
    )
    now = "2026-10-27T00:00:00+00:00"
    tokens = {"member": secrets.token_urlsafe(24), "admin": secrets.token_urlsafe(24)}
    with sqlite3.connect(database) as conn:
        for role in ("member", "admin"):
            student_id = role + "-live"
            conn.execute(
                "INSERT INTO account (student_id,role,nickname,pw_hash,pw_changed,created_at,updated_at)"
                " VALUES (?,?,?,'live-password',1,?,?)",
                (student_id, role, role + " display", now, now),
            )
            conn.execute(
                "INSERT INTO login_session (token_hash,kind,student_id,created_at,expires_at)"
                " VALUES (?,?,?,?,'2099-01-01T00:00:00+00:00')",
                (hashlib.sha256(tokens[role].encode()).hexdigest(), role, student_id, now),
            )
        conn.execute(
            "INSERT INTO org_document (id,source_repo,path,revision,visibility,source_url,title,content,indexed_at,updated_at)"
            " VALUES ('doc-live','governance-public','docs/zh-CN/membership.md','deadbeef','public',"
            "'https://example.invalid/membership','成员制度','成员应当尊重协作者并保护基础设施。',?,?)",
            (now, now),
        )
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=ROOT / "server", env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.time() + 20
        while True:
            if process.poll() is not None:
                raise RuntimeError("uvicorn exited before the live test")
            try:
                with urlopen(base + "/api/health", timeout=1) as response:
                    if response.status == 200:
                        break
            except OSError:
                if time.time() > deadline:
                    raise
                time.sleep(0.1)
        yield base, tokens, tmp_path
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
