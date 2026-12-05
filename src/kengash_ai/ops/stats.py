"""What a run cost and what it bought (SP20 spec §3.4), read from the journal only."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from statistics import median

from kengash_ai import journal
from kengash_ai.model import Event
from kengash_ai.store.paths import StorePaths

IMPLEMENTER = "implementer"
REVIEWER = "code-reviewer"
SESSION = "session"  # `step.end` by a conductor's session (SP23)


@dataclass
class ModelRow:
    """One implementing model: runs, tokens, and how often the next review passed."""

    cli: str
    runs: int = 0
    tokens: int = 0
    reviewed: int = 0
    passed: int = 0
    session: bool = False  # a conductor's session ran it: tokens unmeasured (SP23)


@dataclass
class LeadTime:
    """Merged tickets' claim-to-merge minutes, split by what filled them (SP22 spec §3.1)."""

    tickets: int = 0
    median_min: int = 0
    work_min: int = 0
    gate_min: int = 0
    quota_min: int = 0
    other_min: int = 0
    shares: dict[str, int] = field(default_factory=dict)  # each part's whole percentage

    def __post_init__(self) -> None:
        """Each part as a whole percentage of the total; all 0 when nothing merged."""
        parts = {
            "work": self.work_min,
            "gates": self.gate_min,
            "quota": self.quota_min,
            "other": self.other_min,
        }
        total = sum(parts.values())
        self.shares = {k: round(100 * v / total) if total else 0 for k, v in parts.items()}


@dataclass
class Stats:
    days: int
    minutes: dict[int, int] = field(default_factory=dict)  # workers running → minutes
    merged: int = 0
    first_pass: int = 0
    tokens: int = 0
    models: list[ModelRow] = field(default_factory=list)
    gates: dict[str, int] = field(default_factory=dict)  # cause → how many
    quota_minutes: int = 0  # steps waiting for a subscription limit, added up
    lead: LeadTime = field(default_factory=LeadTime)
    scope: str = ""  # the slug covered, or `all` (SP23)

    @property
    def mean_workers(self) -> float:
        """Workers running at once, averaged over the minutes any was."""
        busy = sum(self.minutes.values())
        return sum(n * m for n, m in self.minutes.items()) / busy if busy else 0.0


def report(project: str | None, days: int) -> Stats:
    """`kengash stats`: `compute` over the user's store."""
    return compute(StorePaths.default(), project, days)


def compute(paths: StorePaths, project: str | None, days: int) -> Stats:
    """The last `days` days of one project, or of every project."""
    since = date.today() - timedelta(days=days - 1)
    events = [e for e in journal.read(paths, since=since) if project in (None, e.project)]
    minutes, quota = _minutes(events)
    found = Stats(days, minutes=minutes, quota_minutes=quota, lead=_lead(events))
    rows: dict[str, ModelRow] = {}
    last: dict[str, ModelRow] = {}  # ticket → the model that last implemented it
    gates: Counter[str] = Counter()
    for event in events:
        extra = event.model_extra or {}
        if event.type == "step.end":
            _count_step(found, rows, last, event, extra)
        elif event.type == "ticket.merged":
            found.merged += 1
            found.first_pass += extra.get("loop") == 1
        elif event.type == "ticket.needs_approval":
            gates[_cause(str(extra.get("reason", "")))] += 1
        elif event.type == "ticket.parked":  # a loop cap Auto mode parked (SP22)
            gates["parked"] += 1
    found.models = sorted(rows.values(), key=lambda row: -row.tokens)
    found.gates = dict(gates.most_common())
    return found


def _count_step(
    found: Stats,
    rows: dict[str, ModelRow],
    last: dict[str, ModelRow],
    event: Event,
    extra: dict[str, object],
) -> None:
    tokens = extra.get("tokens")
    spent = int(tokens.get("in", 0)) + int(tokens.get("out", 0)) if isinstance(tokens, dict) else 0
    session = extra.get("by") == SESSION
    if session:  # a session's tokens are not measured, so they count in no total (SP23)
        spent = 0
    found.tokens += spent
    ticket = event.ticket or ""
    if extra.get("role") == IMPLEMENTER:
        cli = f"{extra.get('provider')}/{extra.get('model')}"
        row = rows.setdefault(f"{cli} session" if session else cli, ModelRow(cli, session=session))
        row.runs += 1
        row.tokens += spent
        last[ticket] = row
    elif extra.get("role") == REVIEWER and ticket in last:
        row = last.pop(ticket)
        row.reviewed += 1
        row.passed += extra.get("verdict") == "pass"


_GATE_OPEN = frozenset({"ticket.needs_approval", "ticket.stalled", "ticket.parked"})
_GATE_CLOSE = frozenset({"ticket.approved", "ticket.moved", "ticket.claimed"})


