"""End-to-end test of the revival-patch-notes workflow with side-effect activities faked.

The workflow's deterministic orchestration is what's under test: filtering,
patch-notes block extraction, batch merging, the dry-run/publish decision and
the auto-merge handoff. The GitHub REST and model activities are replaced by
fakes registered under the same activity names, so no GitHub or Mistral
credentials are touched. The dry-run input path exercises everything except
publishing; the publish test captures what would be pushed and verifies the
finalize (auto-merge) activity receives the right branch and PR number.
"""

import asyncio
import json
from datetime import timedelta

import pytest
import mistralai.workflows as workflows
from mistralai.workflows.testing import create_test_worker

from worker.workflows import notes_format
from worker.workflows.patch_notes import PatchNotesWorkflow

WORKFLOW_EXECUTION_TIMEOUT = timedelta(seconds=30)

EXISTING = {
    "generated_at": "2026-11-01T00:00:00+00:00",
    "notes": [
        {"date": "2026-11-01", "sections": [{"title": "General", "bullets": ["Old note."]}]}
    ],
}


@workflows.activity(name="fetch-patch-notes")
async def fake_fetch_patch_notes() -> str:
    return json.dumps(EXISTING)


@workflows.activity(name="generate-note-batch", retry_policy_max_attempts=3)
async def fake_generate_note_batch(date: str, notes_lines: list[str], subjects: list[str]) -> str:
    fake_generate_note_batch.called = True  # type: ignore[attr-defined]
    fake_generate_note_batch.calls = getattr(fake_generate_note_batch, "calls", 0) + 1  # type: ignore[attr-defined]
    fake_generate_note_batch.captured_inputs = {  # type: ignore[attr-defined]
        "notes_lines": list(notes_lines),
        "subjects": list(subjects),
    }
    content = json.dumps({"sections": [{"title": "Havoc", "bullets": list(notes_lines)}]})
    # same contract as the real activity: a batch that drops a section a block
    # line names must raise (the activity retries, then the run fails)
    notes_format.validate_block_coverage(notes_format.parse_llm_batch(content), notes_lines)
    return content


@workflows.activity(name="publish-patch-notes")
async def fake_publish_patch_notes(branch: str, content: str, title: str, body: str, date: str) -> str:
    fake_publish_patch_notes.captured = {  # type: ignore[attr-defined]
        "branch": branch,
        "content": content,
        "title": title,
        "body": body,
        "date": date,
    }
    # tests may point this at a URL without a readable PR number
    url = getattr(fake_publish_patch_notes, "url", None)  # type: ignore[attr-defined]
    return (
        url
        if url
        else "https://github.com/Dreadnought-Revival/Dreadnought-Revival-Page/pull/99"
    )


@workflows.activity(name="finalize-patch-notes")
async def fake_finalize_patch_notes(branch: str, number: int, date: str, pr_url: str) -> str:
    fake_finalize_patch_notes.captured = {  # type: ignore[attr-defined]
        "branch": branch,
        "number": number,
        "date": date,
        "pr_url": pr_url,
    }
    return (
        f"published patch notes for {date}: {pr_url} "
        "(auto-merged deadbee, branch deleted)"
    )


@workflows.activity(name="generate-note-batch", retry_policy_max_attempts=3)
async def repeating_generate_note_batch(date: str, notes_lines: list[str], subjects: list[str]) -> str:
    # mirrors 2026-11-15's model output: the same sentence echoed under each
    # mode its block line named (same contract as the real activity: validate
    # before returning, so a batch the gate would refuse raises here)
    dup = "Queue in the first 3 minutes of a match of your mode and fleet and you join it."
    content = json.dumps(
        {
            "sections": [
                {"title": "Team Deathmatch", "bullets": [dup]},
                {"title": "Onslaught", "bullets": [dup]},
                {"title": "Proving Grounds", "bullets": [dup]},
            ]
        }
    )
    notes_format.validate_block_coverage(notes_format.parse_llm_batch(content), notes_lines)
    return content


