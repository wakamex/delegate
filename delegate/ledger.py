"""The append-only ledger: one JSON event per line, folded into task records."""

import fcntl
import json
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

SCHEMA = "delegate-event-1"
# release: a read-only task whose job ended gives up its reservations before the lead closes it.
TASK_EVENTS = ("open", "started", "close", "verdict", "amend", "release")
# The fields of a close an amend may correct, by path; an outcome is changed by an overturn or verdict.
AMENDABLE = (
    "cost.actor",
    "cost.lead",
    "cost.brief",
    "minutes.run",
    "aop_runs",
    "commits",
    "report",
    "score.value",
    "score.reason",
)
# drop is read from earlier ledgers as a suspension in its kind; epoch marks a detected change in an actor; actors
# records who each actor name meant in tasks opened before opens recorded it themselves.
OTHER_EVENTS = ("overturn", "suspend", "resume", "drop", "epoch", "actors")
OUTCOMES = ("held", "steered", "corrected", "aborted", "awaiting")
FINAL = ("held", "steered", "corrected")
REAPED = "no started event within the lease"


class LedgerError(Exception):
    """A ledger line that is not a valid event, or an event that does not fit its task."""


def parse_time(value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        raise LedgerError(f"time without an offset: {value}")
    return moment


@dataclass
class Task:
    id: str
    kind: str
    cls: str
    actor: str
    reason: str
    opened: datetime
    open: dict
    started: dict | None = None
    close: dict | None = None
    verdict: dict | None = None
    overturned: bool = False
    overturn_defect: str | None = None
    redo_cost: float = 0.0
    amended: set = field(default_factory=set)  # the paths of the close that amends changed
    released: bool = False  # its reservations were given up when its job ended; a later start takes them again

    @property
    def outcome(self) -> str | None:
        """The latest judgement: an overturn, then a verdict, then the close."""
        if self.overturned:
            return "corrected"
        if self.verdict:
            return self.verdict["outcome"]
        return self.close["outcome"] if self.close else None

    @property
    def final(self) -> bool:
        return self.outcome in FINAL

    @property
    def stood(self) -> bool | None:
        """Whether the result stood, once judged: held or steered against corrected or overturned."""
        if not self.final:
            return None
        return self.outcome in ("held", "steered")

    @property
    def integrity(self) -> bool:
        """Whether the result was found to have an integrity defect, in review or later."""
        return self.overturn_defect == "integrity" or self.defect == "integrity"

    @property
    def closed_at(self) -> datetime | None:
        """When the task ended: a close that replaced a reap ended at the reap."""
        if not self.close:
            return None
        return parse_time(self.close.get("ended") or self.close["at"])

    @property
    def reaped(self) -> bool:
        """Closed by reap for a missing started event, a close the actor's own close may still replace."""
        return bool(self.close) and self.close.get("outcome") == "aborted" and self.close.get("reason") == REAPED

    @property
    def holding(self) -> bool:
        """Whether its reservations are still held."""
        return self.close is None and not self.released

    @property
    def defect(self) -> str | None:
        if self.overturned:
            return self.overturn_defect or "overturned"
        record = self.verdict if self.verdict and self.verdict.get("outcome") == "corrected" else self.close
        return (record or {}).get("defect")

    @property
    def score(self) -> float | None:
        if self.overturned:
            return 0.0
        for record in (self.verdict, self.close):
            if record and record.get("score") is not None:
                return float(record["score"]["value"])
        return None

    @property
    def yield_(self) -> float | None:
        if self.overturned:
            return 0.0
        for record in (self.verdict, self.close):
            if record and record.get("yield") is not None:
                return float(record["yield"])
        return None

    def cost(self, part: str) -> float | None:
        """The recorded actor or lead cost, or None where unknown. An executor's task that never started and has
        no aop run ran nothing, so its actor cost is nothing; the lead's own task can spend turns without a run."""
        value = ((self.close or {}).get("cost") or {}).get(part)
        if value is None and part == "actor" and self.never_ran:
            return 0.0
        return None if value is None else float(value)

    @property
    def never_ran(self) -> bool:
        return bool(self.close) and self.actor != "lead" and self.started is None and not self.close.get("aop_runs")


@dataclass
class State:
    events: list[dict] = field(default_factory=list)
    tasks: dict[str, Task] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)
    actors: dict[str, dict] = field(default_factory=dict)  # name -> {agent, model, effort}, from actors events


