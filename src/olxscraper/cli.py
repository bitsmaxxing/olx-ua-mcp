"""Thin CLI over OlxService. MCP server and CLI share the exact same core."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import replace

from .backends.base import OlxError
from .config import Config, parse_transport_chain
from .models import SearchFilters
from .service import OlxService


def _print_ads(ads, as_json: bool) -> None:
    if as_json:
        print(json.dumps([a.model_dump(mode="json") for a in ads], ensure_ascii=False, indent=2))
        return
    for a in ads:
        price = a.price.label or "?"
        city = getattr(a.location, "city", None) or ""
        print(f"{a.id:>10}  {price:<16} {city:<14} {a.title[:60]}")


async def _run(args) -> int:
    # Config() is built fresh here so OLX_TRANSPORT_CHAIN still applies: transport_chain is a
    # default_factory that reads the env at construction time, so no explicit plumbing is needed.
    # --transport then beats that env value for THIS command only, handed to OlxService as an
    # immutable Config rather than written to os.environ: olxscraper is an importable module, so an
    # env write would leak into every later cli.main() in the same process (both build_transport
    # calls consume it). Name validation stays where it is — in build_transport, which raises
    # OlxError and main() turns into exit 3.
    cfg = Config()
    transport = getattr(args, "transport", None)
    if transport:
        cfg = replace(cfg, transport_chain=parse_transport_chain(transport))
    # call_deadline_s=None for the CLI: that 45s cap is an MCP contract (a client aborts an
    # unresponsive tool at ~60s), and `olx …` has no such ceiling — capping it here was a silent
    # regression from 1.1.0, where the worst REST path ran ~250-300s. The CLI lets the inner
    # phase budgets bound themselves and lets a slow-but-working call finish.
    svc = OlxService(replace(cfg, call_deadline_s=None), db_path=args.db)
    try:
        return await _dispatch(svc, args)
    finally:
        # Closes the shared httpx pool + sqlite on success, on OlxError (exit 3) and on
        # Ctrl+C (exit 130) alike. In practice the ResourceWarning this gate catches is the
        # leaked *sqlite* connection (an unclosed keep-alive httpx pool is exercised by the
        # service lifecycle tests in tests/test_service.py, not by the CLI); without this
        # finally, a closed-by-gc sqlite connection prints a ResourceWarning to stderr next
        # to --json output.
        await svc.aclose()


async def _dispatch(svc: OlxService, args) -> int:
    if args.cmd == "categories":
        for c in await svc.categories():
            print(f"{c.id:>6}  {c.name}")
    elif args.cmd == "search":
        filters = SearchFilters(
            query=args.query, category_id=args.category, city_id=args.city_id,
            price_from=args.price_from, price_to=args.price_to, sort=args.sort)
        _print_ads(await svc.search(filters, args.limit), args.json)
    elif args.cmd == "ad":
        ad = await svc.ad(args.id_or_url)
        if args.json:
            print(ad.model_dump_json(indent=2))
        else:
            print(f"{ad.title}\n{ad.price.label} | {ad.location.city} | ID {ad.id}")
            print(ad.description[:500])
    elif args.cmd == "watch":
        if args.watch_cmd == "add":
            filters = SearchFilters(query=args.query, category_id=args.category,
                                    city_id=args.city_id, price_from=args.price_from,
                                    price_to=args.price_to)
            print(await svc.add_watch(args.name, filters, args.limit))
        elif args.watch_cmd == "list":
            for w in svc.list_watches():
                print(f"{w['name']:<20} {w['filters_json']}  last: {w['last_check']}")
        elif args.watch_cmd == "check":
            new = await svc.check_watch(args.name)
            print(f"new ads: {len(new)}")
            _print_ads(new, args.json)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="olx", description="OLX.ua client")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default=None, help="sqlite path (default ~/.local/share/olx-mcp/olx.sqlite3)")
    common.add_argument("--json", action="store_true")
    common.add_argument("--transport", default=None, metavar="curl,httpx,jina",
                        help="override OLX_TRANSPORT_CHAIN for this command "
                             "(valid: curl, httpx, jina)")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("categories", parents=[common])

    def add_filters(sp):
        sp.add_argument("--category", type=int)
        sp.add_argument("--city-id", type=int)
        sp.add_argument("--price-from", type=float)
        sp.add_argument("--price-to", type=float)
        sp.add_argument("--limit", type=int, default=40)

    sp = sub.add_parser("search", parents=[common])
    sp.add_argument("query")
    sp.add_argument("--sort")
    add_filters(sp)

    sp = sub.add_parser("ad", parents=[common])
    sp.add_argument("id_or_url")

    sp = sub.add_parser("watch", parents=[common])
    sp.add_argument("watch_cmd", choices=["add", "list", "check"])
    sp.add_argument("name")
    sp.add_argument("--query")
    add_filters(sp)

    args = p.parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except KeyboardInterrupt:
        return 130
    except OlxError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    sys.exit(main())