def push_event(dry_run: bool = True) -> dict:
    return {
        "method": "POST",
        "path": "/",
        "headers": {"x-github-event": "push"},
        "body": {
            "repository": {"name": "Dreadnought-Revival-server", "default_branch": "master"},
            "ref": "refs/heads/master",
            "commits": [
                {
                    "id": "abc1234def",
                    "message": (
                        "add havoc rotation\n\n"
                        "internal: refs #12\n\n"
                        "Patch notes:\n"
                        "- Havoc: New wave rotation on every map.\n"
                        "\n"
                        "Co-Authored-By: Someone <x>"
                    ),
                },
                {
                    "id": "222abcd333",
                    "message": "tune corvette spread\n\nPatch notes: none (internal)",
                },
                {"id": "fff0001111", "message": "Merge branch 'feature'"},
                {"id": "444aaa5555", "message": "fix dreadnought hp"},
            ],
            "dry_run": dry_run,
        },
    }


async def _run(temporal_env, event, activities, test_id):
    async with create_test_worker(
        temporal_env,
        workflows=[PatchNotesWorkflow],
        activities=activities,
    ):
        handle = await temporal_env.client.start_workflow(
            "revival-patch-notes",
            event,
            id=test_id,
            task_queue="test-task-queue",
            execution_timeout=WORKFLOW_EXECUTION_TIMEOUT,
        )
        return await asyncio.wait_for(handle.result(), timeout=60)


def as_text(result, label: str) -> str:
    """Unwrap the workflow result to its text, tolerating SDK result envelopes.

    The SDK may deliver the entrypoint's return value wrapped in a dict; the
    assertion message keeps the full repr so a shape change is visible in CI.
    """
    assert result is not None, f"{label}: result was None"
    if isinstance(result, dict):
        for key in ("result", "output", "value", "text"):
            if isinstance(result.get(key), str):
                return result[key]
        raise AssertionError(f"{label}: unexpected dict result: {result!r}")
    assert isinstance(result, str), f"{label}: unexpected result type {type(result)}: {result!r}"
    return result


@workflows.activity(name="generate-note-batch", retry_policy_max_attempts=3)
async def dashless_generate_note_batch(date: str, notes_lines: list[str], subjects: list[str]) -> str:
    # mirrors a model answer for 2026-11-18's dash-less block: one section
    # per named mode, bullets with the prefix stripped (same contract as the
    # real activity: validate before returning)
    sections:dict[str, list[str]] = {}
    for line in notes_lines:
        prefix, colon, bullet = line.partition(":")
        title = prefix.strip() if colon and prefix.strip() else "General"
        sections.setdefault(title, []).append(bullet.strip())
    content = json.dumps(
        {"sections": [{"title": t, "bullets": b} for t, b in sections.items()]}
    )
    notes_format.validate_block_coverage(notes_format.parse_llm_batch(content), notes_lines)
    return content


def _reset_fakes():
    fake_generate_note_batch.called = False  # type: ignore[attr-defined]
    fake_generate_note_batch.calls = 0  # type: ignore[attr-defined]
    fake_generate_note_batch.captured_inputs = None  # type: ignore[attr-defined]
    fake_finalize_patch_notes.captured = None  # type: ignore[attr-defined]
    if hasattr(fake_publish_patch_notes, "captured"):  # type: ignore[attr-defined]
        del fake_publish_patch_notes.captured  # type: ignore[attr-defined]
    if hasattr(fake_publish_patch_notes, "url"):  # type: ignore[attr-defined]
        del fake_publish_patch_notes.url  # type: ignore[attr-defined]


async def test_dry_run_skips_publishing(temporal_env):
    _reset_fakes()
    result = await _run(
        temporal_env,
        push_event(dry_run=True),
        [fake_fetch_patch_notes, fake_generate_note_batch, fake_publish_patch_notes],
        "test-revival-patch-notes-dry-run",
    )
    text = as_text(result, "dry-run")
    assert text.startswith("dry run:"), f"dry-run text: {text!r}"
    assert "1 section(s)" in text
    assert "1 bullet(s)" in text
    assert not hasattr(fake_publish_patch_notes, "captured")
    # the block line feeds the model; the internal commit is dropped; the
    # block-less commit falls back to its subject
    captured = fake_generate_note_batch.captured_inputs  # type: ignore[attr-defined]
    assert captured == {
        "notes_lines": ["Havoc: New wave rotation on every map."],
        "subjects": ["fix dreadnought hp"],
    }, f"model inputs: {captured!r}"


