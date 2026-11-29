from collections import defaultdict
from itertools import groupby

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

import odds
from extensions import db
from models import SLATE_LABELS, ApiUsage, Game, Pick, User, now_eastern, short_team_name

bp = Blueprint("main", __name__)


def admin_required():
    if not current_user.is_admin():
        abort(403)


def current_season():
    return db.session.query(db.func.max(Game.season)).scalar()


def current_week(season):
    """The calendar week that should be showing right now, using the same
    Tue-Mon windows odds._season_and_week() uses to assign Game.week —
    capped to whatever week's games actually exist yet.

    This deliberately ignores whether a later week's games are already in
    the DB: DraftKings lines for next week can land (via any spread sync,
    not just the Tuesday pull) as soon as they're posted, which is often
    before that week "starts" — e.g. Sunday night, while this week's Monday
    game is still being played. Without this, the default page would jump
    to next week the moment this week's last kickoff passes, even though
    it's not yet that week's Tuesday.
    """
    weeks = [
        w
        for (w,) in db.session.query(Game.week).filter_by(season=season).distinct().order_by(Game.week).all()
    ]
    if not weeks:
        return 1

    season_start_date = current_app.config["SEASON_START_DATE"]
    if season_start_date is None:
        return weeks[-1]

    calendar_week = max(1, (now_eastern().date() - season_start_date).days // 7 + 1)
    return min(calendar_week, weeks[-1])


@bp.route("/")
@login_required
def index():
    season = current_season()
    weeks = []
    week = None
    games = []

    if season is not None:
        week_cap = current_week(season)
        # Don't reveal future weeks until the current one is over.
        weeks = [
            w
            for (w,) in db.session.query(Game.week)
            .filter(Game.season == season, Game.week <= week_cap)
            .distinct()
            .order_by(Game.week)
            .all()
        ]
        requested_week = request.args.get("week", type=int)
        week = requested_week if requested_week in weeks else week_cap
        games = (
            Game.query.filter_by(season=season, week=week).order_by(Game.kickoff_at).all()
        )

    picks = Pick.query.filter_by(user_id=current_user.id).all()
    my_picks = {p.game_id: p.picked_team for p in picks}

    # Consecutive runs of the same slate, in kickoff order — e.g. a Thursday
    # primetime game forms its own leading group, separate from the
    # Sunday/Monday-night primetime group that follows the early/late games.
    slate_groups = [
        {"slate": slate, "games": list(games_in_slate)}
        for slate, games_in_slate in groupby(games, key=lambda g: g.slate)
    ]

    needs_pick_ids = _games_needing_pick(games, my_picks)

    pick_breakdowns = {}
    locked_game_ids = [g.id for g in games if g.is_locked()]
    if locked_game_ids:
        entries_by_game = defaultdict(list)
        locked_picks = (
            Pick.query.filter(Pick.game_id.in_(locked_game_ids))
            .join(User)
            .order_by(User.name)
            .all()
        )
        for p in locked_picks:
            entries_by_game[p.game_id].append((p.user.name, p.picked_team))

        for game in games:
            if game.id not in locked_game_ids:
                continue
            entries = entries_by_game.get(game.id, [])
            total = len(entries)
            home_names = [name for name, team in entries if team == game.home_team]
            away_names = [name for name, team in entries if team == game.away_team]

            my_pick = my_picks.get(game.id)
            if not my_pick:
                my_pick_class = ""
            elif game.winner is None:
                my_pick_class = "selected"
            elif game.winner == "PUSH":
                my_pick_class = "push"
            elif my_pick == game.winner:
                my_pick_class = "win"
            else:
                my_pick_class = "loss"

            pick_breakdowns[game.id] = {
                "total": total,
                "home_names": home_names,
                "away_names": away_names,
                "home_pct": round(len(home_names) / total * 100) if total else 0,
                "away_pct": round(len(away_names) / total * 100) if total else 0,
                "my_pick_class": my_pick_class,
            }

    return render_template(
        "picks.html",
        games=games,
        slate_groups=slate_groups,
        slate_labels=SLATE_LABELS,
        pick_breakdowns=pick_breakdowns,
        my_picks=my_picks,
        needs_pick_ids=needs_pick_ids,
        season=season,
        week=week,
        weeks=weeks,
    )


def _games_needing_pick(games, my_picks):
    """Ids of games to flag as still needing a pick: open for picking (lines
    open, not yet kicked off) and part of a required pick the user hasn't
    made. Each primetime game is its own required pick; an early/late slate
    needs exactly one pick across all its games, so its open games are only
    flagged while the slate has no pick at all."""
    def is_open(game):
        return game.picks_open() and not game.is_locked()

    needs = set()
    for game in games:
        if game.slate == "primetime" and is_open(game) and game.id not in my_picks:
            needs.add(game.id)
    for slate in ("early", "late"):
        slate_games = [g for g in games if g.slate == slate]
        if not any(g.id in my_picks for g in slate_games):
            needs.update(g.id for g in slate_games if is_open(g))
    return needs


@bp.route("/games/<int:game_id>/pick", methods=["POST"])
@login_required
def make_pick(game_id):
    game = Game.query.get_or_404(game_id)

    if game.is_locked():
        flash("Picks are locked for this game — kickoff has passed.", "error")
        return redirect(url_for("main.index", week=game.week))

    if not game.picks_open():
        flash("Picks aren't open for this game yet — its line hasn't snapped.", "error")
        return redirect(url_for("main.index", week=game.week))

    picked_team = request.form.get("picked_team")
    if picked_team not in (game.home_team, game.away_team):
        flash("Invalid team selected.", "error")
        return redirect(url_for("main.index", week=game.week))

    if game.slate in ("early", "late"):
        # Only one pick is allowed per early/late slate — picking a
        # different game in the same slate replaces the earlier one, unless
        # the existing pick's game has already kicked off.
        existing_slate_pick = (
            Pick.query.join(Game, Pick.game_id == Game.id)
            .filter(
                Pick.user_id == current_user.id,
                Game.season == game.season,
                Game.week == game.week,
                Game.slate == game.slate,
                Game.id != game.id,
            )
            .first()
        )
        if existing_slate_pick and existing_slate_pick.game.is_locked():
            flash(
                "Can't switch picks in this slate — your other pick has already kicked off.",
                "error",
            )
            return redirect(url_for("main.index", week=game.week))

        if existing_slate_pick:
            db.session.delete(existing_slate_pick)

    pick = Pick.query.filter_by(user_id=current_user.id, game_id=game.id).first()
    if pick is None:
        pick = Pick(user_id=current_user.id, game_id=game.id, picked_team=picked_team)
        db.session.add(pick)
    else:
        pick.picked_team = picked_team

    db.session.commit()
    flash(f"Pick saved: {picked_team} ({game.spread_display(picked_team)}).", "success")
    return redirect(url_for("main.index", week=game.week))


def _week_pick_slots(games):
    """The independent units a pick was required for within one week: each
    primetime game on its own, and the early/late slates each as a single
    unit, since only one pick is allowed across a whole early/late slate
    (see make_pick)."""
    slots = []
    for game in games:
        if game.slate == "primetime":
            slots.append({
                "games": [game],
                "label": f"{short_team_name(game.away_team)} @ {short_team_name(game.home_team)}",
            })
    for slate in ("early", "late"):
        slate_games = [g for g in games if g.slate == slate]
        if slate_games:
            slots.append({"games": slate_games, "label": SLATE_LABELS[slate]})
    return slots


# The season is scored in three 6-week segments (weeks 1-6, 7-12, 13-18),
# each its own mini-leaderboard, alongside the full-season "Total".
SEGMENT_WEEKS = 6
SEGMENT_COUNT = 3


def week_segment(week):
    # Anything past week 18 (shouldn't happen, but just in case) folds into
    # the last segment rather than creating a fourth.
    return min((week - 1) // SEGMENT_WEEKS + 1, SEGMENT_COUNT)


@bp.route("/leaderboard")
@login_required
def leaderboard():
    season = current_season()
    default_segment = str(week_segment(current_week(season))) if season is not None else "total"
    segment = request.args.get("segment", default_segment)
    if segment not in {str(n) for n in range(1, SEGMENT_COUNT + 1)} | {"total"}:
        segment = default_segment

    def in_view(game):
        if segment == "total":
            return True
        return game.season == season and week_segment(game.week) == int(segment)

    users = User.query.order_by(User.name).all()

    games_by_week = defaultdict(list)
    for g in Game.query.order_by(Game.kickoff_at).all():
        if not in_view(g):
            continue
        games_by_week[(g.season, g.week)].append(g)
    slots_by_week = {key: _week_pick_slots(gs) for key, gs in games_by_week.items()}

    records = []
    for user in users:
        picks = (
            Pick.query.filter_by(user_id=user.id)
            .join(Game)
            .order_by(Game.season.desc(), Game.week.desc(), Game.kickoff_at)
            .all()
        )
        if user.id != current_user.id:
            # Never reveal someone else's pick before their game has locked —
            # only what the main Picks page would already show you.
            picks = [p for p in picks if p.game.is_locked()]
        picks = [p for p in picks if in_view(p.game)]

        picked_game_ids = {p.game_id for p in picks}

        entries = []
        for p in picks:
            game = p.game
            if game.winner is None:
                status = "pending"
            elif game.winner == "PUSH":
                status = "push"
            elif p.picked_team == game.winner:
                status = "win"
            else:
                status = "loss"
            entries.append({
                "season": game.season,
                "week": game.week,
                "kickoff_at": game.kickoff_at,
                "label": f"{short_team_name(p.picked_team)} ({game.spread_display(p.picked_team)})",
                "status": status,
            })

        # A slot counts as missed once every game in it has locked — i.e.
        # there's no way left to pick it — and the user has no pick in it.
        # Missed slots count as losses, same as picking wrong.
        missed = 0
        for (season, week), slots in slots_by_week.items():
            for slot in slots:
                if not all(g.is_locked() for g in slot["games"]):
                    continue
                if picked_game_ids.isdisjoint(g.id for g in slot["games"]):
                    missed += 1
                    entries.append({
                        "season": season,
                        "week": week,
                        "kickoff_at": min(g.kickoff_at for g in slot["games"]),
                        "label": slot["label"],
                        "status": "missed",
                    })

        entries.sort(key=lambda e: (-e["season"], -e["week"], e["kickoff_at"]))

        decided_picks = [p for p in picks if p.game.winner is not None]
        ties = sum(1 for p in decided_picks if p.game.winner == "PUSH")
        wins = sum(1 for p in decided_picks if p.game.winner != "PUSH" and p.picked_team == p.game.winner)
        losses = len(decided_picks) - wins - ties + missed
        pct = round(wins / (wins + losses) * 100) if (wins + losses) else None
        records.append({
            "user": user, "wins": wins, "losses": losses, "ties": ties, "pct": pct, "entries": entries,
        })

    records.sort(key=lambda r: (-r["wins"], r["losses"], r["user"].name.lower()))

    # Standard competition ranking (1, 1, 3, ...): players tied on
    # wins/losses share a position, and the next distinct record's
    # position skips ahead by however many tied for the rank before it.
    last_record_key = None
    position = 0
    for rank, record in enumerate(records, start=1):
        record_key = (record["wins"], record["losses"])
        if record_key != last_record_key:
            position = rank
            last_record_key = record_key
        record["position"] = position

    return render_template(
        "leaderboard.html", records=records, segment=segment, segment_count=SEGMENT_COUNT
    )


@bp.route("/lines")
@login_required
def lines():
    season = current_season()
    weeks = []
    week = None
    games = []

    if season is not None:
        week_cap = current_week(season)
        weeks = [
            w
            for (w,) in db.session.query(Game.week)
            .filter(Game.season == season, Game.week <= week_cap)
            .distinct()
            .order_by(Game.week)
            .all()
        ]
        requested_week = request.args.get("week", type=int)
        week = requested_week if requested_week in weeks else week_cap
        games = Game.query.filter_by(season=season, week=week).order_by(Game.kickoff_at).all()

    return render_template("lines.html", games=games, season=season, week=week, weeks=weeks)


@bp.route("/admin/participation")
@login_required
def admin_participation():
    admin_required()

    api_usage = ApiUsage.query.get(1)
    next_odds_sync, next_results_sync = odds.next_sync_times(current_app.extensions.get("odds_scheduler"))

    season = current_season()
    weeks = []
    week = None
    groups = []
    games = []

    if season is not None:
        week_cap = current_week(season)
        weeks = [
            w
            for (w,) in db.session.query(Game.week)
            .filter(Game.season == season, Game.week <= week_cap)
            .distinct()
            .order_by(Game.week)
            .all()
        ]
        requested_week = request.args.get("week", type=int)
        week = requested_week if requested_week in weeks else week_cap

        games = Game.query.filter_by(season=season, week=week).order_by(Game.kickoff_at).all()
        all_users = User.query.order_by(User.name).all()

        picked_ids_by_game = defaultdict(set)
        game_ids = [g.id for g in games]
        if game_ids:
            for user_id, game_id in (
                db.session.query(Pick.user_id, Pick.game_id).filter(Pick.game_id.in_(game_ids)).all()
            ):
                picked_ids_by_game[game_id].add(user_id)

        def split(picked_ids):
            picked = [u.name for u in all_users if u.id in picked_ids]
            not_picked = [u.name for u in all_users if u.id not in picked_ids]
            return picked, not_picked

        # Primetime: each game is picked independently, so report per game.
        for game in games:
            if game.slate != "primetime":
                continue
            picked, not_picked = split(picked_ids_by_game.get(game.id, set()))
            groups.append({
                "label": f"{short_team_name(game.away_team)} @ {short_team_name(game.home_team)}",
                "picked": picked,
                "not_picked": not_picked,
            })

        # Early/late: only one pick allowed across the whole slate, so
        # report participation for the slate as a whole — never which
        # specific game within it someone chose.
        for slate in ("early", "late"):
            slate_game_ids = [g.id for g in games if g.slate == slate]
            if not slate_game_ids:
                continue
            picked_ids = set()
            for game_id in slate_game_ids:
                picked_ids |= picked_ids_by_game.get(game_id, set())
            picked, not_picked = split(picked_ids)
            groups.append({"label": SLATE_LABELS[slate], "picked": picked, "not_picked": not_picked})

    return render_template(
        "admin_participation.html",
        groups=groups,
        season=season,
        week=week,
        weeks=weeks,
        api_usage=api_usage,
        next_odds_sync=next_odds_sync,
        next_results_sync=next_results_sync,
        server_now=now_eastern(),
    )


@bp.route("/rules")
@login_required
def rules():
    return render_template("rules.html")
