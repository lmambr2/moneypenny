"""CLI entrypoint for Moneypenny v2 (`moneypenny serve | migrate-v1 | create-admin | reindex | tidal-login`)."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import logging
import sys
from pathlib import Path

import uvicorn

from moneypenny.config import RuntimePaths, Secrets
from moneypenny.db.migrate_v1 import migrate_v1_to_v2
from moneypenny.db.store import Database
from moneypenny.runtime import AppRuntime
from moneypenny.web.app import create_app


def _cmd_serve(args: argparse.Namespace) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    paths = RuntimePaths.from_env()
    secrets = Secrets.from_env(paths.data_dir)
    runtime = AppRuntime(paths, secrets)
    app = create_app(runtime, manage_lifecycle=True)
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)
    return 0


def _cmd_migrate_v1(args: argparse.Namespace) -> int:
    report = migrate_v1_to_v2(
        v1_db_path=Path(args.from_db),
        v2_db_path=Path(args.to_db),
        v1_config_path=Path(args.from_config) if args.from_config else None,
    )
    print(
        json.dumps(
            {
                "counts": report.counts,
                "settings_migrated": report.settings_migrated,
                "required_env_keys": report.required_env_keys,
                "warnings": report.warnings,
            },
            indent=2,
        )
    )
    if report.required_env_keys:
        print(
            "\nNOTE: Configure the listed environment variable names in ~/.config/moneypenny/secrets.env "
            "(chmod 0600); v2 never stores credentials in SQLite.",
            file=sys.stderr,
        )
    return 0


def _cmd_create_admin(args: argparse.Namespace) -> int:
    paths = RuntimePaths.from_env()
    db = Database(paths.db_path)
    try:
        pw = args.password or getpass.getpass("Admin password: ")
        if len(pw) < 8:
            print("Error: password must be at least 8 characters.", file=sys.stderr)
            return 1
        user = db.create_user(args.username, pw, role="admin", ts_nickname=args.ts_nickname or None)
        print(f"Created admin user `{user['username']}` (id={user['id']}).")
        return 0
    finally:
        db.close()


def _cmd_reindex(_args: argparse.Namespace) -> int:
    paths = RuntimePaths.from_env()
    secrets = Secrets.from_env(paths.data_dir)
    runtime = AppRuntime(paths, secrets)

    async def _run() -> None:
        try:
            stats = await runtime.doctrine.reindex_all()
            tracks = runtime.library.scan()
            print(
                f"Indexed {stats['docs']} doctrine docs ({stats['chunks']} chunks) "
                f"and {len(tracks)} local audio tracks."
            )
        finally:
            await runtime.stop()

    asyncio.run(_run())
    return 0


def _cmd_serve_duplex(args: argparse.Namespace) -> int:
    from moneypenny.duplex_server import DuplexServer, DuplexServerConfig

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    cfg = DuplexServerConfig.from_env(host=args.host, port=args.port)
    server = DuplexServer(cfg)

    async def _run() -> None:
        try:
            await server.serve_forever()
        finally:
            await server.close()

    asyncio.run(_run())
    return 0


def _cmd_tidal_login(args: argparse.Namespace) -> int:
    from moneypenny.music import TidalSessionManager

    paths = RuntimePaths.from_env()
    db = Database(paths.db_path)
    try:
        quality = db.get_settings().music.tidal_quality
    finally:
        db.close()
    manager = TidalSessionManager(paths.data_dir / ".tidal-session.json")

    async def _run() -> int:
        info, future = await asyncio.to_thread(manager._start_login_sync, quality)
        url = info.get("verification_url", "")
        code = info.get("user_code", "")
        exp = info.get("expires_in", 300)
        print(f"Open {url} and authorize code {code} (expires in {exp}s)...")
        try:
            await asyncio.to_thread(future.result, max(1.0, float(args.timeout)))
        except Exception:  # noqa: BLE001 - do not leak auth error details
            print("Tidal login did not complete before timeout.", file=sys.stderr)
            return 1
        st = manager.status(quality=quality)
        if not st["logged_in"]:
            print("Tidal login was not approved.", file=sys.stderr)
            return 1
        print(
            f"Tidal session saved to {paths.data_dir / '.tidal-session.json'} (0600) "
            f"[quality={st['quality']}, country={st['country_code'] or 'unknown'}]."
        )
        return 0

    return asyncio.run(_run())


def cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="moneypenny", description="Moneypenny v2 CLI")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_serve = sub.add_parser("serve", help="Run the Moneypenny v2 server and Operator Console")
    p_serve.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=3000, help="Bind port (default 3000)")
    p_serve.add_argument("--log-level", default="info")
    p_serve.set_defaults(func=_cmd_serve)

    p_dup = sub.add_parser("serve-duplex", help="Run the local full-duplex S2S WebSocket server")
    p_dup.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)")
    p_dup.add_argument("--port", type=int, default=8999, help="Bind port (default 8999)")
    p_dup.set_defaults(func=_cmd_serve_duplex)

    p_mig = sub.add_parser("migrate-v1", help="Non-destructively migrate v1 moneypenny.db + config.json")
    p_mig.add_argument("--from-db", required=True, help="Path to v1 moneypenny.db")
    p_mig.add_argument("--to-db", required=True, help="Destination path for v2 moneypenny.db")
    p_mig.add_argument("--from-config", default="", help="Optional path to v1 config.json")
    p_mig.set_defaults(func=_cmd_migrate_v1)

    p_admin = sub.add_parser("create-admin", help="Create an Operator Console admin account")
    p_admin.add_argument("--username", required=True)
    p_admin.add_argument("--password", default="")
    p_admin.add_argument("--ts-nickname", default="")
    p_admin.set_defaults(func=_cmd_create_admin)

    p_re = sub.add_parser("reindex", help="Reindex doctrine/ corpus and scan local music/")
    p_re.set_defaults(func=_cmd_reindex)

    p_tidal = sub.add_parser("tidal-login", help="Interactive Tidal OAuth device login (saves 0600 session file)")
    p_tidal.add_argument("--timeout", type=int, default=300, help="Max seconds to wait for approval")
    p_tidal.set_defaults(func=_cmd_tidal_login)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(cli())
