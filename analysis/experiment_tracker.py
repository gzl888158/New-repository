"""轻量实验追踪（P1-④）：JSONL 持久化，记录参数/指标/标签，支持查询与择优。"""
import json
import os
import time
import uuid
from typing import Dict, List, Optional


class ExperimentTracker:
    def __init__(self, path: str = "data/experiments.jsonl"):
        self._path = path
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)

    def log(self, name: str, params: Optional[Dict] = None,
            metrics: Optional[Dict] = None, tags: Optional[List[str]] = None) -> str:
        rec = {"id": uuid.uuid4().hex[:12], "name": name, "ts": time.time(),
               "params": params or {}, "metrics": metrics or {}, "tags": tags or []}
        with open(self._path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec["id"]

    def list(self, name: Optional[str] = None, tag: Optional[str] = None) -> List[Dict]:
        out: List[Dict] = []
        if not os.path.exists(self._path):
            return out
        with open(self._path, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if name and rec.get("name") != name:
                    continue
                if tag and tag not in rec.get("tags", []):
                    continue
                out.append(rec)
        return out

    def best(self, name: str, metric: str, maximize: bool = True) -> Optional[Dict]:
        runs = [r for r in self.list(name=name)
                if isinstance((r.get("metrics") or {}).get(metric), (int, float))]
        if not runs:
            return None
        return (max(runs, key=lambda r: float(r["metrics"][metric])) if maximize
                else min(runs, key=lambda r: float(r["metrics"][metric])))

    def clear(self, name: Optional[str] = None) -> int:
        runs = self.list()
        keep = [r for r in runs if name is not None and r.get("name") != name]
        with open(self._path, "w", encoding="utf-8") as f:
            for r in keep:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        return len(runs) - len(keep)
