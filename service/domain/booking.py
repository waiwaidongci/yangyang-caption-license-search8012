"""Season-wide program slot booking with film-exclusive assignment.

Each program slot searches captions by its own localized title. A plan assigns
at most one film to each slot and never gives one film to two slots. Licensed
coverage is maximized before total relevance. Claims are version guarded so a
concurrent re-plan forces re-confirmation, while a claim that lands first keeps
the original film. Vouchers are deterministic per confirmed recommendation, so
claim retries never issue a second credential.
"""
from collections.abc import Sequence
import hashlib
import json

from ..errors import ServiceError
from . import catalog, retrieval, rights

DDL = (
    """CREATE TABLE IF NOT EXISTS booking_slot(
        season TEXT NOT NULL, slot TEXT NOT NULL,
        query TEXT NOT NULL, locale TEXT NOT NULL, fallback_locale TEXT,
        subtitle TEXT, region TEXT NOT NULL, purpose TEXT NOT NULL,
        start TEXT NOT NULL, end TEXT NOT NULL, quality_floor INTEGER NOT NULL,
        plan_version INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'open',
        PRIMARY KEY(season, slot)
    )""",
    """CREATE INDEX IF NOT EXISTS booking_slot_season ON booking_slot(season, status)""",
    """CREATE TABLE IF NOT EXISTS booking_recommendation(
        season TEXT NOT NULL, slot TEXT NOT NULL, plan_version INTEGER NOT NULL,
        rank INTEGER NOT NULL, chosen INTEGER NOT NULL,
        asset TEXT NOT NULL, revision INTEGER NOT NULL, film TEXT NOT NULL,
        matched_title TEXT NOT NULL, title_locale TEXT NOT NULL,
        score REAL NOT NULL, licensed INTEGER NOT NULL, permission_json TEXT,
        PRIMARY KEY(season, slot, plan_version, rank),
        FOREIGN KEY(season, slot) REFERENCES booking_slot(season, slot),
        FOREIGN KEY(asset, revision) REFERENCES caption_revision(asset, revision)
    )""",
    """CREATE TABLE IF NOT EXISTS booking_claim(
        season TEXT NOT NULL, slot TEXT NOT NULL,
        film TEXT NOT NULL, asset TEXT NOT NULL, revision INTEGER NOT NULL,
        grant_id TEXT, grant_version INTEGER,
        voucher TEXT NOT NULL, plan_version INTEGER NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(season, slot),
        UNIQUE(season, film),
        FOREIGN KEY(season, slot) REFERENCES booking_slot(season, slot),
        FOREIGN KEY(asset, revision) REFERENCES caption_revision(asset, revision)
    )""",
)

# Licensed coverage dominates any achievable relevance total (scores stay well
# below 1.0e3 per slot even after scaling); tie terms only order exact equals.
LICENSE_WEIGHT = 10**12
SCORE_SCALE = 10**6
FORBIDDEN_COST = 10**18
STORED_ALTERNATIVES = 10


def identifier(value, field, maximum=64):
    label = catalog.text(value, maximum)
    if any(char.isspace() for char in label):
        raise ValueError(f"{field} must be a single token")
    return label


def slot_rows(db, season):
    return list(db.execute(
        "SELECT * FROM booking_slot WHERE season=? ORDER BY slot", (season,)
    ))


def request_for(row):
    data = {"query": row["query"], "locale": row["locale"], "region": row["region"],
            "purpose": row["purpose"], "start": row["start"], "end": row["end"],
            "limit": 50, "quality_floor": row["quality_floor"]}
    if row["fallback_locale"]:
        data["fallback_locale"] = row["fallback_locale"]
    if row["subtitle"]:
        data["subtitle"] = row["subtitle"]
    return retrieval.Request.parse(data)


def slot_candidates(db, row, blocked_films):
    """Return one representative caption per film match for a slot."""
    request = request_for(row)
    _, hits = retrieval.candidate_titles(db, request)
    representatives = {}
    for asset, (caption, hit) in hits.items():
        if caption["film"] in blocked_films:
            continue
        eligibility = rights.decision(db, asset, caption["revision"], request.region,
                                      request.purpose, request.start, request.end)
        candidate = {
            "asset": asset, "film": caption["film"], "revision": caption["revision"],
            "quality": caption["quality"],
            "score": round(hit.score * (0.85 + caption["quality"] / 500), 6),
            "matched_title": hit.title, "title_locale": hit.locale,
            "licensed": eligibility["allowed"], "permission": eligibility["permission"],
            "reason": eligibility["reason"],
        }
        current = representatives.get(caption["film"])
        ranking = (not candidate["licensed"], -candidate["score"],
                   -candidate["quality"], asset)
        if current is None or ranking < current[0]:
            representatives[caption["film"]] = (ranking, candidate)
    return [chosen for _, chosen in representatives.values()]