async def test_publish_branch_and_pr(temporal_env):
    _reset_fakes()
    result = await _run(
        temporal_env,
        push_event(dry_run=False),
        [fake_fetch_patch_notes, fake_generate_note_batch, fake_publish_patch_notes, fake_finalize_patch_notes],
        "test-revival-patch-notes-publish",
    )
    text = as_text(result, "publish")
    captured = fake_publish_patch_notes.captured  # type: ignore[attr-defined]
    assert captured["branch"].startswith("vibe/patch-notes-"), f"branch: {captured['branch']!r}"
    assert captured["branch"].endswith("-abc1234"), f"branch: {captured['branch']!r}"
    assert captured["title"].startswith("Patch notes "), f"title: {captured['title']!r}"
    data = json.loads(captured["content"])
    newest = data["notes"][0]
    assert newest["date"] != "2026-11-01"  # today's batch prepended before the old one
    assert any(s["title"] == "Havoc" for s in newest["sections"])
    assert data["notes"][1]["date"] == "2026-11-01"
    assert "`abc1234` add havoc rotation" in captured["body"], f"body: {captured['body']!r}"
    # publish hands the PR to the finalize (auto-merge) activity: same branch,
    # the number parsed from the PR URL, and the run reports the merge
    finalized = fake_finalize_patch_notes.captured  # type: ignore[attr-defined]
    assert finalized == {
        "branch": captured["branch"],
        "number": 99,
        "date": captured["date"],
        "pr_url": "https://github.com/Dreadnought-Revival/Dreadnought-Revival-Page/pull/99",
    }, f"finalize inputs: {finalized!r}"
    assert "(auto-merged deadbee, branch deleted)" in text, f"publish text: {text!r}"


async def test_repeated_mode_bullets_collapse_into_all_game_modes(temporal_env):
    # 2026-11-15's failure mode, end to end: the operator's block wrote the
    # same join-in-progress line for three modes, and the model echoed it
    # under each. The workflow's publish path collapses the repeats into one
    # "All game modes" bullet, so the published batch says it once.
    _reset_fakes()
    event = push_event(dry_run=False)
    event["body"]["commits"] = [
        {
            "id": "abc1234def",
            "message": (
                "join running matches\n\n"
                "Patch notes:\n"
                "- Team Deathmatch: Queue in the first 3 minutes of a match of your mode and fleet and you join it.\n"
                "- Onslaught: Queue in the first 3 minutes of a match of your mode and fleet and you join it.\n"
                "- Proving Grounds: Queue in the first 3 minutes of a match of your mode and fleet and you join it.\n"
            ),
        },
    ]
    result = await _run(
        temporal_env,
        event,
        [fake_fetch_patch_notes, repeating_generate_note_batch, fake_publish_patch_notes, fake_finalize_patch_notes],
        "test-revival-patch-notes-collapse",
    )
    text = as_text(result, "collapse")
    assert "(auto-merged deadbee, branch deleted)" in text, f"collapse text: {text!r}"
    captured = fake_publish_patch_notes.captured  # type: ignore[attr-defined]
    data = json.loads(captured["content"])
    newest = data["notes"][0]
    assert [s["title"] for s in newest["sections"]] == ["All game modes"]
    bullets = newest["sections"][0]["bullets"]
    assert len(bullets) == 1, f"expected the repeated change collapsed to one bullet: {bullets!r}"
    assert "3 minutes" in bullets[0]


async def test_unreadable_pr_number_skips_auto_merge(temporal_env):
    # a PR URL without a number cannot be auto-merged; the run must complete
    # (the PR exists, it just waits for the daily ops run), not fail
    _reset_fakes()
    fake_publish_patch_notes.url = "https://github.com/Dreadnought-Revival/Dreadnought-Revival-Page/commits/abc1234"  # type: ignore[attr-defined]
    result = await _run(
        temporal_env,
        push_event(dry_run=False),
        [fake_fetch_patch_notes, fake_generate_note_batch, fake_publish_patch_notes, fake_finalize_patch_notes],
        "test-revival-patch-notes-no-number",
    )
    text = as_text(result, "no-number")
    assert "not auto-merged: unreadable PR number" in text, f"text: {text!r}"
    assert fake_finalize_patch_notes.captured is None  # type: ignore[attr-defined]


def _chain_text(exc: BaseException) -> str:
    """Every message of an exception chain: workflow errors arrive wrapped, so
    the original ValueError (which names the dropped section) may live in a
    __cause__ or __context__ link rather than the top message."""
    parts = []
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        parts.append(f"{type(exc).__name__}: {exc}")
        exc = exc.__cause__ or exc.__context__  # type: ignore[assignment]
    return "\n".join(parts)


