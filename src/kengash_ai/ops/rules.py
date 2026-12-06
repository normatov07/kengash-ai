"""Rules (SP24 spec §5): a skill body split into single instructions, one found by a phrase,
one removed. Pure text: a rule is a list item with its continuation lines, a table body row,
or a sentence of a prose paragraph. Frontmatter, headings, fenced code and tables' header rows
hold none."""

import re
from dataclasses import dataclass

from kengash_ai.model import UserError

_ITEM = re.compile(r"^(\s*)(\d+\.|[-*])\s+")
_SENTENCE_GAP = re.compile(r"(?<=[.!?])\s+(?=[A-Z`*\"(])")
_BOLD_ONLY = re.compile(r"^(\*\*[^*]+\*\*|__[^_]+__):?$")
_RULE_LINE = re.compile(r"^(-{3,}|\*{3,}|_{3,})$")
_SEPARATOR = re.compile(r"^\|?[\s:|-]+\|?$")


@dataclass(frozen=True)
class Rule:
    start: int  # 0-based line index into the body
    end: int  # exclusive
    text: str
    depth: int
    parent: int | None  # index of the enclosing list item's rule


@dataclass
class _Draft:
    kind: str  # item, row or sentence
    start: int
    end: int
    depth: int
    parent: int | None
    indent: int = 0
    lines: list[str] | None = None
    text: str = ""
    para: tuple[int, int, int, int] | None = None  # paragraph first line, last line, char lo, hi


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip())


def _norm(text: str) -> str:
    return " ".join(text.split())


def _heading(stripped: str) -> bool:
    return bool(
        re.match(r"#{1,6}(\s|$)", stripped)
        or _BOLD_ONLY.match(stripped)
        or _RULE_LINE.match(stripped)
    )


def _parse(body: str) -> list[_Draft]:
    lines = body.split("\n")
    out: list[_Draft] = []
    stack: list[int] = []  # indexes into out of the open list items
    para: list[int] = []  # line indexes of the open prose paragraph
    fence = ""
    table = False  # the previous top-level line was a table row

    def flush() -> None:
        if not para:
            return
        first, last = para[0], para[-1]
        text = "\n".join(lines[first : last + 1])
        gaps = list(_SENTENCE_GAP.finditer(text))
        edges = [0, *[x for g in gaps for x in (g.start(), g.end())], len(text)]
        for lo, hi in zip(edges[0::2], edges[1::2], strict=True):
            out.append(
                _Draft(
                    "sentence",
                    first + text[:lo].count("\n"),
                    first + text[:hi].count("\n") + 1,
                    0,
                    None,
                    text=_norm(text[lo:hi]),
                    para=(first, last, lo, hi),
                )
            )
        para.clear()

    i = 0
    if lines and lines[0].strip() == "---":
        i = next((j + 1 for j in range(1, len(lines)) if lines[j].strip() == "---"), len(lines))
    for n in range(i, len(lines)):
        line = lines[n]
        stripped = line.strip()
        if fence:
            if stripped.startswith(fence):
                fence = ""
            for k in stack:
                out[k].end = n + 1
            if stack:
                out[stack[-1]].lines.append(stripped)  # type: ignore[union-attr]
            continue
        if not stripped:
            flush()
            table = False
            continue
        pad = _indent(line)
        item = _ITEM.match(line)
        while stack and out[stack[-1]].indent >= pad:
            stack.pop()
        if item and (stack or not _heading(stripped)):
            flush()
            table = False
            draft = _Draft(
                "item", n, n + 1, len(stack), stack[-1] if stack else None, pad, [stripped]
            )
            out.append(draft)
            stack.append(len(out) - 1)
            for k in stack[:-1]:
                out[k].end = n + 1
            continue
        if stripped.startswith(("```", "~~~")):
            fence = stripped[:3]
            if stack:
                out[stack[-1]].lines.append(stripped)  # type: ignore[union-attr]
                for k in stack:
                    out[k].end = n + 1
            else:
                flush()
                table = False
            continue
        if stack:
            out[stack[-1]].lines.append(stripped)  # type: ignore[union-attr]
            for k in stack:
                out[k].end = n + 1
            continue
        if stripped.startswith("|"):
            flush()
            if table and not _SEPARATOR.match(stripped):
                out.append(_Draft("row", n, n + 1, 0, None, text=_norm(stripped)))
            table = True
            continue
        table = False
        if _heading(stripped):
            flush()
            continue
        para.append(n)
    flush()
    for d in out:
        if d.kind == "item":
            d.text = "\n".join(d.lines or [])
    return out


def rules(body: str) -> list[Rule]:
    return [Rule(d.start, d.end, d.text, d.depth, d.parent) for d in _parse(body)]


def find(body: str, phrase: str) -> int:
    """Index of the deepest rule holding `phrase` (whitespace-normalised, case-sensitive)."""
    drafts = _parse(body)
    want = _norm(phrase)
    hits = [i for i, d in enumerate(drafts) if want in _norm(d.text)]
    if not hits:
        raise UserError(f"phrase {phrase!r} is in no rule")

    def ancestors(i: int) -> set[int]:
        found: set[int] = set()
        p = drafts[i].parent
        while p is not None:
            found.add(p)
            p = drafts[p].parent
        return found

    inner = {a for i in hits for a in ancestors(i)}
    best = [i for i in hits if i not in inner]
    if len(best) > 1:
        firsts = "; ".join(drafts[i].text.split("\n")[0] for i in best)
        raise UserError(f"phrase {phrase!r} matches {len(best)} rules: {firsts}")
    return best[0]


def without(body: str, index: int) -> str:
    """`body` with rule `index` removed: a list item with its nested items, a row, or a sentence
    and one joining space."""
    drafts = _parse(body)
    if not 0 <= index < len(drafts):
        raise UserError(f"no rule {index}")
    d = drafts[index]
    lines = body.split("\n")
    if d.kind != "sentence" or d.para is None:
        return "\n".join(lines[: d.start] + lines[d.end :])
    first, last, lo, hi = d.para
    text = "\n".join(lines[first : last + 1])
    gaps = list(_SENTENCE_GAP.finditer(text))
    before = next((g for g in gaps if g.end() == lo), None)
    after = next((g for g in gaps if g.start() == hi), None)
    cut_lo, cut_hi, keep = lo, hi, ""
    if before and after:
        cut_lo, cut_hi = before.start(), after.end()
        keep = (
            after.group()
            if "\n" in after.group() and "\n" not in before.group()
            else before.group()
        )
    elif before:
        cut_lo = before.start()
    elif after:
        cut_hi = after.end()
    new = text[:cut_lo] + keep + text[cut_hi:]
    return "\n".join(lines[:first] + (new.split("\n") if new else []) + lines[last + 1 :])
