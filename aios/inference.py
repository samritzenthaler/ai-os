"""Local inference backends.

The preferred backend runs ``llama-server`` (llama.cpp) as a long-lived local
process and talks to its OpenAI-compatible HTTP API.  The model stays loaded
across agent context rotations; only the prompt changes.

No cloud inference is used or supported.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from .gguf import context_length_from_file, describe_model
from .models import (
    DEFAULT_MODEL_ID, ModelSpec, get_model, is_installed, model_path, runtime_context_for,
    select_model,
)
from .paths import logs_dir, models_dir
from .tokenizer import TokenCounter


class InferenceError(RuntimeError):
    pass


def detect_acceleration() -> dict:
    """Best-effort hardware acceleration detection (CPU is always available)."""
    info = {"cpu": True, "cuda": False, "rocm": False, "vulkan": False, "gpu_devices": 0}
    if shutil.which("nvidia-smi"):
        try:
            res = subprocess.run(["nvidia-smi", "-L"], capture_output=True, text=True, timeout=8)
            if res.returncode == 0 and res.stdout.strip():
                info["cuda"] = True
                info["gpu_devices"] = max(1, res.stdout.count("GPU "))
        except Exception:
            pass
    if shutil.which("rocm-smi"):
        try:
            res = subprocess.run(["rocm-smi", "--showid"], capture_output=True, text=True, timeout=8)
            if res.returncode == 0 and res.stdout.strip():
                info["rocm"] = True
                info["gpu_devices"] = max(info["gpu_devices"], 1)
        except Exception:
            pass
    try:
        dri = [p for p in Path("/dev/dri").glob("renderD*")]
        if dri and info["gpu_devices"] == 0:
            info["vulkan"] = True
            info["gpu_devices"] = len(dri)
    except OSError:
        pass
    return info


def find_llama_server() -> str | None:
    env = os.environ.get("AIOS_LLAMA_SERVER")
    if env and Path(env).is_file() and os.access(env, os.X_OK):
        return env
    candidates = [
        shutil.which("llama-server"),
        shutil.which("llama-server-cpu"),
        "/usr/lib/aios/bin/llama-server",
        "/usr/local/bin/llama-server",
        "/opt/aios/llama/llama-server",
    ]
    for cand in candidates:
        if cand and Path(cand).is_file() and os.access(cand, os.X_OK):
            return str(cand)
    env_dir = os.environ.get("AIOS_LLAMA_DIR")
    if env_dir:
        for name in ("llama-server",):
            cand = Path(env_dir) / name
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
    return None


def _free_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


class Backend:
    """Interface implemented by all inference backends."""

    model_name: str = "unknown"
    model_path: str = ""
    context_size: int = 4096
    load_count: int = 0
    total_loads: int = 0
    acceleration: str = "cpu"

    def chat(self, messages: list[dict], max_tokens: int = 512, temperature: float = 0.25,
             stream_cb: Callable[[str], None] | None = None, stop: list[str] | None = None,
             top_p: float = 0.9) -> str:
        raise NotImplementedError

    def count_tokens(self, text: str) -> int:
        return TokenCounter(chars_per_token=3.0).count_text(text)

    def token_counter(self) -> TokenCounter:
        return TokenCounter(exact_fn=self.count_tokens)

    def health(self) -> bool:
        return True

    def info(self) -> dict:
        return {
            "backend": type(self).__name__,
            "model_name": self.model_name,
            "model_path": self.model_path,
            "context_size": self.context_size,
            "load_count": self.load_count,
            "total_loads": self.total_loads,
            "acceleration": self.acceleration,
        }

    def switch_model(self, path: str, context_size: int | None = None) -> None:
        raise InferenceError("this backend cannot switch models at runtime")

    def close(self) -> None:
        return None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class ScriptedBackend(Backend):
    """Deterministic backend for tests and offline demonstrations.

    Each ``chat`` call consumes the next scripted response: a string, a dict
    (serialised as JSON) or a callable ``handler(messages) -> str``.
    """

    def __init__(self, responses: list[Any] | None = None, handler: Callable[[list[dict]], str] | None = None,
                 context_size: int = 4096, model_name: str = "scripted", model_path: str = "",
                 chunk_size: int = 24, fail_on_calls: set[int] | None = None):
        self.responses = list(responses or [])
        self.handler = handler
        self.context_size = int(context_size)
        self.model_name = model_name
        self.model_path = model_path
        self.chunk_size = max(1, int(chunk_size))
        self.fail_on_calls = set(fail_on_calls or set())
        self.calls: list[list[dict]] = []
        self.load_count = 1
        self.total_loads = 1
        self.acceleration = "cpu"
        self._counter = TokenCounter(chars_per_token=3.0)
        self._index = 0
        self.closed = False

    def add(self, response: Any) -> None:
        self.responses.append(response)

    def chat(self, messages: list[dict], max_tokens: int = 512, temperature: float = 0.25,
             stream_cb: Callable[[str], None] | None = None, stop: list[str] | None = None,
             top_p: float = 0.9) -> str:
        call_no = len(self.calls)
        self.calls.append([dict(m) for m in messages])
        if call_no in self.fail_on_calls:
            raise InferenceError(f"scripted inference failure on call {call_no}")
        if self.handler is not None:
            raw = self.handler(messages)
        elif self._index < len(self.responses):
            raw = self.responses[self._index]
            self._index += 1
        else:
            raise InferenceError("scripted responses exhausted")
        if isinstance(raw, BaseException):
            raise raw
        if callable(raw):
            raw = raw(messages)
        text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
        if stream_cb is not None:
            for i in range(0, len(text), self.chunk_size):
                stream_cb(text[i:i + self.chunk_size])
        return text

    def count_tokens(self, text: str) -> int:
        return self._counter.count_text(text)

    def switch_model(self, path: str, context_size: int | None = None) -> None:
        self.model_path = path
        self.model_name = Path(path).name or path
        if context_size:
            self.context_size = int(context_size)
        self.total_loads += 1
        self.load_count = 1


class LlamaServerBackend(Backend):
    """llama.cpp HTTP server backend.  Keeps the model loaded between rotations."""

    def __init__(self, model_path_: str | Path | None = None, server_bin: str | None = None,
                 url: str | None = None, host: str = "127.0.0.1", port: int = 0,
                 ctx_size: int | None = None, threads: int | None = None,
                 gpu_layers: int | str = "auto", extra_args: list[str] | None = None,
                 log_path: str | Path | None = None, startup_timeout: float = 180.0,
                 request_timeout: float = 600.0, auto_start: bool = True,
                 ram_mb: int | None = None):
        self.server_bin = server_bin or find_llama_server()
        self.external_url = url.rstrip("/") if url else None
        self.host = host
        self.port = port or (0 if self.external_url is None else 0)
        self.model_path = str(model_path_) if model_path_ else ""
        self.model_name = Path(self.model_path).stem if self.model_path else "external"
        self._gguf_ctx = context_length_from_file(self.model_path) if self.model_path else 4096
        if ctx_size is None:
            ctx_size = min(self._gguf_ctx, runtime_context_for(ModelSpec(
                id="x", name="x", family="", params_b=3.0, quant="", filename="", url="", sha256="",
                size_bytes=0, context_length=self._gguf_ctx, license="", min_ram_mb=0,
                recommended_ram_mb=0), ram_mb)) if ram_mb else min(self._gguf_ctx, 8192)
        self.context_size = int(ctx_size)
        self.threads = threads or max(1, os.cpu_count() or 2)
        self.gpu_layers = gpu_layers
        self.extra_args = list(extra_args or [])
        self.log_path = Path(log_path) if log_path else (logs_dir() / "llama-server.log")
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.startup_timeout = startup_timeout
        self.request_timeout = request_timeout
        self.auto_start = auto_start
        self.proc: subprocess.Popen | None = None
        self._log_fh = None
        self.load_count = 0
        self.total_loads = 0
        self.acceleration = "cpu"
        self.n_ctx_detected: int | None = None
        self.last_usage: dict = {}
        self._token_cache: dict[str, int] = {}
        self._fallback_counter = TokenCounter(chars_per_token=3.0)
        self._started = False
        if auto_start:
            self._start()

    # -- lifecycle ---------------------------------------------------------
    def _resolve_gpu_layers(self) -> int:
        if isinstance(self.gpu_layers, int):
            return self.gpu_layers
        mode = str(self.gpu_layers).lower()
        if mode in ("cpu", "none", "0"):
            self.acceleration = "cpu"
            return 0
        acc = detect_acceleration()
        if acc["cuda"]:
            self.acceleration = "cuda"
            return 999
        if acc["rocm"]:
            self.acceleration = "rocm"
            return 999
        if acc["vulkan"] and os.environ.get("AIOS_GPU_VULKAN", "1") == "1":
            # The CPU build ignores GPU layers; Vulkan builds use them.
            self.acceleration = "vulkan"
            return 999
        self.acceleration = "cpu"
        return 0

    def _base_url(self) -> str:
        if self.external_url:
            return self.external_url
        return f"http://{self.host}:{self.port}"

    def _start(self) -> None:
        if self.external_url:
            self.port = int(self.external_url.rsplit(":", 1)[-1].split("/")[0])
            self._wait_ready()
            self._detect_context()
            self.load_count += 1
            self.total_loads += 1
            self._started = True
            return
        if not self.server_bin:
            raise InferenceError(
                "llama-server binary not found. Set AIOS_LLAMA_SERVER or install llama.cpp "
                "(the AI OS image includes /usr/lib/aios/bin/llama-server)."
            )
        if not self.model_path or not Path(self.model_path).is_file():
            raise InferenceError(
                f"model file not found: {self.model_path or '<none>'}. Run 'aios models download'."
            )
        if not self.port:
            self.port = _free_port(self.host)
        ngl = self._resolve_gpu_layers()
        cmd = [
            self.server_bin, "-m", self.model_path, "--host", self.host, "--port", str(self.port),
            "-c", str(self.context_size), "-ngl", str(ngl), "-t", str(self.threads),
            "--parallel", "1",
        ]
        cmd.extend(self.extra_args)
        self._log_fh = self.log_path.open("ab")
        self._log_fh.write(f"\n--- AI OS starting llama-server {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n".encode())
        self._log_fh.write((" ".join(cmd) + "\n").encode())
        self._log_fh.flush()
        self.proc = subprocess.Popen(cmd, stdout=self._log_fh, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, start_new_session=True)
        try:
            self._wait_ready()
        except InferenceError:
            self._stop_process()
            raise
        self._detect_context()
        self.load_count += 1
        self.total_loads += 1
        self._started = True

    def _log_tail(self, limit: int = 1200) -> str:
        try:
            data = self.log_path.read_bytes()[-limit:]
            return data.decode("utf-8", "replace")
        except OSError:
            return ""

    def _wait_ready(self) -> None:
        deadline = time.time() + self.startup_timeout
        last_error = ""
        while time.time() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                raise InferenceError(
                    f"llama-server exited with code {self.proc.returncode}: {self._log_tail()}"
                )
            try:
                with urllib.request.urlopen(self._base_url() + "/health", timeout=2) as resp:
                    body = resp.read().decode("utf-8", "replace")
                    if resp.status == 200 and '"ok"' in body:
                        return
            except urllib.error.HTTPError as exc:
                if exc.code == 503:
                    last_error = "loading model"
                else:
                    last_error = f"HTTP {exc.code}"
            except Exception as exc:
                last_error = str(exc)
            time.sleep(0.3)
        raise InferenceError(f"llama-server did not become ready in {self.startup_timeout:.0f}s ({last_error})")

    def _detect_context(self) -> None:
        try:
            with urllib.request.urlopen(self._base_url() + "/props", timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            n_ctx = (data.get("default_generation_settings") or {}).get("n_ctx") or data.get("n_ctx")
            if isinstance(n_ctx, int) and n_ctx > 0:
                self.context_size = n_ctx
                self.n_ctx_detected = n_ctx
        except Exception:
            pass

    def _stop_process(self) -> None:
        proc = self.proc
        self.proc = None
        if proc is not None and proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass
            try:
                proc.wait(timeout=10)
            except Exception:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        if self._log_fh is not None:
            try:
                self._log_fh.close()
            except Exception:
                pass
            self._log_fh = None

    def ensure_alive(self) -> bool:
        """Restart a dead server.  Returns True if a restart happened."""
        if self.external_url:
            return False
        if self.proc is not None and self.proc.poll() is None:
            return False
        self._stop_process()
        self._start()
        return True

    def health(self) -> bool:
        try:
            with urllib.request.urlopen(self._base_url() + "/health", timeout=3) as resp:
                return resp.status == 200 and '"ok"' in resp.read().decode("utf-8", "replace")
        except Exception:
            return False

    def close(self) -> None:
        self._stop_process()
        self._started = False

    def switch_model(self, path: str, context_size: int | None = None) -> None:
        self._stop_process()
        self.model_path = str(path)
        self.model_name = Path(path).stem
        self._gguf_ctx = context_length_from_file(path)
        if context_size:
            self.context_size = int(context_size)
        else:
            self.context_size = min(self._gguf_ctx, self.context_size or 8192)
        self._token_cache.clear()
        self._start()

    # -- HTTP helpers ------------------------------------------------------
    def _post(self, path: str, payload: dict, timeout: float | None = None):
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self._base_url() + path, data=data,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        return urllib.request.urlopen(req, timeout=timeout or self.request_timeout)

    def _chat_once(self, payload: dict, stream_cb: Callable[[str], None] | None) -> str:
        with self._post("/v1/chat/completions", payload) as resp:
            if stream_cb is None:
                body = json.loads(resp.read().decode("utf-8", "replace"))
                self.last_usage = body.get("usage") or {}
                try:
                    return body["choices"][0]["message"]["content"] or ""
                except (KeyError, IndexError, TypeError) as exc:
                    raise InferenceError(f"unexpected response from llama-server: {exc}") from exc
            parts: list[str] = []
            for raw_line in resp:
                line = raw_line.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except ValueError:
                    continue
                if chunk.get("usage"):
                    self.last_usage = chunk["usage"]
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = (choices[0].get("delta") or {}).get("content")
                if delta:
                    parts.append(delta)
                    try:
                        stream_cb(delta)
                    except Exception:
                        pass
            return "".join(parts)

    def chat(self, messages: list[dict], max_tokens: int = 512, temperature: float = 0.25,
             stream_cb: Callable[[str], None] | None = None, stop: list[str] | None = None,
             top_p: float = 0.9) -> str:
        if not self._started:
            self._start()
        payload: dict[str, Any] = {
            "messages": messages,
            "max_tokens": int(max_tokens),
            "temperature": float(temperature),
            "top_p": float(top_p),
            "stream": stream_cb is not None,
        }
        if stream_cb is not None:
            payload["stream_options"] = {"include_usage": True}
        if stop:
            payload["stop"] = stop
        attempts = 0
        while True:
            attempts += 1
            try:
                return self._chat_once(payload, stream_cb)
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", "replace")[:500]
                except Exception:
                    pass
                raise InferenceError(f"llama-server HTTP {exc.code}: {detail}") from exc
            except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as exc:
                # A crash can kill the model process; restart once and retry the
                # same request.  Scripted run() handlers checkpoint before calls,
                # so a retry is safe for read-only generations.
                if self.external_url or attempts >= 2:
                    raise InferenceError(f"llama-server request failed: {exc}") from exc
                try:
                    self.ensure_alive()
                except InferenceError as restart_exc:
                    raise InferenceError(f"llama-server died and could not restart: {restart_exc}") from restart_exc
                if stream_cb is not None:
                    stream_cb("")
                continue

    def count_tokens(self, text: str) -> int:
        if not text:
            return 0
        cached = self._token_cache.get(text) if len(text) < 4096 else None
        if cached is not None:
            return cached
        if not self._started:
            return self._fallback_counter.count_text(text)
        try:
            with self._post("/tokenize", {"content": text, "add_special": False}, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            tokens = data.get("tokens")
            if isinstance(tokens, list) and len(tokens) > 0:
                count = len(tokens)
                if len(self._token_cache) < 1024 and len(text) < 4096:
                    self._token_cache[text] = count
                return count
        except Exception:
            pass
        return self._fallback_counter.count_text(text)

    def count_message_tokens(self, messages: list[dict]) -> int:
        """Exact chat-template token count when the server supports it."""
        if self._started:
            try:
                with self._post("/apply-template", {"messages": messages}, timeout=20) as resp:
                    data = json.loads(resp.read().decode("utf-8", "replace"))
                prompt = data.get("prompt")
                if isinstance(prompt, str) and prompt:
                    return self.count_tokens(prompt)
            except Exception:
                pass
        counter = self._fallback_counter
        return 3 + sum(8 + counter.count_text(m.get("content", "")) for m in messages)

    def info(self) -> dict:
        d = super().info()
        d.update({
            "server_bin": self.server_bin,
            "pid": self.proc.pid if self.proc is not None and self.proc.poll() is None else None,
            "n_ctx_detected": self.n_ctx_detected,
            "gpu_layers": self.gpu_layers,
            "threads": self.threads,
            "log_path": str(self.log_path),
        })
        return d

    def describe_model(self) -> dict:
        return describe_model(self.model_path) if self.model_path else {}


class LlamaCliBackend(Backend):
    """One-shot ``llama-cli`` fallback for very small systems.

    This backend reloads the model for every call.  Prefer LlamaServerBackend
    whenever llama-server is available.
    """

    def __init__(self, model_path_: str | Path, cli_bin: str | None = None,
                 context_size: int | None = None, timeout: float = 600.0,
                 gpu_layers: int = 0, threads: int | None = None):
        self.model_path = str(model_path_)
        self.model_name = Path(self.model_path).stem
        self.cli_bin = cli_bin or shutil.which("llama-cli") or shutil.which("llama-completion")
        if not self.cli_bin:
            raise InferenceError("llama-cli binary not found")
        self.context_size = int(context_size or min(context_length_from_file(self.model_path), 4096))
        self.timeout = timeout
        self.gpu_layers = gpu_layers
        self.threads = threads or max(1, os.cpu_count() or 2)
        self.load_count = 1
        self.total_loads = 1
        self.acceleration = "cpu"
        self._counter = TokenCounter(chars_per_token=3.0)

    @staticmethod
    def _format_chatml(messages: list[dict]) -> str:
        parts = []
        for msg in messages:
            role = msg.get("role", "user")
            parts.append(f"<|im_start|>{role}\n{msg.get('content', '')}<|im_end|>")
        parts.append("<|im_start|>assistant\n")
        return "\n".join(parts)

    def chat(self, messages: list[dict], max_tokens: int = 512, temperature: float = 0.25,
             stream_cb: Callable[[str], None] | None = None, stop: list[str] | None = None,
             top_p: float = 0.9) -> str:
        prompt = self._format_chatml(messages)
        cmd = [
            self.cli_bin, "-m", self.model_path, "-p", prompt, "-n", str(max_tokens),
            "--temp", str(temperature), "--simple-io", "-no-cnv", "--no-display-prompt",
            "-c", str(self.context_size), "-ngl", str(self.gpu_layers), "-t", str(self.threads),
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=self.timeout,
                                 stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired as exc:
            raise InferenceError("llama-cli timed out") from exc
        if res.returncode != 0:
            raise InferenceError(f"llama-cli failed: {res.stderr[-500:]}")
        self.total_loads += 1
        text = res.stdout
        if "<|im_end|>" in text:
            text = text.split("<|im_end|>")[0]
        text = text.strip()
        if stream_cb is not None:
            stream_cb(text)
        return text

    def count_tokens(self, text: str) -> int:
        return self._counter.count_text(text)


def create_backend(model_id: str | None = None, model_dir: str | Path | None = None,
                   server_url: str | None = None, server_bin: str | None = None,
                   ctx_size: int | None = None, ram_mb: int | None = None,
                   gpu_layers: int | str = "auto") -> LlamaServerBackend:
    """Create the preferred local backend from environment and hardware."""
    model_id = model_id or os.environ.get("AIOS_MODEL") or None
    if model_id:
        spec = get_model(model_id)
    else:
        spec = MODELS_DEFAULT if ram_mb is None else select_model(ram_mb)
    directory = Path(model_dir or models_dir())
    path = model_path(spec, directory)
    if server_url is None and not is_installed(spec, directory):
        raise InferenceError(
            f"model {spec.id} is not installed at {path}. Run: aios models download {spec.id}"
        )
    if ctx_size is None:
        ctx_size = runtime_context_for(spec, ram_mb)
    backend = LlamaServerBackend(
        path if server_url is None else None, server_bin=server_bin, url=server_url,
        ctx_size=ctx_size, gpu_layers=gpu_layers, ram_mb=ram_mb,
    )
    backend.model_name = spec.name
    return backend


MODELS_DEFAULT: ModelSpec = get_model(DEFAULT_MODEL_ID)


def backend_from_env() -> Backend:
    """Build a backend from AI OS environment variables (used by the CLI)."""
    if os.environ.get("AIOS_LLAMA_URL"):
        return LlamaServerBackend(url=os.environ["AIOS_LLAMA_URL"])
    model_id = os.environ.get("AIOS_MODEL") or None
    model_dir = os.environ.get("AIOS_MODELS_DIR") or None
    ctx = os.environ.get("AIOS_CTX_SIZE")
    return create_backend(model_id=model_id, model_dir=model_dir,
                          ctx_size=int(ctx) if ctx else None,
                          server_bin=os.environ.get("AIOS_LLAMA_SERVER") or None)
