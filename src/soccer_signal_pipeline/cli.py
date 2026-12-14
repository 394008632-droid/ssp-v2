"""Command line entry point: ``run``, ``validate-config`` and ``show-latest``."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

import httpx

from ._compat import configure_logging, logger
from .config import Settings, load_env_files, load_settings, missing_keys, resolve_api_key
from .discover import find_upcoming
from .errors import ConfigError, PipelineAborted, PipelineError
from .market_log import MARKET_LOG_NAME, append_market_snapshot, read_market_log, summarise
from .polymarket import GAMMA_BASE_URL, PolymarketClient
from .watch import (
    DEFAULT_SCAN_LIMIT,
    WatchTarget,
    discover_targets,
    parse_targets,
    run_watch,
    watch_settings,
)
from .models import MatchRequest, SignalDiagnostics
from .pipeline import AGENT_ROLES, PRIMARY_PROVIDERS, run_pipeline_full
from .signal_writer import LATEST_NAME, read_signal, write_diagnostics, write_signal

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_ABORTED = 2


def build_parser() -> argparse.ArgumentParser:
    """Create the argument parser with all sub-commands."""
    parser = argparse.ArgumentParser(
        prog="soccer_signal_pipeline",
        description="Run the soccer signal pipeline and write signals/latest.json.",
    )
    parser.add_argument("--config", default=None, help="path to config YAML (default: config/default.yaml)")
    sub = parser.add_subparsers(dest="command", required=True)
    _add_run_parser(sub)
    _add_validate_parser(sub)
    latest_cmd = sub.add_parser("show-latest", help="print and validate signals/latest.json")
    latest_cmd.add_argument("--out", default=None, help="signal directory")
    sub.add_parser("list-models", help="probe which simulate models your region can reach")
    log_cmd = sub.add_parser("show-log", help="summarise the order-book log used for backtests")
    log_cmd.add_argument("--out", default=None, help="signal directory")
    log_cmd.add_argument("--slug", default=None, help="only report this market slug")
    log_cmd.add_argument("--live-only", action="store_true",
                         help="ignore dry-run and simulate rows")
    _add_watch_parser(sub)
    _add_calibrate_parser(sub)
    _add_loop_parser(sub)
    return parser


def _add_calibrate_parser(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Register the ``calibrate`` sub-command (threshold report from the log)."""
    calib_cmd = sub.add_parser(
        "calibrate", help="report spread/depth distributions and threshold pass rates"
    )
    calib_cmd.add_argument("--out", default=None, help="signal directory")
    calib_cmd.add_argument(
        "--thresholds", nargs="+", type=float, default=None, help="candidate max_spread values"
    )
    calib_cmd.add_argument(
        "--depths", nargs="+", type=float, default=None, help="candidate min_ask_size values"
    )
    calib_cmd.add_argument(
        "--live-only", action="store_true", help="ignore dry-run and simulate rows"
    )
    return calib_cmd


def cmd_calibrate(args: argparse.Namespace) -> int:
    """Print the spread/depth calibration report for the collected book history.

    Args:
        args: Parsed CLI arguments.

    Returns:
        ``0`` on success, ``1`` when there is no usable history.
    """
    from .calibration import (
        DEFAULT_DEPTH_THRESHOLDS,
        DEFAULT_SPREAD_THRESHOLDS,
        build_report,
        current_thresholds,
        load_records,
    )

    settings = _settings(args)
    path = _signal_dir(args, settings) / MARKET_LOG_NAME
    records = load_records(path, live_only=args.live_only)
    if not records:
        print(f"no usable market log records at {path}", file=sys.stderr)
        print("collect some first: watch --discover 3 --rounds 12 --interval 600", file=sys.stderr)
        return EXIT_ERROR
    spreads, depths = current_thresholds(settings)
    print(
        build_report(
            records,
            spreads=tuple(args.thresholds or DEFAULT_SPREAD_THRESHOLDS),
            depths=tuple(args.depths or DEFAULT_DEPTH_THRESHOLDS),
            current_spread=spreads,
            current_depth=depths,
        )
    )
    return EXIT_OK