def fold(events: list[dict]) -> State:
    """Task records from events in ledger order."""
    state = State(events=events)
    for number, event in enumerate(events, 1):
        kind = event.get("event")
        if event.get("schema") != SCHEMA or kind not in TASK_EVENTS + OTHER_EVENTS or "at" not in event:
            raise LedgerError(f"line {number} is not a {SCHEMA} event")
        at = parse_time(event["at"])
        if kind == "open":
            if event["task"] in state.tasks:
                raise LedgerError(f"line {number} opens {event['task']} twice")
            state.tasks[event["task"]] = Task(
                event["task"], event["kind"], event["class"], event["actor"], event["reason"], at, event
            )
            state.order.append(event["task"])
            continue
        if kind == "overturn":
            root = state.tasks.get(event["root"])
            if root is None:
                raise LedgerError(f"line {number} overturns unknown task {event['root']}")
            root.overturned = True
            root.overturn_defect = event.get("defect") or root.overturn_defect
            root.redo_cost += float(event.get("redo_cost") or 0)
            continue
        if kind == "actors":
            state.actors.update(event.get("actors") or {})
            continue
        if kind in OTHER_EVENTS:
            continue
        task = state.tasks.get(event.get("task"))
        if task is None:
            raise LedgerError(f"line {number} names unknown task {event.get('task')}")
        if kind == "started":
            # A resume starts another unit of the same task: its units add to those started before.
            if task.started:
                units = [*(task.started.get("units") or []), *(event.get("units") or [])]
                event = {**task.started, **event, "units": units}
            task.started = event
            task.released = False
        elif kind == "release":
            task.released = True
        elif kind == "close":
            task.close = event
        elif kind == "verdict":
            task.verdict = event
        elif kind == "amend":
            if task.close is None:
                raise LedgerError(f"line {number} amends {task.id}, which is not closed")
            task.close = amended(task.close, event.get("changes") or {}, number)
            task.amended |= set(event.get("changes") or {})
    return state


def amended(close: dict, changes: dict, number: int) -> dict:
    """A copy of CLOSE with each changed field set to its new value."""
    close = dict(close)
    for path, change in changes.items():
        if path not in AMENDABLE:
            raise LedgerError(f"line {number} amends {path}, which an amend cannot change")
        head, _, leaf = path.partition(".")
        if leaf:
            close[head] = {**(close.get(head) or {}), leaf: change["new"]}
        else:
            close[head] = change["new"]
    return close


class Ledger:
    """A ledger file. Use `locked()` to read and append atomically."""

    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a+") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            stream.seek(0)
            events = []
            for number, line in enumerate(stream, 1):
                if line.strip():
                    try:
                        events.append(json.loads(line))
                    except json.JSONDecodeError as exc:
                        raise LedgerError(f"{self.path} line {number} is not JSON: {exc}") from exc
            yield Session(stream, events)

    def read(self) -> State:
        with self.locked() as session:
            return session.state


class Session:
    """The ledger's events under the lock, with appends folded in as they are written."""

    def __init__(self, stream, events: list[dict]):
        self.stream = stream
        self.state = fold(events)

    def append(self, event: dict) -> dict:
        event = {"schema": SCHEMA, **event}
        self.state = fold([*self.state.events, event])
        self.stream.write(json.dumps(event, sort_keys=True) + "\n")
        self.stream.flush()
        return event
