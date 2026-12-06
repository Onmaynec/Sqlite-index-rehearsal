"""Supervise the rehearsal in an isolated process, including hard deadlines."""
import copy
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .config import RehearsalError
from .cli_support import error_code
from .engine import rehearse
from .resources import check_disk


def redact(report):
    result = copy.deepcopy(report)
    for field in ("source_sha256", "workload_sha256", "environment"):
        result.pop(field, None)
    result["database"] = "redacted"
    result["metadata_redacted"] = True
    warnings = result.get("warnings", [])
    result["warnings"] = ["Metadata omitted; names, index definitions and query plans are not exported."]
    if any(w.startswith("p99") for w in warnings):
        result["warnings"].append("p99 has limited resolution with fewer than 100 samples.")
    if any(w.startswith("UNIQUE") for w in warnings):
        result["warnings"].append("UNIQUE index removal changes integrity semantics.")
    names = {status["name"]: f"candidate-{i+1}" for i, status in enumerate(result["candidate_statuses"])}
    for status in result["candidate_statuses"]:
        status["name"] = names[status["name"]]
        if "error" in status:
            status["error"] = "details redacted"
    for candidate in result["candidates"]:
        candidate["name"] = names[candidate["name"]]
        candidate["indexes"] = []
        candidate["drop_indexes"] = []
        for kind in ("queries", "writes"):
            for i, item in enumerate(candidate[kind]):
                item["name"] = f"{kind}-{i+1}"
                for side in ("baseline", "candidate"):
                    item.pop(side + "_plan", None)
                for j, check in enumerate(item.get("verification", [])):
                    check["name"] = f"check-{j+1}"
    return result


