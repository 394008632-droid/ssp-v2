"""Polymarket CLOB client: resolve a match to outcome tokens and read top-of-book.

Two market shapes are supported (``config.market.mode``):

* ``binary``  - each side is its own Binary market; the base slug maps to the home
  outcome and side suffixes (``-draw``, ``-away``) map to the others.
* ``negrisk`` - one negative-risk event holds the home / draw / away tokens.

Only the public REST API is used (``/book``, ``/markets/{condition_id}``), so no
signing key is needed. ``LiveMode`` selects where prices come from:

* ``live``      - real CLOB order books;
* ``dry_run``   - local fixture books, no network at all;
* ``simulate``  - local fixture books, but the LLM layer may be live (``--simulate``).

NBA (``settings.sport == "nba"``) is a third shape on top of ``event`` mode: one
moneyline market per game, slug == the event slug, outcomes are the team names
(home first), no draw market. Both sides share that market's two tokens.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import httpx

from ._compat import logger
from .config import Settings
from .errors import MarketUnavailable
from .models import SIDES, MarketSnapshot, MatchRequest

CLOB_BASE_URL = "https://clob.polymarket.com"
GAMMA_BASE_URL = "https://gamma-api.polymarket.com"
SUCCESS_STATUS = 200

# Which suffix value means "this base slug already targets the outcome directly".
SELF_SUFFIX = "yes"
SIDE_HOME = "home"
# Modes that serve fixture books instead of HTTP.
OFFLINE_MODES: frozenset[str] = frozenset({"dry_run", "simulate"})
LiveMode = Literal["live", "dry_run", "simulate"]
# Token that marks the draw market inside a real match event.
DRAW_MARKER = "draw"
# Sides of an NBA game: home/away only, no draw. The moneyline is ONE market
# whose outcomes are the team names, home first (verified live 2026-12-07
# across 47 resolved games and the upcoming board).
NBA_SIDES: tuple[str, ...] = ("home", "away")
# Minimum characters of a team name's code that must appear in a slug suffix.
MIN_CODE_LEN = 2
# Transport-level retry: Polymarket occasionally drops the TLS handshake.
HTTP_ATTEMPTS = 3
HTTP_RETRY_DELAY_SEC = 1.0
# Statuses that mean "you are going too fast"; retried with backoff.
THROTTLE_CODES = ("HTTP 429", "HTTP 451", "HTTP 503")
# Cool-off when the API says "too fast"; longer than the transport retry.
THROTTLE_BACKOFF_SEC = 5.0
# A long unattended run must not burst the public API. One request per interval
# across the whole process keeps a sweep under the rate limit.
MIN_REQUEST_INTERVAL_SEC = 0.35
_last_request_at = 0.0


def _throttle() -> None:
    """Sleep just enough to keep the process below Polymarket's rate limit."""
    global _last_request_at
    elapsed = time.monotonic() - _last_request_at
    if elapsed < MIN_REQUEST_INTERVAL_SEC:
        time.sleep(MIN_REQUEST_INTERVAL_SEC - elapsed)
    _last_request_at = time.monotonic()


def _team_code(team: str) -> str:
    """Best-effort short code for a team, matching Polymarket's slug suffixes.

    Polymarket uses three letters for most clubs (``gal`` for Galatasaray,
    ``che`` for Chennaiyin FC). We try the first three letters of the first
    significant word, then of the whole name, so ``Inter Milan`` yields ``int``.
    """
    words = [w for w in team.replace(".", " ").split() if len(w) >= MIN_CODE_LEN]
    if not words:
        return team[:3].lower()
    first = words[0]
    if first.lower() in {"fc", "sc", "utd", "united", "city"} and len(words) > 1:
        first = words[1]
    return first[:3].lower()


def _suffix_of(slug: str, base: str) -> str:
    """Return the part of ``slug`` that follows the event slug."""
    prefix = f"{base}-"
    return slug[len(prefix):] if slug.startswith(prefix) else slug.rsplit("-", 1)[-1]