def _add_watch_parser(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Register the ``watch`` sub-command (book sampling only, no model calls)."""
    watch_cmd = sub.add_parser(
        "watch", help="sample order books over time for backtests (no LLM calls)"
    )
    watch_cmd.add_argument(
        "--match", action="append", default=None, metavar="HOME|AWAY|SLUG",
        help="match to watch, repeatable; omit to auto-discover live soccer events",
    )
    watch_cmd.add_argument("--slug", action="append", default=None,
                           help="event slug to auto-detect teams for")
    watch_cmd.add_argument("--discover", type=int, default=None, metavar="N",
                           help="auto-discover up to N readable soccer events")
    watch_cmd.add_argument(
        "--min-liquidity", type=float, default=0.0, metavar="SIZE",
        help="skip discovered events whose best side has less top-of-book size than this",
    )
    watch_cmd.add_argument(
        "--max-spread", type=float, default=None, metavar="SPREAD",
        help="skip discovered events where every side quotes wider than this",
    )
    watch_cmd.add_argument(
        "--sort", choices=("soonest", "liquidity"), default="soonest",
        help="discovery order: soonest kick-off (default) or densest book first",
    )
    watch_cmd.add_argument(
        "--scan-limit", type=int, default=DEFAULT_SCAN_LIMIT, metavar="N",
        help="inspect at most N candidate events while discovering (each costs a request)",
    )
    watch_cmd.add_argument("--rounds", type=int, default=1, help="number of sweeps (default 1)")
    watch_cmd.add_argument("--interval", type=float, default=300.0,
                           help="seconds between sweeps (default 300)")
    watch_cmd.add_argument("--out", default=None, help="signal directory")
    return watch_cmd


def _add_run_parser(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Register the ``run`` sub-command and its flags."""
    run_cmd = sub.add_parser("run", help="analyse one match and write the signal")
    run_cmd.add_argument("--home", default=None, help="home team name")
    run_cmd.add_argument("--away", default=None, help="away team name")
    run_cmd.add_argument("--slug", default=None, help="Polymarket market slug")
    run_cmd.add_argument("--condition-id", default=None, help="Polymarket condition id")
    run_cmd.add_argument("--market", default="moneyline", choices=["moneyline"])
    run_cmd.add_argument("--out", default=None, help="signal directory (default: runtime.signal_dir)")
    run_cmd.add_argument(
        "--auto", action="store_true",
        help="pick the next match kicking off soon on Polymarket (no team names needed)",
    )
    run_cmd.add_argument(
        "--window", type=float, default=24.0, metavar="HOURS",
        help="with --auto: how far ahead to look for a match (default 24)",
    )
    run_cmd.add_argument(
        "--next", type=int, default=None, metavar="N",
        help="with --auto: take the Nth upcoming match instead of the soonest",
    )
    run_cmd.add_argument(
        "--allow-started", action="store_true",
        help="with --auto: fall back to matches that already kicked off in the last 3h",
    )
    run_cmd.add_argument("--dry-run", action="store_true", help="fixture providers + mock market, no network")
    run_cmd.add_argument(
        "--simulate",
        action="store_true",
        help="real LLM calls through simulate.provider (OpenRouter), mock market books",
    )
    run_cmd.add_argument(
        "--fail-fast",
        dest="fail_fast",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="abort on the first failed step (default: runtime.fail_fast)",
    )
    run_cmd.add_argument("--timezone", default="UTC", help="IANA zone for the archive timestamp")


def _add_validate_parser(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Register the ``validate-config`` sub-command."""
    validate_cmd = sub.add_parser("validate-config", help="check that provider API keys are present")
    validate_cmd.add_argument(
        "--simulate",
        action="store_true",
        help="only require the simulate gateway key (OpenRouter) and print per-agent models",
    )


def _settings(args: argparse.Namespace) -> Settings:
    """Load settings, applying CLI overrides."""
    settings = load_settings(args.config)
    if getattr(args, "fail_fast", None) is not None:
        settings = settings.model_copy(
            update={"runtime": settings.runtime.model_copy(update={"fail_fast": args.fail_fast})}
        )
    return settings


def _signal_dir(args: argparse.Namespace, settings: Settings) -> Path:
    """Resolve the output directory from ``--out`` or ``runtime.signal_dir``."""
    return Path(getattr(args, "out", None) or settings.runtime.signal_dir)


def _build_request(args: argparse.Namespace, settings: Settings | None = None) -> MatchRequest | None:
    """Build the match request, or ``None`` after logging why it is invalid."""
    if args.dry_run and args.simulate:
        logger.error("--dry-run and --simulate are mutually exclusive")
        return None
    if getattr(args, "auto", False):
        return _auto_request(args, settings)
    if not args.home or not args.away:
        logger.error(
            "either pass --home and --away, or use --auto to let the pipeline pick "
            "the next match kicking off on Polymarket"
        )
        return None
    try:
        return MatchRequest(
            home_team=args.home,
            away_team=args.away,
            polymarket_slug=args.slug,
            condition_id=args.condition_id,
            market=args.market,
        )
    except ValueError as exc:
        logger.error("invalid match request: {}", exc)
        return None


def _auto_request(args: argparse.Namespace, settings: Settings | None = None) -> MatchRequest | None:
    """Pick a match from Polymarket that is live or kicks off soon.

    Saves the caller from looking up team names and slugs by hand: the league tags
    are swept, filtered to a kick-off window, and the soonest match that actually
    publishes a home/draw/away market is chosen. When ``settings`` is given,
    discovery uses its ``runtime.discovery_tags`` and ``sport`` - without them
    an NBA config would silently pick a soccer match.
    """
    tags = tuple(settings.runtime.discovery_tags) if settings and settings.runtime.discovery_tags else None
    sport = settings.sport if settings is not None else "soccer"
    upcoming = find_upcoming(window_hours=args.window, include_started=False, tags=tags, sport=sport)
    if not upcoming and getattr(args, "allow_started", False):
        upcoming = find_upcoming(window_hours=args.window, include_started=True, tags=tags, sport=sport)
    if not upcoming:
        logger.error(
            "no {} match with a moneyline market in the next {:.0f}h; "
            "try a wider --window (e.g. --window 168) or --allow-started",
            "NBA" if sport == "nba" else "football", args.window,
        )
        return None
    index = max(0, (getattr(args, "next", None) or 1) - 1)
    if index >= len(upcoming):
        logger.error("only {} match(es) found; --next {} is out of range", len(upcoming), index + 1)
        return None
    chosen = upcoming[index]
    args._auto_slug = chosen.slug
    logger.info(
        "auto-selected: {} ({}, {:.1f}h to kick-off, slug {})",
        chosen.label, chosen.league, chosen.hours_to_kickoff, chosen.slug,
    )
    return MatchRequest(
        home_team=chosen.home_team,
        away_team=chosen.away_team,
        polymarket_slug=chosen.slug,
        market=args.market,
    )


def cmd_run(args: argparse.Namespace) -> int:
    """Execute the pipeline for one match and persist the signal."""
    settings = _settings(args)
    configure_logging(settings.runtime.log_level)
    out_dir = _signal_dir(args, settings)
    req = _build_request(args, settings)
    if req is None:
        return EXIT_ERROR
    # --auto picks a real, currently-listed match, so its price must also come
    # from the live order book; a fixture has no book for that slug.
    dry_run = args.dry_run and not args.auto
    # A discovered match is a Polymarket event whose per-side market slugs
    # (``...-clt``, ``...-orl``) cannot be derived from the event slug, so the
    # event resolver must be on for the run to see all three sides.
    if args.auto:
        settings = settings.model_copy(
            update={"market": settings.market.model_copy(update={"mode": "event"})}
        )
    try:
        signal, diagnostics = run_pipeline_full(
            req, settings, dry_run=dry_run, simulate=args.simulate, live_book=args.auto
        )
    except PipelineAborted as exc:
        logger.error("pipeline aborted, no signal written: {}", exc)
        return EXIT_ABORTED
    except ConfigError as exc:
        logger.error("configuration problem: {}", exc)
        return EXIT_ERROR
    except PipelineError as exc:
        logger.error("pipeline failed: {}", exc)
        return EXIT_ERROR
    _persist(signal, diagnostics, out_dir, args.timezone)
    if not dry_run:
        # Only real books produce a checkable prediction; a fixture price is not
        # a price anyone could have paid.
        _record(signal, diagnostics, out_dir, kickoff=_auto_kickoff(args, settings))
    print(signal.dumps())
    return EXIT_OK


def _auto_kickoff(args: argparse.Namespace, settings: Settings | None = None) -> datetime | None:
    """Look up the kick-off time for the match ``--auto`` chose.

    The ledger needs it to know when a prediction becomes settleable; without it a
    pending row could only ever be graded by chance.
    """
    if not getattr(args, "auto", False):
        return None
    tags = tuple(settings.runtime.discovery_tags) if settings and settings.runtime.discovery_tags else None
    sport = settings.sport if settings is not None else "soccer"
    try:
        for match in find_upcoming(window_hours=args.window, include_started=True, tags=tags, sport=sport):
            if match.slug == getattr(args, "_auto_slug", None):
                return match.kickoff
    except Exception:  # a lookup failure must not lose the signal
        return None
    return None


def _record(
    signal: SignalJSON,
    diagnostics: SignalDiagnostics,
    out_dir: Path,
    *,
    kickoff: datetime | None = None,
) -> None:
    """Append the signal to the prediction ledger so its accuracy can be tracked."""
    from .results import record_prediction

    prediction = record_prediction(diagnostics, out_dir, kickoff=kickoff)
    if prediction is not None:
        logger.info(
            "prediction recorded ({} @ {:.3f}); see `results` for the track record",
            prediction.side, prediction.entry_price,
        )


def _persist(
    signal: SignalJSON, diagnostics: SignalDiagnostics, out_dir: Path, tz_name: str
) -> None:
    """Write the signal, its diagnostics side-car and the order-book log line(s)."""
    path = write_signal(signal, out_dir, tz_name=tz_name)
    side_car = write_diagnostics(diagnostics, out_dir)
    log_path = append_market_snapshot(
        diagnostics.match, diagnostics.markets, out_dir, mode=diagnostics.mode
    )
    logger.info("signal written to {} (diagnostics: {}, market log: {})", path, side_car, log_path)
    _print_agent_summary(diagnostics)


def _print_agent_summary(diagnostics: SignalDiagnostics) -> None:
    """Print which model served each agent, how long it took and how it voted."""
    print("\nagent breakdown:", file=sys.stderr)
    for trace in diagnostics.agents:
        vote = ""
        if trace.probs is not None:
            vote = f" -> {trace.probs.home:.2f}/{trace.probs.draw:.2f}/{trace.probs.away:.2f}"
        status = "ok" if trace.ok else "FAILED"
        print(
            f"  {trace.agent:8s} {trace.model:42s} {trace.elapsed_ms:8.0f} ms  {status}{vote}",
            file=sys.stderr,
        )
    print(f"  consensus {diagnostics.consensus.confidence}", file=sys.stderr)


def cmd_validate_config(args: argparse.Namespace) -> int:
    """Report which providers have keys; exit non-zero when required ones are missing.

    Without ``--simulate`` every configured provider is required (that is the live
    path). With ``--simulate`` only ``simulate.provider`` (OpenRouter by default)
    is required, because all four agents route through it.
    """
    try:
        settings = _settings(args)
    except ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return EXIT_ERROR
    missing = missing_keys(settings)
    _print_provider_table(settings, missing)
    _print_agent_routing(settings, args.simulate)
    if args.simulate:
        return _validate_simulate(settings, missing)
    if missing:
        _print_missing(missing)
        return EXIT_ERROR
    print("\nAll provider keys present.")
    return EXIT_OK


def _print_provider_table(settings: Settings, missing: list[str]) -> None:
    """Print one line per configured provider with its key status."""
    for name, cfg in settings.providers.items():
        status = "MISSING" if f"{name}: {cfg.api_key_env}" in missing else "OK"
        print(f"{name:11s} model={cfg.model:34s} {cfg.api_key_env:22s} {status}")


def _print_agent_routing(settings: Settings, simulate: bool) -> None:
    """Print which provider+model serves each agent in the selected mode."""
    print("\nagent routing:")
    for agent in AGENT_ROLES:
        if simulate:
            gateway = settings.simulate.provider
            model = settings.simulate.model_for(agent, settings.providers[gateway].model)
            print(f"  {agent:8s} -> {gateway} ({model})")
            continue
        primary = PRIMARY_PROVIDERS[agent]
        print(
            f"  {agent:8s} -> {primary} ({settings.providers[primary].model})"
            f"  [fallback {settings.fallbacks.for_agent(agent)}]"
        )


def _validate_simulate(settings: Settings, missing: list[str]) -> int:
    """Check that the simulate gateway has a key; warn about unusable fallbacks."""
    gateway = settings.simulate.provider
    if gateway not in settings.providers:
        print(f"\nproviders.{gateway} is not configured but simulate.provider points at it",
              file=sys.stderr)
        return EXIT_ERROR
    entry = f"{gateway}: {settings.providers[gateway].api_key_env}"
    if entry in missing:
        print(f"\n--simulate needs a key for {gateway}:", file=sys.stderr)
        _print_missing([entry])
        return EXIT_ERROR
    print(f"\nSimulate mode ready: all four agents will call {gateway}.")
    if missing:
        print("Other providers have no key (unused by --simulate):")
        _print_missing(missing, stream=sys.stdout)
    return EXIT_OK


def _print_missing(missing: list[str], stream: object = sys.stderr) -> None:
    """Print the missing env vars, one per line."""
    print("Missing API keys - add them to .env (see .env.example):", file=stream)  # type: ignore[arg-type]
    for entry in missing:
        print(f"  - {entry}", file=stream)  # type: ignore[arg-type]


CANDIDATE_MODELS: tuple[str, ...] = (
    "deepseek/deepseek-chat",
    "meta-llama/llama-3.3-70b-instruct",
    "qwen/qwen-2.5-72b-instruct",
    "mistralai/mistral-small-3.2-24b-instruct",
    "google/gemini-2.5-flash",
    "anthropic/claude-sonnet-4.5",
    "openai/gpt-4o-mini",
)


def cmd_list_models(args: argparse.Namespace) -> int:
    """Probe the simulate gateway and report which models this region can reach.

    OpenRouter returns HTTP 403 "not available in your region" for some routes;
    this command sends a tiny completion to each candidate so you can copy a
    working id straight into ``simulate.models``.

    Args:
        args: Parsed CLI arguments (``--config``).

    Returns:
        ``0`` when at least one model answered, else ``1``.
    """
    settings = _settings(args)
    load_env_files()
    gateway = settings.simulate.provider
    cfg = settings.require(gateway)
    key = resolve_api_key(cfg)
    if key is None:
        print(f"no key for {gateway}: set {cfg.api_key_env}", file=sys.stderr)
        return EXIT_ERROR
    candidates = list(dict.fromkeys([*settings.simulate.models.values(), *CANDIDATE_MODELS]))
    print(f"probing {gateway} ({len(candidates)} models)...\n")
    headers = {"Authorization": f"Bearer {key}", **cfg.extra_headers}
    usable: list[str] = []
    for model in candidates:
        status, note = _probe_model(str(cfg.base_url), headers, model)
        print(f"  {status:6s} {model:45s} {note}")
        if status == "OK":
            usable.append(model)
    if not usable:
        print("\nNo reachable model found. Check your balance and region.", file=sys.stderr)
        return EXIT_ERROR
    print("\nReachable models - paste into simulate.models in config/default.yaml:")
    for model in usable:
        print(f"    {model}")
    return EXIT_OK


def _probe_model(base_url: str, headers: dict[str, str], model: str) -> tuple[str, str]:
    """Send a one-token completion and classify the outcome."""
    import httpx

    body = {"model": model, "max_tokens": 4, "messages": [{"role": "user", "content": "ok"}]}
    try:
        response = httpx.post(f"{base_url}/chat/completions", headers=headers, json=body, timeout=60)
    except httpx.HTTPError as exc:
        return "ERROR", type(exc).__name__
    if response.status_code == 200:
        return "OK", ""
    try:
        message = str(response.json()["error"]["message"])
    except (ValueError, KeyError, TypeError):
        message = response.text
    return str(response.status_code), message[:70]


def cmd_show_latest(args: argparse.Namespace) -> int:
    """Print ``latest.json`` after validating it against the 9-field contract."""
    settings = _settings(args)
    path = _signal_dir(args, settings) / LATEST_NAME
    if not path.is_file():
        print(f"no signal at {path}", file=sys.stderr)
        return EXIT_ERROR
    signal = read_signal(path.parent)
    print(f"file: {path}")
    print(signal.dumps())
    return EXIT_OK


def cmd_show_log(args: argparse.Namespace) -> int:
    """Summarise the order-book log so you can judge it before backtesting.

    Args:
        args: Parsed CLI arguments (``--out``, ``--slug``, ``--live-only``).

    Returns:
        ``0`` on success, ``1`` when the log is missing or empty.
    """
    settings = _settings(args)
    path = _signal_dir(args, settings) / MARKET_LOG_NAME
    records = read_market_log(path)
    if args.slug:
        records = [r for r in records if r.get("slug") == args.slug]
    if getattr(args, "live_only", False):
        records = [r for r in records if r.get("mode") == "live"]
    if not records:
        print(f"no market log records at {path}", file=sys.stderr)
        return EXIT_ERROR
    stats = summarise(records)
    print(f"file    : {path}")
    print(f"records : {stats['count']}  (markets/sides: {stats['markets']})")
    print(f"window  : {stats['first']}  ->  {stats['last']}")
    print(f"spread  : median {stats['median_spread']}")
    print(f"ask size: median {stats['median_ask_size']}")
    by_mode: dict[str, int] = {}
    for record in records:
        key = str(record.get("mode", "?"))
        by_mode[key] = by_mode.get(key, 0) + 1
    print(f"by mode : {by_mode}")
    return EXIT_OK


def cmd_watch(args: argparse.Namespace) -> int:
    """Sample order books on a schedule and append them to the market log.

    Books only: no model is called and no signal is written, so this is free to
    run continuously. Target selection, in order of precedence:

    1. ``--match "Home|Away|slug"`` (repeatable);
    2. ``--slug <event>`` (teams read from the event title);
    3. ``--discover N`` (auto-pick N live soccer events with readable books).

    Args:
        args: Parsed CLI arguments.

    Returns:
        ``0`` when at least one market was sampled, else ``1``.
    """
    settings = _settings(args)
    configure_logging(settings.runtime.log_level)
    out_dir = _signal_dir(args, settings)
    try:
        targets = _watch_targets(args, settings)
    except (ValueError, PipelineError) as exc:
        logger.error("{}", exc)
        return EXIT_ERROR
    if not targets:
        logger.error("no matches to watch; pass --match, --slug or --discover N")
        return EXIT_ERROR
    logger.info("watching {} match(es), {} round(s) every {:.0f}s",
                len(targets), args.rounds, args.interval)
    result = run_watch(
        settings, targets, out_dir, rounds=args.rounds, interval_sec=args.interval
    )
    logger.info(
        "done: {} sampled, {} failed (log: {})",
        len(result.sampled), len(result.failures), out_dir / MARKET_LOG_NAME,
    )
    return EXIT_OK if result.ok else EXIT_ERROR


def _watch_targets(args: argparse.Namespace, settings: Settings) -> list[WatchTarget]:
    """Resolve the watch targets from the CLI arguments."""
    if args.match:
        return parse_targets(args.match)
    client = PolymarketClient(watch_settings(settings), mode="live")
    if args.slug:
        return [target_for_slug(slug) for slug in args.slug]
    if args.discover:
        targets = discover_targets(
            client,
            limit=args.discover,
            min_liquidity=args.min_liquidity,
            sort_by=args.sort,
            max_spread=args.max_spread,
            scan_limit=args.scan_limit,
        )
        logger.info(
            "discovered {} match(es) (min_liq={}, sort={}): {}",
            len(targets), args.min_liquidity, args.sort, [t.slug for t in targets],
        )
        return targets
    return []


def target_for_slug(slug: str) -> WatchTarget:
    """Build a target from an event slug, reading the team names from its title.

    Raises:
        ValueError: The event is missing or its title is not a match.
    """
    data = httpx.get(f"{GAMMA_BASE_URL}/events", params={"slug": slug}, timeout=60).json()
    if not data:
        raise ValueError(f"no Polymarket event with slug {slug!r}")
    title = str(data[0].get("title") or "")
    if " vs. " not in title:
        raise ValueError(f"event {slug!r} is not a match: {title!r}")
    home, away = (part.strip() for part in title.split(" vs. ", 1))
    return WatchTarget(home_team=home, away_team=away, slug=slug)


def _add_loop_parser(sub: argparse._SubParsersAction) -> None:  # type: ignore[type-arg]
    """Register ``loop`` (unattended) and the result-tracking commands."""
    loop_cmd = sub.add_parser(
        "loop", help="unattended: analyse every match of the day, then keep settling"
    )
    loop_cmd.add_argument("--out", default=None, help="signal directory")
    loop_cmd.add_argument("--window", type=float, default=24.0, metavar="HOURS",
                          help="how far ahead counts as today's matches (default 24)")
    loop_cmd.add_argument("--every", type=float, default=900.0, metavar="SEC",
                          help="seconds between cycles (default 900)")
    loop_cmd.add_argument("--cycles", type=int, default=0,
                          help="number of passes; 0 runs until interrupted (default 0)")
    loop_cmd.add_argument("--simulate", action="store_true",
                          help="real models through the gateway (recommended)")
    loop_cmd.add_argument("--dry-run", action="store_true", help="fixtures only")
    loop_cmd.add_argument(
        "--analyse-within", type=float, default=None, metavar="HOURS",
        help="only analyse matches kicking off within HOURS (team news is settled "
             "a few hours out; default: runtime.analyse_within_hours, else no limit)",
    )

    record_cmd = sub.add_parser("results", help="show the win-rate track record")
    record_cmd.add_argument("--out", default=None, help="signal directory")

    settle_cmd = sub.add_parser("settle", help="grade pending predictions now")
    settle_cmd.add_argument("--out", default=None, help="signal directory")
    return loop_cmd


def cmd_loop(args: argparse.Namespace) -> int:
    """Run the unattended continuous mode.

    Args:
        args: Parsed CLI arguments.

    Returns:
        ``0`` on a clean run, ``1`` when configuration prevents starting.
    """
    from .loop import acquire_single_instance, run_loop

    settings = _settings(args)
    configure_logging(settings.runtime.log_level)
    # A watchdog may try to restart this process while a human is also restarting
    # it. Without a guard both survive and every match is analysed twice.
    if not acquire_single_instance(settings):
        logger.error("another loop is already running; refusing to start a second one")
        return EXIT_ERROR
    if args.dry_run and args.simulate:
        logger.error("--dry-run and --simulate are mutually exclusive")
        return EXIT_ERROR
    out_dir = _signal_dir(args, settings)
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        stats = run_loop(
            settings,
            out_dir,
            window_hours=args.window,
            simulate=args.simulate and not args.dry_run,
            cycles=args.cycles,
            interval_sec=args.every,
            analyse_within_hours=(
                args.analyse_within
                if args.analyse_within is not None
                else settings.runtime.analyse_within_hours
            ),
        )
    except ConfigError as exc:
        logger.error("configuration problem: {}", exc)
        return EXIT_ERROR
    except KeyboardInterrupt:
        logger.warning("loop interrupted by user")
        return EXIT_OK
    return EXIT_OK if stats.failures == 0 else EXIT_ERROR


def cmd_results(args: argparse.Namespace) -> int:
    """Print the win-rate track record of recorded predictions."""
    from .results import (
        PREDICTIONS_NAME,
        build_track_record,
        format_track_record,
        load_predictions,
    )

    settings = _settings(args)
    path = _signal_dir(args, settings) / PREDICTIONS_NAME
    predictions = load_predictions(path)
    if not predictions:
        print(f"no predictions recorded at {path}", file=sys.stderr)
        print("run `loop` or `run --auto --simulate` first", file=sys.stderr)
        return EXIT_ERROR
    print(format_track_record(build_track_record(predictions), predictions))
    return EXIT_OK


def cmd_settle(args: argparse.Namespace) -> int:
    """Grade every pending prediction whose match has finished."""
    from .discover import find_upcoming
    from .results import (
        PREDICTIONS_NAME,
        build_track_record,
        format_track_record,
        load_predictions,
        settle,
    )

    settings = _settings(args)
    out_dir = _signal_dir(args, settings)
    path = out_dir / PREDICTIONS_NAME
    if not path.is_file():
        print(f"no predictions recorded at {path}", file=sys.stderr)
        return EXIT_ERROR
    tags = ("nba",) if settings.sport == "nba" else None
    upcoming = find_upcoming(
        window_hours=48, include_started=True, tags=tags, sport=settings.sport
    )
    home_of = {match.slug: match.home_team for match in upcoming}
    away_of = {match.slug: match.away_team for match in upcoming}
    settled = settle(path, home_of=home_of, away_of=away_of, sport=settings.sport)
    print(f"settled {settled} prediction(s)")
    predictions = load_predictions(path)
    print(format_track_record(build_track_record(predictions), predictions))
    return EXIT_OK


_COMMANDS = {
    "run": cmd_run,
    "loop": cmd_loop,
    "settle": cmd_settle,
    "results": cmd_results,
    "validate-config": cmd_validate_config,
    "show-latest": cmd_show_latest,
    "list-models": cmd_list_models,
    "show-log": cmd_show_log,
    "watch": cmd_watch,
    "calibrate": cmd_calibrate,
}


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and dispatch; returns the process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _COMMANDS[args.command](args)
    except ConfigError as exc:
        print(f"CONFIG ERROR: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

