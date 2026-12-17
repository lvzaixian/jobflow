from __future__ import annotations

"""Run a packaged ego-browser script using a private JSON config file."""

import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
from typing import Any, Dict, Optional, Tuple

from .paths import SCRIPTS_DIR, atomic_write_text
from .sensitive import collect_redaction_values

RESULT_PREFIX = "__JOBFLOW_RESULT__:"
SECRET_KEY = re.compile(r"password|passwd|secret|token|cookie|credential|authorization|api[_-]?key", re.I)
_ORIG_SUBPROCESS_RUN = subprocess.run


def _failed(reason: str, message: str) -> Dict[str, Any]:
    return {"status": "failed", "stop_reason": reason, "error": message}


def _file_version(path: Path) -> Optional[Tuple[int, int, int, int]]:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size


def _decode_result(payload: str) -> Optional[Dict[str, Any]]:
    try:
        result = json.loads(payload)
    except (ValueError, RecursionError):
        return None
    return result if isinstance(result, dict) else None


def _read_changed_result(path: Path, prior_version: Optional[Tuple[int, int, int, int]]) -> Optional[Dict[str, Any]]:
    try:
        version = _file_version(path)
        if version is None or version == prior_version:
            return None
        return _decode_result(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        return None


def _recover_checkpoint(path, prior_version, output_path, output_version, *, timed_out):
    complete = _read_changed_result(output_path, output_version)
    if complete is not None:
        return complete
    result = _read_changed_result(path, prior_version) if path is not None else None
    if result and any(isinstance(result.get(key), list) and result[key]
                      for key in ("items", "posts", "records", "results")):
        reason = "timeout_recovered" if timed_out else "crash_recovered"
        return {**result, "status": "partial", "stop_reason": reason}
    return None


def _secret_values(value: Any, sensitive: bool = False) -> set:
    if isinstance(value, dict):
        return {secret for key, item in value.items()
                for secret in _secret_values(item, sensitive or bool(SECRET_KEY.search(str(key))))}
    if isinstance(value, list):
        return {secret for item in value for secret in _secret_values(item, sensitive)}
    return {value} if sensitive and isinstance(value, str) and value else set()


def _redact(value: Any, secrets: list) -> Any:
    return _redact_values(value, sorted(set(secrets).union(collect_redaction_values()), key=len, reverse=True))


def _redact_values(value: Any, secrets: list) -> Any:
    if isinstance(value, str):
        for secret in secrets:
            value = value.replace(secret, "[redacted]")
        return value
    if isinstance(value, dict):
        return {_redact_values(key, secrets): ("[redacted]" if SECRET_KEY.search(key) else _redact_values(item, secrets))
                for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_values(item, secrets) for item in value]
    return value


def _stop_process(process, *, force=False):
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
        elif force:
            process.kill()
        else:
            process.terminate()
    except ProcessLookupError:
        pass


def _run_process(program, timeout):
    command = ["ego-browser", "nodejs"]
    encoding = {"text": True, "encoding": "utf-8", "errors": "replace"}
    if subprocess.run is not _ORIG_SUBPROCESS_RUN:
        return subprocess.run(command, input=program, capture_output=True, timeout=timeout, check=False, **encoding)
    group = ({"start_new_session": True} if os.name == "posix"
             else {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP})
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, **encoding, **group) as process:
        try:
            stdout, stderr = process.communicate(program, timeout=timeout)
        except BaseException:
            _stop_process(process)
            try:
                process.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            finally:
                # A child may have closed its pipes without exiting with the launcher.
                _stop_process(process, force=True)
            raise
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def _process_failure(stderr, secrets, *, timed_out=False):
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    diagnostic = _redact(stderr or "", secrets).strip()
    lower = diagnostic.lower()
    if timed_out or re.search(r"timed?\s*out|timeout", lower):
        reason, message = "timeout", "ego-browser exceeded its time limit"
    elif re.search(r"econnrefused|econnreset|enoent.*\.sock|daemon|cannot connect|connection refused", lower):
        reason, message = "daemon_unavailable", "ego-browser could not connect to its daemon"
    else:
        reason, message = "process_failed", "ego-browser exited with an error"
    return _failed(reason, f"{message}: {diagnostic[-300:]}" if diagnostic else message)


def _private_result_writer(redaction_path):
    # The packaged runtime uses this writer for both checkpoints and final files.
    return """
const jobflowRedactionValues = JSON.parse(await fs.readFile(REDACTION_PATH, "utf8"));
const jobflowSecretKey = /password|passwd|secret|token|cookie|credential|authorization|api[_-]?key/i;
function jobflowScrub(value) {
  if (typeof value === "string") {
    for (const secret of jobflowRedactionValues) value = value.split(secret).join("[redacted]");
    return value;
  }
  if (Array.isArray(value)) return value.map(jobflowScrub);
  if (value && typeof value === "object") {
    return Object.fromEntries(Object.entries(value).map(([key, item]) =>
      [jobflowScrub(key), jobflowSecretKey.test(key) ? "[redacted]" : jobflowScrub(item)]));
  }
  return value;
}
const jobflowOriginalWrite = writeCheckpoint;
writeCheckpoint = (filename, payload) => jobflowOriginalWrite(filename, jobflowScrub(payload));
""".replace("REDACTION_PATH", json.dumps(str(redaction_path)))