def atomic_json(path, report):
    # Private sibling; replace only the checkpoint reserved by this invocation.
    fd, temporary = tempfile.mkstemp(prefix=".sir-checkpoint-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(report, stream, ensure_ascii=True, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(10):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.02)
    finally:
        Path(temporary).unlink(missing_ok=True)



def read_checkpoint(path, *, attempts=10):
    """Windows can reject an open during an atomic replacement."""
    for attempt in range(attempts):
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None
        except PermissionError:
            if attempt == attempts - 1:
                return None
            time.sleep(0.01)


def worker_main():
    request = json.load(sys.stdin)
    try:
        if request["max_memory_mib"] is not None:
            try:
                import resource
                budget = request["max_memory_mib"] * 1024 * 1024
                _, hard = resource.getrlimit(resource.RLIMIT_AS)
                if hard != resource.RLIM_INFINITY:
                    budget = min(budget, hard)
                resource.setrlimit(resource.RLIMIT_AS, (budget, hard))
            except (ImportError, AttributeError, OSError, ValueError) as error:
                raise RehearsalError("address-space limit unsupported on this platform") from error
        checkpoint = Path(request["checkpoint"]) if request["checkpoint"] else None
        def export(report):
            return redact(report) if request["redact_metadata"] else report
        if request.get("concurrency") is not None:
            from .concurrency import run_concurrency
            report = run_concurrency(Path(request["source"]), request["cfg"], request["concurrency"],
                                     temp_dir=request["root"], max_temp_mib=request["max_temp_mib"],
                                     min_free_mib=request["min_free_mib"])
        else:
            report = rehearse(Path(request["source"]), request["cfg"],
                              result_key=bytes.fromhex(request["key"]) if request["key"] else None,
                              temp_dir=request["root"], max_temp_mib=request["max_temp_mib"],
                              min_free_mib=request["min_free_mib"], continue_on_error=request["continue_on_error"],
                              checkpoint=(lambda report: atomic_json(checkpoint, export(report))) if checkpoint else None)
        print(json.dumps(export(report), ensure_ascii=True, allow_nan=False))
        return 0
    except Exception as error:
        print(json.dumps({"code": error_code(error), "message": "rehearsal failed (details redacted)" if request["redact_metadata"] else str(error)[:4096]}, ensure_ascii=True), file=sys.stderr)
        return 2


def supervised(source, cfg, *, result_key=None, temp_dir=None, max_temp_mib=None,
               min_free_mib=0, max_memory_mib=None, overall_timeout_ms=None,
               continue_on_error=False, checkpoint=None, redact_metadata=False, progress=None, concurrency=None):
    if concurrency is not None and (result_key is not None or checkpoint or redact_metadata or progress or continue_on_error):
        raise RehearsalError("Несовместимые параметры конкурентной репетиции")
    if result_key is not None and len(result_key) != 32:
        raise RehearsalError("result key must contain exactly 32 random bytes")
    if max_memory_mib is not None and sys.platform == "win32":
        raise RehearsalError("--max-memory-mib requires a Unix address-space limit")
    with tempfile.TemporaryDirectory(prefix="sir-worker-", dir=temp_dir) as root:
        root = Path(root)
        check_disk(root, max_temp_mib=max_temp_mib, min_free_mib=min_free_mib)
        if checkpoint:
            # Refuse existing files, including symlinks. No secrets written here.
            with os.fdopen(os.open(checkpoint, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf-8") as stream:
                json.dump({"complete": False, "result_match": False, "status": "starting"}, stream)
        request = {"source": str(source.resolve()), "cfg": cfg,
                   "key": result_key.hex() if result_key else None, "root": str(root),
                   "max_temp_mib": max_temp_mib, "min_free_mib": min_free_mib,
                   "max_memory_mib": max_memory_mib, "continue_on_error": continue_on_error,
                   "checkpoint": str(root / "checkpoint.json") if checkpoint or progress else None,
                   "redact_metadata": redact_metadata, "concurrency": concurrency}
        # A zipapp must launch itself; an installed package launches as a module.
        program = Path(sys.argv[0])
        command = [sys.executable, str(program.resolve())] if program.suffix == ".pyz" else [sys.executable, "-m", "indexrehearsal"]
        deadline = time.monotonic() + overall_timeout_ms / 1000 if overall_timeout_ms is not None else None
        private_checkpoint = root / "checkpoint.json"
        last_contents = None
        last_statuses = {}
        def sync_checkpoint(failure=None):
            nonlocal last_contents
            if checkpoint is None and progress is None:
                return
            contents = read_checkpoint(private_checkpoint, attempts=10 if failure else 2)
            if contents is None:
                if failure and last_contents is not None:
                    contents = last_contents
                else:
                    return
            if contents != last_contents or failure:
                data = json.loads(contents)
                if failure:
                    for status in data["candidate_statuses"]:
                        if status["status"] == "running":
                            status.update(status="timeout" if "timed out" in failure else "failed",
                                          error="details redacted" if redact_metadata else failure)
                if checkpoint:
                    atomic_json(checkpoint, data)
                if progress:
                    for i, status in enumerate(data["candidate_statuses"], 1):
                        if last_statuses.get(i) != status["status"]:
                            progress(f"Вариант {i}: {status['status']}")
                            last_statuses[i] = status["status"]
                last_contents = contents
        with tempfile.TemporaryFile(dir=root) as output, tempfile.TemporaryFile(dir=root) as errors:
            proc = subprocess.Popen(command + ["__worker"], stdin=subprocess.PIPE, stdout=output, stderr=errors)
            try:
                # communicate handles large JSON requests without pipe deadlock.
                payload = json.dumps(request, ensure_ascii=True).encode("ascii")
                while True:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise RehearsalError("overall rehearsal timed out", code="timeout")
                    check_disk(root, max_temp_mib=max_temp_mib, min_free_mib=min_free_mib)
                    sync_checkpoint()
                    try:
                        proc.communicate(payload, timeout=0.05)
                        break
                    except subprocess.TimeoutExpired:
                        payload = None
                if deadline is not None and time.monotonic() >= deadline:
                    raise RehearsalError("overall rehearsal timed out", code="timeout")
                check_disk(root, max_temp_mib=max_temp_mib, min_free_mib=min_free_mib)
                sync_checkpoint()
                if proc.returncode:
                    errors.seek(0)
                    detail = errors.read(65536).decode("utf-8", errors="replace").strip()
                    try:
                        info = json.loads(detail)
                        raise RehearsalError(info["message"], code=info["code"])
                    except (ValueError, TypeError, KeyError):
                        raise RehearsalError(detail or f"rehearsal worker exited with status {proc.returncode}", code="worker_error")
                output.seek(0)
                report = json.load(output)
                if checkpoint:
                    atomic_json(checkpoint, report)
                return report
            except BaseException as error:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
                sync_checkpoint(str(error))
                raise
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
                # A deadline can expire during Popen itself, before communicate
                # has a chance to close stdin (notably on slower macOS runners).
                # Release that pipe explicitly on every path.
                if proc.stdin is not None and not proc.stdin.closed:
                    try:
                        proc.stdin.close()
                    except BrokenPipeError:
                        pass
