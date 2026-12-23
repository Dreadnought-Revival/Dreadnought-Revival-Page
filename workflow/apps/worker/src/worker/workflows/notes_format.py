"""Pure helpers for the patch-notes pipeline.

Only the standard library here: these helpers run inside the workflow's
deterministic sandbox and in plain pytest on a CI runner, with no SDK imports.

The format follows the server repo's ``dreadnought-patch-notes`` skill
(``.claude/skills/dreadnought-patch-notes``): every commit ends its body with a
``Patch notes:`` block of per-mode, player-worded lines (or ``Patch notes:
none (internal)`` for work players never see), and the notes are built starting
from those blocks. Context lines — a line whose prefix names an operator-side
area like ``Admin panel``, or whose text opens with ``no change for players`` —
are dropped like ``none (internal)``: they explain why nothing is publishable,
they are not changes. Commits without a block (pre-convention) fall back to their
subject, which the model phrases for players.
"""

from __future__ import annotations

import json
import re
from typing import Any

# GitHub never sends more than 20 commits per push payload; the cap is defense in depth.
MAX_COMMITS = 20
MAX_SUBJECT_LEN = 200

# The section order the skill prescribes: game modes first (in the skill's
# order), then the cross-mode section, then the daily contracts progression
# system, then the out-of-match areas, and General. ``All game modes`` sits
# after the modes because a player reads their own mode's section first and
# then the everything-section. Batches carry no known-issues closer: issue
# reporting is the site's link to the server repo's GitHub issue tracker.
KNOWN_SECTION_TITLES = (
    "Team Deathmatch",
    "Team Elimination",
    "Conquest",
    "Onslaught",
    "Ceres Awakens",
    "Proving Grounds",
    "Havoc",
    "Turbo TDM",
    "Escalation",
    "All game modes",
    "Daily contracts",
    "Launcher",
    "Hangar",
    "Market",
    "Tech tree",
    "Social",
    "General",
)
SECTION_ORDER = KNOWN_SECTION_TITLES

_FENCE_RE = re.compile(r"^```[a-zA-Z0-9_-]*\s*|\s*```$")
_PATCH_NOTES_RE = re.compile(r"^patch notes:\s*(.*)$", re.IGNORECASE)
_INTERNAL_BLOCK = "none (internal)"

# Context lines: operator-side information, not player-facing changes
# (2026-11-17's two failed runs: the operator's block carried "All game
# modes: no change for players; sign-in is by account only." and an
# "Admin panel: ..." observation; the model rightly published nothing for
# them, and the coverage gate failed the run demanding the named section).
# Such lines are dropped before the model, like a "none (internal)" commit.
# 2026-12-13: "General: none for players (the balancing test mode ...)" opens
# a context line too — it did not match, the coverage gate demanded a General
# section, the run failed and two real player-facing bullets were lost.
_NO_CHANGE_RE = re.compile(
    r"^no\s+(?:player[-\s]facing\s+|visible\s+)?changes?\b"
    r"|^nothing\s+(?:changed?\s+)?for\s+players\b"
    r"|^none\s+for\s+players\b",
    re.IGNORECASE,
)
OPERATOR_PREFIXES = ("admin panel", "internal")


# ---------------------------------------------------------------------------
# GitHub push payload helpers
# ---------------------------------------------------------------------------


def repo_name(push: dict[str, Any]) -> str:
    repository = push.get("repository") or {}
    if isinstance(repository, dict):
        return str(repository.get("name") or "")
    return ""


def push_ref(push: dict[str, Any]) -> str:
    return str(push.get("ref") or "")


def default_branch_ref(push: dict[str, Any]) -> str | None:
    """The ref a push must target to be the default branch, or None if unknown."""
    repository = push.get("repository") or {}
    if isinstance(repository, dict) and repository.get("default_branch"):
        return f"refs/heads/{repository['default_branch']}"
    return None


def _is_merge_subject(subject: str) -> bool:
    return subject.startswith("Merge ") or subject.startswith("Revert commit ")


