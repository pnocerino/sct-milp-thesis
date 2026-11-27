"""@package campaign.worker
@brief One MILP run (check 6 or campaign run) in its own process, with its wall time and peak memory.

@details Started by ``campaign.milp`` as ``python -m campaign.worker`` with the run specification as JSON on
stdin: ``{"folder", "variant", "seed", "config" (SolverConfig fields), "out_dir"}``. The worker prepares the
instance (``sct_milp.batch.prepare_instance``), solves and validates the variant (``sct_milp.batch.run_variant``)
and writes the run record to ``<out_dir>/runs/NAME_<variant>_seed<seed>.json`` atomically, so a run killed
midway leaves no JSON and is run again. The record gets a ``process`` entry:
``prepare_s`` (instance preparation), ``solve_wall_s`` (model build, solve, validation), ``peak_working_set_mb``
and ``peak_private_mb`` of the process (Windows; on Linux ``ru_maxrss``), ``pid``.
Errors are recorded in the JSON (status ERROR), never raised, as in ``sct_milp.batch._run_one``.

One process per run: the peak memory is the one of that run alone (Python, instance preparation, model and
Gurobi), and runs in parallel do not share anything but the disk.
"""

from __future__ import annotations

import dataclasses
import json
import os
import sys
import time
from pathlib import Path

from . import paths  # noqa: F401  (sys.path for sct_milp)

INTERRUPTED = "INTERRUPTED"
EXIT_INTERRUPTED = 130
EXIT_REFUSED = 3            # V2: the guard file read does not have the SHA-256 of the manifest (nothing is solved)


