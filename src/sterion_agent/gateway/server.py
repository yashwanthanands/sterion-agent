"""WSGI entry point for an administrator-owned gateway, with a loopback smoke-test CLI."""

import json
import os
import sqlite3
import stat
from http import HTTPStatus
from pathlib import Path
from wsgiref.simple_server import make_server

import httpx
import typer
from openai import AzureOpenAI

from sterion_agent.gateway.service import MAX_BODY, Gateway, GatewayDenied, Ledger, _unique, load_policy


def azure_chat(model, messages):
    # The deployment, endpoint and credential name come exclusively from server policy.
    credential = os.environ[model["credential_env"]]
    with AzureOpenAI(
        azure_endpoint=model["endpoint"],
        api_version=model["api_version"],
        api_key=credential,
        max_retries=0,
        timeout=90,
        http_client=httpx.Client(trust_env=False, follow_redirects=False),
    ) as client:
        return client.chat.completions.create(
            model=model["deployment"],
            messages=messages,
            max_completion_tokens=model["max_output_tokens"],
            stream=False,
        ).model_dump()


def _private_ledger(path: Path) -> Ledger:
    if not path.is_absolute() or path.is_symlink() or not path.parent.is_dir():
        raise ValueError("Gateway ledger requires an absolute path in an existing private directory.")
    if os.name == "posix":
        parent = path.parent.stat()
        if parent.st_uid != os.getuid() or parent.st_mode & 0o077:
            raise ValueError("Gateway ledger directory must be private and service-owned.")
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), 0o600)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or (os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077))
        ):
            raise ValueError("Gateway ledger must be private and service-owned.")
    finally:
        os.close(fd)
    return Ledger(path)


def create_app(policy_path: Path, ledger_path: Path, *, provider=azure_chat):
    load_policy(policy_path)
    gateway = Gateway(policy_path, _private_ledger(ledger_path), provider)

    def app(environ, start_response):
        try:
            if (
                environ.get("REQUEST_METHOD") != "POST"
                or environ.get("PATH_INFO") != "/v1/chat/completions"
                or environ.get("QUERY_STRING")
            ):
                raise GatewayDenied(404, "not_found")
            if environ.get("CONTENT_TYPE", "").split(";")[0].strip().lower() != "application/json":
                raise GatewayDenied(415, "unsupported_media_type")
            length = int(environ.get("CONTENT_LENGTH") or 0)
            if not 0 < length <= MAX_BODY:
                raise GatewayDenied(413, "invalid_body_size")
            raw = environ["wsgi.input"].read(length)
            if len(raw) != length:
                raise GatewayDenied(400, "invalid_body")
            body = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
            result = gateway.chat(environ.get("HTTP_AUTHORIZATION"), body)
            status = 200
        except GatewayDenied as exc:
            result, status = {"error": exc.code}, exc.status
        except (OSError, sqlite3.Error):
            result, status = {"error": "gateway_unavailable"}, 503
        except (ValueError, RecursionError):
            result, status = {"error": "invalid_request"}, 400
        encoded = json.dumps(result, ensure_ascii=True, allow_nan=False).encode()
        start_response(
            f"{status} {HTTPStatus(status).phrase}",
            [
                ("Content-Type", "application/json"),
                ("Content-Length", str(len(encoded))),
                ("Cache-Control", "no-store"),
                ("X-Content-Type-Options", "nosniff"),
            ],
        )
        return [encoded]

    return app


def application_factory():
    """Production WSGI servers should load this factory in a dedicated service account."""
    return create_app(Path(os.environ["STERION_SERVER_POLICY"]), Path(os.environ["STERION_SERVER_LEDGER"]))


def serve(policy: Path, ledger: Path, port: int = 8765):
    """Local integration only; use an authenticated HTTPS reverse proxy in deployment."""
    app = create_app(policy, ledger)
    with make_server("127.0.0.1", port, app) as server:
        server.serve_forever()


def cli():
    typer.run(serve)


if __name__ == "__main__":
    cli()