def match_sides_to_markets(
    markets: list[dict[str, Any]], home_team: str, away_team: str, base: str
) -> dict[str, str]:
    """Map ``home``/``draw``/``away`` to the slug of each per-side Binary market.

    Real Polymarket football events publish one Binary market per outcome, with
    slugs such as ``trsk-gal-tra-2026-05-01-gal`` and ``...-draw``. The team code
    is not derivable from the event slug, so it is identified by matching the
    market question and slug suffix against the team names.

    Raises:
        MarketUnavailable: A side cannot be identified unambiguously.
    """
    home_code = _team_code(home_team)
    away_code = _team_code(away_team)
    found: dict[str, str] = {}
    for market in markets:
        slug = str(market.get("slug") or "")
        question = str(market.get("question") or "").lower()
        if not slug:
            continue
        suffix = _suffix_of(slug, base).lower()
        if suffix == DRAW_MARKER or "draw" in question:
            found.setdefault("draw", slug)
            continue
        if suffix == home_code or home_team.lower() in question:
            found.setdefault("home", slug)
        elif suffix == away_code or away_team.lower() in question:
            found.setdefault("away", slug)
    missing = [s for s in SIDES if s not in found]
    if missing:
        known = [str(m.get("slug")) for m in markets]
        raise MarketUnavailable(
            f"could not map sides {missing} to markets of event {base!r} "
            f"(home code {home_code!r}, away code {away_code!r}; markets: {known})"
        )
    return found


def _parse_outcome_names(value: Any) -> list[str] | None:
    """Parse an ``outcomes`` field that may be a list or a JSON string.

    Gamma returns ``outcomes`` / ``outcomePrices`` / ``clobTokenIds`` as
    JSON-encoded strings inside event payloads (verified live 2026-12-07),
    while the market endpoint returns real lists. Both shapes occur.
    """
    if isinstance(value, list):
        return [str(v) for v in value]
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return None
        if isinstance(parsed, list):
            return [str(v) for v in parsed]
    return None


def _team_name_matches(team: str, name: str) -> bool:
    """True when ``name`` is the team, allowing for a longer official name.

    Outcomes use short names (``Lakers``, ``Trail Blazers``) while a caller may
    pass the full name (``Los Angeles Lakers``); either direction may carry the
    extra words, so both suffix directions count as a match.
    """
    team_n = " ".join(team.strip().lower().split())
    name_n = " ".join(name.strip().lower().split())
    if not team_n or not name_n:
        return False
    return (
        team_n == name_n
        or team_n.endswith(" " + name_n)
        or name_n.endswith(" " + team_n)
    )


def _names_cover_teams(names: list[str], home_team: str, away_team: str) -> bool:
    """True when a 2-outcome list names exactly the home and away teams."""
    if len(names) != 2:
        return False
    return any(_team_name_matches(home_team, n) for n in names) and any(
        _team_name_matches(away_team, n) for n in names
    )


def match_moneyline_nba(
    markets: list[dict[str, Any]], home_team: str, away_team: str, base: str
) -> dict[str, str]:
    """Map ``home``/``away`` to the ONE moneyline market of an NBA event.

    Live shape (verified 2026-12-07): an NBA game event publishes a single
    moneyline market whose slug IS the event slug, whose question is the event
    title (``"Kings vs. Nuggets"``) and whose outcomes are the team names,
    away first (``["Kings", "Nuggets"]``; Kings are the away team). Both sides share that market, so
    both map to the same slug; the token for each side is picked later by
    :meth:`PolymarketClient._side_index` from the team-name outcomes.

    Spread markets (``"...-spread-home-14pt5"``, question ``"Spread: ..."``),
    totals (``"...-total-228pt5"``, outcomes ``["Over", "Under"]``) and player
    props (Yes/No outcomes) are never the moneyline, even though spread
    outcomes are also team names.

    Raises:
        MarketUnavailable: No moneyline market, or two different candidates.
    """
    found: str | None = None
    for market in markets:
        slug = str(market.get("slug") or "")
        if not slug:
            continue
        question = str(market.get("question") or "").strip()
        is_moneyline = slug == base or question.lower() in (
            f"{away_team} vs. {home_team}".lower(),
            f"{home_team} vs. {away_team}".lower(),
        )
        if not is_moneyline:
            continue
        names = _parse_outcome_names(market.get("outcomes"))
        if names is not None and not _names_cover_teams(names, home_team, away_team):
            continue
        if found is not None and found != slug:
            raise MarketUnavailable(
                f"ambiguous NBA moneyline markets for event {base!r}: {found!r} and {slug!r}"
            )
        found = slug
    if found is None:
        known = [str(m.get("slug")) for m in markets]
        raise MarketUnavailable(
            f"could not find an NBA moneyline market for event {base!r} "
            f"({home_team!r} vs {away_team!r}; markets: {known})"
        )
    return {"home": found, "away": found}