def commit_entries(push: dict[str, Any]) -> list[dict[str, str]]:
    """Player-relevant commits of a push payload: [{"sha", "subject", "message"}].

    Merge commits and empty messages are dropped; the full message is kept so the
    ``Patch notes:`` block can be parsed out of it later.
    """
    commits = push.get("commits") or []
    if not isinstance(commits, list):
        return []
    entries: list[dict[str, str]] = []
    for commit in commits:
        if not isinstance(commit, dict):
            continue
        message = str(commit.get("message") or "").strip()
        if not message:
            continue
        subject = message.splitlines()[0].strip()
        if not subject or _is_merge_subject(subject):
            continue
        entries.append(
            {
                "sha": str(commit.get("id") or commit.get("sha") or ""),
                "subject": subject[:MAX_SUBJECT_LEN],
                "message": message,
            }
        )
        if len(entries) >= MAX_COMMITS:
            break
    return entries


def _is_context_line(line: str) -> bool:
    """True when a block line is operator context, not a player-facing change.

    Either the prefix names an operator-side area ("Admin panel: ..."), or
    the change text opens by saying nothing changed for players ("no change
    for players; sign-in is by account only."). A real change that merely
    contains the words mid-sentence stays.
    """
    prefix, sep, text = line.partition(":")
    if sep and prefix.strip():
        if prefix.strip().casefold() in OPERATOR_PREFIXES:
            return True
        return bool(_NO_CHANGE_RE.match(text.strip()))
    return bool(_NO_CHANGE_RE.match(line.strip()))


def patch_note_lines(message: str) -> list[str] | None:
    """The ``Patch notes:`` block of a commit message.

    Returns the block's bullet lines without their leading ``-``, with
    wrapped bullets joined back into one line (commit messages wrap, so a
    bullet may continue on indented follow lines). Block lines are also
    read without their ``-`` bullets: every line that names its mode or
    area before the first colon is a dash-less bullet (2026-11-18's push
    lost its whole block to them being treated as the block's end, a
    silent skip of live player-facing changes). Context lines - ones
    whose prefix names an operator-side area, or whose text opens with "no
    change for players" - are dropped like ``none (internal)``: they explain
    why nothing is publishable, they are not changes. Returns ``[]`` when
    the block says ``none (internal)`` or everything in it is context
    (explicitly internal or context-only: drop the commit), or ``None``
    when the commit has no block (pre-convention commit: fall back to its
    subject).
    """
    if not message:
        return None
    lines = message.splitlines()
    for idx, line in enumerate(lines):
        match = _PATCH_NOTES_RE.match(line.strip())
        if not match:
            continue
        rest = match.group(1).strip()
        if rest.lower() == _INTERNAL_BLOCK:
            return []
        out: list[str] = []
        if rest:
            if rest.startswith("-"):
                rest = rest[1:].strip()
            if rest:
                out.append(rest)
        for follow in lines[idx + 1:]:
            stripped = follow.strip()
            if not stripped:
                break  # blank line: the block is over
            if stripped.startswith("-"):
                bullet = stripped[1:].strip()
                if bullet:
                    out.append(bullet)
                continue
            if follow[:1] in (" ", "\t"):
                if out:
                    # An indented follow line continues the previous bullet:
                    # commit messages wrap, so one bullet can span several lines
                    # (its text must survive whole, not just its first line).
                    out[-1] = f"{out[-1]} {stripped}"
                    continue
                break  # indented prose with no bullet yet: not block content
            # A column-0 line without a "-": block lines are sometimes written
            # dash-less (2026-11-18's push: "Patch notes:\nOnslaught: team 1
            # no longer ..."). A block line names its mode or area before the
            # first colon, so such a line is a dash-less bullet; bare prose
            # with no colon still ends the block.
            lead, colon, _ = stripped.partition(":")
            if colon and lead.strip():
                out.append(stripped)
                continue
            break  # bare prose at column 0: the block is over
        return [line for line in out if not _is_context_line(line)]
    return None


# ---------------------------------------------------------------------------
# Connector-response helpers (the GitHub connector's shapes vary by version)
# ---------------------------------------------------------------------------


