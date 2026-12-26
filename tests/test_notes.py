from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "skill" / "scripts" / "notes.py"


def load_notes_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("notes_script", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


notes = load_notes_module()


def run_git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def make_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    run_git(repo, "init")
    run_git(repo, "checkout", "-B", "main")
    run_git(repo, "config", "user.email", "test@example.com")
    run_git(repo, "config", "user.name", "Test User")
    (repo / "README.md").write_text("# test\n", encoding="utf-8")
    run_git(repo, "add", "README.md")
    run_git(repo, "commit", "-m", "initial")
    return repo


def cli(
    tmp_path: Path,
    repo: Path,
    *args: str,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    child_env = os.environ.copy()
    child_env.pop("NOTE_TAKER_SESSION_ID", None)
    child_env.pop("CODEX_THREAD_ID", None)
    child_env.pop("NOTE_TAKER_ROOT", None)
    child_env.update(env or {"CODEX_THREAD_ID": "thread-a"})
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--root",
            str(tmp_path / "notes-root"),
            "--cwd",
            str(repo),
            *args,
        ],
        check=False,
        capture_output=True,
        text=True,
        env=child_env,
    )


def test_same_thread_repo_and_branch_resolve_same_session(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path)
    env = {"CODEX_THREAD_ID": "thread-a"}
    base = tmp_path / "notes-root"

    first = notes.resolve_session(cwd=repo, env=env, base_dir=base)
    second = notes.resolve_session(cwd=repo, env=env, base_dir=base)

    assert first.path == second.path
    assert first.scope.git_ref == "main"


def test_different_thread_or_branch_resolves_different_session(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path)
    base = tmp_path / "notes-root"

    thread_a = notes.resolve_session(
        cwd=repo, env={"CODEX_THREAD_ID": "thread-a"}, base_dir=base
    )
    thread_b = notes.resolve_session(
        cwd=repo, env={"CODEX_THREAD_ID": "thread-b"}, base_dir=base
    )
    run_git(repo, "checkout", "-b", "feature")
    feature = notes.resolve_session(
        cwd=repo, env={"CODEX_THREAD_ID": "thread-a"}, base_dir=base
    )

    assert thread_a.path != thread_b.path
    assert thread_a.path != feature.path
    assert feature.scope.git_ref == "feature"


def test_note_taker_session_id_overrides_codex_thread_id(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path)
    base = tmp_path / "notes-root"

    first = notes.resolve_session(
        cwd=repo,
        env={"NOTE_TAKER_SESSION_ID": "explicit", "CODEX_THREAD_ID": "thread-a"},
        base_dir=base,
    )
    second = notes.resolve_session(
        cwd=repo,
        env={"NOTE_TAKER_SESSION_ID": "explicit", "CODEX_THREAD_ID": "thread-b"},
        base_dir=base,
    )

    assert first.path == second.path
    assert first.scope.identity_source == "NOTE_TAKER_SESSION_ID"


def test_missing_identity_fails_loudly(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path)

    with pytest.raises(notes.SessionIdentityError):
        notes.resolve_session(cwd=repo, env={}, base_dir=tmp_path / "notes-root")


def test_init_creates_manifest_notes_and_todo(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path)
    session = notes.ensure_session(
        cwd=repo,
        env={"CODEX_THREAD_ID": "thread-a"},
        base_dir=tmp_path / "notes-root",
        now=dt.datetime(2026, 5, 13, 12, 0, tzinfo=dt.timezone.utc),
    )

    manifest = json.loads(session.manifest_path.read_text(encoding="utf-8"))
    assert manifest["identity_source"] == "CODEX_THREAD_ID"
    assert manifest["git_ref"] == "main"
    assert "identity_value" not in manifest
    assert "Current Understanding" in session.notes_path.read_text(encoding="utf-8")
    assert "## Current" in session.todo_path.read_text(encoding="utf-8")


def test_resume_cli_prints_bounded_context_and_paths(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path)

    result = cli(tmp_path, repo, "resume", "--max-chars", "1000")

    assert result.returncode == 0, result.stderr
    assert "Session:" in result.stdout
    assert "NOTES.md:" in result.stdout
    assert "TODO.md:" in result.stdout
    assert "## TODO.md" in result.stdout
    assert "## NOTES.md" in result.stdout


