"""Command line entry point.

    tokentrace sessions                      list Claude Code sessions on this machine
    tokentrace report <target> [--format]    per-step attribution report for one session
    tokentrace context [<target>] [--all]    what filled the context, and what carrying each piece cost
    tokentrace check <target>                findings only; exit 1 on any error-level finding
    tokentrace demo [--open]                 a dashboard of invented sessions, to look around
    tokentrace setup [--write]               add the status line and automatic sync to Claude Code
    tokentrace sync                          copy every session into the permanent database
    tokentrace ingest <target>...            store chosen sessions in the database
    tokentrace totals                        per-day, per-model totals from the database
    tokentrace watch [<target>]              follow a live session: cost per turn, budget and cache-expiry alerts
    tokentrace statusline                    print a status bar line from Claude Code's JSON on stdin
    tokentrace dashboard [--open]            sync all sessions into SQLite and build the HTML dashboard
    tokentrace compare <date>                waste per dollar before and after a day you changed something
    tokentrace savings [<target>] [--all]    concrete ways to lower cost, each with an estimated saving

<target> is a transcript path, a session directory, a session id prefix, or ``latest``.
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
import time
from datetime import date
from pathlib import Path

from . import __version__, attribution, budget, checks, compare, context, dashboard, demo, paths, report, savings, setup, statusline, store, watch
from . import sync as syncing
from .adapters import claude_code


def _load(target: str, root: str | None):
    path = claude_code.resolve_session(target, root or claude_code.DEFAULT_ROOT)
    events = claude_code.parse_session(path)
    return path, events


def cmd_sessions(args: argparse.Namespace) -> int:
    rows = claude_code.list_sessions(args.root or claude_code.DEFAULT_ROOT)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    print(f"{'session':<38} {'modified':<17} {'size':>8} {'agents':>6}  title")
    for r in rows[: args.limit]:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(r["modified"]))
        size = f"{r['bytes'] / 1e6:.1f}MB" if r["bytes"] > 1e6 else f"{r['bytes'] // 1024}KB"
        print(f"{r['session_id']:<38} {when:<17} {size:>8} {r['subagents']:>6}  {r['title'] or ''}")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    path, events = _load(args.target, args.root)
    attr = attribution.build(events)
    th = checks.Thresholds(oversized_result_chars=args.oversized, cache_rewarm_gap_s=args.cache_gap)
    findings = checks.run_all(events, attr, th)
    tips = savings.advise(events, attr, findings)
    ctx = context.build(events)
    if args.format == "json":
        out = report.render_json(attr, findings, tips, ctx)
    elif args.format == "html":
        out = report.render_html(attr, findings, tips, ctx)
    else:
        out = report.render_text(attr, findings, max_rows=args.rows, tips=tips, ctx=ctx)
    if args.out:
        Path(args.out).write_text(out, encoding="utf-8")
        print(f"wrote {args.out} ({len(out):,} bytes) for {path}", file=sys.stderr)
    else:
        sys.stdout.write(out)
    if args.db:
        conn = store.open_db(args.db)
        n = store.ingest(conn, events, path=str(path), title=attr.title, parser_version=claude_code.PARSER_VERSION)
        print(f"stored {n} events in {args.db}", file=sys.stderr)
    return 0


def cmd_context(args: argparse.Namespace) -> int:
    if args.all:
        conn = store.open_db(args.db)
        if args.sync:
            syncing.sync(conn, args.root)
        rows = store.sessions(conn)
        found = [context.build(store.load_events(conn, s["session_id"])) for s in rows
                 if not args.since or (s["last_ts"] or "") >= args.since]
        cost = context.combine(found)
        title = f"{len(found)} sessions" + (f" since {args.since}" if args.since else "")
    else:
        path, events = _load(args.target, args.root)
        cost = context.build(events)
        title = attribution.build(events).title or path.stem
    if args.json:
        print(json.dumps(cost.to_dict(), indent=2))
        return 0
    print(f"{title}: ${cost.total_usd:,.2f} estimated\n")
    print(report.context_text(cost, max_items=args.rows))
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    _, events = _load(args.target, args.root)
    attr = attribution.build(events)
    findings = checks.run_all(events, attr)
    for f in findings:
        print(f"[{f.severity:<5}] {f.code:<24} {f.message}")
    return 1 if any(f.severity == "error" for f in findings) else 0


def cmd_sync(args: argparse.Namespace) -> int:
    conn = store.open_db(args.db)
    if args.import_db:
        copied, skipped = syncing.import_db(conn, args.import_db)
        print(f"imported {copied} sessions from {args.import_db} ({skipped} with nothing new)")
    res = syncing.sync(conn, args.root)
    if not args.quiet:
        rows = store.sessions(conn)
        first = min((r["first_ts"] for r in rows if r["first_ts"]), default="")[:10]
        print(_sync_line(res))
        print(f"{args.db}: {len(rows)} sessions" + (f" since {first}" if first else ""))
    return 0


def _sync_line(r: syncing.Result) -> str:
    merged = f", {r.merged} merged with calls the file no longer has" if r.merged else ""
    return f"synced {r.stored} new or changed sessions ({r.unchanged} unchanged{merged})"


def cmd_ingest(args: argparse.Namespace) -> int:
    conn = store.open_db(args.db)
    total = 0
    for target in args.targets:
        path, events = _load(target, args.root)
        attr = attribution.build(events)
        n = store.ingest(conn, events, path=str(path), title=attr.title, parser_version=claude_code.PARSER_VERSION)
        total += n
        print(f"{path.stem}: {n} events, ${attr.total_cost_usd:,.2f}")
    print(f"stored {total} events in {args.db}")
    return 0


def cmd_totals(args: argparse.Namespace) -> int:
    conn = store.open_db(args.db)
    rows = store.daily_totals(conn)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    print(f"{'day':<11} {'model':<26} {'calls':>6} {'tokens':>14} {'cost':>10}")
    for r in rows:
        total = r["input_tokens"] + r["cache_read_tokens"] + r["cache_write_tokens"] + r["output_tokens"]
        cost = "n/a" if r["cost_usd"] is None else f"${r['cost_usd']:,.2f}"
        print(f"{r['day']:<11} {str(r['model']):<26} {r['calls']:>6} {total:>14,} {cost:>10}")
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    limits = None
    if args.alerts:
        limits = budget.from_sources(budget.load_config(args.config), session_usd=args.session_budget,
                                     day_usd=args.day_budget, warn_at=args.warn_at,
                                     notify=True if args.notify else None)
    return watch.watch(args.target, root=args.root, interval=args.interval, once=args.once, limits=limits)


def cmd_setup(args: argparse.Namespace) -> int:
    path = Path(args.settings).expanduser()
    old = setup.load(path)
    new, notes = setup.plan(old, setup.executable(), statusline=not args.no_statusline, hook=not args.no_sync,
                            replace_statusline=args.replace_statusline)
    print("\n".join(notes))
    if new == old:
        return 0
    if not args.write:
        changed = {k: new[k] for k in ("statusLine", "hooks") if new.get(k) != old.get(k)}
        print(f"\nWould set in {path}:\n{json.dumps(changed, indent=2)}\n\nRun again with --write to apply.")
        return 0
    backup = setup.write(path, new)
    print(f"\nwrote {path}" + (f" (old version: {backup})" if backup else ""))
    return 0


def cmd_statusline(args: argparse.Namespace) -> int:
    try:
        limits = budget.from_sources(budget.load_config(args.config))
    except (OSError, ValueError):        # a broken config file must not blank the status bar
        limits = None
    return statusline.main(sys.stdin, sys.stdout, limits)


def cmd_dashboard(args: argparse.Namespace) -> int:
    conn = store.open_db(args.db)
    if args.sync:
        print(_sync_line(syncing.sync(conn, args.root)), file=sys.stderr)
    index = dashboard.build(conn, args.out, session_limit=args.sessions, days=args.days,
                            per_session=not args.no_session_pages)
    print(f"wrote {index}", file=sys.stderr)
    if args.open:
        import webbrowser
        webbrowser.open(index.resolve().as_uri())
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    # Its own folder and database, so invented sessions never mix with real ones.
    out = Path(args.out).expanduser()
    demo.prepare(out)
    transcripts = out / "projects"
    n = demo.write(transcripts)
    conn = store.open_db(out / "usage.db")
    syncing.sync(conn, transcripts)
    index = dashboard.build(conn, out / "dashboard", days=7 * demo.WEEKS + 1)
    print(f"wrote {n} invented sessions and {index}")
    print(f"try: tokentrace --root {shlex.quote(str(transcripts))} report latest")
    if args.open:
        import webbrowser
        webbrowser.open(index.resolve().as_uri())
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    conn = store.open_db(args.db)
    if args.sync:
        syncing.sync(conn, args.root)
    days = [d for s in store.sessions(conn) for d in compare.measure(store.load_events(conn, s["session_id"]))]
    result = compare.split(days, args.date, first=args.first, last=args.last)
    print(json.dumps(result.to_dict(), indent=2) if args.json else compare.text(result))
    return 0


def cmd_savings(args: argparse.Namespace) -> int:
    if args.all:
        return _savings_all(args)
    path, events = _load(args.target, args.root)
    attr = attribution.build(events)
    tips = savings.advise(events, attr, checks.run_all(events, attr), context_cap=args.cap)
    if args.json:
        print(json.dumps({"session_id": attr.session_id, "total_cost_usd": attr.total_cost_usd,
                          "tips": [t.to_dict() for t in tips]}, indent=2))
        return 0
    print(f"{attr.title or path.stem}: ${attr.total_cost_usd:,.2f} estimated\n")
    print(report.tips_text(tips) if tips else "No changes worth making in this session.")
    return 0


def _savings_all(args: argparse.Namespace) -> int:
    conn = store.open_db(args.db)
    if args.sync:
        syncing.sync(conn, args.root)
    per_session = []
    total = 0.0
    for s in store.sessions(conn):
        events = store.load_events(conn, s["session_id"])
        if not events:
            continue
        attr = attribution.build(events)
        total += attr.total_cost_usd
        tips = savings.advise(events, attr, checks.run_all(events, attr), context_cap=args.cap)
        per_session.append((s["session_id"], tips))
    rows = savings.summarize(per_session)
    if args.json:
        print(json.dumps({"sessions": len(per_session), "total_cost_usd": total, "tips": rows}, indent=2))
        return 0
    free = sum(r["saved_usd"] for r in rows if r["kind"] == "free")
    print(f"{len(per_session)} sessions, ${total:,.2f} estimated. Free wins found: ~${free:,.2f}.\n")
    for r in rows:
        print(f"  ${r['saved_usd']:>9,.2f}  [{r['kind']}] {r['title']}  ({r['sessions']} sessions; "
              f"largest ${r['top_usd']:,.2f} in {r['top_session'][:8]})")
        print(f"              {r['fix']}\n")
    print("Run 'tokentrace savings <session>' for the evidence behind one session's numbers.")
    return 0


def _db_arg(p: argparse.ArgumentParser) -> None:
    p.add_argument("--db", default=str(paths.db_path()), help="SQLite database (default %(default)s)")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tokentrace", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"tokentrace {__version__}")
    p.add_argument("--root", help="Claude Code projects directory (default ~/.claude/projects)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("sessions", help="list sessions")
    s.add_argument("--limit", type=int, default=40)
    s.add_argument("--json", action="store_true")
    s.set_defaults(fn=cmd_sessions)

    r = sub.add_parser("report", help="attribution report for one session")
    r.add_argument("target")
    r.add_argument("--format", choices=("text", "json", "html"), default="text")
    r.add_argument("--out", help="write to this file instead of stdout")
    r.add_argument("--rows", type=int, default=12, help="rows per table in text output")
    r.add_argument("--oversized", type=int, default=15_000, help="tool result size (chars) that counts as oversized")
    r.add_argument("--cache-gap", type=float, default=300.0, dest="cache_gap",
                   help="idle seconds after which a big cache write counts as a re-warm")
    r.add_argument("--db", help="also store the parsed events in this SQLite file")
    r.set_defaults(fn=cmd_report)

    x = sub.add_parser("context", help="what filled the context, and what carrying each piece cost")
    x.add_argument("target", nargs="?", default="latest")
    x.add_argument("--all", action="store_true", help="add up every session in the database")
    x.add_argument("--since", metavar="YYYY-MM-DD", help="with --all, only sessions active on or after this day")
    x.add_argument("--rows", type=int, default=15, help="pieces to list")
    x.add_argument("--json", action="store_true")
    x.add_argument("--no-sync", dest="sync", action="store_false", help="with --all, skip scanning for new sessions")
    _db_arg(x)
    x.set_defaults(fn=cmd_context)

    c = sub.add_parser("check", help="print findings; exit 1 on error-level findings")
    c.add_argument("target")
    c.set_defaults(fn=cmd_check)

    y = sub.add_parser("sync", help="copy new and changed sessions into the database")
    _db_arg(y)
    y.add_argument("--import-db", metavar="FILE", help="first copy in the sessions of another tokentrace database")
    y.add_argument("--quiet", action="store_true", help="print nothing on success")
    y.set_defaults(fn=cmd_sync)

    i = sub.add_parser("ingest", help="store sessions in SQLite")
    i.add_argument("targets", nargs="+")
    _db_arg(i)
    i.set_defaults(fn=cmd_ingest)

    t = sub.add_parser("totals", help="per-day, per-model totals from the database")
    _db_arg(t)
    t.add_argument("--json", action="store_true")
    t.set_defaults(fn=cmd_totals)

    w = sub.add_parser("watch", help="follow a live session and print cost per turn")
    w.add_argument("target", nargs="?", default="latest")
    w.add_argument("--interval", type=float, default=2.0, help="seconds between checks for new transcript lines")
    w.add_argument("--once", action="store_true", help="print the current state and exit")
    w.add_argument("--session-budget", type=float, metavar="USD", help="warn as this session nears and passes USD")
    w.add_argument("--day-budget", type=float, metavar="USD",
                   help="warn as today's spend across all sessions nears and passes USD")
    w.add_argument("--warn-at", type=float, metavar="FRACTION",
                   help="fraction of a budget that triggers the first warning (default 0.8)")
    w.add_argument("--notify", action="store_true", help="also show alerts as macOS notifications")
    w.add_argument("--no-alerts", dest="alerts", action="store_false",
                   help="turn off budget and cache-expiry alerts")
    w.add_argument("--config", help=f"config file with a [budget] table (default {budget.CONFIG_PATH})")
    w.set_defaults(fn=cmd_watch)

    u = sub.add_parser("setup", help="add the status line and automatic sync to Claude Code's settings")
    u.add_argument("--write", action="store_true", help="apply the change; without it, only show it")
    u.add_argument("--settings", default=str(setup.SETTINGS), help="settings file (default %(default)s)")
    u.add_argument("--no-statusline", action="store_true", help="leave the status line alone")
    u.add_argument("--no-sync", action="store_true", help="do not sync when a session ends")
    u.add_argument("--replace-statusline", action="store_true", help="replace a status line you already have")
    u.set_defaults(fn=cmd_setup)

    n = sub.add_parser("statusline", help="one line for Claude Code's status bar; reads JSON on stdin")
    n.add_argument("--config", help=f"config file with a [budget] table (default {budget.CONFIG_PATH})")
    n.set_defaults(fn=cmd_statusline)

    v = sub.add_parser("savings", help="ways to lower cost, with estimated savings")
    v.add_argument("target", nargs="?", default="latest")
    v.add_argument("--all", action="store_true", help="add up tips across every session in the database")
    _db_arg(v)
    v.add_argument("--no-sync", dest="sync", action="store_false", help="with --all, skip scanning for new sessions")
    v.add_argument("--cap", type=int, default=200_000,
                   help="context size at which the long-context tip simulates a /compact (default 200000)")
    v.add_argument("--json", action="store_true")
    v.set_defaults(fn=cmd_savings)

    o = sub.add_parser("demo", help="build a dashboard from invented sessions")
    o.add_argument("--out", default=str(paths.data_dir() / "demo"), help="folder to write (default %(default)s)")
    o.add_argument("--open", action="store_true", help="open it in the browser")
    o.set_defaults(fn=cmd_demo)

    m = sub.add_parser("compare", help="waste per dollar before and after a date")
    m.add_argument("date", type=date.fromisoformat, metavar="YYYY-MM-DD", help="first day of the second period")
    m.add_argument("--from", dest="first", type=date.fromisoformat, metavar="YYYY-MM-DD", help="ignore earlier days")
    m.add_argument("--to", dest="last", type=date.fromisoformat, metavar="YYYY-MM-DD", help="ignore later days")
    m.add_argument("--json", action="store_true")
    m.add_argument("--no-sync", dest="sync", action="store_false", help="skip scanning for new sessions")
    _db_arg(m)
    m.set_defaults(fn=cmd_compare)

    d = sub.add_parser("dashboard", help="build a static HTML dashboard over the SQLite store")
    _db_arg(d)
    d.add_argument("--out", default=str(paths.dashboard_dir()), help="output directory (default %(default)s)")
    d.add_argument("--sessions", type=int, metavar="N", help="only the newest N sessions (default: all)")
    d.add_argument("--days", type=int, default=45, help="days shown in the spend chart")
    d.add_argument("--no-sync", dest="sync", action="store_false",
                   help="do not scan ~/.claude/projects for new or changed sessions first")
    d.add_argument("--no-session-pages", action="store_true", help="skip the per-session report pages")
    d.add_argument("--open", action="store_true", help="open the dashboard in a browser when done")
    d.set_defaults(fn=cmd_dashboard)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except (FileNotFoundError, ValueError) as e:
        print(f"tokentrace: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
