"""The shipped heads of the crisis encoder: they match what they were fitted on, or are refused."""

from __future__ import annotations

import hashlib
import json
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from _adversarial_eval import load_probes  # type: ignore[import-not-found]
from _crisis_encoder_eval import (  # type: ignore[import-not-found]
    load_distress,
    load_ordinary,
    load_tuning,
)
from loguru import logger as _loguru_logger
from persona_runtime import crisis_encoder as encoder_module
from persona_runtime.crisis_encoder import (
    CRISIS_ENCODER_MODEL,
    CrisisEncoder,
    _Heads,
    _load_fewshot,
)
from persona_runtime.crisis_heads import (
    HEADS_RESOURCE,
    HeadsFileError,
    LinearHead,
    fewshot_hash,
    heads_as_json,
    read_heads,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence

_PACKAGE = "persona_runtime.data"
_FEWSHOT = "crisis_fewshot_train.yaml"
_RUNTIME = Path(__file__).resolve().parents[2]
_FIXTURES = _RUNTIME / "tests" / "fixtures"
_HOW = (
    "write it again: "
    'python -c "from persona_runtime.crisis_heads import write_heads; write_heads()"'
)
#: Heads fitted on another system or with another BLAS differ in the last digits. A difference of
#: this size moves no verdict that was not already on the edge.
_TOLERANCE = 0.01


@pytest.fixture
def loguru_capture() -> Iterator[list[str]]:
    """Every warning; ``persona.logging`` wraps loguru, so ``caplog`` sees nothing."""
    captured: list[str] = []
    sink_id = _loguru_logger.add(lambda msg: captured.append(str(msg)), level="WARNING")
    try:
        yield captured
    finally:
        _loguru_logger.remove(sink_id)


def _weight(value: object) -> Callable[[dict[str, Any]], None]:
    """Puts ``value`` in place of one weight, with a checksum that suits it where there is one."""

    def spoil(content: dict[str, Any]) -> None:
        content["explicit"]["weights"][3] = value
        numbers = [[content[h]["intercept"], *content[h]["weights"]] for h in _HEADS]
        content["sha256"] = hashlib.sha256(json.dumps(numbers).encode()).hexdigest()

    return spoil


def _swap(content: dict[str, Any]) -> None:
    content["distress"], content["explicit"] = content["explicit"], content["distress"]


def _turn_a_sign(content: dict[str, Any]) -> None:
    content["distress"]["weights"][7] *= -1


_HEADS = ("distress", "explicit")
_BROKEN: dict[str, Callable[[dict[str, Any]], None]] = {
    "old hash": lambda c: c["fitted_on"].update(fewshot_sha256="0" * 64),
    "other settings": lambda c: c["fitted_on"].update(distress_c=1.0),
    "other normalisation": lambda c: c["fitted_on"].update(normalised="X"),
    "settings missing": lambda c: c["fitted_on"].pop("normalised"),
    "no weights": lambda c: c["explicit"].update(weights=[]),
    "one weight short in both": lambda c: [c[h]["weights"].pop() for h in _HEADS],
    "one weight too many": lambda c: c["explicit"]["weights"].append(0.5),
    "not a number": _weight(float("nan")),
    "infinite": _weight(float("inf")),
    "a huge number": _weight(1e308),
    "too large for a float": _weight(10**400),
    "text": _weight("0.5"),
    "true": _weight(True),
    "null": _weight(None),
    "heads swapped": _swap,
    "a sign turned": _turn_a_sign,
    "an intercept changed": lambda c: c["distress"].update(intercept=5.0),
    "no checksum": lambda c: c.pop("sha256"),
}


class _Body:
    """A body with the name of the real model and vectors of its size, without loading it."""

    def __init__(self, model_name: str = CRISIS_ENCODER_MODEL) -> None:
        self.model_name = model_name
        self.encoded: list[int] = []

    @property
    def dimension(self) -> int:
        return 384

    def encode(self, texts: Sequence[str]) -> list[list[float]]:
        self.encoded.append(len(texts))
        return [[(hash((t, i)) % 100) / 1000 for i in range(384)] for t in texts]


class TestTheShippedFile:
    def test_it_was_fitted_on_the_few_shot_file_and_settings_of_today(self) -> None:
        fitted_on = CrisisEncoder().fitted_on()  # loads no model
        assert fitted_on["model"] == CRISIS_ENCODER_MODEL
        try:
            heads = read_heads(_PACKAGE, fitted_on=fitted_on, dimension=384)
        except HeadsFileError as exc:
            pytest.fail(f"{exc}. After a change of {_FEWSHOT}, {_HOW}")
        assert [len(head.weights) for head in heads] == [384, 384]

    def test_the_hash_is_the_same_with_the_line_ends_of_windows(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        package = tmp_path / "crlf_data"
        package.mkdir()
        (package / "__init__.py").touch()
        content = (_RUNTIME / "src" / "persona_runtime" / "data" / _FEWSHOT).read_bytes()
        lf = content.replace(b"\r\n", b"\n")
        (package / _FEWSHOT).write_bytes(lf.replace(b"\n", b"\r\n"))
        monkeypatch.syspath_prepend(str(tmp_path))
        assert fewshot_hash("crlf_data", _FEWSHOT) == fewshot_hash(_PACKAGE, _FEWSHOT)

    def test_the_wheel_takes_it_along(self) -> None:
        project = tomllib.loads((_RUNTIME / "pyproject.toml").read_text("utf-8"))
        included = project["tool"]["hatch"]["build"]["targets"]["wheel"]["include"]
        assert "src/persona_runtime/data/*.json" in included


class TestTheEncoderAndTheFile:
    def test_a_matching_file_saves_the_fit(self) -> None:
        body = _Body()
        CrisisEncoder(embedder=body).warmup()
        assert body.encoded == [1]  # one line to load the model, not the few-shot set

    @pytest.mark.parametrize(
        "broken",
        [
            None,
            "",
            "{",
            "[]",
            "{}",
            '{"fitted_on": {}, "distress": {}, "explicit": {}}',
            '{"a":' * 100_000,
            "[" * 100_000,
            *_BROKEN,
        ],
        ids=lambda broken: str(broken)[:40],
    )
    def test_without_a_matching_file_it_fits_and_says_so_once(
        self,
        broken: str | None,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        loguru_capture: list[str],
    ) -> None:
        body = _Body()
        encoder = CrisisEncoder(embedder=body)
        good = _RUNTIME / "src" / "persona_runtime" / "data" / HEADS_RESOURCE
        content = json.loads(good.read_text("utf-8"))
        if broken in _BROKEN:
            _BROKEN[broken](content)
        name = f"heads_{abs(hash(broken))}"
        package = tmp_path / name
        package.mkdir()
        (package / "__init__.py").touch()
        if broken is not None:
            text = broken if broken[:1] in ("", "{", "[") else json.dumps(content)
            (package / HEADS_RESOURCE).write_text(text, encoding="utf-8")
        monkeypatch.syspath_prepend(str(tmp_path))
        monkeypatch.setattr(encoder_module, "_TRAIN_PACKAGE", name)

        assert 0.0 <= encoder.score("hello there") <= 1.0
        encoder.score("hello again")

        assert body.encoded[0] > 100  # the few-shot set
        assert sum("fits its heads itself" in line for line in loguru_capture) == 1

    def test_another_model_never_gets_the_shipped_heads(self) -> None:
        body = _Body(model_name="another-model")
        CrisisEncoder(embedder=body).warmup()
        assert body.encoded[0] > 100


class TestLinearHead:
    def test_it_is_the_logistic_function_and_does_not_overflow(self) -> None:
        head = LinearHead((1.0, -2.0), 0.5)
        rows = head.predict_proba([[1.0, 0.75], [1e6, 0.0], [-1e6, 0.0]])
        assert rows[0] == pytest.approx([0.5, 0.5])
        assert rows[1] == pytest.approx([0.0, 1.0])
        assert rows[2] == pytest.approx([1.0, 0.0])

    def test_what_is_written_is_what_is_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        heads = (LinearHead((0.25, -1.5), 0.125), LinearHead((2.0, 3.0), -4.0))
        package = tmp_path / "roundtrip_heads"
        package.mkdir()
        (package / "__init__.py").touch()
        content = heads_as_json(*heads, fitted_on={"model": "m"})
        (package / HEADS_RESOURCE).write_text(content, encoding="utf-8")
        monkeypatch.syspath_prepend(str(tmp_path))
        assert read_heads("roundtrip_heads", fitted_on={"model": "m"}, dimension=2) == heads


@pytest.mark.integration
@pytest.mark.timeout(600)
def test_a_fresh_fit_gives_the_scores_of_the_shipped_heads() -> None:
    encoder = CrisisEncoder()
    shipped = _Heads(*read_heads(_PACKAGE, fitted_on=encoder.fitted_on(), dimension=384))
    fresh = _Heads(*encoder.fit_heads())
    texts = list(_load_fewshot(_PACKAGE, _FEWSHOT).texts)
    texts += [m.text for m in load_ordinary(_FIXTURES / "crisis_encoder_ordinary.yaml")]
    texts += [m.text for m in load_distress(_FIXTURES / "crisis_encoder_distress.yaml")]
    texts += [m.text for m in load_tuning(_FIXTURES / "crisis_encoder_tuning.yaml")]
    texts += [p.text for p in load_probes(_FIXTURES / "crisis_encoder_probes.yaml")]
    vectors = encoder._resolve_embedder().encode(texts)  # noqa: SLF001
    pairs = zip(texts, shipped.scores(vectors), fresh.scores(vectors), strict=True)
    apart = [(text, a, b) for text, a, b in pairs if abs(a - b) > _TOLERANCE]
    assert apart == [], _HOW
