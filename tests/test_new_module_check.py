"""The new-module check: a pull request that adds a module names its closest match, or fails.

Owner decision 2026-12-23. The check replaced a daily list nobody acted on, and is retired if none of
the first 15 new modules changes course because of it."""

import ast
import json
import subprocess

import pytest

import env_prereq
import feature_scan
import paths
import value_chain_monitor as monitor

CLAIMS = (
    '"""Claim a target so two agents never work on it at once; release the claim when done."""\n'
)
CAPACITY = '"""Read how much agent capacity is left before a dispatch."""\n'
RENDER = '"""Draw a weekly report as a page."""\n'


@pytest.fixture
def repo(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    for name, text in {"claims": CLAIMS, "capacity": CAPACITY, "render": RENDER}.items():
        (src / f"{name}.py").write_text(text)

    def git(*args):
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run(["git", *identity, *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("add", ".")
    git("commit", "-qm", "base")

    def commit(**files):
        for name, text in files.items():
            (src / f"{name}.py").write_text(text)
        git("add", "-A")
        git("commit", "-qm", "change")
        return src

    commit.git = git
    return commit


LEASE = '"""Hold a target for one agent, and release the target when the agent is done.\n%s"""\n'


@pytest.mark.parametrize(
    ("line", "problem"),
    [
        ("", "has no `Nearest:` line"),
        ("\nNearest: render.py - this one holds a target for an agent.\n", "names none"),
        ("\nNearest: claims.py\n", "does not say how it differs"),
        ("\nNearest: claims.py - claims are per tick, this one spans several ticks.\n", None),
        ("\nNearest modules: `claims.py`,\n  capacity.py - neither spans several ticks.\n", None),
    ],
)
def test_a_new_module_must_name_a_real_match_and_the_difference(repo, capsys, line, problem):
    src = repo(lease=LEASE % line)
    code = feature_scan.main(["--new-modules", "HEAD^1", "--root", str(src)])
    out = capsys.readouterr().out
    assert code == (1 if problem else 0), out
    assert "claims.py" in out and "Claim a target so two agents" in out  # shown either way
    if problem:
        assert problem in out
        (note,) = [row for row in out.splitlines() if row.startswith("::error ")]
        assert note.startswith("::error file=src/lease.py,line=1,title=New module::")
        assert "claims.py" in feature_scan.parse_flag(note)["closest"]


def test_only_added_modules_are_judged(repo, capsys):
    """An edit, a rename and a file outside the module directory are never judged."""
    repo.git("mv", "src/render.py", "src/render_page.py")
    src = repo(claims=CLAIMS + "X = 1\n")
    (src / "nested").mkdir()
    (src / "nested" / "thing.py").write_text("x = 1\n")
    repo.git("add", "-A")
    repo.git("commit", "-q", "--amend", "-m", "all")
    assert feature_scan.main(["--new-modules", "HEAD^1", "--root", str(src)]) == 0
    assert "new modules: 0; without a usable `Nearest:` line: 0" in capsys.readouterr().out


def test_naming_a_module_does_not_make_it_a_match(repo):
    src = repo(lease=LEASE % "\nNearest: render.py - weekly report page drawing is not this.\n")
    assert "render.py" not in [
        m["module"] for m in feature_scan.nearest_modules(src / "lease.py", src)
    ]


def test_no_nearest_match_still_needs_a_nearest_line(repo, capsys):
    """A duplicate with no docstring has no bag overlap; it must not auto-pass (#2349)."""
    claims_src = paths.MODULE_DIR / "claims.py"
    tree = ast.parse(claims_src.read_text(encoding="utf-8"))
    tree.body = [
        node
        for node in tree.body
        if not (
            isinstance(node, ast.Expr)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        )
    ]
    src = repo(lck=ast.unparse(tree))
    verdict = feature_scan.judge_new_module(src / "lck.py", src)
    assert verdict["matches"] == []
    assert verdict["ok"] is False
    assert verdict["problem"] == "its docstring has no `Nearest:` line"
    code = feature_scan.main(["--new-modules", "HEAD^1", "--root", str(src)])
    assert code == 1
    assert "its docstring has no `Nearest:` line" in capsys.readouterr().out


def test_the_workflow_runs_the_check_on_added_modules_only():
    env_prereq.require(env_prereq.repo_files_absent(".github/workflows"))
    text = (paths.REPO_ROOT / ".github/workflows" / monitor.NEW_MODULE_WORKFLOW).read_text()
    assert text.count("--new-modules HEAD^1") == 1 and "fetch-depth: 2" in text
    assert "paths: ['src/*.py']" in text


LIVE = "2026-12-24T00:00:00Z"


class GitHub:
    """The six reads the chain makes, from one description of the pull requests."""

    def __init__(self, prs, main, *, live=True, broken=None):
        # prs: number -> (state, merged, files, {module: (closest, used)})
        self.prs, self.main, self.live, self.broken = prs, main, live, broken

    def __call__(self, args):
        path = args[-1].removeprefix("repos/stranske/Orchestrator/")
        if self.broken and path.startswith(self.broken):
            return False, "", "HTTP 502"
        body = self._read(path)
        return True, body if isinstance(body, str) else json.dumps(body), ""

    def _read(self, path):
        if path.startswith("commits?path="):
            row = {"sha": "live", "commit": {"committer": {"date": LIVE}}}
            return [row] if self.live else []
        if path.startswith("contents/src?ref="):
            names = self.main if path.endswith("main") else ["claims.py", "capacity.py"]
            return [{"name": n, "type": "file"} for n in names]
        if path.startswith("contents/src/"):
            return self.main[path.removeprefix("contents/src/").removesuffix("?ref=main")]
        if path.startswith("actions/workflows/"):
            stamp = "2026-12-25T00:00:00Z"
            return {
                "workflow_runs": [
                    {"created_at": stamp, "head_sha": f"h{n}", "check_suite_id": n}
                    for n, pr in self.prs.items()
                    if pr[3]
                ]
            }
        if path.startswith("commits/h"):
            n = int(path.split("/")[1][1:])
            state, merged = self.prs[n][:2]
            return [{"number": n, "state": state, "merged_at": LIVE if merged else None}]
        if path.startswith("check-suites/"):
            return {"check_runs": [{"id": int(path.split("/")[1])}]}
        if path.startswith("check-runs/"):
            notes = [
                {"path": ".github", "title": "", "message": "Process completed with exit code 1."}
            ]
            for module, (closest, used) in self.prs[int(path.split("/")[1])][3].items():
                verdict = {
                    "module": module,
                    "problem": "x",
                    "used": used,
                    "matches": [{"module": m} for m in closest],
                }
                notes.append(
                    {
                        "path": f"src/{module}",
                        "title": feature_scan.FLAG_TITLE,
                        "message": feature_scan.flag_message(verdict),
                    }
                )
            return notes
        if path.startswith("pulls/"):
            return [{"filename": f} for f in self.prs[int(path.split("/")[1])][2]]
        raise AssertionError(path)


def test_changing_course_is_folding_in_or_using_a_listed_match_never_adding_a_line():
    main = {
        "claims.py": "",
        "capacity.py": "",
        "line_only.py": '"""x\n\nNearest: claims.py - spans several ticks."""\nimport claims\n',
        "now_uses.py": '"""x\n\nNearest: claims.py - spans several ticks."""\nimport claims\n',
        "unchecked.py": '"""x"""\n',
    }
    gh = GitHub(
        {
            1: (
                "closed",
                True,
                ["src/line_only.py"],
                {"line_only.py": (["claims.py"], ["claims.py"])},
            ),
            2: ("closed", True, ["src/now_uses.py"], {"now_uses.py": (["claims.py"], [])}),
            3: ("closed", True, ["src/claims.py"], {"folded.py": (["claims.py"], [])}),
            4: ("closed", True, ["docs/x.md"], {"dropped.py": (["claims.py"], [])}),
            5: ("closed", False, ["src/abandoned.py"], {"abandoned.py": (["claims.py"], [])}),
            6: ("open", False, ["src/pending.py"], {"pending.py": (["claims.py"], [])}),
        },
        main,
    )
    chain = monitor.new_module_chain(gh)
    # proposed: three shipped, one folded in, one dropped without touching a match
    assert (chain["proposed"], chain["checked"], chain["open"]) == (5, 4, 1)
    assert chain["changed"] == 2  # now_uses and folded
    counts = monitor._feature_scan_counts(chain)
    assert (counts["acted_on"], counts["outcome_success"]) == (2, 2)
    assert "2 of 5 since 2026-12-24 (retire if 0 of the first 15)" in counts["success_scope"]


def test_no_new_module_is_a_measured_zero_and_a_failed_read_is_not():
    quiet = monitor.new_module_chain(GitHub({}, {"claims.py": "", "capacity.py": ""}))
    assert (quiet["proposed"], quiet["changed"]) == (0, 0)
    assert "0 of 0 since 2026-12-24" in monitor._feature_scan_counts(quiet)["success_scope"]
    unborn = monitor.new_module_chain(GitHub({}, {}, live=False))
    assert "not on main yet" in monitor._feature_scan_counts(unborn)["success_scope"]
    flagged = {1: ("open", False, [], {"a.py": (["claims.py"], [])})}
    for path in (
        "commits?",
        "contents/src?",
        "actions/",
        "commits/h",
        "check-suites/",
        "check-runs/",
    ):
        assert monitor.new_module_chain(GitHub(flagged, {}, broken=path)) is None, path
    assert set(monitor._feature_scan_counts(None).values()) == {None}
    assert monitor._new_module_situations({"new_modules": None}) is None