def test_resume_keeps_working_context_ahead_of_history(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path)
    session = notes.ensure_session(
        cwd=repo, env={"CODEX_THREAD_ID": "thread-a"}, base_dir=tmp_path / "notes-root"
    )
    todo = (
        "# TODO\n\n## Current\n- [ ] Fix timeout\n\n## Blocked\n- Waiting on keys\n\n"
        "## Done\n" + "- [x] Prior task\n" * 60
    )
    context = (
        "# Notes\n\n## Current Understanding\n- Local cache\n\n## Decisions\n- Use SQLite\n\n"
        "## Findings\n" + "- Trace line 23\n" * 60
    )
    session.todo_path.write_text(todo, encoding="utf-8")
    session.notes_path.write_text(context, encoding="utf-8")

    result = cli(tmp_path, repo, "resume", "--max-chars", "112")

    assert result.returncode == 0, result.stderr
    tasks, facts = result.stdout.split("## TODO.md\n", 1)[1].split(
        "\n\n## NOTES.md\n", 1
    )
    assert "## Current\n- [ ] Fix timeout" in tasks
    assert "## Blocked\n- Waiting on keys" in tasks
    assert "## Current Understanding\n- Local cache" in facts
    assert "## Decisions\n- Use SQLite" in facts
    for view in (tasks, facts.removesuffix("\n")):
        assert "truncated" in view
        assert len(view) <= 112
    assert session.todo_path.read_text(encoding="utf-8") == todo
    assert session.notes_path.read_text(encoding="utf-8") == context


def test_long_current_item_leaves_room_for_blocker(tmp_path: Path) -> None:
    path = tmp_path / "TODO.md"
    path.write_text(
        "## Current\n- [ ] Repair parser "
        + "🧩" * 500
        + "\n## Blocked\n- Need fixture\n"
        "## Done\n- [x] Old work\n",
        encoding="utf-8",
    )

    view = notes._bounded_file_text(path, max_chars=90)

    assert "## Current\n- [ ] Repair parser" in view
    assert "## Blocked\n- Need fixture" in view
    assert "Old work" not in view
    assert len(view) <= 90


def test_history_never_displaces_work_or_appears_as_a_fragment(tmp_path: Path) -> None:
    path = tmp_path / "TODO.md"
    path.write_text(
        "## Current\n- [ ] Fix timeout\n## Blocked\n- Waiting on keys\n## Done\n"
        + "- [x] Prior task\n" * 20,
        encoding="utf-8",
    )

    for limit in range(1, 110):
        view = notes._bounded_file_text(path, max_chars=limit)
        assert len(view) <= limit
        if "## done" in view.lower():
            assert "- [ ] Fix timeout" in view
            assert "- Waiting on keys" in view
            assert "## Done\n- [x] Prior task" in view
    assert "## Done\n- [x] Prior task" in notes._bounded_file_text(path, max_chars=110)


def test_long_decisions_keep_the_first_and_latest_entries(tmp_path: Path) -> None:
    path = tmp_path / "NOTES.md"
    path.write_text(
        "## Decisions\n- Stay offline\n"
        + "- Detail\n" * 100
        + "- Disable retries until the cache is ready\n",
        encoding="utf-8",
    )

    view = notes._bounded_file_text(path, max_chars=85)

    assert "## Decisions\n- Stay offline" in view
    assert view.endswith("\n- Disable retries until the cache is ready")
    assert len(view) <= 85


def test_busy_sections_share_space_with_questions_and_corrections(
    tmp_path: Path,
) -> None:
    path = tmp_path / "NOTES.md"
    path.write_text(
        "## Current Understanding\n- Retry on timeout\n"
        + "- detail\n" * 100
        + "## Findings\n- Trace noise\n## Decisions\n- Use a queue\n"
        + "- detail\n" * 100
        + "## Open Questions\n- Max retries?\n## Corrected Assumptions\n- No backoff yet\n",
        encoding="utf-8",
    )

    view = notes._bounded_file_text(path, max_chars=180)

    for line in (
        "- Retry on timeout",
        "- Use a queue",
        "- Max retries?",
        "- No backoff yet",
    ):
        assert line in view.splitlines()
    assert "Trace noise" not in view
    assert len(view) <= 180
    assert notes._bounded_file_text(path, max_chars=180) == view


def test_resume_recognizes_repeated_headings_but_skips_fenced_examples(
    tmp_path: Path,
) -> None:
    path = tmp_path / "NOTES.md"
    path.write_text(
        "## Findings\n```md\n## Decisions\n- Example only\n```\n"
        + "- log\n" * 100
        + "## decisions  \n- Pin version\n## Decisions\n- Use offline mode\n"
        "## Archive\n" + "- old\n" * 100,
        encoding="utf-8",
    )

    view = notes._bounded_file_text(path, max_chars=78)

    assert "- Pin version" in view
    assert "- Use offline mode" in view
    assert "Example only" not in view
    assert len(view) <= 78