def hungarian(cost):
    """Minimum-cost square assignment; returns {row_index: column_index}."""
    size = len(cost)
    u = [0] * (size + 1)
    v = [0] * (size + 1)
    mate = [0] * (size + 1)
    way = [0] * (size + 1)
    for i in range(1, size + 1):
        mate[0] = i
        column = 0
        minima = [FORBIDDEN_COST] * (size + 1)
        used = [False] * (size + 1)
        while True:
            used[column] = True
            row = mate[column]
            delta, next_column = FORBIDDEN_COST, 0
            for j in range(1, size + 1):
                if used[j]:
                    continue
                current = cost[row - 1][j - 1] - u[row] - v[j]
                if current < minima[j]:
                    minima[j], way[j] = current, column
                if minima[j] < delta:
                    delta, next_column = minima[j], j
            for j in range(size + 1):
                if used[j]:
                    u[mate[j]] += delta
                    v[j] -= delta
                else:
                    minima[j] -= delta
            column = next_column
            if mate[column] == 0:
                break
        while True:
            previous = way[column]
            mate[column] = mate[previous]
            column = previous
            if column == 0:
                break
    return {mate[j] - 1: j - 1 for j in range(1, size + 1) if mate[j] != 0}


def assignment_weights(rows: Sequence[Sequence[dict | None]]):
    columns = sorted({candidate["film"] for row in rows for candidate in row})
    index = {film: j for j, film in enumerate(columns)}
    weights = [[None] * len(columns) for _ in rows]
    for i, row in enumerate(rows):
        for candidate in row:
            weights[i][index[candidate["film"]]] = (
                int(candidate["licensed"]) * LICENSE_WEIGHT
                + int(round(candidate["score"] * SCORE_SCALE))
            )
    return columns, weights


def solve(rows: Sequence[Sequence[dict | None]]):
    """Maximize licensed count first, total relevance second; deterministic."""
    columns, weights = assignment_weights(rows)
    size = max(len(rows), len(columns), 1)
    cost = [[0] * size for _ in range(size)]  # zero cells are dummy rows/columns
    for i, row in enumerate(weights):
        for j, weight in enumerate(row):
            cost[i][j] = -weight if weight is not None else FORBIDDEN_COST
    pairing = hungarian(cost)
    chosen = {}
    for i in range(len(rows)):
        j = pairing.get(i)
        if j is None or j >= len(columns) or weights[i][j] is None:
            continue  # Assigned to a dummy column: slot stays without a film.
        chosen[i] = columns[j]
    return chosen


