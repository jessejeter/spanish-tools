"""
Nightly SRS model retraining.

Fetches review history from Google Sheets via Apps Script, trains a small
neural net on the vocab review history, and writes JSON weight files that the
browser loads on startup.

Dependencies:
    pip install requests numpy scikit-learn
"""

import json
import math
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    import numpy as np
    from joblib import Parallel, delayed
    from sklearn.neural_network import MLPClassifier
    from sklearn.preprocessing import StandardScaler
except ImportError:
    print("ERROR: Missing dependencies. Run: pip install numpy scikit-learn requests")
    sys.exit(1)

try:
    import requests
except ImportError:
    print("ERROR: Missing requests. Run: pip install requests")
    sys.exit(1)


APPS_SCRIPT_URL = (
    "https://script.google.com/macros/s/"
    "AKfycbx30d0mWQenHRSmE3i0KTvG0rCg9cxbWiLuT_XlLxYAFk4hGHdXikoB1SGx-t5QPQsg/exec"
)

OUTPUT_DIR = Path(__file__).parent

MIN_SAMPLES = 30  # skip training if fewer rows than this

# Averaging several nets trained from different random starts keeps nightly
# retrains from shifting predictions much: a single net lands in a slightly
# different place each night, and with hundreds of cards sitting near 90%,
# small shifts flip many cards between due and not due.
ENSEMBLE_SIZE = 10


# ---------------------------------------------------------------------------
# Data fetching
# ---------------------------------------------------------------------------

def fetch_srs(url: str, retries: int = 3, timeout: int = 60) -> dict:
    for attempt in range(1, retries + 1):
        try:
            resp = requests.get(url, timeout=timeout)
            resp.raise_for_status()
            return resp.json()
        except (requests.RequestException, ValueError):
            if attempt == retries:
                raise
            wait = 5 * attempt
            print(f"  fetch attempt {attempt} failed, retrying in {wait}s...")
            time.sleep(wait)


# ---------------------------------------------------------------------------
# Feature engineering
# ---------------------------------------------------------------------------
# For each review event (index i >= 1), we use the history *before* that
# review as features and the review outcome as the label.
#
# Features:
#   0: log1p(days_since_last_review)   — recency of last review
#   1: n_correct_so_far                — raw correct count
#   2: n_wrong_so_far                  — raw wrong count
#   3: accuracy_so_far                 — n_correct / n_total
#   4: log1p(n_reviews_so_far)         — total exposure (log-scaled)
#   5: log1p(days_since_first_review)  — how long the word has been studied
#   6: changed_since_last_review       — 1 if the card's text was edited after
#                                        the previous review (a card being relearned)
#   7: changed_outside_app             — 1 if one of those edits was made outside the
#                                        app (nightly check, Claude), not by the learner
#   8: changed_by_accepted_suggestion  — 1 if one of those edits was a subtext suggestion
#                                        the learner accepted in the app (often a sibling
#                                        card's clarification, which may barely affect recall)
# ---------------------------------------------------------------------------

N_FEATURES = 9


