"""Experiment files: a YAML experiment and a JSONL dataset, validated, rendered, started as a run.

Prompts are rendered once, here, and stored with the run (one request body per item and variant), so
a running experiment never depends on files that may change under it.
"""

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any
from uuid import UUID

import jinja2
import psycopg
import yaml
from psycopg.types.json import Jsonb
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    ValidationError,
    field_validator,
)

from verdict.runs import create_run

VariantName = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_-]*$")]


class ExperimentError(Exception):
    """An experiment file, dataset or prompt template that cannot be used."""


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    temperature: float = Field(default=1.0, ge=0, le=2)
    max_tokens: int = Field(gt=0)  # required: a call's worst-case cost depends on it (budgets, M2)

    @field_validator("temperature")
    @classmethod
    def _no_negative_zero(cls, value: float) -> float:
        # `ge=0` accepts -0.0, but jsonb has no negative zero: it would come back as 0.0 and the
        # cache key computed before storing would not match the one computed after (SPEC 4.1).
        return value + 0.0  # -0.0 + 0.0 == 0.0


class Variant(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    model: str = Field(min_length=1)
    params: Params
    prompt: Path  # a Jinja2 template, relative to the experiment file


class Budget(BaseModel):
    """Limits for the whole run (SPEC §6). Either may be left out; both apply when both are set."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_usd: Decimal | None = Field(default=None, gt=0)
    max_calls: int | None = Field(default=None, gt=0)


class Experiment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    seed: int
    dataset: Path  # JSONL, relative to the experiment file
    samples_per_item: int = Field(default=1, ge=1)
    variants: dict[VariantName, Variant] = Field(min_length=2)
    budget: Budget = Field(default_factory=Budget)


class Item(BaseModel):
    """One line of the dataset."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    input: str = Field(min_length=1)
    expected: JsonValue = None
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


Body = dict[str, Any]


@dataclass(frozen=True)
class LoadedExperiment:
    experiment: Experiment
    items: tuple[Item, ...]
    dataset_sha256: str
    requests: dict[tuple[int, str], Body]  # (item_index, variant) -> request body


def load_experiment(path: Path) -> LoadedExperiment:
    """Read and validate an experiment, its dataset and its templates; render every request."""
    experiment = _validated(Experiment, _read_yaml(path), source=path)
    base = path.parent

    dataset_path = base / experiment.dataset
    raw = _read_bytes(dataset_path)
    items = _parse_dataset(raw, source=dataset_path)

    requests = {}
    for name, variant in experiment.variants.items():
        template_path = base / variant.prompt
        template = _template(_read_bytes(template_path).decode(), source=template_path)
        for index, item in enumerate(items):
            requests[index, name] = _render(variant, template, item, where=f"item {index}, {name}")

    _check_storable(experiment.model_dump(mode="json"), where=str(path))
    for (index, name), body in requests.items():
        _check_storable(body, where=f"item {index}, {name}")

    return LoadedExperiment(
        experiment=experiment,
        items=items,
        dataset_sha256=hashlib.sha256(raw).hexdigest(),
        requests=requests,
    )


async def start_run(conn: psycopg.AsyncConnection, loaded: LoadedExperiment) -> UUID:
    """Create the run, its tasks and its request bodies in one transaction; return the run id.

    Every model must have a price (SPEC §6.1): calls are costed even without a money limit.
    """
    experiment = loaded.experiment
    models = sorted({variant.model for variant in experiment.variants.values()})
    cur = await conn.execute(
        "select m from unnest(%s::text[]) m"
        " where not exists (select from prices p where p.model = m and p.effective_from <= now())",
        (models,),
    )
    unpriced = [model for (model,) in await cur.fetchall()]
    if unpriced:
        raise ExperimentError(f"no price for model(s): {', '.join(unpriced)}")

    async with conn.transaction():
        run_id = await create_run(
            conn,
            name=experiment.name,
            seed=experiment.seed,
            n_items=len(loaded.items),
            variants=list(experiment.variants),
            samples_per_item=experiment.samples_per_item,
        )
        await conn.execute(
            "update runs set experiment = %s, dataset_sha256 = %s, budget_usd = %s, max_calls = %s"
            " where id = %s",
            (
                Jsonb(experiment.model_dump(mode="json")),
                loaded.dataset_sha256,
                experiment.budget.max_usd,
                experiment.budget.max_calls,
                run_id,
            ),
        )
        cur = conn.cursor()
        await cur.executemany(
            "insert into requests (run_id, item_index, variant, body) values (%s, %s, %s, %s)",
            [
                (run_id, index, variant, Jsonb(body))
                for (index, variant), body in loaded.requests.items()
            ],
        )
    return run_id


def _check_storable(value: object, *, where: str) -> None:
    """Postgres `text` and `jsonb` reject the NUL character: fail here with a clear message."""
    if isinstance(value, str) and "\x00" in value:
        raise ExperimentError(f"{where}: NUL character (\\u0000) is not allowed")
    if isinstance(value, dict):
        for key, item in value.items():
            _check_storable(key, where=where)
            _check_storable(item, where=where)
    if isinstance(value, list):
        for item in value:
            _check_storable(item, where=where)


def _read_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise ExperimentError(f"{path}: {exc.strerror}") from exc


def _read_yaml(path: Path) -> object:
    try:
        return yaml.safe_load(_read_bytes(path))
    except yaml.YAMLError as exc:
        raise ExperimentError(f"{path}: invalid YAML: {exc}") from exc


def _validated[M: BaseModel](model: type[M], data: object, *, source: str | Path) -> M:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise ExperimentError(f"{source}: {exc}") from exc


def _parse_dataset(raw: bytes, *, source: Path) -> tuple[Item, ...]:
    """One item per line; the item index is the 0-based line number, so blank lines are errors."""
    items = []
    for number, line in enumerate(raw.decode().splitlines(), start=1):
        where = f"{source}:{number}"
        if not line.strip():
            raise ExperimentError(f"{where}: blank line")
        try:
            data = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ExperimentError(f"{where}: invalid JSON: {exc.msg}") from exc
        items.append(_validated(Item, data, source=where))
    if not items:
        raise ExperimentError(f"{source}: empty dataset")
    return tuple(items)


# StrictUndefined: a typo like `{{ inptu }}` fails at load time instead of rendering as "".
_JINJA = jinja2.Environment(undefined=jinja2.StrictUndefined, autoescape=False)


def _template(text: str, *, source: Path) -> jinja2.Template:
    try:
        return _JINJA.from_string(text)
    except jinja2.TemplateSyntaxError as exc:
        raise ExperimentError(f"{source}:{exc.lineno}: {exc.message}") from exc


def _render(variant: Variant, template: jinja2.Template, item: Item, *, where: str) -> Body:
    # The template sees the input and the metadata, never the expected answer.
    try:
        content = template.render(input=item.input, metadata=item.metadata).strip()
    except jinja2.UndefinedError as exc:
        raise ExperimentError(f"{where}: {exc.message}") from exc
    if not content:
        raise ExperimentError(f"{where}: the prompt renders empty")
    return {
        "model": variant.model,
        "messages": [{"role": "user", "content": content}],
        **variant.params.model_dump(),
    }