def _field(obj: Any, name: str) -> Any:
    if isinstance(obj, dict):
        return obj.get(name)
    return getattr(obj, name, None)


def extract_file_text(result: Any) -> str:
    """Pull file text out of a GitHub `get_file_contents` connector response.

    The MCP connector returns ``[headerText, {"resource": {"uri", "text"}}]``
    (or attribute-based equivalents); tolerate the plain-string and bare
    resource shapes too so a connector update cannot break the pipeline.
    """
    if isinstance(result, str):
        return result
    if isinstance(result, list):
        for item in result[1:] if len(result) > 1 else result:
            text = extract_file_text(item)
            if text:
                return text
        return ""
    resource = _field(result, "resource")
    if resource is not None:
        text = _field(resource, "text")
        if isinstance(text, str):
            return text
    content = _field(result, "content")
    if isinstance(content, str):
        return content
    return ""


def extract_pr_url(result: Any) -> str:
    """Best-effort pull-request URL from a `create_pull_request` response."""
    url = _field(result, "url")
    if isinstance(url, str) and url:
        return url
    if isinstance(result, list):
        for item in result:
            url = extract_pr_url(item)
            if url and url != "created":
                return url
    return "created"


def pr_url_number(url: str) -> int | None:
    """The PR number from a github.com ``.../pull/N`` URL, or None.

    The publish activity returns the PR's ``html_url``; the auto-merge step
    needs the number for the merge API. An unparseable URL means auto-merge is
    skipped, not failed: the PR still exists for the daily ops run.
    """
    match = re.search(r"/pull/(\d+)", url)
    return int(match.group(1)) if match else None


# ---------------------------------------------------------------------------
# LLM batch handling
# ---------------------------------------------------------------------------


def _canonical_title(title: str) -> str:
    """Map a model-written section title onto the skill's canonical spelling."""
    for known in KNOWN_SECTION_TITLES:
        if known.casefold() == title.strip().casefold():
            return known
    return title