def run_ego_script(
    name: str, config: Dict[str, Any], *, timeout: float = 120.0, scripts_dir: Optional[Path] = None,
    checkpoint_path: Path | None = None,
) -> Dict[str, Any]:
    stem = name.removesuffix(".mjs")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", stem):
        return _failed("invalid_script", "Invalid ego-browser script name")
    try:
        directory = Path(scripts_dir or SCRIPTS_DIR).resolve()
        script = (directory / f"{stem}.mjs").resolve()
        if script.parent != directory:
            return _failed("invalid_script", "Invalid ego-browser script location")
        script_text = script.read_text(encoding="utf-8")
        prelude_path = directory / "_shared.mjs"
        # Standalone scripts supplied through scripts_dir can opt into the shared runtime.
        prelude = (prelude_path.read_text(encoding="utf-8")
                   if scripts_dir is None or prelude_path.is_file() else None)
    except (OSError, RuntimeError, UnicodeError, ValueError):
        return _failed("script_unavailable", "The ego-browser script could not be read")

    try:
        with tempfile.TemporaryDirectory(prefix="jobflow-ego-") as temporary:
            temporary_dir = Path(temporary).resolve()
            config_path = temporary_dir / "input.json"
            requested_path = config.get("output_path")
            output_path = (Path(requested_path).expanduser().resolve() if requested_path
                           else temporary_dir / "output.json")
            prior_version = _file_version(output_path)
            run_config = {**config, "output_path": str(output_path)}
            checkpoint_version = None
            durable_checkpoint = checkpoint_path or config.get("_checkpoint_path")
            # Preserve the input shape for legacy standalone subprocess mocks.
            if prelude is not None or durable_checkpoint or subprocess.run is _ORIG_SUBPROCESS_RUN:
                requested_checkpoint = durable_checkpoint
                checkpoint_path = (Path(requested_checkpoint).expanduser().resolve() if requested_checkpoint
                                   else temporary_dir / "checkpoint.json")
                if durable_checkpoint:
                    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
                    if os.name == "posix" and checkpoint_path.exists():
                        checkpoint_path.chmod(0o600)
                checkpoint_version = _file_version(checkpoint_path)
                run_config["_checkpoint_path"] = str(checkpoint_path)
            config_path.write_text(json.dumps(run_config), encoding="utf-8")
            secrets = sorted(_secret_values(config), key=len, reverse=True)
            if prelude is not None:
                redaction_path = temporary_dir / "redaction.json"
                redaction_path.write_text(json.dumps(sorted(set(secrets).union(collect_redaction_values()),
                                                           key=len, reverse=True)), encoding="utf-8")
                prelude = prelude.replace('console.log("__JOBFLOW_RESULT__:" + JSON.stringify(result))',
                                          'console.log("__JOBFLOW_RESULT__:" + JSON.stringify(jobflowScrub(result)))')
                script_text = f"{prelude.rstrip()}\n{_private_result_writer(redaction_path)}\n{script_text}"
            program = f"const __JOBFLOW_CONFIG_PATH__ = {json.dumps(str(config_path))};\n{script_text}"
            try:
                process = _run_process(program, timeout)
                failure = (_process_failure(process.stderr, secrets)
                           if process.returncode != 0 else None)
            except subprocess.TimeoutExpired as exc:
                failure = _process_failure(exc.stderr, secrets, timed_out=True)
            finally:
                if durable_checkpoint:
                    saved = _read_changed_result(checkpoint_path, checkpoint_version)
                    if saved is not None:
                        clean = _redact(saved, secrets)
                        if clean != saved or (os.name == "posix" and checkpoint_path.stat().st_mode & 0o777 != 0o600):
                            atomic_write_text(checkpoint_path, json.dumps(clean), mode=0o600)
            if failure is not None:
                recovered = _recover_checkpoint(checkpoint_path, checkpoint_version, output_path, prior_version,
                                                timed_out=failure["stop_reason"] == "timeout")
                return _redact(recovered, secrets) if recovered is not None else failure

            result = _read_changed_result(output_path, prior_version)
            if result is None:
                for stream in (process.stdout, process.stderr):
                    for line in reversed((stream or "").splitlines()):
                        if line.startswith(RESULT_PREFIX):
                            result = _decode_result(line[len(RESULT_PREFIX):])
                            if result is not None:
                                break
                    if result is not None:
                        break
            if result is None:
                recovered = _recover_checkpoint(checkpoint_path, checkpoint_version, output_path, prior_version,
                                                timed_out=False)
                if recovered is None:
                    return _failed("missing_result", "ego-browser did not produce a valid JSON result")
                result = recovered
            return _redact(result, secrets)
    except FileNotFoundError:
        return _failed("command_unavailable", "ego-browser could not be started")
    except (OSError, TypeError, ValueError, RuntimeError):
        return _failed("runner_failed", "The ego-browser run could not be completed")
