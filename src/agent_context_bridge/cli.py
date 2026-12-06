"""Command-line interface for agent-context-bridge."""

import argparse
import json
import sys
from pathlib import Path

from agent_context_bridge.core import (
    MemoryStore,
    ContextRecord,
    MAX_LIST_LIMIT,
    MAX_SEARCH_LIMIT,
    get_status,
    prune_records,
    record_id,
    record_to_search_dict,
    search_records,
    load_rejected_patches,
    append_rejected_patch,
)
from agent_context_bridge import get_version
from agent_context_bridge.audit import MASK as AUDIT_MASK, audit_store, scan_line, redact
from agent_context_bridge.utils import ensure_secure_umask

ensure_secure_umask()
from agent_context_bridge.hooks import (
    HOOK_TARGETS,
    DEFAULT_MAX_ENTRIES,
    hook_command,
    render_claude_settings_snippet,
    hermes_wiring_snippet,
    install_claude_hook,
    run_hook_injection,
)
from agent_context_bridge.adapters import (
    HermesAdapter,
    ClaudeCodeAdapter,
    OpenCodeAdapter,
    CodexAdapter,
)


def _require_valid_limit(parser: argparse.ArgumentParser, limit) -> int:
    """Validate --limit/-n: reject <= 0 with exit code 2, cap at MAX_LIST_LIMIT."""
    if limit is None:
        return 10
    if limit <= 0:
        parser.error(f"--limit/-n must be a positive integer (got {limit}).")
    return min(limit, MAX_LIST_LIMIT)


def _require_valid_search_limit(parser: argparse.ArgumentParser, limit) -> int:
    """Validate search --limit/-n: must be within 1..MAX_SEARCH_LIMIT (exit 2)."""
    if limit is None:
        return 10
    if not 1 <= limit <= MAX_SEARCH_LIMIT:
        parser.error(f"--limit/-n must be between 1 and {MAX_SEARCH_LIMIT} (got {limit}).")
    return limit


def _check_workspace_dir(parser: argparse.ArgumentParser, workspace: Path, as_json: bool = False) -> None:
    """Exit 1 when --dir points at a non-existent path (no implicit creation)."""
    if not workspace.exists():
        _eprint(f"error: no such directory: {workspace}")
        sys.exit(1)


def _not_initialized(workspace: Path) -> None:
    _eprint(f"ACB not initialized in {workspace} (run 'acb init').")
    sys.exit(1)


def _safe_log_text(text) -> str:
    """Redact secrets/PII in log/diagnostic text while preserving structure."""
    return redact(text)


def _trunc_line(text: str, width: int = 100) -> str:
    text = _safe_log_text(text)
    if len(text) <= width:
        return text
    return text[: max(0, width - 1)] + "…"


def _eprint(msg: str) -> None:
    # Redact dynamic/log content; keep diagnostic usability.
    print(_safe_log_text(msg), file=sys.stderr)


def _oprint(msg: str = "") -> None:
    print(msg)