async def test_all_internal_commits_publish_nothing(temporal_env):
    _reset_fakes()
    event = push_event(dry_run=False)
    event["body"]["commits"] = [
        {"id": "999eee8888", "message": "refactor internals\n\nPatch notes: none (internal)"},
    ]
    result = await _run(
        temporal_env,
        event,
        [fake_fetch_patch_notes, fake_generate_note_batch, fake_publish_patch_notes],
        "test-revival-patch-notes-all-internal",
    )
    text = as_text(result, "all-internal")
    assert text.startswith("no player-facing changes in 1 commit(s)"), f"text: {text!r}"
    assert not fake_generate_note_batch.called  # type: ignore[attr-defined]
    assert not hasattr(fake_publish_patch_notes, "captured")


async def test_dropped_block_section_fails_the_run(temporal_env):
    # PR #25's failure mode: the model dropped one of a commit's two block
    # lines. The generation activity validates its own batch (same contract as
    # the real one, mirrored by the fake): a batch missing a section a block
    # line names raises, the activity retries, and once retries are exhausted
    # the run is marked failed naming the dropped section — nothing publishes,
    # so the site can never ship incomplete notes. The fake puts every block
    # line under "Havoc", so the "Escalation" line's section is missing on
    # purpose, on every attempt.
    _reset_fakes()
    event = push_event(dry_run=False)
    event["body"]["commits"] = [
        {
            "id": "abc1234def",
            "message": (
                "add escalation queue\n\n"
                "Patch notes:\n"
                "- Havoc: Waves rotate on every map.\n"
                "- Escalation: **Escalation** returns to the queues.\n"
                "\n"
                "Co-Authored-By: Someone <x>"
            ),
        },
    ]
    with pytest.raises(Exception) as exc_info:
        await _run(
            temporal_env,
            event,
            [fake_fetch_patch_notes, fake_generate_note_batch, fake_publish_patch_notes],
            "test-revival-patch-notes-dropped-section",
        )
    chain = _chain_text(exc_info.value)
    assert "Escalation" in chain, f"failure must name the dropped section: {chain!r}"
    assert fake_generate_note_batch.called  # type: ignore[attr-defined]
    assert not hasattr(fake_publish_patch_notes, "captured")  # nothing published


async def test_dropped_unprefixed_block_line_fails_the_run(temporal_env):
    # 2026-11-07's failure mode: the model dropped a block line with no
    # section prefix ("New players start with 10000 GP."). The section half
    # of validate_block_coverage cannot see such a line; the content half
    # (distinctive words and numbers must be recognizable in the batch)
    # catches it, so the run fails instead of publishing incomplete notes.
    _reset_fakes()

    @workflows.activity(name="generate-note-batch", retry_policy_max_attempts=3)
    async def dropping_generate_note_batch(date: str, notes_lines: list[str], subjects: list[str]) -> str:
        # drops the unprefixed line on purpose, on every attempt
        content = json.dumps(
            {"sections": [{"title": "Daily contracts", "bullets": [notes_lines[0]]}]}
        )
        notes_format.validate_block_coverage(
            notes_format.parse_llm_batch(content), notes_lines
        )
        return content

    event = push_event(dry_run=False)
    event["body"]["commits"] = [
        {
            "id": "f700742e4",
            "message": (
                "daily contracts pay GP on claim\n\n"
                "Patch notes:\n"
                "- All modes: Claiming a finished daily contract now also gives 200 GP.\n"
                "- New players start with 10000 GP.\n"
            ),
        },
    ]
    with pytest.raises(Exception) as exc_info:
        await _run(
            temporal_env,
            event,
            [fake_fetch_patch_notes, dropping_generate_note_batch, fake_publish_patch_notes],
            "test-revival-patch-notes-dropped-line",
        )
    chain = _chain_text(exc_info.value)
    assert "10000" in chain, f"failure must name the dropped line: {chain!r}"
    assert not hasattr(fake_publish_patch_notes, "captured")  # nothing published


