"""Skill eval scenarios, `evals/<skill>/<scenario>.yaml` (SP4 spec decision 11)."""

from pydantic import BaseModel, ConfigDict, Field, field_validator

# an event type, or a type with fields its event must carry: `{type: step.end, by: session}`
JournalMatch = str | dict[str, str | int | bool]


class _Eval(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SetupStep(_Eval):
    """One `kengash` command run before the conductor starts."""

    args: list[str]
    stdin: str = ""
    save: str | None = None  # keep the first 8-hex word it prints as {save}


class RecordsExpect(_Eval):
    """What every plan (or ticket) in the store must look like, and how many there are."""

    count: int | None = None
    min: int | None = None
    fields: dict[str, str] = Field(default_factory=dict)  # dotted keys, e.g. review.round


class Expect(_Eval):
    journal: list[JournalMatch] = Field(default_factory=list)  # events that must appear
    absent: list[JournalMatch] = Field(default_factory=list)  # events that must not
    plans: RecordsExpect | None = None
    tickets: RecordsExpect | None = None
    memory: list[str] = Field(default_factory=list)  # text MEMORY.md must hold
    decisions: list[str] = Field(default_factory=list)
    reply: list[str] = Field(default_factory=list)  # text the last reply must hold
    clean: bool = False  # the conductor leaves the repo's files alone
    ui: bool = False  # the sandbox store's UI server is running at the end

    @field_validator("journal", "absent")
    @classmethod
    def _typed(cls, matches: list[JournalMatch]) -> list[JournalMatch]:
        for match in matches:
            if isinstance(match, dict) and not isinstance(match.get("type"), str):
                raise ValueError(f"a journal field match needs a type: {match}")
        return matches


class EvalScenario(_Eval):
    skill: str
    description: str = ""
    notes: str = ""  # e.g. how the scenario failed without the skill
    files: dict[str, str] = Field(default_factory=dict)
    settings: str = ""
    setup: list[SetupStep] = Field(default_factory=list)
    turns: list[str] = Field(min_length=1)
    expect: Expect
    timeout_s: int = Field(900, ge=1)