def register_slot(db, data):
    season = identifier(data["season"], "season")
    slot = identifier(data["slot"], "slot")
    probe = retrieval.Request.parse({**data, "limit": data.get("limit", 10)})
    quality = data.get("quality_floor", 0)
    if not probe.title_locales:
        raise ValueError("A title locale is required")
    db.execute(
        """INSERT INTO booking_slot(season,slot,query,locale,fallback_locale,subtitle,
               region,purpose,start,end,quality_floor)
           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
        (season, slot, probe.query, probe.title_locales[0],
         probe.title_locales[1] if len(probe.title_locales) > 1 else None,
         probe.subtitle, probe.region, probe.purpose,
         str(probe.start), str(probe.end), quality),
    )
    return {"season": season, "slot": slot, "status": "open", "plan_version": 0}


def claimed_films(db, season):
    return {row["film"] for row in db.execute(
        "SELECT film FROM booking_claim WHERE season=?", (season,)
    )}


def plan_slots(db, data):
    season = identifier(data["season"], "season")
    slots = slot_rows(db, season)
    if not slots:
        raise ValueError("Season has no registered slots")
    blocked = claimed_films(db, season)
    open_rows = [row for row in slots if row["status"] == "open"]
    candidate_sets = [slot_candidates(db, row, blocked) for row in open_rows]
    pairing = solve(candidate_sets)
    assignments, unassigned = [], []
    licensed_total = 0
    relevance_total = 0.0
    for order, row in enumerate(open_rows):
        version = row["plan_version"] + 1
        candidates = candidate_sets[order]
        chosen_film = pairing.get(order)
        if chosen_film is None:
            unassigned.append({"slot": row["slot"],
                               "reason": "no_text_match" if not candidates else "no_distinct_film"})
            continue
        chosen = next(item for item in candidates if item["film"] == chosen_film)
        ordered = sorted(candidates, key=lambda item: (item["film"] != chosen_film,
                                                       not item["licensed"], -item["score"],
                                                       -item["quality"], item["asset"]))
        for rank, candidate in enumerate(ordered[:STORED_ALTERNATIVES], 1):
            db.execute(
                """INSERT INTO booking_recommendation(season,slot,plan_version,rank,chosen,
                       asset,revision,film,matched_title,title_locale,score,licensed,
                       permission_json)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (season, row["slot"], version, rank, int(rank == 1), candidate["asset"],
                 candidate["revision"], candidate["film"], candidate["matched_title"],
                 candidate["title_locale"], candidate["score"], int(candidate["licensed"]),
                 json.dumps(candidate["permission"], sort_keys=True)),
            )
        db.execute("UPDATE booking_slot SET plan_version=? WHERE season=? AND slot=?",
                   (version, season, row["slot"]))
        assignments.append({"slot": row["slot"], "film": chosen["film"],
                            "asset": chosen["asset"], "revision": chosen["revision"],
                            "matched_title": chosen["matched_title"],
                            "score": chosen["score"], "licensed": chosen["licensed"]})
        licensed_total += int(chosen["licensed"])
        relevance_total += chosen["score"]
    assignments.sort(key=lambda item: item["slot"])
    unassigned.sort(key=lambda item: item["slot"])
    latest_version = max((row["plan_version"] for row in slots), default=0) + (1 if open_rows else 0)
    return {"season": season, "planned_slots": len(open_rows),
            "plan_version": latest_version,
            "assignments": assignments, "unassigned": unassigned,
            "licensed_assignments": licensed_total,
            "total_relevance": round(relevance_total, 6)}


def voucher_for(season, slot, version):
    digest = hashlib.sha256(
        f"{season}\x1f{slot}\x1f{version}".encode("utf-8")
    ).hexdigest()[:16]
    return f"claim-{digest}"