async def test_context_only_commits_publish_nothing(temporal_env):
    # 2026-11-17's two failed runs, end to end: the operator's block carried
    # only context lines ("no change for players; ..." and an Admin panel
    # observation). The model rightly published nothing, but the coverage
    # gate demanded the named section and failed the run. Context lines are
    # dropped before the model now, so the push completes gracefully.
    _reset_fakes()
    event = push_event(dry_run=False)
    event["body"]["commits"] = [
        {
            "id": "7778889990",
            "message": (
                "accounts and sign-in\n\n"
                "Patch notes:\n"
                "- All game modes: no change for players; accounts are created in the launcher only.\n"
                "- Admin panel: game logs tell a crash on exit from a crash during play.\n"
            ),
        },
    ]
    result = await _run(
        temporal_env,
        event,
        [fake_fetch_patch_notes, fake_generate_note_batch, fake_publish_patch_notes],
        "test-revival-patch-notes-context-only",
    )
    text = as_text(result, "context-only")
    assert text.startswith("no player-facing changes in 1 commit(s)"), f"text: {text!r}"
    assert not fake_generate_note_batch.called  # type: ignore[attr-defined]
    assert not hasattr(fake_publish_patch_notes, "captured")


async def test_context_lines_never_reach_the_model(temporal_env):
    # a mixed block: the context line is filtered out before the model call,
    # the real change reaches it alone
    _reset_fakes()
    event = push_event(dry_run=True)
    event["body"]["commits"] = [
        {
            "id": "7778889990",
            "message": (
                "sign-in wording\n\n"
                "Patch notes:\n"
                "- All game modes: no change for players; sign-in is by account only.\n"
                "- Havoc: Waves rotate on every map.\n"
            ),
        },
    ]
    result = await _run(
        temporal_env,
        event,
        [fake_fetch_patch_notes, fake_generate_note_batch, fake_publish_patch_notes],
        "test-revival-patch-notes-context-filtered",
    )
    text = as_text(result, "context-filtered")
    assert text.startswith("dry run:"), f"text: {text!r}"
    captured = fake_generate_note_batch.captured_inputs  # type: ignore[attr-defined]
    assert captured == {
        "notes_lines": ["Havoc: Waves rotate on every map."],
        "subjects": [],
    }, f"model inputs: {captured!r}"


async def test_dashless_block_lines_reach_the_model(temporal_env):
    # 2026-11-18's real push, end to end: both block lines were written
    # without "-" bullets, plain at column 0; the parser saw the block end
    # immediately and the run completed "no player-facing changes" while two
    # live player-facing fixes sat in the commits — a silent skip. Dash-less
    # lines are bullets now, so the run publishes them like dashed ones.
    _reset_fakes()
    event = push_event(dry_run=True)
    event["body"]["commits"] = [
        {
            "id": "7778889990",
            "message": (
                "onslaught: size the creep manager\n\n"
                "Body.\n\n"
                "Patch notes:\n"
                "Onslaught: team 1 no longer loses a fighter every 2 seconds for nothing.\n"
                "All game modes: players get their team assigned the moment they join.\n"
                "\n"
                "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
            ),
        },
    ]
    result = await _run(
        temporal_env,
        event,
        [fake_fetch_patch_notes, dashless_generate_note_batch, fake_publish_patch_notes],
        "test-revival-patch-notes-dashless",
    )
    text = as_text(result, "dashless")
    assert text.startswith("dry run:"), f"dashless text: {text!r}"
    assert "2 section(s)" in text, f"dashless text: {text!r}"
    assert "2 bullet(s)" in text, f"dashless text: {text!r}"
    assert not hasattr(fake_publish_patch_notes, "captured")


async def test_ignores_non_push_events(temporal_env):
    event = push_event()
    event["headers"] = {"x-github-event": "ping"}
    result = await _run(
        temporal_env,
        event,
        [fake_fetch_patch_notes, fake_generate_note_batch, fake_publish_patch_notes],
        "test-revival-patch-notes-ping",
    )
    text = as_text(result, "ping")
    assert text.startswith("ignored: event_type='ping'"), f"ping text: {text!r}"


async def test_ignores_other_repos(temporal_env):
    event = push_event()
    event["body"]["repository"]["name"] = "Dreadnought-Revival-Page"  # foreign repo: the launcher is watched now
    result = await _run(
        temporal_env,
        event,
        [fake_fetch_patch_notes, fake_generate_note_batch, fake_publish_patch_notes],
        "test-revival-patch-notes-other-repo",
    )
    text = as_text(result, "other-repo")
    assert text.startswith("ignored: repo="), f"other-repo text: {text!r}"


