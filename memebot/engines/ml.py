"""Learning from outcomes.

1. Labelling: every scored token is followed for a fixed window. Starting from the FIRST price
   seen after the decision (no look-ahead), did it reach +take% before -stop%?  Tokens whose
   data disappears while being tracked are counted as losses (no survivorship bias).
2. Training: gradient boosting on the features recorded at decision time. The split is by time:
   the model is judged only on tokens it saw AFTER its training period (out-of-sample).
3. Governance: a trained model is only a CANDIDATE. It affects nothing until a human activates
   it. Every version and every activation is recorded. The model can't change code or risk limits.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import numpy as np


def label_evaluations(cfg: Any, db: Any, now: float | None = None) -> int:
    now = now or time.time()
    horizon = cfg.ml.horizon_min * 60
    rows = db.query("SELECT e.id, e.mint, e.ts FROM evaluations e LEFT JOIN labels l ON l.evaluation_id=e.id "
                    "WHERE l.evaluation_id IS NULL AND e.decision IN ('ENTER','WATCH') AND e.ts < ? ORDER BY e.ts LIMIT 500",
                    (now - horizon - 120,))
    done = 0
    for r in rows:
        snaps = db.query("SELECT ts, price_usd, liquidity_usd FROM snapshots WHERE mint=? AND ts>? AND ts<=? ORDER BY ts",
                         (r["mint"], r["ts"], r["ts"] + horizon))
        label, ret, outcome = None, None, "no_data"
        if snaps and snaps[0]["ts"] - r["ts"] <= 300:
            entry = snaps[0]["price_usd"]
            outcome, label, ret = "timeout", 0, (snaps[-1]["price_usd"] / entry - 1) * 100
            for s in snaps[1:]:
                chg = (s["price_usd"] / entry - 1) * 100
                if chg <= -cfg.ml.label_stop_pct:
                    outcome, label, ret = "stopped", 0, chg
                    break
                if chg >= cfg.ml.label_take_pct:
                    outcome, label, ret = "target", 1, chg
                    break
            if outcome == "timeout" and snaps[-1]["ts"] < r["ts"] + horizon * 0.6:
                outcome, label, ret = "data_vanished", 0, -100.0     # stopped being reported: assume dead
        db.execute("INSERT OR REPLACE INTO labels(evaluation_id,label,ret_pct,outcome,computed_at) VALUES(?,?,?,?,?)",
                   (r["id"], label, ret, outcome, now))
        done += 1
    return done


def _dataset(db: Any) -> tuple[list[str], np.ndarray, np.ndarray, np.ndarray]:
    rows = db.query("SELECT e.ts, e.features_json, l.label FROM evaluations e JOIN labels l ON l.evaluation_id=e.id "
                    "WHERE l.label IS NOT NULL AND e.features_json IS NOT NULL ORDER BY e.ts")
    feats = [json.loads(r["features_json"]) for r in rows]
    names = sorted({k for f in feats for k in f})
    X = np.array([[float(f.get(k, -1.0)) for k in names] for f in feats], dtype=float) if feats else np.zeros((0, 0))
    y = np.array([int(r["label"]) for r in rows], dtype=int)
    ts = np.array([r["ts"] for r in rows], dtype=float)
    return names, X, y, ts


class MLEngine:
    def __init__(self, cfg: Any, db: Any, model_dir: str | Path):
        self.cfg, self.db = cfg, db
        self.dir = Path(model_dir)
        self._active: tuple[int, Any, list[str]] | None = None

    def dataset_size(self) -> dict[str, int]:
        r = self.db.one("SELECT COUNT(*) n, COALESCE(SUM(label),0) pos FROM labels WHERE label IS NOT NULL")
        return {"labelled": r["n"], "positives": int(r["pos"]), "needed": int(self.cfg.ml.min_samples)}

    def train(self) -> dict[str, Any]:
        """Train a candidate model. Refuses when there isn't enough evidence to learn from."""
        import joblib
        from sklearn.ensemble import GradientBoostingClassifier
        from sklearn.inspection import permutation_importance
        from sklearn.metrics import brier_score_loss, roc_auc_score

        names, X, y, ts = _dataset(self.db)
        n = len(y)
        if n < self.cfg.ml.min_samples:
            return {"ok": False, "error": f"Only {n} labelled outcomes; need {self.cfg.ml.min_samples}. Keep the bot running to collect more."}
        cut = int(n * 0.7)
        embargo = self.cfg.ml.horizon_min * 60                # gap so test outcomes can't leak into training
        test = np.arange(n)[(np.arange(n) >= cut) & (ts >= ts[cut - 1] + embargo)]
        train = np.arange(cut)
        if len(test) < 30 or len(set(y[train])) < 2 or len(set(y[test])) < 2:
            return {"ok": False, "error": "Not enough varied outcomes in the train/test periods yet."}
        model = GradientBoostingClassifier(n_estimators=150, max_depth=3, learning_rate=0.05, subsample=0.8, random_state=0)
        model.fit(X[train], y[train])
        p = model.predict_proba(X[test])[:, 1]
        base = float(y[test].mean())
        top = p >= np.quantile(p, 0.8)
        imp = permutation_importance(model, X[test], y[test], n_repeats=5, random_state=0, scoring="roc_auc")
        ranked = sorted(zip(names, imp.importances_mean), key=lambda t: -t[1])
        metrics = {"auc": float(roc_auc_score(y[test], p)), "brier": float(brier_score_loss(y[test], p)),
                   "brier_baseline": float(base * (1 - base)), "base_rate": base,
                   "precision_top20pct": float(y[test][top].mean()) if top.any() else None,
                   "useful_features": [{"name": k, "importance": round(float(v), 4)} for k, v in ranked[:10] if v > 0],
                   "useless_features": [k for k, v in ranked if v <= 0][:15]}
        metrics["beats_baseline"] = bool(metrics["auc"] > 0.55 and metrics["brier"] < metrics["brier_baseline"])
        self.dir.mkdir(parents=True, exist_ok=True)
        vid = self.db.insert("model_versions", {"created": time.time(), "status": "candidate", "n_train": int(len(train)),
                                                "n_test": int(len(test)), "metrics_json": json.dumps(metrics),
                                                "features_json": json.dumps(names), "path": "", "notes": ""})
        path = self.dir / f"model_v{vid}.joblib"
        joblib.dump(model, path)
        self.db.update("model_versions", vid, {"path": str(path)})
        return {"ok": True, "version": vid, "metrics": metrics}

    def activate(self, version_id: int, approved_by: str = "dashboard") -> dict[str, Any]:
        row = self.db.one("SELECT * FROM model_versions WHERE id=?", (version_id,))
        if not row or not row["path"] or not Path(row["path"]).exists():
            return {"ok": False, "error": "Model version not found"}
        self.db.execute("UPDATE model_versions SET status='retired' WHERE status='active'")
        self.db.update("model_versions", version_id, {"status": "active"})
        self.db.insert("strategy_changes", {"ts": time.time(), "description": f"ML model v{version_id} activated by {approved_by}",
                                            "params_json": row["metrics_json"]})
        self._active = None
        return {"ok": True}

    def deactivate(self) -> None:
        self.db.execute("UPDATE model_versions SET status='retired' WHERE status='active'")
        self.db.insert("strategy_changes", {"ts": time.time(), "description": "ML model deactivated", "params_json": "{}"})
        self._active = None

    def predict(self, feats: dict[str, float]) -> float | None:
        row = self.db.one("SELECT id, path, features_json FROM model_versions WHERE status='active' ORDER BY id DESC LIMIT 1")
        if not row:
            return None
        if self._active is None or self._active[0] != row["id"]:
            import joblib
            try:
                self._active = (row["id"], joblib.load(row["path"]), json.loads(row["features_json"]))
            except Exception:
                return None
        _, model, names = self._active
        x = np.array([[float(feats.get(k, -1.0)) for k in names]])
        return float(model.predict_proba(x)[0, 1])

    def versions(self) -> list[dict[str, Any]]:
        out = self.db.query("SELECT id, created, status, n_train, n_test, metrics_json FROM model_versions ORDER BY id DESC LIMIT 20")
        for o in out:
            o["metrics"] = json.loads(o.pop("metrics_json") or "{}")
        return out
