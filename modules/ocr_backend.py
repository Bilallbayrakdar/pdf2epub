"""Hardware-aware local MoganOCR-TR page OCR with atomic resumable cache."""
from __future__ import annotations

import base64
import gc
import hashlib
import importlib.util
import io
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable, Literal

import pypdfium2 as pdfium

# @start PDF-IR-OCR
OCR_PROMPT = "Sayfayı markdown olarak yaz."
DEFAULT_DPI = 150
DEFAULT_MAX_TOKENS = 2048
GGUF_REPO = "moganai/MoganOCR-TR-GGUF"
GGUF_MODEL_FILE = "MoganOCR-TR-Q8_0.gguf"
GGUF_MMPROJ_FILE = "mmproj-MoganOCR-TR-F16.gguf"
MLX_REPO = "moganai/MoganOCR-TR-MLX-8bit"
HF_REPO = "moganai/MoganOCR-TR"
CACHE_MODEL_KEY = "MoganOCR-TR"

BackendName = Literal["mlx", "transformers", "llamacpp"]
_THINK_BLOCK_RE = re.compile(r"<think>[\s\S]*?</think>\s*", re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"^```(?:markdown|md)?\s*\n([\s\S]*?)\n```\s*$")


def pdf_sha1_head(pdf_path: Path, length: int = 12) -> str:
    h = hashlib.sha1()
    with pdf_path.open("rb") as fh:
        h.update(fh.read(256 * 1024))
    h.update(str(pdf_path.stat().st_size).encode())
    return h.hexdigest()[:length]