async def test_ignores_non_default_branch(temporal_env):
    event = push_event()
    event["body"]["ref"] = "refs/heads/feature-x"
    result = await _run(
        temporal_env,
        event,
        [fake_fetch_patch_notes, fake_generate_note_batch, fake_publish_patch_notes],
        "test-revival-patch-notes-feature-branch",
    )
    text = as_text(result, "feature-branch")
    assert text.startswith("ignored: 'refs/heads/feature-x'"), f"feature-branch text: {text!r}"


def test_generate_repairs_a_rejected_draft_instead_of_repeating_it():
    # 2026-12-23's failed run: the model dropped two "General:" lines and all
    # three activity retries repeated the same drop, because every retry sent
    # the identical prompt. The generation loop now appends the rejected draft
    # plus the validator's error as a repair turn, so the next call fixes the
    # batch instead of failing the whole push.
    from worker.workflows.patch_notes import complete_batch_with_repair

    notes_lines = [
        "Team Elimination: The score shows the rounds each team has won.",
        "General: Logging in no longer hangs now and then on the last step.",
        "General: More matches can run at the same time, so queues are shorter at busy hours.",
    ]
    dropped = json.dumps(
        {"sections": [{"title": "Team Elimination", "bullets": ["The score shows the rounds each team has won."]}]}
    )
    repaired = json.dumps(
        {
            "sections": [
                {"title": "Team Elimination", "bullets": ["The score shows the rounds each team has won."]},
                {
                    "title": "General",
                    "bullets": [
                        "Logging in no longer hangs now and then on the last step.",
                        "More matches run at the same time, so queues are shorter at busy hours.",
                    ],
                },
            ]
        }
    )

    class _Msg:
        def __init__(self, content):
            self.content = content

    class _Choice:
        def __init__(self, content):
            self.message = _Msg(content)

    class _Resp:
        def __init__(self, content):
            self.choices = [_Choice(content)]

    seen = []
    calls = {"n": 0}

    async def fake_complete(model, messages, temperature):
        seen.append([dict(m) for m in messages])
        calls["n"] += 1
        return _Resp(dropped if calls["n"] == 1 else repaired)

    content = asyncio.run(
        complete_batch_with_repair(fake_complete, date="2026-12-23", notes_lines=notes_lines, subjects=[])
    )
    sections = notes_format.parse_llm_batch(content)
    notes_format.validate_block_coverage(sections, notes_lines)  # the repaired batch passes
    assert calls["n"] == 2, "the second call should have repaired the draft"
    second_call = seen[1]
    assert any(m["role"] == "assistant" and m["content"] == dropped for m in second_call)
    repair_turns = [m["content"] for m in second_call if m["role"] == "user"]
    assert any("General" in t and "NOT published" in t for t in repair_turns), repair_turns

    async def always_dropping_complete(model, messages, temperature):
        return _Resp(dropped)

    with pytest.raises(ValueError, match="General"):
        asyncio.run(
            complete_batch_with_repair(
                always_dropping_complete, date="2026-12-23", notes_lines=notes_lines, subjects=[], attempts=3
            )
        )


async def test_launcher_push_is_accepted(temporal_env):
    # 2026-12-23 wiring: launcher pushes used to be ignored (only the server
    # repo was watched), so the operator's launcher updates never reached the
    # notes. A launcher push now runs the same pipeline; its "Launcher:" block
    # lines land in the Launcher section.
    _reset_fakes()
    event = push_event(dry_run=True)
    event["body"]["repository"]["name"] = "Dreadnought-Revival-Launcher"
    event["body"]["commits"] = [
        {
            "id": "3daadc50ff",
            "message": (
                "launcher: offline mode\n\n"
                "Patch notes:\n"
                "- Launcher: New \"Play offline\": play with bots on your own PC when the server is down.\n"
            ),
        },
    ]
    result = await _run(
        temporal_env,
        event,
        [fake_fetch_patch_notes, dashless_generate_note_batch, fake_publish_patch_notes],
        "test-revival-patch-notes-launcher",
    )
    text = as_text(result, "launcher")
    assert text.startswith("dry run:"), f"launcher text: {text!r}"
    assert "1 section(s)" in text and "1 bullet(s)" in text, f"launcher text: {text!r}"
    assert not hasattr(fake_publish_patch_notes, "captured")
