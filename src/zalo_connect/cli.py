"""
zalo_connect.cli — Zero-dependency CLI for setting up and managing Zalo connections.

Examples:
    zalo-connect doctor
    zalo-connect status --engine all
    zalo-connect start --engine web --account default
    zalo-connect qr --engine web --account work
    zalo-connect accounts list
    zalo-connect accounts add work --label "Work Zalo"
    zalo-connect send --engine web --target "Cloud của tôi" --message "Ping" --test
    zalo-connect stop --engine web
"""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from zalo_connect.client import DEFAULT_PORTS, ZaloConnectionClient
from zalo_connect.manager import ZaloConnectionManager


def _emit(payload: Any, as_json: bool = True) -> int:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(payload)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="zalo-connect",
        description="Setup and manage multi-engine Zalo connections (Web CDP, Desktop, Android AVD, zca-js).",
    )
    parser.add_argument("--engine", default="web", choices=["web", "desktop", "android", "zca", "all"], help="Target Zalo engine (default: web)")
    parser.add_argument("--account", default="default", help="Account profile ID for multi-account Web CDP engine")
    parser.add_argument("--host", default="127.0.0.1", help="Sidecar bind/connect host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=None, help="Override sidecar TCP port")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="Check host prerequisites and probe all 4 Zalo engines")
    sub.add_parser("engines", help="List supported Zalo engines and default ports")
    sub.add_parser("status", help="Probe connection/authentication status without spawning daemons")
    sub.add_parser("start", help="Ensure the selected Zalo sidecar daemon is running and check auth status")
    sub.add_parser("stop", help="Gracefully shut down the selected Zalo sidecar daemon")
    sub.add_parser("qr", help="Export a 1-time QR bootstrap PNG for authentication")

    p_login = sub.add_parser("login", help="Trigger login / interactive QR onboarding on the selected engine")
    p_login.add_argument("--interactive", action="store_true", help="Allow interactive window / QR flow")

    p_acct = sub.add_parser("accounts", help="Manage isolated multi-account Web CDP profiles")
    acct_sub = p_acct.add_subparsers(dest="accounts_action", required=True)
    acct_sub.add_parser("list", help="List registered account profiles and auth states")
    p_acct_add = acct_sub.add_parser("add", help="Register a new isolated account profile")
    p_acct_add.add_argument("account_id", help="Account identifier (e.g. work, sales)")
    p_acct_add.add_argument("--label", default="", help="Optional human-readable account label")

    sub.add_parser("friends", help="Fetch friend directory from active sidecar")
    sub.add_parser("groups", help="Fetch joined groups directory from active sidecar")

    p_hist = sub.add_parser("history", help="Fetch recent messages from a thread")
    p_hist.add_argument("--target", required=True, help="Conversation name or thread ID")
    p_hist.add_argument("--count", type=int, default=20, help="Number of messages (default: 20)")
    p_hist.add_argument("--unread-only", action="store_true", help="Only return unread threads/messages")

    p_send = sub.add_parser("send", help="Send a text message or file attachment via active sidecar")
    p_send.add_argument("--target", required=True, help="Recipient conversation name or thread ID")
    p_send.add_argument("--message", default="", help="Message text")
    p_send.add_argument("--file", action="append", dest="files", default=None, help="File path to attach (repeatable)")
    p_send.add_argument("--test", action="store_true", help="Sandbox test mode (restricted to Cloud của tôi)")

    p_ev = sub.add_parser("events", help="Poll buffered real-time inbound events")
    p_ev.add_argument("--since-id", type=int, default=0, help="Event cursor ID")
    p_ev.add_argument("--limit", type=int, default=50, help="Maximum events to fetch")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "engines":
        return _emit(
            {
                "engines": [
                    {"name": name, "default_port": port}
                    for name, port in DEFAULT_PORTS.items()
                ]
            }
        )

    selected_engine = "web" if args.engine == "all" else args.engine
    mgr = ZaloConnectionManager(
        engine=selected_engine,
        account=args.account,
        host=args.host,
        port=args.port,
    )

    if args.command == "doctor":
        return _emit(mgr.doctor())

    if args.command == "status":
        if args.engine == "all":
            return _emit({"engines": mgr.probe_all_engines()})
        return _emit(mgr.probe_engine(selected_engine, account=args.account).to_dict())

    cli = ZaloConnectionClient(
        engine=selected_engine,
        host=args.host,
        port=args.port,
        account=args.account,
    )

    if args.command == "start":
        return _emit(mgr.connect(auto_start=True))

    if args.command == "stop":
        stopped = cli.shutdown()
        return _emit({"engine": selected_engine, "stopped": stopped})

    if args.command == "qr":
        return _emit(cli.export_qr())

    if args.command == "login":
        return _emit(cli.login(interactive=args.interactive))

    if args.command == "accounts":
        if args.accounts_action == "list":
            return _emit(cli.list_accounts())
        return _emit(cli.register_account(args.account_id, label=args.label))

    if args.command == "friends":
        return _emit(cli.get_friends())

    if args.command == "groups":
        return _emit(cli.get_groups())

    if args.command == "history":
        return _emit(
            cli.get_chat_history(
                thread_id=args.target,
                count=args.count,
                unread_only=True if args.unread_only else None,
            )
        )

    if args.command == "send":
        return _emit(
            cli.send_message(
                target=args.target,
                message=args.message,
                files=args.files,
                is_test=args.test,
            )
        )

    if args.command == "events":
        return _emit({"events": cli.poll_events(since_id=args.since_id, limit=args.limit)})

    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