def build_prompt(date: str, notes_lines: list[str], subjects: list[str]) -> str:
    """Ask the model for one player-facing batch.

    ``notes_lines`` are the commits' ``Patch notes:`` block lines (already
    player-worded, each prefixed with its game mode or area). ``subjects`` are
    the bare subjects of commits without a block, which the model phrases for
    players itself.
    """
    return (
        "You write player-facing patch notes for Dreadnought Revival, a community "
        "server for the discontinued game Dreadnought (UE4, Steam 835860): "
        "5v5/8v8 sci-fi capital-ship combat with game modes like Team Deathmatch, "
        "Team Elimination, Conquest, Onslaught, Ceres Awakens, Proving Grounds, "
        "Havoc, Turbo TDM and Escalation.\n\n"
        f"Today is {date}. Build one patch-notes batch for players from the "
        "commits below.\n\n"
        "Most commits end with a \"Patch notes:\" block whose lines are already "
        "written for players, each prefixed with the game mode or area it belongs "
        "to (for example \"Conquest: Captured points now show as your team's "
        "territory on the minimap.\"). Those lines are the source of truth: sort "
        "each line into the section its prefix names, stripping the prefix from "
        "the bullet. Every block line's change MUST reach the batch: never drop "
        "a line, and never let a change survive only inside another section's "
        "bullet. You may reword a line for players, but the change itself must "
        "survive, distinctive words and numbers included. Publish each change "
        "ONCE: when several block lines describe the same change (identical or "
        "near-identical wording under different modes' prefixes), write ONE "
        "bullet for it under \"All game modes\", never the same sentence "
        "repeated in each mode's section. Only a genuinely mode-specific "
        "change gets a mode section's bullet. When a line's prefix is not one "
        "of the section titles, do not invent a section for it: put the change "
        "under the section it actually affects. A dropped block line fails "
        "the run. Commits marked "
        "\"Patch notes: none (internal)\" have already been dropped.\n\n"
        "Commits without a block (older style) are given as bare subjects: write "
        "bullets for them in the same style, but only for what players can feel "
        "in the game.\n\n"
        "Rules:\n"
        "- Map each change to the game mode it actually affects, never a mode it "
        "does not touch: the mode a \"Patch notes:\" line names, or the mode the "
        "commit's context makes clear. A change that affects every mode (scoring, "
        "bots, rewards, matchmaker-wide behavior) goes under \"All game modes\"; "
        "chat, squads and social features under \"Social\"; daily contracts "
        "and their payouts under \"Daily contracts\"; launcher, hangar, "
        "market and tech tree under their own sections. When a commit touches two "
        "modes, give each mode its own bullet. If you cannot tell the mode, use "
        "\"General\" rather than guessing.\n"
        "- Group bullets into sections titled exactly one of: "
        + ", ".join(KNOWN_SECTION_TITLES) + ".\n"
        "- Order the sections exactly like that list.\n"
        "- Patch-note style, not prose: one bullet is ONE sentence that says "
        "what changed. Aim for under 20 words, never more than 25.\n"
        "- No multi-sentence explanations, no side details, no lists of "
        "everything a feature can do: keep only what a player must know to "
        "feel the change. \"Matches are 5v5 again.\" is a bullet; \"The custom "
        "game lobby is functional: pick the map, mode, team size and bot "
        "settings, invite friends, switch teams, choose a fleet, and start "
        "the countdown.\" is a blob, not a patch note.\n"
        "- No two bullets may say the same thing, and the same sentence must "
        "never appear in two sections.\n"
        "- A short \"before ...\" contrast inside the same sentence is fine "
        "when players knew the old behavior.\n"
        "- Plain present tense, active voice: \"X now does Y\" or \"X no longer "
        "does Z\".\n"
        "- Bold a map or feature name when it is new or back.\n"
        "- Map names as players know them: Ryugu Haven (Space02), Elysium (Paradise), "
        "Amirani, Juno (Space03), Cronian Rapids (Space04), Thebe (DansMap). "
        "Never the internal path.\n"
        "- Never invent. If a value is our best estimate, say so plainly.\n"
        "- No internals: no commit hashes, file names, offsets, function names or "
        "log lines. Never mention commits or repos.\n"
        "- No \"Known issues\" section and no requests to report: the site links "
        "the server's issue tracker for that.\n"
        "- If nothing is player-facing, return {\"sections\": []}.\n\n"
        "Answer with strict JSON only, no markdown: "
        '{"sections": [{"title": "...", "bullets": ["...", "..."]}]}\n\n'
        "Patch-notes lines from the commits' blocks:\n"
        + ("\n".join(f"- {line}" for line in notes_lines) if notes_lines else "- (none)")
        + "\n\n"
        "Commits without a block (bare subjects):\n"
        + ("\n".join(f"- {s}" for s in subjects) if subjects else "- (none)")
    )


def parse_llm_batch(text: str) -> list[dict[str, Any]]:
    """Validate the model's JSON answer into [{"title": str, "bullets": [str]}]."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = _FENCE_RE.sub("", cleaned).strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start < 0 or end <= start:
        raise ValueError(f"no JSON object in model answer: {cleaned[:120]!r}")
    data = json.loads(cleaned[start : end + 1])
    sections_raw = data.get("sections") if isinstance(data, dict) else None
    if not isinstance(sections_raw, list):
        raise ValueError("model answer has no 'sections' list")
    sections: list[dict[str, Any]] = []
    for section in sections_raw:
        if not isinstance(section, dict):
            continue
        title = _canonical_title(str(section.get("title") or ""))
        bullets_raw = section.get("bullets") or []
        if not title or not isinstance(bullets_raw, list):
            continue
        bullets = [str(b).strip() for b in bullets_raw if str(b or "").strip()]
        if bullets:
            sections.append({"title": title, "bullets": bullets})
    return sections


def sort_sections(sections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order sections the way the skill prescribes; unknown titles go last."""
    def rank(section: dict[str, Any]) -> tuple[int, Any]:
        title = str(section.get("title") or "").strip()
        for position, known in enumerate(SECTION_ORDER):
            if known.casefold() == title.casefold():
                return (0, position)
        return (1, title.lower())

    return sorted(sections, key=rank)