def effective_cpu_threads() -> int:
    """Respect Linux cgroup v2 CPU quota (e.g. Kubernetes/Docker containers)."""
    host = os.cpu_count() or 4
    cg = Path("/sys/fs/cgroup/cpu.max")
    if cg.exists():
        try:
            quota, period = cg.read_text().strip().split()[:2]
            if quota != "max" and int(period) > 0:
                return max(1, min(host, int(quota) // int(period)))
        except (ValueError, OSError):
            pass
    return max(1, host)


def detect_ocr_backend(preferred: str = "auto") -> BackendName:
    if preferred in ("mlx", "transformers", "llamacpp"):
        return preferred  # type: ignore[return-value]
    if platform.system() == "Darwin" and platform.machine() == "arm64":
        if importlib.util.find_spec("mlx_vlm") is not None:
            return "mlx"
    if importlib.util.find_spec("torch") is not None:
        try:
            import torch
            if torch.cuda.is_available():
                return "transformers"
        except Exception:
            pass
    return "llamacpp"


_EXTREME_PUNCT_STALL_RE = re.compile(r"([^\w\s])\1{299,}")


def _is_meaningful_repeat(s: str) -> bool:
    """Ignore dot leaders ('......'), rules ('------'), and pure punctuation/whitespace."""
    alpha = sum(1 for c in s if c.isalpha())
    return alpha >= 10 and len(set(s)) >= 4


def find_repetition_loop(text: str) -> str | None:
    """Guaranteed O(n) detector for local VLM repetition stalls (ignores dot leaders & Homeric formulas)."""
    s = text.strip()
    if len(s) < 120:
        return None
    # 0. Extreme single-punctuation stall (>= 300 identical punct chars in a row)
    mp = _EXTREME_PUNCT_STALL_RE.search(s)
    if mp:
        return mp.group(0)[:80]
    # 1. >= 4 consecutive identical non-trivial alphabetic lines
    prev_ln = ""
    run = 0
    for ln in s.splitlines():
        k = ln.strip()
        if len(k) >= 20 and _is_meaningful_repeat(k):
            if k == prev_ln:
                run += 1
                if run >= 4:
                    return k[:80]
            else:
                prev_ln = k
                run = 1
        else:
            prev_ln = ""
            run = 0
    # 2. Local 1,200-char sliding window: >= 4 repeats of a 30-char alphabetic chunk
    #    catches contiguous & alternating VLM stalls without flagging formulas pages apart
    win = 30
    span = 1200
    step = 600
    for start in range(0, max(1, len(s) - win), step):
        seg = s[start : start + span]
        seen: dict[str, int] = {}
        for i in range(0, len(seg) - win + 1, 2):
            chunk = seg[i : i + win]
            if not _is_meaningful_repeat(chunk):
                continue
            cnt = seen.get(chunk, 0) + 1
            if cnt >= 4:
                return chunk.strip()[:80]
            seen[chunk] = cnt
    return None


def has_repetition_loop(text: str) -> bool:
    """Detect degenerate local VLM repetition loops (not cross-chapter literary refrains)."""
    return find_repetition_loop(text) is not None


def _clean_vlm_output(raw: str) -> str:
    txt = _THINK_BLOCK_RE.sub("", raw).strip()
    m = _CODE_FENCE_RE.match(txt)
    if m:
        txt = m.group(1).strip()
    return txt


class OcrPageCache:
    """Atomic per-page JSON cache for resumable and cross-machine OCR runs."""

    def __init__(self, cache_dir: Path, pdf_sha1: str, model_id: str, dpi: int = DEFAULT_DPI) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.pdf_sha1 = pdf_sha1
        self.model_id = model_id
        self.dpi = dpi

    def _path(self, page_idx: int) -> Path:
        return self.cache_dir / f"p{page_idx:04d}.json"

    def get(self, page_idx: int) -> str | None:
        p = self._path(page_idx)
        if not p.exists():
            return None
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if (
            obj.get("pdf_sha1") == self.pdf_sha1
            and obj.get("page_idx") == page_idx
            and obj.get("model_id") == self.model_id
            and obj.get("dpi") == self.dpi
            and isinstance(obj.get("text"), str)
        ):
            return obj["text"]
        return None

    def put(self, page_idx: int, text: str, backend: str = "") -> Path:
        p = self._path(page_idx)
        tmp = p.with_suffix(".json.tmp")
        payload = {
            "pdf_sha1": self.pdf_sha1,
            "page_idx": page_idx,
            "model_id": self.model_id,
            "dpi": self.dpi,
            "backend": backend,
            "text": text,
        }
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
        return p


def _find_llama_server() -> Path:
    env_bin = os.environ.get("LLAMA_SERVER_BIN")
    if env_bin and Path(env_bin).is_file():
        return Path(env_bin)
    found = shutil.which("llama-server")
    if found:
        return Path(found)
    candidates = [
        Path("/opt/homebrew/bin/llama-server"),
        Path("/usr/local/bin/llama-server"),
        *Path.home().glob(".cache/pdf2epub/llama*/**/llama-server"),
        *Path("/tmp/llama-pilot").glob("**/llama-server"),
    ]
    for c in candidates:
        if c.is_file() and os.access(c, os.X_OK):
            return c
    if platform.system() == "Darwin" and platform.machine() == "arm64":
        raise FileNotFoundError(
            "Apple Silicon MLX backend ('mlx-vlm') is not installed and 'llama-server' was not found. "
            "Run './setup.sh' (recommended: installs mlx-vlm for ~1-2s/page GPU OCR) or 'brew install llama.cpp'."
        )
    raise FileNotFoundError(
        "llama-server binary not found. Run './setup.sh', install llama.cpp, or set LLAMA_SERVER_BIN."
    )


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def is_blank_page_image(png_bytes: bytes) -> bool:
    """Return True if the rendered page image has virtually no ink (pure blank separator page)."""
    from PIL import Image

    with Image.open(io.BytesIO(png_bytes)) as im:
        gray = im.convert("L")
        lo, hi = gray.getextrema()
        if hi - lo < 15:
            return True
        hist = gray.histogram()
        total = max(1, sum(hist))
        dark_ratio = sum(hist[:240]) / total
        return dark_ratio < 0.0005


def render_page_png(pdf_path: Path, page_idx: int, dpi: int = DEFAULT_DPI) -> bytes:
    """Render a single PDF page to PNG bytes and release pypdfium2 handles immediately."""
    pdf = pdfium.PdfDocument(str(pdf_path))
    try:
        page = pdf[page_idx]
        bmp = page.render(scale=dpi / 72.0)
        pil_img = bmp.to_pil()
        buf = io.BytesIO()
        pil_img.save(buf, format="PNG")
        return buf.getvalue()
    finally:
        bmp = page = None  # type: ignore[assignment]
        pdf.close()
        gc.collect()


def default_ocr_workers(backend: BackendName) -> int:
    """Choose safe parallel worker / continuous-batching slot count for this machine."""
    is_apple_silicon = platform.system() == "Darwin" and platform.machine() == "arm64"
    if not is_apple_silicon:
        return 1
    mem_gb = 16
    try:
        out = subprocess.check_output(["sysctl", "-n", "hw.memsize"], timeout=2).decode().strip()
        mem_gb = int(out) // (1024 ** 3)
    except Exception:
        pass
    if backend == "llamacpp":
        # Single llama-server process with Metal continuous batching (-np N)
        return 4 if mem_gb >= 24 else 2
    if backend == "mlx":
        # 24GB Macs hit Metal wired-memory ceiling with 2 MLX processes; default to 1 unless >=48GB
        if mem_gb >= 48:
            return 2
        return 1
    return 1


class OcrSession:
    """Managed local MoganOCR-TR inference session (mlx / transformers / llamacpp)."""

    def __init__(self, backend: str = "auto", threads: int | None = None, parallel_slots: int = 1) -> None:
        self.backend: BackendName = detect_ocr_backend(backend)
        self.threads = threads or effective_cpu_threads()
        self.parallel_slots = max(1, parallel_slots)
        self._proc: subprocess.Popen[bytes] | None = None
        self._port: int = 0
        self._mlx_model = None
        self._mlx_proc = None
        self._mlx_prompt: str | None = None
        self._batch_supported: bool = True
        self._hf_model = None
        self._hf_proc = None

    def __enter__(self) -> OcrSession:
        if self.backend == "llamacpp":
            self._start_llama_server()
        elif self.backend == "mlx":
            import mlx_vlm
            self._mlx_model, self._mlx_proc = mlx_vlm.load(MLX_REPO)
            self._mlx_prompt = mlx_vlm.prompt_utils.apply_chat_template(
                self._mlx_proc, self._mlx_model.config, OCR_PROMPT, num_images=1, enable_thinking=False
            )
        elif self.backend == "transformers":
            import torch
            from transformers import AutoModelForImageTextToText, AutoProcessor
            self._hf_proc = AutoProcessor.from_pretrained(HF_REPO)
            self._hf_model = AutoModelForImageTextToText.from_pretrained(
                HF_REPO, torch_dtype=torch.bfloat16, device_map="auto"
            )
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self._proc is not None:
            proc, self._proc = self._proc, None
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)

    def _start_llama_server(self) -> None:
        from huggingface_hub import hf_hub_download

        server_bin = _find_llama_server()
        model_path = hf_hub_download(GGUF_REPO, GGUF_MODEL_FILE)
        mmproj_path = hf_hub_download(GGUF_REPO, GGUF_MMPROJ_FILE)
        self._port = _free_port()
        env = os.environ.copy()
        lib_dir = str(server_bin.parent)
        env["LD_LIBRARY_PATH"] = f"{lib_dir}:{env.get('LD_LIBRARY_PATH', '')}".rstrip(":")
        ctx_size = max(8192, self.parallel_slots * 4096)
        cmd = [
            str(server_bin),
            "-m", model_path,
            "--mmproj", mmproj_path,
            "--host", "127.0.0.1",
            "--port", str(self._port),
            "-t", str(self.threads),
            "-c", str(ctx_size),
            "-np", str(self.parallel_slots),
            "--reasoning-budget", "0",
            "--no-warmup",
        ]
        self._proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env
        )
        deadline = time.monotonic() + 120.0
        health_url = f"http://127.0.0.1:{self._port}/health"
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                err = (self._proc.stderr.read().decode("utf-8", "ignore") if self._proc.stderr else "")
                raise RuntimeError(f"llama-server exited early ({self._proc.returncode}): {err[-600:]}")
            try:
                with urllib.request.urlopen(health_url, timeout=2) as r:
                    if r.status == 200:
                        return
            except Exception:
                time.sleep(0.5)
        self.close()
        raise TimeoutError("llama-server did not become healthy within 120s")

    def ocr_image_bytes(self, png_bytes: bytes, repeat_penalty: float = 1.0) -> str:
        if is_blank_page_image(png_bytes):
            return ""
        try:
            text = self._infer_once(png_bytes, repeat_penalty=repeat_penalty)
        except (TimeoutError, urllib.error.URLError, OSError):
            if self.backend == "llamacpp" and (self._proc is None or self._proc.poll() is not None):
                self.close()
                self._start_llama_server()
            text = self._infer_once(png_bytes, repeat_penalty=max(repeat_penalty, 1.15))
            return text
        if repeat_penalty <= 1.0 and has_repetition_loop(text):
            text = self._infer_once(png_bytes, repeat_penalty=1.15)
        return text

    def _infer_once(self, png_bytes: bytes, repeat_penalty: float = 1.0) -> str:
        if self.backend == "llamacpp":
            b64 = base64.b64encode(png_bytes).decode("ascii")
            body = {
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                        {"type": "text", "text": OCR_PROMPT},
                    ],
                }],
                "temperature": 0.0,
                "max_tokens": DEFAULT_MAX_TOKENS,
                "repeat_penalty": repeat_penalty,
                "stream": True,
                "chat_template_kwargs": {"enable_thinking": False},
            }
            req = urllib.request.Request(
                f"http://127.0.0.1:{self._port}/v1/chat/completions",
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            chunks: list[str] = []
            acc_len = 0
            next_check = 256
            with urllib.request.urlopen(req, timeout=300) as resp:
                for raw_line in resp:
                    line = raw_line.decode("utf-8", "ignore").strip()
                    if not line.startswith("data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == "[DONE]":
                        break
                    try:
                        delta = json.loads(payload)["choices"][0].get("delta", {})
                    except (ValueError, KeyError, IndexError):
                        continue
                    piece = delta.get("content") or ""
                    if piece:
                        chunks.append(piece)
                        acc_len += len(piece)
                        if repeat_penalty <= 1.0 and acc_len >= next_check:
                            next_check = acc_len + 160
                            if has_repetition_loop("".join(chunks)):
                                break
            return _clean_vlm_output("".join(chunks))

        if self.backend == "mlx":
            import mlx.core as mx
            import mlx_vlm
            from PIL import Image
            img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
            prompt = self._mlx_prompt or mlx_vlm.prompt_utils.apply_chat_template(
                self._mlx_proc, self._mlx_model.config, OCR_PROMPT, num_images=1, enable_thinking=False
            )
            kwargs: dict[str, object] = {
                "max_tokens": DEFAULT_MAX_TOKENS,
                "temp": 0.0,
                "prefill_step_size": 2048,
            }
            if repeat_penalty > 1.0:
                kwargs["repetition_penalty"] = repeat_penalty
            # Stream when supported so VLM loops abort mid-page instead of running to max_tokens
            if hasattr(mlx_vlm, "stream_generate"):
                chunks: list[str] = []
                acc_len = 0
                next_check = 256
                try:
                    stream = mlx_vlm.stream_generate(self._mlx_model, self._mlx_proc, prompt, [img], **kwargs)
                except TypeError:
                    kwargs.pop("prefill_step_size", None)
                    stream = mlx_vlm.stream_generate(self._mlx_model, self._mlx_proc, prompt, [img], **kwargs)
                for tok in stream:
                    piece = tok.text if hasattr(tok, "text") else str(tok)
                    if piece:
                        chunks.append(piece)
                        acc_len += len(piece)
                        if repeat_penalty <= 1.0 and acc_len >= next_check:
                            next_check = acc_len + 160
                            if has_repetition_loop("".join(chunks)):
                                break
                mx.clear_cache()
                return _clean_vlm_output("".join(chunks))
            try:
                out = mlx_vlm.generate(self._mlx_model, self._mlx_proc, prompt, [img], **kwargs)
            except TypeError:
                kwargs.pop("prefill_step_size", None)
                out = mlx_vlm.generate(self._mlx_model, self._mlx_proc, prompt, [img], **kwargs)
            mx.clear_cache()
            txt = out.text if hasattr(out, "text") else str(out)
            return _clean_vlm_output(txt)

        # transformers (CUDA)
        import torch
        from PIL import Image
        img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
        msgs = [{"role": "user", "content": [{"type": "image", "image": img}, {"type": "text", "text": OCR_PROMPT}]}]
        prompt = self._hf_proc.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True, enable_thinking=False)
        inputs = self._hf_proc(text=[prompt], images=[img], return_tensors="pt").to(self._hf_model.device)
        with torch.inference_mode():
            gen = self._hf_model.generate(
                **inputs, max_new_tokens=DEFAULT_MAX_TOKENS, do_sample=False, repetition_penalty=repeat_penalty
            )
        new_toks = gen[0, inputs["input_ids"].shape[1]:]
        return _clean_vlm_output(self._hf_proc.decode(new_toks, skip_special_tokens=True))

    def ocr_image_batch(self, png_batch: list[bytes]) -> list[str]:
        """Optional MLX batch OCR; disables itself permanently if model/mlx-vlm lacks batch support."""
        if len(png_batch) <= 1 or self.backend != "mlx" or not self._batch_supported:
            return [self.ocr_image_bytes(b) for b in png_batch]
        try:
            import mlx.core as mx
            import mlx_vlm
            from PIL import Image

            if not hasattr(mlx_vlm, "batch_generate"):
                self._batch_supported = False
                return [self.ocr_image_bytes(b) for b in png_batch]

            imgs = [Image.open(io.BytesIO(b)).convert("RGB") for b in png_batch]
            prompt = self._mlx_prompt or mlx_vlm.prompt_utils.apply_chat_template(
                self._mlx_proc, self._mlx_model.config, OCR_PROMPT, num_images=1, enable_thinking=False
            )
            prompts = [prompt] * len(imgs)
            res = mlx_vlm.batch_generate(
                self._mlx_model,
                self._mlx_proc,
                images=imgs,
                prompts=prompts,
                max_tokens=DEFAULT_MAX_TOKENS,
                temp=0.0,
            )
            raw_texts = res.texts if hasattr(res, "texts") else list(res)
            cleaned = [_clean_vlm_output(str(t)) for t in raw_texts]
            for i, txt in enumerate(cleaned):
                if has_repetition_loop(txt):
                    cleaned[i] = self._infer_once(png_batch[i], repeat_penalty=1.15)
            mx.clear_cache()
            return cleaned
        except Exception:
            self._batch_supported = False
            return [self.ocr_image_bytes(b) for b in png_batch]


def _iter_prefetched_pages(pdf_path: Path, indices: list[int], dpi: int):
    """Render PDF pages on a background CPU thread with a persistent PdfDocument handle."""
    import queue
    import threading

    q: queue.Queue[tuple[int, bytes | None] | None] = queue.Queue(maxsize=8)
    err: list[BaseException] = []

    def _producer() -> None:
        pdf = pdfium.PdfDocument(str(pdf_path))
        try:
            for pi in indices:
                page = bmp = None
                try:
                    page = pdf[pi]
                    bmp = page.render(scale=dpi / 72.0)
                    buf = io.BytesIO()
                    bmp.to_pil().save(buf, format="PNG", compress_level=1)
                    png = buf.getvalue()
                finally:
                    bmp = page = None  # type: ignore[assignment]
                q.put((pi, None if is_blank_page_image(png) else png))
        except BaseException as exc:
            err.append(exc)
        finally:
            pdf.close()
            gc.collect()
            q.put(None)

    t = threading.Thread(target=_producer, daemon=True)
    t.start()
    while True:
        item = q.get()
        if item is None:
            break
        yield item
    t.join(timeout=5)
    if err:
        raise err[0]


def _mlx_worker_entry(
    pdf_path_str: str,
    shard: list[int],
    retry_pages: set[int],
    cache_dir_str: str,
    sha1: str,
    dpi: int,
    progress_q: object,
) -> None:
    """Top-level spawn worker: runs one dedicated MLX session on its page shard."""
    pdf_path = Path(pdf_path_str)
    cache = OcrPageCache(Path(cache_dir_str), sha1, CACHE_MODEL_KEY, dpi=dpi)
    with OcrSession(backend="mlx") as sess:
        for pi, png in _iter_prefetched_pages(pdf_path, shard, dpi):
            if png is None:
                cache.put(pi, "", backend="blank-skip")
                progress_q.put(pi)  # type: ignore[attr-defined]
                continue
            rp = 1.15 if pi in retry_pages else 1.0
            text = sess.ocr_image_bytes(png, repeat_penalty=rp)
            cache.put(pi, text, backend=sess.backend)
            progress_q.put(pi)  # type: ignore[attr-defined]


def ocr_pages(
    pdf_path: Path,
    page_indices: list[int],
    cache_dir: Path,
    *,
    backend: str = "auto",
    dpi: int = DEFAULT_DPI,
    batch_size: int = 0,
    workers: int = 0,
    on_progress: Callable[[int, int, int, bool], None] | None = None,
) -> dict[int, str]:
    """OCR requested pages using atomic cache first, with parallel MLX workers or llama.cpp continuous batching."""
    sha1 = pdf_sha1_head(pdf_path)
    cache = OcrPageCache(cache_dir, sha1, CACHE_MODEL_KEY, dpi=dpi)
    results: dict[int, str] = {}
    missing: list[int] = []
    retry_pages: set[int] = set()
    for idx in page_indices:
        hit = cache.get(idx)
        if hit is not None and not has_repetition_loop(hit):
            results[idx] = hit
        else:
            if hit is not None:
                retry_pages.add(idx)
            missing.append(idx)

    total = len(page_indices)
    done = len(results)
    if on_progress and done:
        on_progress(done, total, -1, True)

    if not missing:
        return results

    resolved_backend = detect_ocr_backend(backend)
    eff_workers = workers if workers > 0 else default_ocr_workers(resolved_backend)
    eff_workers = max(1, min(eff_workers, len(missing)))

    # Multi-process MLX workers: saturates Apple Silicon Metal GPU without broken BatchGenerator
    if resolved_backend == "mlx" and eff_workers > 1:
        import multiprocessing as mp

        ctx = mp.get_context("spawn")
        progress_q = ctx.Queue()
        shards = [missing[w::eff_workers] for w in range(eff_workers)]
        procs = [
            ctx.Process(
                target=_mlx_worker_entry,
                args=(str(pdf_path), sh, retry_pages, str(cache_dir), sha1, dpi, progress_q),
            )
            for sh in shards if sh
        ]
        for p in procs:
            p.start()
        try:
            remaining = len(missing)
            while remaining > 0:
                try:
                    pi = progress_q.get(timeout=1.0)
                    cached_txt = cache.get(pi)
                    results[pi] = cached_txt if cached_txt is not None else ""
                    done += 1
                    remaining -= 1
                    if on_progress:
                        on_progress(done, total, pi, False)
                except Exception:
                    if not any(p.is_alive() for p in procs) and progress_q.empty():
                        break
            for p in procs:
                p.join()
                if p.exitcode not in (0, None):
                    raise RuntimeError(
                        f"MLX OCR worker exited with code {p.exitcode} (hint: on 24GB Macs use --ocr-workers 1 for MLX, or --ocr-backend llamacpp --ocr-workers 4)"
                    )
            dropped = [pi for pi in missing if pi not in results]
            if dropped:
                raise RuntimeError(
                    f"OCR stopped early: {len(dropped)} page(s) missing (first: p{dropped[0]}). Re-run to resume from cache."
                )
        finally:
            for p in procs:
                if p.is_alive():
                    p.terminate()
                    p.join(timeout=5)
        return results

    # llama.cpp continuous batching (-np N) via concurrent HTTP slots to ONE llama-server
    if resolved_backend == "llamacpp" and eff_workers > 1:
        from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

        with OcrSession(backend="llamacpp", parallel_slots=eff_workers) as sess:
            def _run_one(pi: int, png: bytes) -> tuple[int, str]:
                rp = 1.15 if pi in retry_pages else 1.0
                txt = sess.ocr_image_bytes(png, repeat_penalty=rp)
                cache.put(pi, txt, backend=sess.backend)
                return pi, txt

            in_flight: set = set()
            with ThreadPoolExecutor(max_workers=eff_workers) as pool:
                for pi, png in _iter_prefetched_pages(pdf_path, missing, dpi):
                    if png is None:
                        cache.put(pi, "", backend="blank-skip")
                        results[pi] = ""
                        done += 1
                        if on_progress:
                            on_progress(done, total, pi, False)
                        continue
                    in_flight.add(pool.submit(_run_one, pi, png))
                    while len(in_flight) >= eff_workers:
                        finished, in_flight = wait(in_flight, return_when=FIRST_COMPLETED)
                        for fut in finished:
                            r_pi, r_txt = fut.result()
                            results[r_pi] = r_txt
                            done += 1
                            if on_progress:
                                on_progress(done, total, r_pi, False)
                while in_flight:
                    finished, in_flight = wait(in_flight, return_when=FIRST_COMPLETED)
                    for fut in finished:
                        r_pi, r_txt = fut.result()
                        results[r_pi] = r_txt
                        done += 1
                        if on_progress:
                            on_progress(done, total, r_pi, False)
        return results

    with OcrSession(backend=resolved_backend) as sess:
        eff_batch = max(1, batch_size) if batch_size > 0 else 1
        pending_ids: list[int] = []
        pending_pngs: list[bytes] = []

        def _flush() -> None:
            nonlocal done
            if not pending_ids:
                return
            if eff_batch > 1 and sess.backend == "mlx" and not any(i in retry_pages for i in pending_ids):
                texts = sess.ocr_image_batch(pending_pngs)
            else:
                texts = [
                    sess.ocr_image_bytes(png, repeat_penalty=1.15 if pi in retry_pages else 1.0)
                    for pi, png in zip(pending_ids, pending_pngs)
                ]
            for pi, text in zip(pending_ids, texts):
                cache.put(pi, text, backend=sess.backend)
                results[pi] = text
                done += 1
                if on_progress:
                    on_progress(done, total, pi, False)
            pending_ids.clear()
            pending_pngs.clear()

        for pi, png in _iter_prefetched_pages(pdf_path, missing, dpi):
            if png is None:
                cache.put(pi, "", backend="blank-skip")
                results[pi] = ""
                done += 1
                if on_progress:
                    on_progress(done, total, pi, False)
                continue
            pending_ids.append(pi)
            pending_pngs.append(png)
            if len(pending_ids) >= eff_batch:
                _flush()
        _flush()
    return results
# @end PDF-IR-OCR