def peak_memory_mb() -> dict:
    """Peak memory of the current process in MB: working set and private bytes (Windows) or max RSS (Linux)."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        class PMC(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]

        k32 = ctypes.WinDLL("kernel32")
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
        k32.K32GetProcessMemoryInfo.restype = wintypes.BOOL
        pmc = PMC()
        pmc.cb = ctypes.sizeof(PMC)
        if not k32.K32GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
            return {"peak_working_set_mb": None, "peak_private_mb": None}
        return {"peak_working_set_mb": pmc.PeakWorkingSetSize / 2**20, "peak_private_mb": pmc.PeakPagefileUsage / 2**20}
    import resource
    return {"peak_working_set_mb": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, "peak_private_mb": None}


def _write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, default=str)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def run_file(out_dir: Path, name: str, variant: str, seed: int) -> Path:
    return Path(out_dir) / "runs" / f"{name}_{variant}_seed{seed}.json"


def execute(spec: dict) -> dict:
    from sct_milp.batch import _base_record, prepare_instance, run_variant
    from sct_milp.io_instance import _instance_files
    from sct_milp.milp_model import SolverConfig

    t0 = time.perf_counter()
    folder, variant, seed = Path(spec["folder"]), spec["variant"], int(spec["seed"])
    cfg = SolverConfig(**spec["config"])
    prep = prepare_instance(_instance_files(folder), variants=(variant,))
    expected = spec.get("expect_guards_sha256")
    if variant in ("V2", "V5") and "expect_guards_sha256" in spec and prep.input_sha256.get("guards") != expected:
        print(f"{variant} refused: SHA-256 of the guard file {prep.input_sha256.get('guards')} != manifest {expected}")
        return {"status": "REFUSED"}
    t1 = time.perf_counter()
    if prep.error_type is not None:
        record = _base_record(prep, variant, seed, cfg)
        record.update(status="ERROR", error_type=prep.error_type, error_message=prep.error_message)
    else:
        try:
            record = run_variant(prep, variant, seed, cfg, Path(spec["out_dir"]),
                                 load_lp(spec.get("lp_cache"), prep, variant, cfg.strengthen))
        except Exception as exc:
            record = _base_record(prep, variant, seed, cfg)
            record.update(status="ERROR", error_type=type(exc).__name__, error_message=str(exc))
    t2 = time.perf_counter()
    record["process"] = {"prepare_s": t1 - t0, "solve_wall_s": t2 - t1, "pid": os.getpid(), **peak_memory_mb()}
    record.setdefault("timing", {})["prepare_s"] = t1 - t0
    if record.get("status") != INTERRUPTED:     # Ctrl+C stops Gurobi gracefully: not a result, run it again
        _write_json_atomic(run_file(spec["out_dir"], folder.name, variant, seed), record)
    return record


def lp_file(out: Path, family: str, name: str, variant: str, strengthen: bool) -> Path:
    """The shared LP relaxation of one (instance, variant): outside the presolve folders of the runs."""
    return Path(out) / family / name / "lp" / f"{name}_{variant}_strengthen{int(strengthen)}.json"


def load_lp(path: str | Path | None, prep, variant: str, strengthen: bool) -> dict | None:
    """The cached relaxation, only if it was computed from the same model and guard files; else None."""
    if not path or not Path(path).is_file():
        return None
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    want = {"variant": variant, "strengthen": strengthen, **_input_hashes(prep, variant)}
    return data if all(data.get(k) == v for k, v in want.items()) else None


def _input_hashes(prep, variant: str) -> dict:
    return {"wmod_sha256": prep.input_sha256.get("comp_wmod" if variant in ("V3", "V6") else "wmod"),
            "guards_sha256": prep.input_sha256.get("guards") if variant in ("V2", "V5") else None}


def execute_lp(spec: dict) -> dict:
    """``task`` "lp": build the model of (instance, variant) and solve its LP relaxation (default presolve), once for
    all the presolve settings and seeds; written atomically to ``spec["lp_out"]`` only if it succeeds."""
    from sct_milp.batch import prepare_instance
    from sct_milp.io_instance import _instance_files
    from sct_milp.milp_model import SolverConfig, build_model, dispose, lp_relaxation

    t0 = time.perf_counter()
    folder, variant = Path(spec["folder"]), spec["variant"]
    cfg = dataclasses.replace(SolverConfig(**spec["config"]), presolve=-1, log_file=None, output_flag=0)
    prep = prepare_instance(_instance_files(folder), variants=(variant,))
    if prep.error_type is not None or prep.variants[variant].status != "READY":
        return {"status": "ERROR", "error_message": prep.error_message or prep.variants[variant].error_message}
    pv = prep.variants[variant]
    t1 = time.perf_counter()
    handle = build_model(pv.system, pv.conjunctions, cfg, pv.derived)
    try:
        handle.model.update()
        t2 = time.perf_counter()
        sizes = {"num_vars": handle.model.NumVars, "num_bin_vars": handle.model.NumBinVars,
                 "num_constrs": handle.model.NumConstrs}
        res = lp_relaxation(handle.model)
    finally:
        dispose(handle)
    data = {"instance": folder.name, "variant": variant, "strengthen": cfg.strengthen, **_input_hashes(prep, variant),
            **sizes, **res, "prepare_s": t1 - t0, "build_s": t2 - t1, "presolve": "default", **peak_memory_mb()}
    if res["lp_status"] in ("INTERRUPTED",):
        return {"status": INTERRUPTED}
    _write_json_atomic(Path(spec["lp_out"]), data)
    return {"status": "OK", **data}


def spec_for(folder: Path, variant: str, seed: int, cfg, out_dir: Path) -> dict:
    """The JSON specification of one run (``cfg`` is a SolverConfig; its seed and log file are set per run)."""
    return {"folder": str(folder), "variant": variant, "seed": seed, "config": dataclasses.asdict(cfg),
            "out_dir": str(out_dir)}


def main() -> int:
    spec = json.loads(sys.stdin.read())
    if spec.get("task") == "lp":
        res = execute_lp(spec)
        if res["status"] == INTERRUPTED:
            return EXIT_INTERRUPTED
        if res["status"] != "OK":
            print(res.get("error_message"), file=sys.stderr)
            return 1
        return 0
    record = execute(spec)
    if record.get("status") == "REFUSED":
        return EXIT_REFUSED
    return EXIT_INTERRUPTED if record.get("status") == INTERRUPTED else 0


if __name__ == "__main__":
    sys.exit(main())