def card_edit_times(all_srs: dict) -> dict:
    """{srs key: [(edit time (ms), "app" | "auto" | "sugg"), ...]} from the app's display edits
    (the __display__ record; each entry's "h" history, else its latest edit as "app").
    Edits are stored per card id ("spanish: english"); the meaning that owns a legacy
    Spanish-only review record (srs_keys.json) is keyed by its Spanish word."""
    try:
        owners = json.loads((OUTPUT_DIR / "srs_keys.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        owners = {}
    key_for_id = {card_id: spanish for spanish, card_id in owners.items()}
    # Accepted subtext suggestions ("__suggest__" rows): their edit is the one made within a
    # few seconds before the decision. Older app copies tagged those edits "app".
    accepted = {}
    for k, v in all_srs.items():
        if k == "__suggest__" or k.startswith("__suggest__:"):
            for s in (v or {}).get("reviews") or []:
                if isinstance(s, dict) and s.get("decided") == "accepted" and s.get("counts") is not False and s.get("dt"):
                    accepted.setdefault(s.get("id"), []).append(int(s["dt"]))
    edits = {}
    # The edit record may be split over several rows ("__display__", "__display__:2", ...)
    parts = [v for k, v in all_srs.items() if k == "__display__" or k.startswith("__display__:")]
    for e in [e for p in parts for e in (p or {}).get("reviews") or []]:
        if not (isinstance(e, dict) and e.get("id")):
            continue
        hist = e.get("h") if isinstance(e.get("h"), list) else ([[e["t"], "app"]] if e.get("t") else [])
        out = edits.setdefault(key_for_id.get(e["id"], e["id"]), [])
        for h in hist:
            if not (isinstance(h, list) and h and h[0]):
                continue
            src = h[1] if len(h) > 1 else "app"
            if src == "app" and any(0 <= dt - int(h[0]) <= 5000 for dt in accepted.get(e["id"], [])):
                src = "sugg"
            if src == "fmt":  # format-only edit (e.g. adding "(algo)"): not a change to the card
                continue
            same = [i for i, (t, _) in enumerate(out) if t == int(h[0])]
            rank = {"app": 0, "sugg": 1, "auto": 3}  # copies disagree: see index.html mergeHistory
            if not same:
                out.append((int(h[0]), src))
            elif rank.get(src, 0) > rank.get(out[same[0]][1], 0):
                out[same[0]] = (int(h[0]), src)
    return edits


REVIEW_TZ = ZoneInfo("America/New_York")  # review dates are the phone's local time, no offset


def changed_between(edit_times: list, start: datetime, end: datetime) -> list:
    """[any edit, an edit made outside the app, an accepted subtext suggestion] after start
    and at or before end, as
    0/1. Edit times are UTC ms; review dates without an offset are read as Eastern."""
    if start.tzinfo is None:
        start = start.replace(tzinfo=REVIEW_TZ)
    if end.tzinfo is None:
        end = end.replace(tzinfo=REVIEW_TZ)
    s, e = start.timestamp() * 1000, end.timestamp() * 1000
    hits = [src for t, src in edit_times if s < t <= e]
    return [1.0 if hits else 0.0, 1.0 if "auto" in hits else 0.0, 1.0 if "sugg" in hits else 0.0]


def build_dataset(srs: dict, edits: dict | None = None) -> list[tuple[list[float], int]]:
    edits = edits or {}
    rows = []
    for word, data in srs.items():
        if data.get("retired"):
            continue
        edit_times = edits.get(word, [])
        reviews = data.get("reviews", [])
        if len(reviews) < 2:
            continue

        for i in range(1, len(reviews)):
            prev = reviews[:i]
            curr = reviews[i]

            try:
                curr_date  = datetime.fromisoformat(curr["date"])
                prev_date  = datetime.fromisoformat(prev[-1]["date"])
                first_date = datetime.fromisoformat(prev[0]["date"])
            except (KeyError, ValueError):
                continue

            dt_days          = max((curr_date - prev_date).total_seconds()  / 86400, 0.01)
            days_since_first = max((curr_date - first_date).total_seconds() / 86400, 0.01)
            n_correct = sum(1 for r in prev if r.get("passed"))
            n_wrong   = sum(1 for r in prev if not r.get("passed"))
            n_total   = len(prev)
            accuracy  = n_correct / n_total

            features = [
                math.log1p(dt_days),
                n_correct,
                n_wrong,
                accuracy,
                math.log1p(n_total),
                math.log1p(days_since_first),
                *changed_between(edit_times, prev_date, curr_date),
            ]
            label = 1 if curr.get("passed") else 0
            rows.append((features, label))

    return rows


# ---------------------------------------------------------------------------
# Training
# ---------------------------------------------------------------------------

def fit_member(X_scaled: np.ndarray, y: np.ndarray, seed: int) -> MLPClassifier:
    clf = MLPClassifier(
        hidden_layer_sizes=(16, 8),
        activation="relu",
        solver="adam",
        alpha=0.01,        # L2 regularization
        max_iter=1000,
        random_state=seed,
    )
    return clf.fit(X_scaled, y)


def train(rows: list, name: str) -> dict:
    X = np.array([r[0] for r in rows], dtype=float)
    y = np.array([r[1] for r in rows], dtype=float)

    scaler = StandardScaler()
    X_scaled = scaler.fit_transform(X)

    clfs = Parallel(n_jobs=-1)(delayed(fit_member)(X_scaled, y, seed) for seed in range(ENSEMBLE_SIZE))

    p = np.mean([c.predict_proba(X_scaled)[:, 1] for c in clfs], axis=0)
    train_acc = float(((p >= 0.5) == y).mean())
    class_balance = y.mean()
    print(f"  {name}: {len(rows)} samples, {ENSEMBLE_SIZE} members, "
          f"train acc={train_acc:.3f}, "
          f"positive rate={class_balance:.2f}")

    # sklearn stores weights as [in x out], which matches our JS forward pass
    members = [{
        "scaler_mean":  scaler.mean_.tolist(),
        "scaler_std":   scaler.scale_.tolist(),
        "weights":      [w.tolist() for w in c.coefs_],
        "biases":       [b.tolist() for b in c.intercepts_],
    } for c in clfs]

    return {
        "trained_at":   datetime.now().isoformat(),
        "n_samples":    len(rows),
        "n_features":   N_FEATURES,
        "feature_names": [
            "log1p_days_since_last",
            "n_correct",
            "n_wrong",
            "accuracy",
            "log1p_n_reviews",
            "log1p_days_since_first",
            "changed_since_last_review",
            "changed_outside_app",
            "changed_by_accepted_suggestion",
        ],
        # Top level holds the first member so older cached pages still work;
        # current pages average everything in "ensemble".
        **members[0],
        "ensemble":     members,
    }


# ---------------------------------------------------------------------------
# Model shift: how many cards are due (P(recall) < 90%) right now under the previous model
# vs the new one, for the Stats page. Same inputs as the app; retired and snoozed cards left out.
# ---------------------------------------------------------------------------
SHIFT_FILE = OUTPUT_DIR / "model_shift.json"


def forward(X: np.ndarray, model: dict) -> np.ndarray:
    if model.get("ensemble"):
        return np.mean([forward(X, m) for m in model["ensemble"]], axis=0)
    n = len(model["scaler_mean"])
    X = X[:, :n] if X.shape[1] >= n else np.hstack([X, np.zeros((len(X), n - X.shape[1]))])
    a = (X - np.array(model["scaler_mean"])) / np.array(model["scaler_std"])
    for i, (W, b) in enumerate(zip(model["weights"], model["biases"])):
        z = a @ np.array(W) + np.array(b)
        a = np.maximum(z, 0) if i < len(model["weights"]) - 1 else 1 / (1 + np.exp(-np.clip(z, -20, 20)))
    return a[:, 0]


def current_features(srs: dict, edits: dict, all_srs: dict) -> np.ndarray:
    now = datetime.now(REVIEW_TZ).replace(tzinfo=None)
    now_ms = time.time() * 1000
    today = now.strftime("%Y-%m-%d")
    snoozed = set()
    for k, v in all_srs.items():
        if k == "__snooze__":
            for e in (v or {}).get("reviews") or []:
                if (e.get("until") and today < e["until"]) or (e.get("until_t") or 0) > now_ms:
                    snoozed.add(e.get("id"))
    try:
        owners = json.loads((OUTPUT_DIR / "srs_keys.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        owners = {}
    rows = []
    for word, data in srs.items():
        reviews = data.get("reviews") or []
        if data.get("retired") or not reviews or owners.get(word, word) in snoozed or word in snoozed:
            continue
        try:
            last = datetime.fromisoformat(reviews[-1]["date"].replace("Z", ""))
            first = datetime.fromisoformat(reviews[0]["date"].replace("Z", ""))
        except (KeyError, ValueError):
            continue
        nc = sum(1 for r in reviews if r.get("passed"))
        nw = len(reviews) - nc
        rows.append([
            math.log1p(max((now - last).total_seconds() / 86400, 0.01)), nc, nw, nc / len(reviews),
            math.log1p(len(reviews)), math.log1p(max((now - first).total_seconds() / 86400, 0.01)),
            *changed_between(edits.get(word, []), last, now),
        ])
    return np.array(rows, dtype=float)


def write_model_shift(old_model: dict | None, new_model: dict, X: np.ndarray):
    if old_model is None or not len(X):
        return
    before = int((forward(X, old_model) < 0.9).sum())
    after = int((forward(X, new_model) < 0.9).sum())
    SHIFT_FILE.write_text(json.dumps({"at": datetime.now(REVIEW_TZ).isoformat(timespec="minutes"),
                                      "due_before": before, "due_after": after, "shift": after - before}))
    print(f"  model shift: {before} due under the old model, {after} under the new ({after - before:+d})")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    print("=" * 50)
    print("SRS Model Retraining")
    print(f"Running at: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 50)

    print("\nFetching SRS data...")
    try:
        all_srs = fetch_srs(APPS_SCRIPT_URL)
        print(f"  fetched {len(all_srs)} entries total")
    except Exception as e:
        print(f"  ERROR fetching: {e}")
        sys.exit(1)

    vocab_srs = {k: v for k, v in all_srs.items() if not k.startswith("frame:") and not k.startswith("__")}
    edits = card_edit_times(all_srs)
    print(f"  cards with display edits: {len(edits)}")
    print(f"  vocab: {len(vocab_srs)}")

    jobs = [
        ("vocab", vocab_srs, OUTPUT_DIR / "vocab_model.json"),
    ]

    failed = False

    for name, srs, output_path in jobs:
        print(f"\n--- {name} ---")

        rows = build_dataset(srs, edits)
        print(f"  built {len(rows)} training rows "
              f"({sum(1 for r in rows if r[0][6])} right after a card change, "
              f"{sum(1 for r in rows if r[0][7])} of them made outside the app)")

        if len(rows) < MIN_SAMPLES:
            print(f"  too few samples (need {MIN_SAMPLES}), skipping")
            continue

        try:
            model = train(rows, name)
        except Exception as e:
            print(f"  ERROR training: {e}")
            failed = True
            continue

        try:
            old_model = json.loads(output_path.read_text()) if output_path.exists() else None
            write_model_shift(old_model, model, current_features(srs, edits, all_srs))
        except Exception as e:  # never blocks saving the model
            print(f"  couldn't measure the model shift ({e})")
        output_path.write_text(json.dumps(model))  # compact: 10 members
        print(f"  wrote {output_path.name}")

    print("\nDone!")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
