"""The search model for memories in many languages: multilingual-e5-base, on this machine (R9-504).

An int8 ONNX file, run by onnxruntime: no pickle and no code from the model's page. The version
and both files are fixed by hash and checked before the first use. The app never downloads:
``python -m persona.stores.many_languages`` does, once for each machine, into the same cache as
the other models. Without the file :class:`ModelNotReadyError` says so, and the caller goes on
with the English model.

The numbers of an int8 model depend on the processor. Against one arm64 machine, the same sentence
came out 0.01 away on a new amd64 machine, 0.08 to 0.10 on another, and up to 0.02 on another arm64
machine, our server (measured 2026-12-31). Different sentences are about 0.2 apart. So the model
encodes three kept sentences when it loads and compares them with ``many_languages_check.json``,
made on the server itself (Neoverse-N1). A machine that computes something else does not get to use
the model, since its questions would not fit the stored memories.

The model was trained with a word in front of each text, so a question and a stored text are
encoded in two ways. It reads 512 tokens at a time: the vector of a longer stored text is the
mean over its pieces, so that its end can be found too. After eight pieces it stops.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
import threading
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from persona.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = [
    "DIMENSION",
    "MODEL_KEY",
    "ManyLanguagesModel",
    "ModelNotReadyError",
    "WrongProcessorError",
    "shared_model",
]

_log = get_logger("stores.many_languages")

DIMENSION: Final = 768
#: Stored with every vector. Change it with anything that changes the numbers, a new check file
#: included.
MODEL_KEY: Final = "e5-base-int8-1"

_REPO: Final = "intfloat/multilingual-e5-base"
_REVISION: Final = "d128750597153bb5987e10b1c3493a34e5a4502a"
_MODEL_FILE: Final = "onnx/model_qint8_avx512_vnni.onnx"
_TOKENIZER_FILE: Final = "onnx/tokenizer.json"
_SHA256: Final = {
    _MODEL_FILE: "2523551878658b305550d8759443822dbfda9ed9c8012ef2c354ba2c5b9de503",
    _TOKENIZER_FILE: "62c24cdc13d4c9952d63718d6c9fa4c287974249e16b7ade6d5a85e7bbb75626",
}
_LONGEST: Final = 512
_MOST_PIECES: Final = 8
_CHECK_TEXTS: Final = (
    "USER: Min søster Tuva har begynt å bake surdeigsbrød.\nASSISTANT: Så fint.",
    "USER: The garage in Moss fixes the rear brakes for 4,200 kroner.\nASSISTANT: A fair price.",
    "USER: Mein Hund Balder hat Angst vor Feuerwerk.\nASSISTANT: Ein ruhiges Zimmer hilft.",
)
_CHECK_FILE: Final = Path(__file__).with_name("many_languages_check.json")
#: The largest cosine distance between two machines that cannot matter: the nearest right and
#: wrong memories lie about 0.06 apart.
SAME_WITHIN: Final = 0.003
_FETCH: Final = "python -m persona.stores.many_languages"


class ModelNotReadyError(RuntimeError):
    """The model's files are not here, or are not the files we chose."""


class WrongProcessorError(ModelNotReadyError):
    """This machine computes other numbers with the model. That does not change while it runs."""


def _file(name: str, *, download: bool) -> Path:
    """One file from the cache, checked. Only ``download`` may use the network."""
    from huggingface_hub import hf_hub_download
    from huggingface_hub.errors import LocalEntryNotFoundError

    try:
        path = Path(hf_hub_download(_REPO, name, revision=_REVISION, local_files_only=not download))
    except LocalEntryNotFoundError:
        msg = f"the many-language search model is not on this machine; get it with: {_FETCH}"
        raise ModelNotReadyError(msg) from None
    with path.open("rb") as stream:
        found = hashlib.file_digest(stream, "sha256").hexdigest()
    if found != _SHA256[name]:
        msg = f"{name} of the many-language search model is not the file we chose"
        raise ModelNotReadyError(msg)
    return path


def fetch() -> None:
    """Download what is missing, and check both files."""
    for name in _SHA256:
        _file(name, download=True)


class ManyLanguagesModel:
    """Vectors of length 1 for questions and for stored texts. Loads on first use."""

    key = MODEL_KEY
    dimension = DIMENSION

    def __init__(self, *, checked: bool = True) -> None:
        self._checked = checked
        self._lock = threading.Lock()
        self._loaded: tuple[Any, Any] | None = None
        self._refused: str | None = None

    @property
    def ready(self) -> bool:
        """Whether an answer needs no loading first. True also for a model that is refused."""
        return self._loaded is not None or self._refused is not None

    def questions(self, texts: Sequence[str]) -> list[list[float]]:
        """Vectors to search with."""
        return self._encode("query: ", texts, pieces=1)

    def texts(self, texts: Sequence[str]) -> list[list[float]]:
        """Vectors to store."""
        return self._encode("passage: ", texts, pieces=_MOST_PIECES)

    def _load(self) -> tuple[Any, Any]:
        if self._loaded is not None:
            return self._loaded
        with self._lock:
            if self._refused is not None:
                raise WrongProcessorError(self._refused)
            if self._loaded is None:
                loaded = _open_files()
                if self._checked:
                    self._refuse_other_numbers(loaded)
                self._loaded = loaded
                _log.info("many-language search model loaded key={key}", key=self.key)
            return self._loaded

    def _refuse_other_numbers(self, loaded: tuple[Any, Any]) -> None:
        apart = _apart(_run(loaded, "passage: ", _CHECK_TEXTS, pieces=1))
        if apart <= SAME_WITHIN:
            return
        self._refused = (
            "this processor computes other numbers with the many-language search model than the "
            f"ones stored ({apart:.3f} apart)"
        )
        _log.warning("memories go on with the English search model: {why}", why=self._refused)
        raise WrongProcessorError(self._refused)

    def _encode(self, prefix: str, texts: Sequence[str], *, pieces: int) -> list[list[float]]:
        return _run(self._load(), prefix, texts, pieces=pieces) if texts else []


