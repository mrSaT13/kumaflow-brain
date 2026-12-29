"""CLAP text/audio эмбеддинги CPU ONNX (laion/larger_clap_general, 512-dim).

Если файлов нет — всё тихо fallback в keyword (не падает).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np

from app.core.config import get_settings
from app.core.logging import get_logger

logger = get_logger("clap")

MODELS_DIR = Path(__file__).resolve().parents[2] / "ml" / "models"
TEXT_ONNX_CANDIDATES = [MODELS_DIR / "clap_text.onnx", MODELS_DIR / "text_model.onnx", *list(MODELS_DIR.rglob("*.onnx"))]
AUDIO_ONNX_CANDIDATES = [MODELS_DIR / "clap_audio.onnx", MODELS_DIR / "audio_model.onnx"]

_sess_text = None
_sess_audio = None
_tokenizer = None
_last_audio_error = ""


def get_last_audio_error() -> str:
    """Последняя причина, почему get_audio_embedding() вернул None (для логов)."""
    return _last_audio_error


def _find_text_onnx() -> Path | None:
    # ищем text onnx приоритетно с "text" в имени
    for p in TEXT_ONNX_CANDIDATES:
        if p.exists() and "text" in p.name.lower():
            return p
    for p in MODELS_DIR.rglob("*.onnx"):
        if "text" in p.name.lower():
            return p
    # иначе первый onnx
    for p in MODELS_DIR.rglob("*.onnx"):
        return p
    return None


def _find_audio_onnx() -> Path | None:
    for p in AUDIO_ONNX_CANDIDATES:
        if p.exists():
            return p
    for p in MODELS_DIR.rglob("*.onnx"):
        if "audio" in p.name.lower():
            return p
    return None


def is_available() -> bool:
    # Флаг берётся из веба (AppSetting), а не только из env: модель уже запечена
    # в образ, поэтому включать/выключать можно без пересборки и рестарта.
    try:
        from app.services.automation import clap_enabled as _flag

        if not _flag():
            return False
    except Exception:
        try:
            s = get_settings()
            if not s.clap_enabled:
                return False
        except Exception:
            pass
    p = _find_text_onnx()
    return bool(p and p.exists() and p.stat().st_size > 1024)


def text_semantic_available() -> bool:
    """0.5.17: true, только если текстовый эмбеддинг будет НАСТОЯЩИМ (ONNX +
    токенизатор). Иначе get_text_embedding() вернёт хеш-вектор без семантики:
    для zero-shot тегов/поиска по смыслу он бесполезен и только врёт."""
    try:
        if not is_available():
            return False
        return _get_text_session() is not None and _get_tokenizer() is not None
    except Exception:
        return False


def _get_tokenizer():
    global _tokenizer
    if _tokenizer is not None:
        return _tokenizer
    # пробуем transformers AutoTokenizer если есть tokenizer.json
    try:
        from transformers import AutoTokenizer  # type: ignore

        # local tokenizer.json рядом
        tok_path = MODELS_DIR / "tokenizer.json"
        if tok_path.exists():
            _tokenizer = AutoTokenizer.from_pretrained(str(MODELS_DIR), local_files_only=True, trust_remote_code=True)
        else:
            _tokenizer = AutoTokenizer.from_pretrained("laion/larger_clap_general", trust_remote_code=True)
        return _tokenizer
    except Exception as e:
        logger.warning("clap tokenizer not available: {}", e)
        return None


def _get_text_session():
    global _sess_text
    if _sess_text is not None:
        return _sess_text
    p = _find_text_onnx()
    if not p:
        return None
    try:
        import onnxruntime as ort  # type: ignore

        _sess_text = ort.InferenceSession(str(p), providers=["CPUExecutionProvider"])
        logger.info("clap text session loaded: {}", p)
        return _sess_text
    except Exception as e:
        logger.warning("clap text session failed: {}", e)
        return None


def get_text_embedding(q: str, dim: int = 512) -> list[float] | None:
    """Текст -> 512-дим нормализованный вектор. None = fallback."""
    if not q or not q.strip():
        return None
    if not is_available():
        return None
    q = q.strip()[:200]
    # 1. пробуем onnx
    try:
        sess = _get_text_session()
        tok = _get_tokenizer()
        if sess is not None and tok is not None:
            enc = tok(q, padding="max_length", truncation=True, max_length=77, return_tensors="np")
            # разные экспорты: input_ids / attention_mask
            ort_inputs = {}
            for inp in sess.get_inputs():
                name = inp.name
                if "input_ids" in name and "input_ids" in enc:
                    ort_inputs[name] = enc["input_ids"].astype(np.int64)
                elif "attention_mask" in name and "attention_mask" in enc:
                    ort_inputs[name] = enc["attention_mask"].astype(np.int64)
            if not ort_inputs:
                # fallback: первый инпут
                ort_inputs[sess.get_inputs()[0].name] = enc["input_ids"].astype(np.int64)
            out = sess.run(None, ort_inputs)
            vec = np.array(out[0][0], dtype=np.float32)
            n = float(np.linalg.norm(vec))
            if n > 0:
                vec = vec / n
            # усечь/пад до dim
            if vec.shape[0] != dim:
                if vec.shape[0] > dim:
                    vec = vec[:dim]
                else:
                    vec = np.pad(vec, (0, dim - vec.shape[0]))
                n2 = float(np.linalg.norm(vec))
                if n2 > 0:
                    vec = vec / n2
            return vec.astype(np.float32).tolist()
    except Exception as e:
        logger.warning("clap text embedding failed (onnx): {}", e)
    # 2. fallback — хеш-эмбеддинг (детерминированный, лучше чем keyword но без семантики)
    try:
        import hashlib

        h = hashlib.sha256(q.lower().encode("utf-8")).digest()
        # растягиваем до dim
        rep = (h * ((dim // len(h)) + 1))[:dim]
        vec = np.frombuffer(rep, dtype=np.uint8).astype(np.float32) / 255.0
        vec = vec - 0.5
        n = float(np.linalg.norm(vec))
        if n > 0:
            vec = vec / n
        return vec.tolist()
    except Exception:
        return None


def is_audio_available() -> bool:
    """Аудио-ONNX доступен и фича включена (тумблер в вебе + фолбэк на env)."""
    try:
        from app.services.automation import clap_audio_enabled as _flag

        if not _flag():
            return False
    except Exception:
        try:
            s = get_settings()
            if not getattr(s, "clap_audio_enabled", False):
                return False
        except Exception:
            return False
    p = _find_audio_onnx()
    return bool(p and p.exists() and p.stat().st_size > 1024)


def _get_audio_session():
    global _sess_audio
    if _sess_audio is not None:
        return _sess_audio
    p = _find_audio_onnx()
    if not p:
        return None
    try:
        import onnxruntime as ort  # type: ignore

        try:
            threads = int(getattr(get_settings(), "clap_audio_threads", 1) or 1)
        except Exception:
            threads = 1
        threads = max(1, min(4, threads))
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = threads
        opts.inter_op_num_threads = 1
        _sess_audio = ort.InferenceSession(
            str(p), sess_options=opts, providers=["CPUExecutionProvider"]
        )
        logger.info("clap audio session loaded: {} threads={}", p, threads)
        return _sess_audio
    except Exception as e:
        global _last_audio_error
        _last_audio_error = f"session: {type(e).__name__}: {e}"
        logger.warning("clap audio session failed: {}", e)
        return None


def _clap_log_mel(path: Path) -> np.ndarray | None:
    """10с моно 48кГц -> log-mel [T, 64] как в ClapFeatureExtractor (rand_trunc).

    Xenova/clap-htsat-unfused обучен на 48кГц, n_fft=1024, hop=480,
    64 mel-полосы 50..14000 Гц, 10 секунд (1001 кадр), dB-шкала. Старый код
    грузил 22кГц + mel 0..11025 и слал [64,431] — модель падала на каждом
    треке (и исключение глоталось в warning, поэтому в задачах было ok:0).
    """
    from app.services.audio_analysis import load_audio_mono as _load

    y, _ = _load(str(path), sr=48000, offset=0.0, duration=10.0)
    if y is None or len(y) == 0:
        return None
    y = np.asarray(y, dtype=np.float32).ravel()
    max_len = 48000 * 10
    if y.size < max_len:
        # padding="repeatpad": повторяем короткий фрагмент, потом нули
        reps = int(np.ceil(max_len / max(1, y.size)))
        y = np.tile(y, reps)[:max_len]
        y = np.pad(y, (0, max(0, max_len - y.size)))
    else:
        y = y[:max_len]
    import librosa  # type: ignore

    mel = librosa.feature.melspectrogram(
        y=y, sr=48000, n_fft=1024, hop_length=480, win_length=1024,
        window="hann", n_mels=64, fmin=50, fmax=14000, power=2.0,
        center=True,
    )
    mel = (10.0 * np.log10(np.maximum(mel, 1e-10))).astype(np.float32)
    return mel.T  # [T=1001, M=64]


def _fit_audio_input(mel: np.ndarray, dims: list[int]) -> tuple[np.ndarray, str] | None:
    """Подогнать [T, 64] под форму входа ONNX (обычно [B,1,T,64])."""
    T, M = mel.shape
    def _fit_axis(a: np.ndarray, axis: int, target: int) -> np.ndarray:
        if target <= 0 or a.shape[axis] == target:
            return a
        if a.shape[axis] > target:
            sl = [slice(None)] * a.ndim
            sl[axis] = slice(0, target)
            return a[tuple(sl)]
        pad = [(0, 0)] * a.ndim
        pad[axis] = (0, target - a.shape[axis])
        return np.pad(a, pad)
    if len(dims) == 4:
        if dims[3] == M or (dims[3] in (-1, 0) and dims[2] != M):
            t_target = dims[2] if dims[2] > 0 else 0
            a = _fit_axis(mel, 0, t_target)[None, None, :, :]
            return a.astype(np.float32), "nchw_tm"
        if dims[2] == M:
            t_target = dims[3] if dims[3] > 0 else 0
            a = _fit_axis(mel, 0, t_target).T[None, None, :, :]
            return a.astype(np.float32), "nchw_mt"
        a = _fit_axis(mel, 0, dims[2] if dims[2] > 0 else 0)[None, None, :, :]
        return a.astype(np.float32), "nchw_guess"
    if len(dims) == 3:
        if dims[1] == M:
            t_target = dims[2] if dims[2] > 0 else 0
            return _fit_axis(mel, 0, t_target).T[None, :, :].astype(np.float32), "tm"
        t_target = dims[1] if dims[1] > 0 else 0
        return _fit_axis(mel, 0, t_target)[None, :, :].astype(np.float32), "tm"
    return None


def get_audio_embedding(path: str | Path, dim: int = 512) -> list[float] | None:
    """Аудио -> нормализованный эмбеддинг CPU ONNX. None = фолбек на librosa.

    Динозавр-friendly: opt-in флагом, 1 поток, 10с моно 48кГц в формате
    ClapFeatureExtractor. Без модели/флага — тихо None.
    """
    global _last_audio_error
    _last_audio_error = ""
    if not is_audio_available():
        _last_audio_error = "clap audio недоступен (флаг/модель)"
        return None
    p = Path(path)
    if not p.exists() or p.stat().st_size == 0:
        _last_audio_error = f"файл не найден/пуст: {p}"
        return None
    try:
        sess = _get_audio_session()
        if sess is None:
            if not _last_audio_error:
                _last_audio_error = "audio session не загрузилась"
            return None
        mel = _clap_log_mel(p)
        if mel is None:
            _last_audio_error = "не удалось декодировать аудио"
            return None
        try:
            inputs = list(sess.get_inputs())
            first = inputs[0]
            dims = [int(d) if isinstance(d, int) else -1
                    for d in (first.shape or [])]
        except Exception as e:  # noqa: BLE001
            _last_audio_error = f"inputs: {type(e).__name__}: {e}"
            return None
        fitted = _fit_audio_input(mel, dims)
        if fitted is None:
            _last_audio_error = f"неподдерживаемая форма входа {dims}"
            return None
        arr, _layout = fitted
        ort_inputs = {}
        for inp in inputs:
            nm = inp.name.lower()
            if "feature" in nm or inp is first:
                ort_inputs[inp.name] = arr
            elif "is_longer" in nm:
                # 10с уже repeatpad-нуты до max_length -> is_longer = False
                if "bool" in str(getattr(inp, "type", "")).lower():
                    ort_inputs[inp.name] = np.zeros((1, 1), dtype=bool)
                else:
                    ort_inputs[inp.name] = np.zeros((1, 1), dtype=np.int64)
            else:
                # прочие входы: нулевой тензор нужной формы (если есть)
                try:
                    shp = [int(d) if isinstance(d, int) and d > 0 else 1
                           for d in (inp.shape or [1])]
                    dt = np.bool_ if "bool" in str(getattr(inp, "type", "")).lower() else np.int64
                    ort_inputs[inp.name] = np.zeros(tuple(shp), dtype=dt)
                except Exception:
                    pass
        out = sess.run(None, ort_inputs)
        vec = np.array(out[0].reshape(-1), dtype=np.float32)
        n = float(np.linalg.norm(vec))
        if n <= 0:
            _last_audio_error = "нулевой эмбеддинг"
            return None
        vec = vec / n
        if vec.shape[0] != dim:
            if vec.shape[0] > dim:
                vec = vec[:dim]
            else:
                vec = np.pad(vec, (0, dim - vec.shape[0]))
            n2 = float(np.linalg.norm(vec))
            if n2 > 0:
                vec = vec / n2
        return vec.astype(np.float32).tolist()
    except Exception as e:  # noqa: BLE001
        _last_audio_error = f"{type(e).__name__}: {e}"
        logger.warning("clap audio embedding failed: {}", e)
        return None