def _lead(events: list[Event]) -> LeadTime:
    """Per merged ticket, from its first claim (else creation) to its merge: step time, gate
    time (a gate until the ticket's next approval, move or claim), quota time (a wait until
    its resume), and the rest. A wait or gate that never closes adds nothing."""
    claimed: dict[str, datetime] = {}
    created: dict[str, datetime] = {}
    work: defaultdict[str, float] = defaultdict(float)
    gate: defaultdict[str, float] = defaultdict(float)
    quota: defaultdict[str, float] = defaultdict(float)
    gate_open: dict[str, datetime] = {}
    quota_open: dict[tuple[str, object], datetime] = {}
    spans: dict[str, float] = {}
    started: dict[tuple[str, object], datetime] = {}
    for event in events:
        ticket = event.ticket
        if not ticket:
            continue
        extra = event.model_extra or {}
        key = (ticket, extra.get("step"))
        if event.type == "ticket.claimed":
            claimed.setdefault(ticket, event.ts)
        elif event.type == "ticket.created":
            created.setdefault(ticket, event.ts)
        if event.type == "step.start":
            started[key] = event.ts
            quota_open.pop(key, None)  # a wait its worker never closed: it died
        elif event.type == "step.end":
            # the whole step, fix turns and checks included; its quota wait comes off below
            began = started.pop(key, None)
            spent = (event.ts - began).total_seconds() if began else extra.get("duration_s")
            work[ticket] += float(spent or 0)
        elif event.type in _GATE_OPEN:
            gate_open.setdefault(ticket, event.ts)
        elif event.type == "step.quota_wait":
            quota_open[key] = event.ts
        elif event.type == "step.quota_resume":
            opened = quota_open.pop(key, None)
            if opened is not None:
                quota[ticket] += (event.ts - opened).total_seconds()
        elif event.type == "ticket.merged" and (start := claimed.get(ticket, created.get(ticket))):
            spans[ticket] = (event.ts - start).total_seconds()
        if event.type in _GATE_CLOSE and ticket in gate_open:
            gate[ticket] += (event.ts - gate_open.pop(ticket)).total_seconds()
    if not spans:
        return LeadTime()
    seconds = {"work": 0.0, "gate": 0.0, "quota": 0.0, "other": 0.0}
    for ticket, span in spans.items():
        parts = (max(work[ticket] - quota[ticket], 0.0), gate[ticket], quota[ticket])
        seconds["work"] += parts[0]
        seconds["gate"] += parts[1]
        seconds["quota"] += parts[2]
        seconds["other"] += max(span - sum(parts), 0.0)
    return LeadTime(
        tickets=len(spans),
        median_min=round(median(spans.values()) / 60),
        work_min=round(seconds["work"] / 60),
        gate_min=round(seconds["gate"] / 60),
        quota_min=round(seconds["quota"] / 60),
        other_min=round(seconds["other"] / 60),
    )


def _cause(reason: str) -> str:
    """`loop cap`, `token cap`, `blocked`, `conflict`: the kind of gate a reason names."""
    return reason.split(":")[0].split(" in ")[0].strip() or "other"


def _minutes(events: list[Event]) -> tuple[dict[int, int], int]:
    """Minutes spent with each number of steps working, and minutes waiting for a limit. A
    step waiting for a subscription limit does no work, so it does not count as running."""
    opened: dict[tuple[str | None, object], datetime] = {}
    waiting: dict[tuple[str | None, object], datetime] = {}
    edges: list[tuple[datetime, int]] = []
    waited = 0.0
    for event in events:
        key = (event.ticket, (event.model_extra or {}).get("step"))
        if event.type == "step.start":
            opened[key] = event.ts
            waiting.pop(key, None)  # a wait its worker never closed: it died
        elif event.type == "step.end" and key in opened:
            edges += [(opened.pop(key), 1), (event.ts, -1)]
        elif event.type == "step.quota_wait" and key in opened:
            edges += [(opened.pop(key), 1), (event.ts, -1)]
            waiting[key] = event.ts
        elif event.type == "step.quota_resume" and key in waiting:
            began = waiting.pop(key)
            waited += (event.ts - began).total_seconds()
            opened[key] = event.ts
    seconds: Counter[int] = Counter()
    running = 0
    previous: datetime | None = None
    for moment, change in sorted(edges, key=lambda edge: (edge[0], edge[1])):
        if previous is not None and running > 0:
            seconds[running] += int((moment - previous).total_seconds())
        running += change
        previous = moment
    return {count: round(total / 60) for count, total in sorted(seconds.items())}, round(
        waited / 60
    )