def _block_line_groups(
    notes_lines: list[str],
) -> list[tuple[str, set[str]]]:
    """Block lines grouped by change text: (normalized text, named titles).

    The operator sometimes writes the SAME line under several modes' prefixes
    (2026-11-15: one join-in-progress sentence for Team Deathmatch, Onslaught
    and Proving Grounds). Grouped, the gate treats those lines as one change
    that any of its named sections, or the cross-mode section, can carry,
    instead of three changes demanding three sections of repeated bullets.
    """
    groups: dict[str, set[str]] = {}
    for line in notes_lines:
        if ":" not in line:
            continue
        prefix = line.split(":", 1)[0].strip()
        title = _canonical_title(prefix)
        if not prefix or title not in KNOWN_SECTION_TITLES:
            continue
        text = _normalize_text(line.split(":", 1)[1])
        groups.setdefault(text, set()).add(title)
    return list(groups.items())


def missing_block_sections(
    sections: list[dict[str, Any]], notes_lines: list[str]
) -> list[str]:
    """Canonical section titles that block lines name but the batch lacks.

    Only lines whose prefix (the text before the first colon) canonicalizes to a
    known section title are checked: the author of a ``Patch notes:`` block
    names the mode on purpose, so a batch without that section dropped a change.
    Lines with no colon or an unknown prefix stay the model's call (it decides
    placement), so they never fail the gate. One exception, learned from
    2026-11-15's triple bullet: when the same change is named for several
    modes at once, one bullet under any of those modes, or under "All game
    modes", covers the whole group.
    """
    present = {
        str(s.get("title") or "").strip().casefold()
        for s in sections
        if isinstance(s, dict)
    }
    missing: list[str] = []
    for _text, titles in _block_line_groups(notes_lines):
        covered = any(title.casefold() in present for title in titles)
        if not covered and len(titles) > 1:
            covered = "all game modes" in present
        if not covered:
            for title in sorted(titles):
                if title not in missing:
                    missing.append(title)
    return missing


def _normalize_text(text: str) -> str:
    """Lowercased text without markdown noise, for token comparisons."""
    return re.sub(r"\s+", " ", re.sub(r"[*_`~]", " ", text.casefold())).strip()


_WORD_RE = re.compile(r"[0-9a-z]+(?:['-][0-9a-z]+)*")


def _distinctive_tokens(text: str) -> list[str]:
    """The tokens that make a change recognizable: numbers and longer words.

    Short words (\"new\", \"now\", \"GP\") match everything and prove nothing;
    a number (\"10000\") or a five-plus-character word (\"contract\",
    \"Escalation\") is what a reworded bullet still carries when the change
    survived, and what a dropped change leaves behind nowhere.
    """
    words = _WORD_RE.findall(_normalize_text(text))
    return [w for w in dict.fromkeys(words) if len(w) >= 5 or w.isdigit()]


def missing_block_lines(
    sections: list[dict[str, Any]], notes_lines: list[str]
) -> list[str]:
    """Block lines whose change never reached the batch.

    A line whose prefix names a known section passes when that section is in
    the batch (the author named it on purpose, so the content check must not
    excuse a wrong placement); when the same change is named for several
    modes at once, any of those sections or the cross-mode section covers
    every line of the group. Any other line - no prefix, or a prefix the
    section list does not have - passes when at least one of its distinctive
    tokens appears in some bullet: the model may reword freely, but the
    change's recognizable content must survive somewhere. A line failing
    both was dropped, like 2026-11-07's \"New players start with 10000
    GP.\".
    """
    present = {
        str(s.get("title") or "").strip().casefold()
        for s in sections
        if isinstance(s, dict)
    }
    groups = dict(_block_line_groups(notes_lines))
    haystack = " ".join(
        _normalize_text(str(bullet))
        for section in sections
        if isinstance(section, dict)
        for bullet in (section.get("bullets") or [])
        if str(bullet or "").strip()
    )
    missing: list[str] = []
    for line in notes_lines:
        if ":" in line:
            prefix = line.split(":", 1)[0].strip()
            if prefix:
                title = _canonical_title(prefix)
                if title in KNOWN_SECTION_TITLES:
                    titles = groups.get(
                        _normalize_text(line.split(":", 1)[1]), {title}
                    )
                    covered = any(t.casefold() in present for t in titles)
                    if not covered and len(titles) > 1:
                        covered = "all game modes" in present
                    if not covered:
                        missing.append(line)
                    continue
        tokens = _distinctive_tokens(line)
        if tokens and not any(token in haystack for token in tokens):
            missing.append(line)
    return missing


