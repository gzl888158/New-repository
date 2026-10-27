"""Walk-forward 分折与 OOS 汇总（P0-2）：纯函数，evaluate 可注入任意回测逻辑。"""
from typing import Callable, Dict, List, Sequence, Tuple


def build_folds(
    n: int, train: int, test: int, purge: int = 1, embargo: int = 0, step: int = 0
) -> List[Tuple[range, range]]:
    if min(n, train, test) <= 0:
        return []
    step = step or test
    folds: List[Tuple[range, range]] = []
    start = 0
    while start + train + purge + embargo + test <= n:
        test_start = start + train + purge + embargo
        folds.append((range(start, start + train), range(test_start, test_start + test)))
        start += step
    return folds

def run(
    data: Sequence, evaluate: Callable, train: int, test: int,
    purge: int = 1, embargo: int = 0, step: int = 0,
    tracker=None, experiment_name: str = "walk_forward",
) -> Dict:
    results: List[Dict] = []
    for i, (tr, te) in enumerate(build_folds(len(data), train, test, purge, embargo, step)):
        metrics = evaluate([data[j] for j in tr], [data[j] for j in te]) or {}
        results.append({"fold": i, "test_start": te.start, "test_end": te.stop, "metrics": metrics})
    out = {"folds": results, "summary": _summarize(results)}
    if tracker is not None:
        flat = {k: v["mean"] for k, v in out["summary"].items() if isinstance(v, dict)}
        tracker.log(experiment_name,
                    {"train": train, "test": test, "purge": purge, "embargo": embargo},
                    flat, ["walk_forward"])
    return out

def _summarize(folds: List[Dict]) -> Dict:
    keys = {k for f in folds for k, v in f["metrics"].items() if isinstance(v, (int, float))}
    out: Dict = {"n_folds": len(folds)}
    for k in sorted(keys):
        vals = [float(f["metrics"][k]) for f in folds if isinstance(f["metrics"].get(k), (int, float))]
        mean = sum(vals) / len(vals)
        std = (sum((v - mean) ** 2 for v in vals) / len(vals)) ** 0.5 if len(vals) > 1 else 0.0
        out[k] = {"mean": mean, "std": std}
    return out
