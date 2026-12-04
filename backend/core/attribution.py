from typing import Dict, Optional


def compute_channel_delta_shares(channel_deltas: Dict[str, int]) -> Dict[str, Dict[str, Optional[float]]]:
    """Compute deterministic attribution shares with zero-net & offsetting safeguards (PRD v1.6 Gap 06).

    Returns for each channel:
    - delta: raw order/profit delta
    - net_delta_share: channel_delta / total_net_delta (None if total_net_delta == 0)
    - negative_delta_share: share of total decline across declining channels
    - positive_delta_share: share of total growth across growing channels
    """
    total_net = sum(channel_deltas.values())
    total_neg = sum(v for v in channel_deltas.values() if v < 0)
    total_pos = sum(v for v in channel_deltas.values() if v > 0)

    out: Dict[str, Dict[str, Optional[float]]] = {}
    for ch, delta in channel_deltas.items():
        net_share = round(delta / total_net, 4) if total_net != 0 else None
        neg_share = round(delta / total_neg, 4) if (delta < 0 and total_neg != 0) else 0.0
        pos_share = round(delta / total_pos, 4) if (delta > 0 and total_pos != 0) else 0.0
        out[ch] = {
            "delta": delta,
            "net_delta_share": net_share,
            "negative_delta_share": neg_share,
            "positive_delta_share": pos_share,
        }
    return out