def validate_block_coverage(
    sections: list[dict[str, Any]], notes_lines: list[str]
) -> None:
    """Fail loudly when the model drops a ``Patch notes:`` block line.

    A silent skip (a change never reaching the site) is the pipeline's
    worst failure mode: it publishes incomplete notes and nobody notices. So
    the workflow calls this before merging, and a raise here fails the run
    and lets the trigger retry instead of publishing an incomplete batch.
    Both halves are needed: a dropped section (a prefixed line's section
    missing) and a dropped change (an unprefixed or unknown-prefixed line
    recognizable nowhere in the batch).
    """
    missing_sections = missing_block_sections(sections, notes_lines)
    missing_lines = missing_block_lines(sections, notes_lines)
    if not missing_sections and not missing_lines:
        return
    parts: list[str] = []
    if missing_sections:
        parts.append("missing section(s) named by commit block lines: " + ", ".join(missing_sections))
    if missing_lines:
        parts.append("dropped block line(s), recognizable nowhere in the batch: " + " | ".join(missing_lines))
    raise ValueError(
        "patch-notes batch dropped commit block content ("
        + "; ".join(parts)
        + "); refusing to publish incomplete notes"
    )


def build_repair_prompt(error: Exception) -> str:
    """The follow-up user turn after the coverage gate rejected a draft.

    The validator's message names exactly what was dropped (missing section(s)
    or block line(s)); handing it back lets the model repair the batch instead
    of repeating the same omission on an identical retry (2026-12-23's failed
    run: all three activity retries dropped the same two "General:" lines
    because every retry sent the same prompt).
    """
    return (
        "Your previous draft was rejected by the automated coverage check and "
        "was NOT published:\n\n"
        f"{error}\n\n"
        "Repair the draft so every change named in the commit block lines "
        "reaches the batch: a line whose prefix names a section belongs in that "
        'section, and when several lines describe the same cross-mode change, '
        'one bullet under "All game modes" covers them all. Keep every other '
        "rule from the original request. Answer with the full corrected batch "
        "as strict JSON only, no markdown: "
        '{"sections": [{"title": "...", "bullets": ["..."]}]}'
    )