class PolymarketClient:
    """Read-only access to Polymarket order books."""

    def __init__(
        self,
        settings: Settings,
        *,
        dry_run: bool = False,
        mode: LiveMode | None = None,
        fixture_path: Path | None = None,
        http: httpx.Client | None = None,
        base_url: str = CLOB_BASE_URL,
        fixture_events: bool = False,
    ) -> None:
        """Configure the client.

        Args:
            settings: Supplies ``market.mode``, suffixes, timeouts and rounding.
            dry_run: Legacy flag; equivalent to ``mode="dry_run"``.
            mode: ``live``, ``dry_run`` or ``simulate``. Overrides ``dry_run``.
            fixture_path: JSON file with an offline book payload.
            http: Optional injected client (tests).
            base_url: CLOB REST root.
            fixture_events: Keep event resolution on even in offline mode (tests).
        """
        self.settings = settings
        self.market_cfg = settings.market
        self.mode: LiveMode = mode or ("dry_run" if dry_run else "live")
        self.dry_run = self.mode != "live"
        self.fixture_events = fixture_events
        self._attempts = HTTP_ATTEMPTS
        self._retry_delay = HTTP_RETRY_DELAY_SEC
        self.base_url = base_url.rstrip("/")
        self.fixture_path = fixture_path
        self._http = http
        self.log = logger.bind(component="polymarket")

    # -- public API ---------------------------------------------------------
    def get_mid_price(
        self,
        slug_or_condition_id: str,
        outcome: str,
        *,
        home_team: str | None = None,
        away_team: str | None = None,
    ) -> MarketSnapshot:
        """Return the top-of-book snapshot for one outcome.

        Args:
            slug_or_condition_id: Market slug or condition id (or token id).
            outcome: ``home`` / ``draw`` / ``away``; used for dry-run lookup only.
            home_team: Team names, used for NBA moneylines whose outcomes are
                team names rather than ``Yes``/``No``. When omitted the NBA
                token is resolved by position (verified live shape: home first).

        Returns:
            A :class:`MarketSnapshot` with ``mid = (best_bid + best_ask) / 2``.

        Raises:
            MarketUnavailable: No order book, an empty side, or a zero mid price.
        """
        token_id = self._resolve_token(
            slug_or_condition_id, outcome, home_team=home_team, away_team=away_team
        )
        book = self._fetch_book(token_id)
        return self._to_snapshot(book, outcome)

    def get_market_snapshots(self, request: MatchRequest) -> dict[str, MarketSnapshot]:
        """Return a snapshot for every side that has a usable book.

        Sides without a book are omitted (and logged) so the decision layer can
        trade the remaining ones.

        Raises:
            MarketUnavailable: No side at all has a usable book.
        """
        target = request.polymarket_slug or request.condition_id or ""
        snapshots: dict[str, MarketSnapshot] = {}
        for side, market_ref in self._market_refs(target, request).items():
            try:
                snapshots[side] = self.get_mid_price(
                    market_ref,
                    side,
                    home_team=request.home_team,
                    away_team=request.away_team,
                )
            except MarketUnavailable as exc:
                self.log.bind(match=request.label).warning("no market for {}: {}", side, exc)
        if not snapshots:
            raise MarketUnavailable(f"no tradable side found for {request.label} ({target})")
        sides = NBA_SIDES if self.settings.sport == "nba" else SIDES
        missing = [s for s in sides if s not in snapshots]
        if missing:
            self.log.bind(match=request.label).info("missing sides: {}", missing)
        return snapshots

    def resolve_side_token(self, request: MatchRequest, side: str) -> str:
        """Return the CLOB token id for one side of a match (read-only lookup).

        Used by the live trader so a log-only intent already carries the token
        a future live order would need. Raises MarketUnavailable when the side
        cannot be mapped to a market.
        """
        return self.resolve_side_asset(request, side)[0]

    def resolve_side_asset(self, request: MatchRequest, side: str) -> tuple[str, bool]:
        """Return ``(asset_id, is_position)`` for one side of a match.

        V2 markets (Gamma ``version == "v2"``, equivalently
        ``clobTokenIds == positionIds``) trade on Exchange V3 via the
        position id, not on Exchange V2 via the CLOB token id; the live
        trader routes on ``is_position`` (2026-12-08: the Celtics NBA
        market failed 4x with "invalid POLY_1271 signature" on the
        token_id path, because the EIP-712 domain separator binds the
        exchange). V1 (CTF) markets return ``is_position=False`` and the
        asset id is the plain token id. Raises MarketUnavailable when the
        side cannot be mapped to a market.
        """
        base = request.polymarket_slug or request.condition_id or ""
        refs = self._market_refs(base, request)
        ref = refs.get(side)
        if ref is None:
            raise MarketUnavailable(
                f"no market ref for side {side!r} of {request.label}"
            )
        token_id, payload = self._resolve_token_and_market(
            ref, side, home_team=request.home_team, away_team=request.away_team
        )
        return token_id, self._is_position_market(payload)

    def _market_refs(self, base: str, request: MatchRequest) -> dict[str, str]:
        """Map each side to the slug or condition id that actually carries it.

        NBA: the moneyline is ONE market (slug == the event slug) whose two
        tokens are the home and away outcomes, so both sides map to that slug.
        There is no draw market to invent, so a failed NBA event lookup NEVER
        falls back to the soccer slug-suffix derivation - that would fabricate
        ``...-draw`` / ``...-away`` markets that do not exist.

        In ``event`` mode the per-side slugs are read from the Polymarket event:
        a match is published as separate Binary markets whose slugs end in a team
        code (``...-gal``, ``...-tra``) plus ``...-draw``, and those codes cannot
        be derived from the event slug. Any other mode falls back to suffix rules.

        Offline modes normally skip the resolver entirely, because fixtures are
        keyed by the derived slugs; ``fixture_events=True`` opts back in so the
        resolver itself can be exercised without a network.
        """
        if self.settings.sport == "nba":
            if self.market_cfg.mode != "event" or (self.dry_run and not self.fixture_events):
                # Both sides share the moneyline market; its slug is the event slug.
                return {"home": base, "away": base}
            try:
                refs = self._refs_from_event(base, request)
            except MarketUnavailable as exc:
                self.log.bind(match=request.label).warning(
                    "could not resolve NBA event {!r} ({}); no slug-suffix fallback "
                    "for a 2-outcome moneyline",
                    base,
                    exc,
                )
                raise
            self.log.bind(match=request.label).info("resolved NBA event {} -> {}", base, refs)
            return refs
        if self.market_cfg.mode != "event":
            return {side: self._slug_for(base, side) for side in SIDES}
        if self.dry_run and not self.fixture_events:
            return {side: self._slug_for(base, side) for side in SIDES}
        try:
            refs = self._refs_from_event(base, request)
        except MarketUnavailable as exc:
            self.log.bind(match=request.label).warning(
                "could not resolve event {!r} ({}); falling back to slug suffixes", base, exc
            )
            return {side: self._slug_for(base, side) for side in SIDES}
        self.log.bind(match=request.label).info("resolved event {} -> {}", base, refs)
        return refs

    def _refs_from_event(self, base: str, request: MatchRequest) -> dict[str, str]:
        """Read the per-side market slugs out of one Polymarket event.

        Soccer reads three per-side Binary markets; NBA reads the single
        moneyline market both sides share.
        """
        data = self._get_json(f"{GAMMA_BASE_URL}/events", params={"slug": base})
        events = data if isinstance(data, list) else [data]
        if not events or not isinstance(events[0], dict):
            raise MarketUnavailable(f"no Polymarket event for slug {base!r}")
        markets = [m for m in (events[0].get("markets") or []) if isinstance(m, dict)]
        if not markets:
            raise MarketUnavailable(f"event {base!r} has no markets")
        if self.settings.sport == "nba":
            return match_moneyline_nba(markets, request.home_team, request.away_team, base)
        return match_sides_to_markets(markets, request.home_team, request.away_team, base)

    # -- resolution ---------------------------------------------------------
    def _slug_for(self, base: str, side: str) -> str:
        """Derive the slug or condition id that carries ``side``."""
        if self.market_cfg.mode == "negrisk":
            return base
        suffix = self.market_cfg.slug_suffix.get(side, side)
        if suffix == SELF_SUFFIX:
            return base
        return f"{base}{suffix}"

    def _resolve_token(
        self,
        slug_or_condition_id: str,
        outcome: str,
        *,
        home_team: str | None = None,
        away_team: str | None = None,
    ) -> str:
        """Turn a slug into a CLOB token id (or pass a token/condition id through)."""
        token_id, _ = self._resolve_token_and_market(
            slug_or_condition_id, outcome, home_team=home_team, away_team=away_team
        )
        return token_id

    def _resolve_token_and_market(
        self,
        slug_or_condition_id: str,
        outcome: str,
        *,
        home_team: str | None = None,
        away_team: str | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        """Resolve a slug to its token id, keeping the market payload.

        The payload carries the Gamma ``version`` / ``positionIds`` the
        live trader needs to route V2 markets to Exchange V3. It is None
        when no market was fetched (dry-run passthrough, or a condition id
        that is already a token id and the CLOB lookup could not resolve).
        """
        if self.dry_run:
            return slug_or_condition_id, None
        if slug_or_condition_id.startswith("0x") and len(slug_or_condition_id) >= 40:
            try:
                token_id, payload = self._token_from_market(
                    slug_or_condition_id, outcome, home_team=home_team, away_team=away_team
                )
                return token_id, payload
            except MarketUnavailable:
                return slug_or_condition_id, None  # already a token id
        market = self._fetch_market_by_slug(slug_or_condition_id)
        return (
            self._token_from_market_payload(
                market, outcome, home_team=home_team, away_team=away_team
            ),
            market,
        )

    @staticmethod
    def _is_position_market(payload: dict[str, Any] | None) -> bool:
        """True when a market payload is a Polymarket V2 market.

        V2 markets carry Gamma ``version == "v2"`` and their
        ``clobTokenIds`` are the ``positionIds`` (verified live 2026-12-08:
        the Celtics NBA market, id 7625142). Either signal routes the
        order through ``position_id`` / Exchange V3.
        """
        if not payload:
            return False
        if str(payload.get("version") or "").strip().lower() == "v2":
            return True
        tokens = _parse_outcome_names(payload.get("clobTokenIds"))
        positions = _parse_outcome_names(payload.get("positionIds"))
        return bool(tokens) and tokens == positions

    def _token_from_market(
        self,
        condition_id: str,
        outcome: str,
        *,
        home_team: str | None = None,
        away_team: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Fetch a market by condition id and pick the token for ``outcome``."""
        payload = self._get_json(f"{self.base_url}/markets/{condition_id}")
        if not isinstance(payload, dict):
            raise MarketUnavailable(f"unexpected market payload for {condition_id}")
        return (
            self._token_from_market_payload(
                payload, outcome, home_team=home_team, away_team=away_team
            ),
            payload,
        )

    def _fetch_market_by_slug(self, slug: str) -> dict[str, Any]:
        """Look up a market by slug through the Gamma REST API."""
        query = {"slug": slug}
        data = self._get_json(f"{GAMMA_BASE_URL}/markets", params=query)
        if isinstance(data, dict):
            data = data.get("data") or [data]
        if not data:
            raise MarketUnavailable(f"no Polymarket market for slug {slug!r}")
        return dict(data[0])

    def _token_from_market_payload(
        self,
        payload: dict[str, Any],
        outcome: str,
        *,
        home_team: str | None = None,
        away_team: str | None = None,
    ) -> str:
        """Extract the token id for one side out of a market payload."""
        ids = self._first_list(payload, self.market_cfg.outcome_id_fields)
        names = payload.get(self.market_cfg.outcome_names_field)
        if self.settings.sport == "nba":
            # Gamma returns outcomes as a JSON string inside event payloads;
            # without parsing it, the 2-token list looks like a single string
            # and the away side would silently get the home token.
            names = _parse_outcome_names(names)
        if not ids:
            raise MarketUnavailable(f"market has no token ids (fields {self.market_cfg.outcome_id_fields})")
        if self.market_cfg.mode == "negrisk" or (isinstance(names, list) and len(ids) > 1):
            index = self._side_index(names, outcome, home_team=home_team, away_team=away_team)
        else:
            index = 0
        try:
            return str(ids[index])
        except IndexError as exc:
            raise MarketUnavailable(f"token list too short for side {outcome!r}") from exc

    def _side_index(
        self,
        names: Any,
        outcome: str,
        *,
        home_team: str | None = None,
        away_team: str | None = None,
    ) -> int:
        """Map a side to its index in the market's ``outcomes`` list.

        A binary market names its tokens (usually ``["Yes", "No"]``); a negative-risk
        event names them ``home / draw / away``. We match on the side name first,
        then on the conventional aliases, and fall back to position only for
        negative-risk events where position is the documented contract.

        An NBA moneyline names its tokens with the team names, away first
        (``["Kings", "Nuggets"]``), so the side is matched against the team
        names when they are known, and by the verified [away, home] position
        when they are not.
        """
        if self.settings.sport == "nba":
            return self._nba_side_index(names, outcome, home_team, away_team)
        if not isinstance(names, list) or not names:
            if self.market_cfg.mode == "negrisk":
                return SIDES.index(outcome)
            return 0
        lowered = [str(n).strip().lower() for n in names]
        if outcome in lowered:
            return lowered.index(outcome)
        home_name = self.market_cfg.outcome_home.strip().lower()
        aliases: dict[str, tuple[str, ...]] = {
            SIDE_HOME: (home_name, "home"),
            "draw": ("draw", "tie", "x"),
            "away": ("away", "not " + home_name, "no"),
        }
        for alias in aliases.get(outcome, ()):
            if alias in lowered:
                return lowered.index(alias)
        raise MarketUnavailable(f"outcome {outcome!r} not present in {names}")

    def _nba_side_index(
        self,
        names: Any,
        outcome: str,
        home_team: str | None,
        away_team: str | None,
    ) -> int:
        """Map ``home``/``away`` to an index in an NBA moneyline's outcomes.

        Outcomes are the team names, away first (``["Kings", "Nuggets"]``; Kings are the away team),
        verified live across 47 resolved games. The side is matched against
        the team names when they are known, so a flipped order still resolves
        correctly; without team names the verified [home, away] position is
        used. There is no draw side in basketball.
        """
        if outcome not in NBA_SIDES:
            raise MarketUnavailable(f"NBA has no {outcome!r} side (home/away only)")
        parsed = _parse_outcome_names(names)
        if isinstance(parsed, list) and len(parsed) == 2:
            for side, team in (("home", home_team), ("away", away_team)):
                if team and any(_team_name_matches(team, n) for n in parsed):
                    if outcome == side:
                        return next(
                            i for i, n in enumerate(parsed) if _team_name_matches(team, n)
                        )
            # Teams unknown or names differ from the request: fall through to
            # the verified positional shape.
        return {"home": 1, "away": 0}[outcome]

    @staticmethod
    def _first_list(payload: dict[str, Any], fields: list[str]) -> list[Any]:
        """Return the first non-empty list field among ``fields``.

        Values may be JSON strings (Gamma returns ``clobTokenIds`` as a string).
        """
        for field in fields:
            value = payload.get(field)
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except json.JSONDecodeError:
                    value = [v for v in value.split(",") if v]
            if isinstance(value, list) and value:
                return value
        return []

    # -- I/O ----------------------------------------------------------------
    def _client(self) -> httpx.Client:
        """Lazily create the shared HTTP client."""
        if self._http is None:
            self._http = httpx.Client(timeout=self.market_cfg.request_timeout_sec)
        return self._http

    def _get_json(self, url: str, params: dict[str, Any] | None = None) -> Any:
        """GET ``url`` and decode JSON, retrying transient transport failures.

        Polymarket's edges occasionally drop the TLS handshake
        (``UNEXPECTED_EOF_WHILE_READING``); one retry after a short pause turns
        that into a success instead of a degraded run.
        """
        if self.dry_run:
            raise MarketUnavailable("dry-run mode must not perform network calls")
        last: Exception | None = None
        for attempt in range(1, self._attempts + 1):
            try:
                return self._get_json_once(url, params)
            except MarketUnavailable as exc:
                if not self._is_transport_error(exc):
                    raise
                last = exc
                # A throttle needs a longer cool-off than a dropped connection.
                delay = self._retry_delay * attempt
                if any(code in str(exc) for code in THROTTLE_CODES):
                    delay = max(delay, THROTTLE_BACKOFF_SEC * attempt)
                self.log.warning("GET {} failed (attempt {}/{}): {}", url, attempt, self._attempts, exc)
                if attempt < self._attempts:
                    time.sleep(delay)
        raise MarketUnavailable(f"request to {url} failed after {self._attempts} attempts: {last}")

    @staticmethod
    def _is_transport_error(exc: MarketUnavailable) -> bool:
        """True when the failure is transient: a transport hiccup or a throttle.

        Polymarket answers ``HTTP 451`` (legal reasons) and ``429`` (too many
        requests) when a client bursts. Both clear after a pause, so they are
        retried like a dropped connection instead of being treated as fatal.
        """
        text = str(exc)
        if any(code in text for code in THROTTLE_CODES):
            return True
        return "failed:" in text and "HTTP" not in text

    def _get_json_once(self, url: str, params: dict[str, Any] | None = None) -> Any:
        """Perform a single GET and decode JSON, translating transport/HTTP errors."""
        _throttle()
        try:
            response = self._client().get(url, params=params)
        except httpx.HTTPError as exc:
            raise MarketUnavailable(f"request to {url} failed: {exc}") from exc
        if response.status_code != SUCCESS_STATUS:
            raise MarketUnavailable(f"GET {url} returned HTTP {response.status_code}")
        try:
            return response.json()
        except ValueError as exc:
            raise MarketUnavailable(f"GET {url} returned non-JSON body") from exc

    def _fetch_book(self, token_id: str) -> dict[str, Any]:
        """Return the CLOB order book for a token id."""
        if self.dry_run:
            return self._fixture_book(token_id)
        data = self._get_json(f"{self.base_url}/book", params={"token_id": token_id})
        if not isinstance(data, dict):
            raise MarketUnavailable(f"unexpected book payload for token {token_id}")
        return data

    def _fixture_book(self, token_id: str) -> dict[str, Any]:
        """Load the offline book payload from disk."""
        if self.fixture_path is None or not self.fixture_path.is_file():
            raise MarketUnavailable(
                f"offline ({self.mode}) mode needs a fixture book but none was found at "
                f"{self.fixture_path}; run from the project root or pass fixture_path"
            )
        raw = json.loads(self.fixture_path.read_text(encoding="utf-8"))
        if "books" in raw and isinstance(raw["books"], dict):
            book = raw["books"].get(token_id) or raw["books"].get("*")
            if book is None:
                raise MarketUnavailable(
                    f"fixture {self.fixture_path.name} has no book for {token_id!r}; "
                    "add that slug to the fixture or pass the matching --slug"
                )
            return dict(book)
        return dict(raw)

    # -- parsing ------------------------------------------------------------
    def _to_snapshot(self, book: dict[str, Any], side: str) -> MarketSnapshot:
        """Convert a book payload into a :class:`MarketSnapshot`.

        Raises:
            MarketUnavailable: A side of the book is empty or the mid price is not in (0, 1).
        """
        best_bid, bid_size = self._best(book.get("bids"), highest=True)
        best_ask, ask_size = self._best(book.get("asks"), highest=False)
        if best_bid is None or best_ask is None:
            raise MarketUnavailable(f"incomplete book for {side}: bid={best_bid} ask={best_ask}")
        mid = (best_bid + best_ask) / 2.0
        if not 0.0 < mid < 1.0:
            raise MarketUnavailable(f"mid price {mid:.4f} outside (0,1) for {side}")
        ndigits = self.market_cfg.round_decimals
        return MarketSnapshot(
            mid_price=round(mid, ndigits),
            best_bid=round(best_bid, ndigits),
            best_ask=round(best_ask, ndigits),
            spread=round(max(0.0, best_ask - best_bid), ndigits),
            liquidity=bid_size + ask_size,
            bid_size=bid_size,
            ask_size=ask_size,
            fetched_at=datetime.now(tz=UTC),
        )

    @staticmethod
    def _best(levels: Any, *, highest: bool) -> tuple[float | None, float]:
        """Return ``(price, size)`` of the best level on one side of the book."""
        if not levels:
            return None, 0.0
        parsed: list[tuple[float, float]] = []
        for level in levels:
            try:
                price = float(level["price"])
                size = float(level.get("size", 0.0))
            except (KeyError, TypeError, ValueError):
                continue
            parsed.append((price, size))
        if not parsed:
            return None, 0.0
        price, size = max(parsed) if highest else min(parsed)
        return price, size


__all__ = [
    "CLOB_BASE_URL",
    "GAMMA_BASE_URL",
    "LiveMode",
    "NBA_SIDES",
    "OFFLINE_MODES",
    "PolymarketClient",
    "match_moneyline_nba",
]