def main():
    parent_parser = argparse.ArgumentParser(add_help=False)
    # NOTE: default=SUPPRESS so the subparser-level --dir does not shadow a
    # top-level `--dir <path>` with its own default (classic argparse pitfall).
    parent_parser.add_argument("--dir", default=argparse.SUPPRESS, help="Workspace root directory")

    parser = argparse.ArgumentParser(
        prog="agent-bridge",
        description="Agent Context Bridge (ACB) — Universal memory & context handoff for coding agents.",
        epilog=(
            "Examples:\n"
            "  acb init\n"
            "  acb add \"Enforced JWT bearer token validation.\"\n"
            "  acb search \"JWT\" --limit 5"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[parent_parser],
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {get_version()}",
        help="Show package version (coherent with git tag vX.Y.Z and pyproject).",
    )
    parser.add_argument("--status", action="store_true", help="Machine-friendly status alias (use with --json).")
    parser.add_argument("--json", action="store_true", help="JSON output for top-level --status.")
    subparsers = parser.add_subparsers(dest="command", help="Available subcommands")

    # init
    init_parser = subparsers.add_parser("init", help="Initialize ACB in current workspace", parents=[parent_parser])

    # record
    record_parser = subparsers.add_parser("record", help="Record a new context item", parents=[parent_parser])
    record_parser.add_argument("--agent", required=True, help="Agent name (e.g. hermes, claude, opencode)")
    record_parser.add_argument("--topic", required=True, help="Short topic/scope of the decision")
    record_parser.add_argument("--summary", required=True, help="1-sentence executive summary")
    record_parser.add_argument("--details", help="Optional detailed markdown explanation")
    record_parser.add_argument("--tag", action="append", default=[], help="Categorization tag (repeatable)")

    # list
    list_parser = subparsers.add_parser("list", help="List recent shared context items", parents=[parent_parser])
    list_parser.add_argument("-n", "--limit", type=int, default=10, help="Maximum items to show")

    # inject
    inject_parser = subparsers.add_parser("inject", help="Output formatted context for specific agent", parents=[parent_parser])
    inject_parser.add_argument(
        "--target",
        choices=["hermes", "claude", "opencode", "codex"],
        default="hermes",
        help="Target agent prompt format",
    )
    inject_parser.add_argument("-n", "--limit", type=int, default=5, help="Maximum items to inject")

    # export
    export_parser = subparsers.add_parser("export", help="Export full snapshot to JSON", parents=[parent_parser])

    # search (§2.1)
    search_parser = subparsers.add_parser(
        "search", help="Full-text search over shared context", parents=[parent_parser]
    )
    search_parser.add_argument("query", nargs="*", help="1+ words, OR-combined (case-insensitive)")
    search_parser.add_argument("-n", "--limit", type=int, default=10, help="Max results 1..100 (default 10)")
    search_parser.add_argument("--tag", action="append", default=[], help="Filter: record must carry ALL tags (repeatable)")
    search_parser.add_argument("--agent", default=None, help="Filter: exact agent name (case-insensitive)")
    search_parser.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    # status (§2.2)
    status_parser = subparsers.add_parser(
        "status", help="Read-only workspace diagnostic", parents=[parent_parser]
    )
    status_parser.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    # audit (§C2) — read-only secrets/PII scan, exit 1 if findings.
    audit_parser = subparsers.add_parser(
        "audit", help="Scan records for secrets/PII (exit 1 if found, values masked)",
        parents=[parent_parser],
    )
    audit_parser.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    # prune (§2.3) — SEULE commande destructive
    prune_parser = subparsers.add_parser(
        "prune", help="Delete old entries (destructive: confirmation required)", parents=[parent_parser]
    )
    prune_parser.add_argument("--older-than", type=int, default=None, metavar="DAYS",
                              help="Delete records older than DAYS (>= 1)")
    prune_parser.add_argument("--keep-last", type=int, default=None, metavar="N",
                              help="Keep N newest records, delete the rest (>= 0)")
    prune_parser.add_argument("--tag", action="append", default=[],
                              help="Restrict deletion to records carrying ALL tags (repeatable)")
    prune_parser.add_argument("--dry-run", action="store_true",
                              help="List what would be deleted without deleting")
    prune_parser.add_argument("--yes", action="store_true",
                              help="Skip interactive confirmation (required non-TTY)")
    prune_parser.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    # rejected-patches (storage for search injection; additive CLI helper)
    rejected_parser = subparsers.add_parser(
        "rejected-patches", help="Store/list rejected patches injected by search", parents=[parent_parser]
    )
    rejected_sub = rejected_parser.add_subparsers(dest="rejected_action", help="Rejected patches operations")
    rejected_add = rejected_sub.add_parser("add", help="Append a rejected patch record", parents=[parent_parser])
    rejected_add.add_argument("--attempt", type=int, required=True, help="Attempt number (>=1)")
    rejected_add.add_argument("--diff-hash", required=True, help="Diff hash identifier")
    rejected_add.add_argument("--reason", required=True, help="Why the patch was rejected")
    rejected_add.add_argument("--regressed", required=True, help="Regression flag (0/1/true/false)")
    rejected_add.add_argument("--at", required=True, help="ISO-8601 timestamp")
    rejected_add.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    rejected_list = rejected_sub.add_parser("list", help="List rejected patches (newest first)", parents=[parent_parser])
    rejected_list.add_argument("-n", "--limit", type=int, default=10, help="Max items to show")
    rejected_list.add_argument("--json", action="store_true", help="Machine-readable JSON output")

    # hooks
    hooks_parser = subparsers.add_parser(
        "hooks", help="Native agent hooks (Claude SessionStart, Hermes inject)", parents=[parent_parser]
    )
    hooks_sub = hooks_parser.add_subparsers(dest="hooks_action", help="Hook operations")

    hooks_claude = hooks_sub.add_parser("claude", help="Claude Code SessionStart hook", parents=[parent_parser])
    hooks_claude.add_argument("--print", dest="print_snippet", action="store_true",
                              help="Print .claude/settings.json snippet (default)")
    hooks_claude.add_argument("--install", action="store_true",
                              help="Write/merge hook into <workspace>/.claude/settings.json")
    hooks_claude.add_argument("-n", "--max-entries", type=int, default=DEFAULT_MAX_ENTRIES,
                              help="Maximum context entries injected per session")

    hooks_hermes = hooks_sub.add_parser("hermes", help="Hermes Agent inject wiring", parents=[parent_parser])
    hooks_hermes.add_argument("--print", dest="print_snippet", action="store_true", default=True,
                              help="Print one-command Hermes wiring snippet")

    hooks_run = hooks_sub.add_parser("run", help="Execute hook injection (reads hook JSON on stdin, prints context on stdout)",
                                     parents=[parent_parser])
    hooks_run.add_argument("--target", choices=list(HOOK_TARGETS), default="hermes",
                           help="Target agent prompt format")
    hooks_run.add_argument("-n", "--max-entries", type=int, default=DEFAULT_MAX_ENTRIES,
                           help="Maximum entries to inject")

    args = parser.parse_args()

    if getattr(args, "status", False):
        args.command = "status"
        args.json = True

    if not args.command:
        parser.print_help()
        sys.exit(0)

    workspace = Path(getattr(args, "dir", ".")).resolve()
    store = MemoryStore(workspace)

    if args.command == "init":
        try:
            p = store.initialize()
        except OSError as exc:
            _eprint(f"error: failed to initialize store at {store.bridge_dir}: {exc}")
            sys.exit(1)
        _oprint(f"✓ Initialized Agent Context Bridge at: {p}")
        _oprint(f"✓ Context document created: {store.summary_md}")

    elif args.command == "record":
        try:
            record = ContextRecord(
                agent=args.agent,
                topic=args.topic,
                summary=args.summary,
                details=args.details,
                tags=args.tag,
            )
        except ValueError as exc:
            _eprint(f"error: invalid record: {exc}")
            sys.exit(2)
        try:
            store.add_record(record)
        except (OSError, ValueError) as exc:
            _eprint(f"error: failed to record context: {exc}")
            sys.exit(1)
        # H2: warn (stderr, non-blocking) when the content looks like a
        # secret/PII — values are stored in clear text. Types only, never
        # the matched values.
        _hits = scan_line(" ".join([
            str(record.topic or ""), str(record.summary or ""),
            str(record.details or ""), " ".join(record.tags or []),
        ]))
        if _hits:
            _types = ", ".join(sorted(_hits))
            _eprint(f"warning: possible secret/PII detected ({_types}). Values are stored in clear text in records.jsonl; run 'acb audit' to review.")
        _oprint(_safe_log_text(f"✓ Recorded [{record.agent}] {record.topic} ({record.estimated_tokens} tokens)"))

    elif args.command == "list":
        limit = _require_valid_limit(parser, args.limit)
        try:
            records = store.list_records(limit=limit)
        except OSError as exc:
            _eprint(f"error: failed to list records: {exc}")
            sys.exit(1)
        if not records:
            _oprint("No shared context records found. Run `agent-bridge record` first.")
            return
        _oprint(f"\n--- Shared Context ({len(records)} recent records) ---")
        for r in records:
            _oprint(_safe_log_text(f"[{r.timestamp[:19]}] [{r.agent}] {r.topic}: {r.summary}"))
        _oprint(f"\nFull log: {store.summary_md}")

    elif args.command == "inject":
        limit = _require_valid_limit(parser, args.limit)
        adapters = {
            "hermes": HermesAdapter(),
            "claude": ClaudeCodeAdapter(),
            "opencode": OpenCodeAdapter(),
            "codex": CodexAdapter(),
        }
        adapter = adapters[args.target]
        try:
            output = adapter.format_prompt_injection(store, max_entries=limit)
        except OSError as exc:
            _eprint(f"error: failed to inject context: {exc}")
            sys.exit(1)
        if not output.strip():
            _oprint("No shared context records found. Run `agent-bridge record` first.")
            return
        _oprint(output)

    elif args.command == "export":
        try:
            snap = store.snapshot()
        except OSError as exc:
            _eprint(f"error: failed to export snapshot: {exc}")
            sys.exit(1)
        sys.stdout.write(json.dumps(snap.to_dict(), indent=2, ensure_ascii=False) + "\n")

    elif args.command == "search":
        query = " ".join(args.query or []).strip()
        if not query:
            parser.error("search requires a non-empty <query>.")
        limit = _require_valid_search_limit(parser, args.limit)
        _check_workspace_dir(parser, workspace, as_json=args.json)
        if not store.records_file.exists():
            _not_initialized(workspace)
        try:
            results, skipped = search_records(
                store, query, limit=limit, tags=args.tag or [], agent=args.agent
            )
        except ValueError as exc:
            _eprint(f"error: {exc}")
            sys.exit(2)
        rejected_patches, rejected_skipped = load_rejected_patches(store, limit=10)
        if args.json:
            payload = {
                "version": get_version(),
                "command": "search",
                "query": query,
                "count": len(results),
                "results": [record_to_search_dict(r) for r in results],
                "rejected_patches": rejected_patches,
            }
            if skipped:
                payload["skipped"] = skipped
            if rejected_skipped:
                payload["rejected_patches_skipped"] = rejected_skipped
            sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
            if skipped:
                _eprint(f"warning: skipped {skipped} invalid record(s).")
            if rejected_skipped:
                _eprint(f"warning: skipped {rejected_skipped} invalid rejected patch record(s).")
            return
        if skipped:
            _eprint(f"warning: skipped {skipped} invalid record(s).")
        if rejected_skipped:
            _eprint(f"warning: skipped {rejected_skipped} invalid rejected patch record(s).")
        if not results:
            _oprint(_safe_log_text(f'No matches for "{query}".'))
        else:
            for r in results:
                print(_trunc_line(f"* [{r.agent}] {r.topic} \u2014 {r.summary} ({record_id(r)})"))
            _oprint(f"  {len(results)} result." if len(results) == 1 else f"  {len(results)} results.")
            if len(results) == 1:
                only = results[0]
                if only.tags:
                    _oprint(_trunc_line(f"  Tags: {', '.join(only.tags)}"))
                _oprint(_trunc_line(f"  Created: {only.timestamp}"))
                if only.details and str(only.details).strip():
                    _oprint(_trunc_line(f"  Details: {str(only.details).strip()}".replace("\n", " "), width=500))
        if rejected_patches:
            _oprint(f"Rejected patches ({len(rejected_patches)}):")
            for rp in rejected_patches:
                _oprint(_trunc_line(
                    f"  - attempt={rp.get('attempt')} diff_hash={rp.get('diff_hash')} regressed={rp.get('regressed')} at={rp.get('at')} reason={rp.get('reason')}",
                    width=200,
                ))

    elif args.command == "status":
        _check_workspace_dir(parser, workspace, as_json=args.json)
        try:
            info = get_status(store)
        except OSError as exc:
            _eprint(f"error: failed to read status: {exc}")
            sys.exit(1)
        skipped = int(info.get("skipped", 0) or 0)
        if args.json:
            payload = {"command": "status", **{k: v for k, v in info.items() if k != "skipped"}}
            if skipped:
                payload["skipped"] = skipped
            sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
            if skipped:
                _eprint(f"warning: skipped {skipped} invalid record(s).")
            return
        if skipped:
            _eprint(f"warning: skipped {skipped} invalid record(s).")
        last = info.get("last_updated") or "never"
        _oprint(f"ACB {info.get('version')}")
        _oprint(f"Workspace:    {info.get('workspace')}")
        _oprint(f"Initialized:  {'yes' if info.get('initialized') else 'no'}")
        _oprint(f"Records:      {info.get('records')}")
        _oprint(f"Store size:   {info.get('store_bytes')} bytes")
        _oprint(f"Last updated: {last}")
        _oprint(f"Targets:      {', '.join(info.get('targets', []))}")

    elif args.command == "audit":
        _check_workspace_dir(parser, workspace, as_json=args.json)
        if not store.records_file.exists():
            _not_initialized(workspace)
        try:
            report = audit_store(store)
        except OSError as exc:
            _eprint(f"error: failed to audit store: {exc}")
            sys.exit(1)
        n_records = int(report.get("records", 0))
        counts = dict(report.get("counts", {}))
        findings = list(report.get("findings", []))
        clean = not findings
        if args.json:
            payload = {
                "version": get_version(),
                "command": "audit",
                "records": n_records,
                "clean": clean,
                "total_findings": int(report.get("total_findings", 0)),
                "counts": counts,
                "findings": findings,
            }
            sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
            sys.exit(0 if clean else 1)
        if clean:
            _oprint(f"✓ No secrets/PII detected in {n_records} record(s).")
            return
        # Findings: report type/count/lines only — values never printed (masked).
        _oprint(f"ACB audit: {len(findings)} finding(s) in {n_records} record(s) (values masked [{AUDIT_MASK}]).")
        for f in findings:
            _oprint(f"  - {f.get('type')}: {f.get('count')} occurrence(s) on line {f.get('line')} [{AUDIT_MASK}]")
        sys.exit(1)

    elif args.command == "prune":
        _check_workspace_dir(parser, workspace, as_json=args.json)
        if not store.records_file.exists():
            _not_initialized(workspace)
        older_than = args.older_than
        keep_last = args.keep_last
        if (older_than is None) == (keep_last is None):
            parser.error("exactly one of --older-than / --keep-last is required.")
        if older_than is not None and older_than < 1:
            parser.error(f"--older-than must be >= 1 (got {older_than}).")
        if keep_last is not None and keep_last < 0:
            parser.error(f"--keep-last must be >= 0 (got {keep_last}).")
        try:
            preview = prune_records(
                store, older_than=older_than, keep_last=keep_last,
                tags=args.tag or [], dry_run=True,
            )
        except (ValueError, FileNotFoundError, OSError) as exc:
            msg = str(exc)
            if isinstance(exc, FileNotFoundError):
                _eprint(str(msg))
                sys.exit(1)
            if "exactly one of" in msg or "must be >=" in msg:
                parser.error(msg)
            _eprint(f"error: {exc}")
            sys.exit(1)
        n_prune = int(preview.get("pruned", 0))
        n_kept = int(preview.get("kept", 0))
        skipped = int(preview.get("skipped", 0) or 0)
        if args.dry_run:
            if args.json:
                payload = {
                    "version": get_version(),
                    "command": "prune",
                    "pruned": n_prune,
                    "kept": n_kept,
                    "dry_run": True,
                    "ids": preview.get("ids", []),
                }
                if skipped:
                    payload["skipped"] = skipped
                sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
            else:
                _oprint(f"Dry run: would prune {n_prune} record(s).")
                for pid in preview.get("ids", []):
                    _oprint(f"  - {pid}")
            if skipped:
                _eprint(f"warning: skipped {skipped} invalid record(s).")
            return
        # Real deletion requires confirmation.
        if not args.yes:
            if not sys.stdin.isatty():
                _eprint("error: refusing without --yes in non-interactive mode (use --dry-run to preview or --yes to confirm).")
                sys.exit(2)
            sys.stderr.write(redact(f"Prune {n_prune} record(s)? [y/N] "))
            sys.stderr.flush()
            try:
                answer = input().strip().lower()
            except (EOFError, OSError):
                answer = ""
            if answer not in ("y", "yes"):
                if args.json:
                    payload = {
                        "version": get_version(),
                        "command": "prune",
                        "pruned": 0,
                        "kept": n_prune + n_kept,
                        "dry_run": True,
                        "ids": [],
                    }
                    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
                else:
                    _oprint("Aborted, 0 pruned.")
                return
        try:
            result = prune_records(
                store, older_than=older_than, keep_last=keep_last,
                tags=args.tag or [], dry_run=False,
            )
        except (ValueError, FileNotFoundError, OSError) as exc:
            _eprint(f"error: {exc}")
            sys.exit(1)
        skipped = int(result.get("skipped", 0) or 0)
        if args.json:
            payload = {
                "version": get_version(),
                "command": "prune",
                "pruned": int(result.get("pruned", 0)),
                "kept": int(result.get("kept", 0)),
                "dry_run": False,
                "ids": result.get("ids", []),
            }
            if skipped:
                payload["skipped"] = skipped
            sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        else:
            _oprint(f"Pruned {int(result.get('pruned', 0))} record(s), kept {int(result.get('kept', 0))}.")
        if skipped:
            _eprint(f"warning: skipped {skipped} invalid record(s).")

    elif args.command == "rejected-patches":
        action = getattr(args, "rejected_action", None)
        if action == "add":
            patch = {
                "attempt": args.attempt,
                "diff_hash": args.diff_hash,
                "reason": args.reason,
                "regressed": args.regressed,
                "at": args.at,
            }
            try:
                normalized = append_rejected_patch(store, patch)
            except (ValueError, OSError) as exc:
                _eprint(f"error: {exc}")
                sys.exit(2 if isinstance(exc, ValueError) else 1)
            if args.json:
                sys.stdout.write(json.dumps({
                    "version": get_version(),
                    "command": "rejected-patches",
                    "action": "add",
                    "rejected_patch": normalized,
                }, ensure_ascii=False) + "\n")
            else:
                _oprint(_safe_log_text(f"✓ Recorded rejected patch attempt={normalized['attempt']} diff_hash={normalized['diff_hash']}"))
            return
        if action == "list":
            limit = _require_valid_limit(parser, args.limit)
            items, skipped = load_rejected_patches(store, limit=limit)
            if args.json:
                payload = {
                    "version": get_version(),
                    "command": "rejected-patches",
                    "action": "list",
                    "count": len(items),
                    "rejected_patches": items,
                }
                if skipped:
                    payload["skipped"] = skipped
                sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
                if skipped:
                    print(f"warning: skipped {skipped} invalid rejected patch record(s).", file=sys.stderr)
                return
            if skipped:
                print(f"warning: skipped {skipped} invalid rejected patch record(s).", file=sys.stderr)
            if not items:
                _oprint("No rejected patches found.")
                return
            for rp in items:
                _oprint(_trunc_line(
                    f"- attempt={rp.get('attempt')} diff_hash={rp.get('diff_hash')} regressed={rp.get('regressed')} at={rp.get('at')} reason={rp.get('reason')}",
                    width=200,
                ))
            return
        rejected_parser.print_help()
        sys.exit(0)

    elif args.command == "hooks":
        action = args.hooks_action
        if action == "claude":
            max_entries = args.max_entries if args.max_entries and args.max_entries > 0 else DEFAULT_MAX_ENTRIES
            if args.install:
                try:
                    settings_path = install_claude_hook(workspace, max_entries=max_entries)
                except OSError as exc:
                    _eprint(f"error: failed to install Claude hook: {exc}")
                    sys.exit(1)
                _oprint(f"✓ Claude SessionStart hook installed: {settings_path}")
                _oprint(f"  command: {hook_command('claude', max_entries)}")
            else:
                _oprint(render_claude_settings_snippet(max_entries=max_entries))
        elif action == "hermes":
            _oprint(hermes_wiring_snippet())
        elif action == "run":
            # Drain hook payload on stdin (Claude SessionStart JSON); content is
            # intentionally ignored (never interpolated). Bounded read (M2: 1 Mo
            # max) to avoid a memory spike on an abnormally large payload.
            try:
                if not sys.stdin.isatty():
                    sys.stdin.read(1_000_000)
            except (OSError, ValueError):
                pass
            limit = args.max_entries
            if limit is not None and limit <= 0:
                parser.error("--max-entries must be a positive integer.")
            try:
                output = run_hook_injection(workspace, target=args.target, max_entries=limit)
            except ValueError as exc:
                _eprint(f"error: {exc}")
                sys.exit(2)
            if not output.strip():
                _eprint("No shared context records found. Run `agent-bridge record` first.")
                sys.exit(0)
            _oprint(output)
        else:
            hooks_parser.print_help()
            sys.exit(0)


if __name__ == "__main__":
    main()