def claim_slot(db, data):
    season = identifier(data["season"], "season")
    slot = identifier(data["slot"], "slot")
    row = db.execute("SELECT * FROM booking_slot WHERE season=? AND slot=?",
                     (season, slot)).fetchone()
    if row is None:
        raise ValueError("Program slot is unknown")
    existing = db.execute("SELECT * FROM booking_claim WHERE season=? AND slot=?",
                          (season, slot)).fetchone()
    if existing is not None:
        # Retries return the original credential instead of issuing another one.
        return claim_snapshot(db, row, existing, reissued=False)
    expected = data["expected_plan"]
    if type(expected) is not int or expected <= 0:
        raise ValueError("expected_plan must reference a published plan")
    if row["plan_version"] != expected:
        raise ServiceError(409, "recommendation_changed",
                           "Re-plan changed the recommendation; confirm the new plan first")
    recommended = db.execute(
        "SELECT * FROM booking_recommendation WHERE season=? AND slot=? AND plan_version=? AND chosen=1",
        (season, slot, expected),
    ).fetchone()
    if recommended is None:
        raise ServiceError(409, "no_recommendation", "Slot has no film to claim")
    eligibility = rights.decision(db, recommended["asset"], recommended["revision"],
                                  row["region"], row["purpose"],
                                  rights.day(row["start"]), rights.day(row["end"]))
    if not eligibility["allowed"]:
        return {"season": season, "slot": slot, "held": False,
                "reason": eligibility["reason"], "voucher": None,
                "film": recommended["film"], "asset": recommended["asset"],
                "revision": recommended["revision"], "plan_version": expected}
    permission = eligibility["permission"]
    voucher = voucher_for(season, slot, expected)
    db.execute(
        """INSERT INTO booking_claim(season,slot,film,asset,revision,grant_id,
               grant_version,voucher,plan_version)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (season, slot, recommended["film"], recommended["asset"], recommended["revision"],
         permission["grant_id"], permission["version"], voucher, expected),
    )
    db.execute("UPDATE booking_slot SET status='claimed' WHERE season=? AND slot=?",
               (season, slot))
    return {"season": season, "slot": slot, "held": True, "voucher": voucher,
            "film": recommended["film"], "asset": recommended["asset"],
            "revision": recommended["revision"], "plan_version": expected,
            "permission": permission, "reissued": False}


def claim_snapshot(db, slot_row, claim, reissued):
    eligibility = rights.decision(db, claim["asset"], claim["revision"], slot_row["region"],
                                  slot_row["purpose"], rights.day(slot_row["start"]),
                                  rights.day(slot_row["end"]))
    return {"season": claim["season"], "slot": claim["slot"],
            "held": eligibility["allowed"], "voucher": claim["voucher"],
            "film": claim["film"], "asset": claim["asset"], "revision": claim["revision"],
            "plan_version": claim["plan_version"], "reissued": reissued,
            "reason": None if eligibility["allowed"] else eligibility["reason"],
            "permission": eligibility["permission"]}


def release_slot(db, data):
    season = identifier(data["season"], "season")
    slot = identifier(data["slot"], "slot")
    claim = db.execute("SELECT * FROM booking_claim WHERE season=? AND slot=?",
                       (season, slot)).fetchone()
    if claim is None:
        return {"season": season, "slot": slot, "released": False, "film": None}
    db.execute("DELETE FROM booking_claim WHERE season=? AND slot=?", (season, slot))
    db.execute("UPDATE booking_slot SET status='open' WHERE season=? AND slot=?",
               (season, slot))
    return {"season": season, "slot": slot, "released": True, "film": claim["film"]}


def latest_recommendation(db, season, slot_row):
    version = slot_row["plan_version"]
    rows = db.execute(
        """SELECT * FROM booking_recommendation WHERE season=? AND slot=? AND plan_version=?
           ORDER BY rank""",
        (season, slot_row["slot"], version),
    ).fetchall()
    if not rows:
        return None, []
    chosen, alternatives = None, []
    for record in rows:
        item = {"rank": record["rank"], "film": record["film"], "asset": record["asset"],
                "revision": record["revision"], "matched_title": record["matched_title"],
                "title_locale": record["title_locale"], "score": record["score"],
                "licensed": bool(record["licensed"])}
        if record["chosen"]:
            live = rights.decision(db, record["asset"], record["revision"],
                                   slot_row["region"], slot_row["purpose"],
                                   rights.day(slot_row["start"]), rights.day(slot_row["end"]))
            item["currently_licensed"] = live["allowed"]
            item["permission"] = live["permission"]
            chosen = item
        else:
            alternatives.append(item)
    return chosen, alternatives


def read_booking(db, data):
    season = identifier(data["season"], "season")
    slots = slot_rows(db, season)
    if not slots:
        raise ValueError("Season has no registered slots")
    result_slots, held_total, suspended_total = [], 0, 0
    for slot_row in slots:
        chosen, alternatives = latest_recommendation(db, season, slot_row)
        claim_row = db.execute("SELECT * FROM booking_claim WHERE season=? AND slot=?",
                               (season, slot_row["slot"])).fetchone()
        claim = None
        if claim_row is not None:
            snapshot = claim_snapshot(db, slot_row, claim_row, reissued=False)
            if snapshot["held"]:
                held_total += 1
                state = "held"
            else:
                suspended_total += 1
                state = "suspended"
            claim = {"state": state, "voucher": snapshot["voucher"], "film": snapshot["film"],
                     "asset": snapshot["asset"], "revision": snapshot["revision"],
                     "plan_version": snapshot["plan_version"], "reason": snapshot["reason"],
                     "permission": snapshot["permission"]}
        result_slots.append({"slot": slot_row["slot"], "status": slot_row["status"],
                             "plan_version": slot_row["plan_version"],
                             "recommendation": chosen, "alternatives": alternatives,
                             "claim": claim})
    claimed = sum(1 for row in slots if row["status"] == "claimed")
    return {"season": season,
            "summary": {"slots": len(slots), "open": len(slots) - claimed, "claimed": claimed,
                        "held": held_total, "suspended": suspended_total},
            "slots": result_slots}