def collapse_duplicate_bullets(
    sections: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Collapse one change repeated across sections into a single bullet.

    2026-11-15's batch published the same join-in-progress sentence under
    Team Deathmatch, Onslaught and Proving Grounds: a change repeated in
    several sections is not mode-specific, it is a cross-mode change. When the
    same (normalized) bullet text appears in more than one section, keep it
    once, in "All game modes" when no copy is there yet, and drop the
    repeats, so the mode sections hold only what is truly theirs; empty
    sections fall away. The coverage gate has already run (inside the
    generation activity) and this only merges identical text, so a collapsed
    batch can be terser, never less complete.
    """
    locations: dict[str, list[tuple[int, int]]] = {}
    for i, section in enumerate(sections):
        if not isinstance(section, dict):
            continue
        for j, bullet in enumerate(section.get("bullets") or []):
            text = _normalize_text(str(bullet))
            if text:
                locations.setdefault(text, []).append((i, j))
    shared = {
        text: locs
        for text, locs in locations.items()
        if len({i for i, _ in locs}) > 1
    }
    if not shared:
        return sections
    out = [
        (
            {
                "title": str(s.get("title") or "").strip(),
                "bullets": [str(b) for b in (s.get("bullets") or [])],
            }
            if isinstance(s, dict)
            else {"title": "", "bullets": []}
        )
        for s in sections
    ]
    for locs in shared.values():
        keep = next(
            (
                pos
                for pos, (i, _j) in enumerate(locs)
                if out[i]["title"].casefold() == "all game modes"
            ),
            0,
        )
        for pos, (i, j) in enumerate(locs):
            if pos != keep:
                out[i]["bullets"][j] = ""
        ki, kj = locs[keep]
        if out[ki]["title"].casefold() != "all game modes":
            bullet = out[ki]["bullets"][kj]
            out[ki]["bullets"][kj] = ""
            agm = next(
                (
                    k
                    for k, s in enumerate(out)
                    if s["title"].casefold() == "all game modes"
                ),
                None,
            )
            if agm is None:
                out.append({"title": "All game modes", "bullets": [bullet]})
            else:
                out[agm]["bullets"].append(bullet)
    result: list[dict[str, Any]] = []
    for section in out:
        bullets = [b for b in section["bullets"] if b.strip()]
        if bullets:
            result.append({"title": section["title"], "bullets": bullets})
    return result


# ---------------------------------------------------------------------------
# Patch-notes data merging
# ---------------------------------------------------------------------------


def _normalize_sections(sections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for section in sections:
        if not isinstance(section, dict):
            continue
        title = str(section.get("title") or "").strip()
        bullets = [str(b) for b in (section.get("bullets") or []) if str(b or "").strip()]
        if title and bullets:
            out.append({"title": title, "bullets": bullets})
    return out


def merge_batch(
    notes_data: dict[str, Any],
    date: str,
    sections: list[dict[str, Any]],
    generated_at: str,
) -> dict[str, Any]:
    """Merge one generated batch into the patch-notes document.

    A batch for a date that already exists (a second push the same day) is
    merged into that day's entry: same-titled sections have their bullets
    appended and deduplicated, new sections are appended.
    """
    data = dict(notes_data) if isinstance(notes_data, dict) else {}
    notes = [n for n in (data.get("notes") or []) if isinstance(n, dict)]
    clean = _normalize_sections(sections)

    index = next((i for i, n in enumerate(notes) if str(n.get("date") or "") == date), None)
    if index is None:
        notes.insert(0, {"date": date, "sections": clean})
    else:
        existing: dict[str, Any] = dict(notes[index])
        merged_titles: list[dict[str, Any]] = list(
            _normalize_sections(existing.get("sections") or [])
        )
        for section in clean:
            same = next(
                (s for s in merged_titles if s["title"].lower() == section["title"].lower()),
                None,
            )
            if same is None:
                merged_titles.append(section)
            else:
                seen = {b.casefold() for b in same["bullets"]}
                for bullet in section["bullets"]:
                    if bullet.casefold() not in seen:
                        same["bullets"].append(bullet)
                        seen.add(bullet.casefold())
        existing["sections"] = merged_titles
        notes[index] = existing

    data["notes"] = notes
    data["generated_at"] = generated_at
    return data


def render_notes_json(data: dict[str, Any]) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def bullet_count(sections: list[dict[str, Any]]) -> int:
    return sum(len(s.get("bullets") or []) for s in sections if isinstance(s, dict))


def build_pr_body(date: str, commits: list[dict[str, str]]) -> str:
    lines = [
        f"Player-facing patch notes for **{date}**, generated from {len(commits)} commit(s) "
        "pushed to Dreadnought-Revival-server.",
        "",
        "Source commits:",
        "",
    ]
    lines += [f"- `{c['sha'][:7]}` {c['subject']}" if c["sha"] else f"- {c['subject']}" for c in commits]
    lines += [
        "",
        "---",
        "",
        "Generated by the `revival-patch-notes` Studio workflow (webhook-triggered). "
        "The workflow squash-merges this PR automatically once CI is green (its "
        "branch is deleted after); if CI fails it stays open for the daily Vibe "
        "ops run. CI validates the JSON before the site deploys.",
    ]
    return "\n".join(lines)
