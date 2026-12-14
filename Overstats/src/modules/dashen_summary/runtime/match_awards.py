"""Deterministic, sample-aware awards. Scores describe visible statistics only."""
from math import isfinite
from statistics import mean

METRICS = {
    "finalHit": ("最后一击", 1), "heroDamage": ("伤害", 1),
    "death": ("死亡", -1), "cure": ("治疗", 1),
    "resistDamage": ("阻挡", 1), "assist": ("助攻", 1),
}
WEIGHTS = {
    "Damage": {"finalHit": .35, "heroDamage": .30, "death": .25, "assist": .10},
    "Tank": {"finalHit": .20, "heroDamage": .20, "death": .30, "resistDamage": .20, "assist": .10},
    "Support": {"finalHit": .10, "heroDamage": .10, "death": .25, "cure": .40, "assist": .15},
}

def rates(player, seconds):
    if seconds < 180:
        return {}
    result = {}
    for key in METRICS:
        raw = player.get(key)
        if raw is None and key == "finalHit":
            raw = player.get("finalBlows")
        try:
            value = float(raw)
        except (ValueError, TypeError):
            continue
        if isfinite(value) and value >= 0:
            result[key] = value * 600 / seconds
    return result


# Minimum comparison scales in per-10-minute units, to damp near-zero gaps.
LOBBY_SCALES = {"finalHit": 4, "heroDamage": 3000, "death": 4,
                "cure": 3000, "resistDamage": 3000, "assist": 4}


def lobby_metric_score(key, current, values):
    scores = []
    for peer in values:
        scale = max(LOBBY_SCALES[key], (current + peer) / 2)
        gap = METRICS[key][1] * (current - peer) / scale
        # Half the maximum adjustment at a gap of 25% of the comparison scale.
        scores.append(50 + 35 * gap / (.25 + abs(gap)))
    return sum(scores) / len(scores)


def compare(record, references, minimum, *, lobby=False):
    """Compare lobby margins or rank against a personal reference sample."""
    weighted, mass, evidence = 0., 0., []
    weights = WEIGHTS.get(record["role"], {})
    for key, weight in weights.items():
        if key not in record["rates"]:
            continue
        values = [r["rates"][key] for r in references if key in r["rates"]]
        if len(values) < minimum:
            continue
        current = record["rates"][key]
        direction = METRICS[key][1]
        if lobby:
            percentile = lobby_metric_score(key, current, values)
        else:
            wins = sum(direction * (current - v) > 0 for v in values)
            ties = sum(current == v for v in values)
            percentile = 100 * (wins + .5 * ties + 2) / (len(values) + 4)
        weighted += percentile * weight
        mass += weight
        evidence.append({"key": key, "value": current, "baseline": mean(values), "score": percentile})
    if len(evidence) < 3 or "death" not in {e["key"] for e in evidence} or mass < .6:
        return None
    return weighted / mass, sorted(evidence, key=lambda e: e["score"], reverse=True)


def grade(score):
    if score is None:
        return "—"
    return "S" if score >= 65 else "A" if score >= 57 else "B" if score >= 45 else "C" if score >= 35 else "D"