def _open_files() -> tuple[Any, Any]:
    """The tokenizer and the model, from checked files."""
    import onnxruntime
    from tokenizers import Tokenizer  # type: ignore[import-untyped]

    tokenizer = Tokenizer.from_file(str(_file(_TOKENIZER_FILE, download=False)))
    tokenizer.no_truncation()
    tokenizer.no_padding()
    options = onnxruntime.SessionOptions()
    # One thread, as it was measured: the app's own work goes on beside it.
    options.intra_op_num_threads = 1
    session = onnxruntime.InferenceSession(
        str(_file(_MODEL_FILE, download=False)), options, providers=["CPUExecutionProvider"]
    )
    return tokenizer, session


def _run(
    loaded: tuple[Any, Any], prefix: str, texts: Sequence[str], *, pieces: int
) -> list[list[float]]:
    import numpy as np

    tokenizer, session = loaded
    wanted = [one.name for one in session.get_inputs()]
    vectors: list[list[float]] = []
    # One at a time: nothing is padded, so a text has the same vector in any company.
    for text in texts:
        total = np.zeros(DIMENSION)
        for piece in _pieces(tokenizer, prefix, text)[:pieces]:
            ids = np.array([piece], dtype=np.int64)
            inputs = {
                "input_ids": ids,
                "attention_mask": np.ones_like(ids),
                "token_type_ids": np.zeros_like(ids),
            }
            hidden = session.run(None, {name: inputs[name] for name in wanted})[0][0]
            mean = hidden.mean(axis=0)
            total += mean / np.linalg.norm(mean)
        vectors.append([float(x) for x in total / np.linalg.norm(total)])
    return vectors


def _pieces(tokenizer: Any, prefix: str, text: str) -> list[list[int]]:  # noqa: ANN401 - no stubs
    """The token ids of ``text``, in pieces the model can read, each opened by ``prefix``."""
    ids: list[int] = tokenizer.encode(prefix + text).ids
    if len(ids) <= _LONGEST:
        return [ids]
    opening: list[int] = tokenizer.encode(prefix.strip(), add_special_tokens=False).ids
    start, end = ids[0], ids[-1]
    body = ids[1 + len(opening) : -1]
    size = _LONGEST - 2 - len(opening)
    return [[start, *opening, *body[at : at + size], end] for at in range(0, len(body), size)]


@cache
def shared_model() -> ManyLanguagesModel:
    """The one instance of this process."""
    return ManyLanguagesModel()


def _apart(vectors: Sequence[Sequence[float]], kept_file: Path = _CHECK_FILE) -> float:
    """The largest cosine distance between these vectors and the kept ones."""
    import numpy as np

    kept = [
        np.frombuffer(base64.b64decode(one), dtype="<f2").astype(np.float64)
        for one in json.loads(kept_file.read_text(encoding="utf-8"))["vectors"]
    ]
    return max(
        1.0 - float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))
        for a, b in zip(vectors, kept, strict=True)
    )


def _main(arguments: Sequence[str]) -> int:
    import numpy as np

    fetch()
    sys.stdout.write(f"{_REPO} is here and is the right file.\n")
    if "--check" not in arguments:
        return 0
    vectors = ManyLanguagesModel(checked=False).texts(_CHECK_TEXTS)
    if "--print" in arguments:
        packed = [base64.b64encode(np.array(v, dtype="<f2").tobytes()).decode() for v in vectors]
        sys.stdout.write(f"CHECKFILE {json.dumps({'key': MODEL_KEY, 'vectors': packed})}\n")
    # Another machine's numbers, for CI: its runner is not the server, but must not change either.
    against = "--against" in arguments
    kept_file = Path(arguments[arguments.index("--against") + 1]) if against else _CHECK_FILE
    apart = _apart(vectors, kept_file)
    fits = apart <= SAME_WITHIN
    if against:
        said = f"This machine {'matches' if fits else 'does NOT match'} {kept_file.name}"
    else:
        said = f"This machine {'can' if fits else 'can NOT'} use it"
    sys.stdout.write(
        f"{said}: its numbers are at most {apart:.5f} from the kept ones, and {SAME_WITHIN} is "
        "allowed.\n"
    )
    return 0 if fits else 1


if __name__ == "__main__":  # pragma: no cover - run by an operator and by CI
    raise SystemExit(_main(sys.argv[1:]))