def test_resume_falls_back_to_recent_complete_lines_for_freeform_notes(
    tmp_path: Path,
) -> None:
    path = tmp_path / "NOTES.md"
    path.write_text(
        "## Journal\n" + "x" * 200 + "\n- Newest result\n", encoding="utf-8"
    )

    view = notes._bounded_file_text(path, max_chars=40)

    assert view.endswith("\n- Newest result")
    assert "x" not in view
    assert len(view) <= 40


@pytest.mark.parametrize("content", [None, " \n", "## Current\n- Fix café\n", "é" * 50])
def test_resume_respects_even_tiny_limits(tmp_path: Path, content: str | None) -> None:
    path = tmp_path / "TODO.md"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    full = "(missing)" if content is None else content.rstrip() or "(empty)"

    for limit in range(-1, len(full) + 1):
        view = notes._bounded_file_text(path, max_chars=limit)
        assert len(view) <= max(0, limit)
    assert notes._bounded_file_text(path, max_chars=len(full)) == full


def test_resume_isolates_threads_workspaces_and_branches(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path)
    (tmp_path / "other").mkdir()
    other_repo = make_git_repo(tmp_path / "other")
    session = notes.ensure_session(
        cwd=repo, env={"CODEX_THREAD_ID": "thread-a"}, base_dir=tmp_path / "notes-root"
    )
    session.todo_path.write_text(
        "## Current\n- Private task\n## Done\n" + "x" * 500, encoding="utf-8"
    )
    session.notes_path.write_text(
        "## Decisions\n- Private choice\n## Findings\n" + "y" * 500, encoding="utf-8"
    )
    args = ("resume", "--max-chars", "80")
    original = cli(tmp_path, repo, *args)
    other_thread = cli(tmp_path, repo, *args, env={"CODEX_THREAD_ID": "thread-b"})
    other_workspace = cli(tmp_path, other_repo, *args)
    run_git(repo, "checkout", "-b", "feature")
    other_branch = cli(tmp_path, repo, *args)

    assert original.returncode == 0, original.stderr
    assert "Private task" in original.stdout
    assert "Private choice" in original.stdout
    for result in (other_thread, other_workspace, other_branch):
        assert result.returncode == 0, result.stderr
        assert "Private task" not in result.stdout
        assert "Private choice" not in result.stdout


def test_search_cli_searches_notes_and_todo(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path)
    session = notes.ensure_session(
        cwd=repo, env={"CODEX_THREAD_ID": "thread-a"}, base_dir=tmp_path / "notes-root"
    )
    session.notes_path.write_text(
        "# Notes\n\nDECISION: Remove MCP and use a skill script.\n",
        encoding="utf-8",
    )
    session.todo_path.write_text(
        "# TODO\n\n## Current\n- [ ] Add resolver tests.\n",
        encoding="utf-8",
    )

    notes_result = cli(tmp_path, repo, "search", "remove skill")
    todo_result = cli(tmp_path, repo, "search", "resolver tests")
    miss_result = cli(tmp_path, repo, "search", "definitely absent")

    assert notes_result.returncode == 0, notes_result.stderr
    assert "NOTES.md:" in notes_result.stdout
    assert "Remove MCP" in notes_result.stdout
    assert "TODO.md:" in todo_result.stdout
    assert "resolver tests" in todo_result.stdout
    assert miss_result.returncode == 0
    assert "No matches." in miss_result.stdout


def test_gc_removes_expired_non_current_sessions_only(tmp_path: Path) -> None:
    repo = make_git_repo(tmp_path)
    base = tmp_path / "notes-root"
    current = notes.ensure_session(
        cwd=repo,
        env={"CODEX_THREAD_ID": "thread-a"},
        base_dir=base,
        now=dt.datetime(2026, 5, 13, 12, 0, tzinfo=dt.timezone.utc),
    )
    old = base / "sessions" / "old-session"
    old.mkdir(parents=True)
    (old / "MANIFEST.json").write_text(
        json.dumps({"last_used_at": "2026-05-10T12:00:00Z"}),
        encoding="utf-8",
    )

    result = cli(tmp_path, repo, "gc", "--ttl-hours", "24")

    assert result.returncode == 0, result.stderr
    assert not old.exists()
    assert current.path.exists()
