"""tests/conftest.py: no test writes the machine's capability ledger, and none needs to.

On 2026-12-07 a local run wrote 16 events into the live ledger: one test drove `switch_review.main()`
with only the Brain isolated, and `capabilities.REG` still resolved to `$ORCH_LOCAL_RUNTIME`. The
conftest now points `ORCH_CAPABILITIES_PATH` at a private copy before any test imports `capabilities`
(the redirect), and fails any test that writes the real ledger anyway (the guard). These tests pin
both layers, that the guarded path is the one `capabilities` itself resolves, and the guard's voice
at zero.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

import capabilities

TESTS = Path(__file__).resolve().parent
CONFTEST = TESTS / "conftest.py"
# The directory `capabilities` was imported from: `src/` in this repo, the root of the sync's flat copy.
SRC = Path(capabilities.__file__).resolve().parent


def _conftest():
    """The conftest module pytest loaded (never a second import, which would redirect again)."""
    for module in list(sys.modules.values()):
        path = getattr(module, "__file__", None)
        if path and Path(path).resolve() == CONFTEST:
            return module
    pytest.fail("tests/conftest.py is not loaded in this session")


def test_the_suite_runs_against_a_private_copy_never_the_real_ledger():
    cf = _conftest()
    assert cf.ledger_isolated() is None, cf.ledger_isolated()
    assert os.environ[cf.LEDGER_ENV] == str(cf.TEST_LEDGER)
    assert capabilities.REG == cf.TEST_LEDGER
    assert os.path.abspath(cf.TEST_LEDGER) not in cf._REAL_KEYS
    # Every default argument bound at import is the copy too.
    assert capabilities.renew.__kwdefaults__["path"] == cf.TEST_LEDGER


def test_a_second_execution_in_the_same_process_keeps_the_one_copy():
    """tests/test_tracked_test_inputs.py executes conftest.py again under another name. That re-run
    must reuse this process's copy, not make a second one and re-point the variable away from the
    copy the session's conftest names (which failed every whole-suite run, 2026-12-09)."""
    import importlib.util

    cf = _conftest()
    before = os.environ[cf.LEDGER_ENV]
    spec = importlib.util.spec_from_file_location("ledger_isolation_second_execution", CONFTEST)
    assert spec is not None and spec.loader is not None
    second = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = second  # dataclasses resolve annotations through sys.modules
    try:
        spec.loader.exec_module(second)
    finally:
        sys.modules.pop(spec.name, None)
    assert os.environ[cf.LEDGER_ENV] == before == str(cf.TEST_LEDGER)
    assert second.TEST_LEDGER == cf.TEST_LEDGER
    assert cf.ledger_isolated() is None, cf.ledger_isolated()


def _resolved_by_capabilities(environ: dict) -> Path:
    out = subprocess.run(
        [sys.executable, "-c", "import capabilities; print(capabilities.REG)"],
        env={**environ, "PYTHONPATH": str(SRC)},
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    ).stdout.strip()
    return Path(out)


def test_the_guarded_path_is_the_one_capabilities_resolves(tmp_path):
    """conftest's resolver against `capabilities` itself, with the variable unset and set."""
    cf = _conftest()
    unset = {k: v for k, v in os.environ.items() if k != cf.LEDGER_ENV}
    unset["ORCH_LOCAL_RUNTIME"] = str(tmp_path / "runtime")
    assert _resolved_by_capabilities(unset) == cf.resolve_ledger(unset)
    explicit = {**unset, cf.LEDGER_ENV: str(tmp_path / "named.json")}
    assert _resolved_by_capabilities(explicit) == cf.resolve_ledger(explicit)
    # The machine's default ledger is guarded whatever the session's variables say.
    assert os.path.abspath(cf.resolve_ledger({})) in cf._REAL_KEYS
    assert os.path.abspath(cf.REAL_LEDGER) in cf._REAL_KEYS
    # Every process this session starts is told which ledger is real.
    assert os.environ[cf.REAL_LEDGER_ENV] == str(cf.REAL_LEDGER)


def test_writing_the_real_ledger_is_refused_and_nothing_reaches_it(monkeypatch):
    """The hook itself, on a stand-in for the real ledger: the write raises and the file is unchanged."""
    cf = _conftest()
    stand_in = Path(cf._LEDGER_COPY_DIR) / "stand-in" / "capabilities.json"
    stand_in.parent.mkdir(exist_ok=True)
    stand_in.write_text("original\n")
    monkeypatch.setattr(cf, "_REAL_KEYS", {os.path.abspath(stand_in), os.path.realpath(stand_in)})
    monkeypatch.setattr(cf, "_REAL_NAMES", (stand_in.name,))
    monkeypatch.setattr(cf, "_LEDGER_HITS", [])
    with pytest.raises(PermissionError, match="real capability ledger"):
        stand_in.write_text("{}")
    tmp = stand_in.with_suffix(".tmp")
    tmp.write_text("{}")
    with pytest.raises(PermissionError):
        os.replace(tmp, stand_in)
    with pytest.raises(PermissionError):
        stand_in.unlink()
    assert stand_in.read_text() == "original\n"  # reads are allowed, and nothing was written
    assert len(cf._LEDGER_HITS) == 3
    cf._LEDGER_HITS.clear()  # this test's own hits are the point, not a failure


@pytest.mark.parametrize(
    ("event", "args", "hit"),
    [
        ("open", ("{real}", "r", os.O_RDONLY), None),
        ("open", ("{real}", None, os.O_RDONLY), None),
        ("open", ("{real}", "w", os.O_WRONLY), "open('w')"),
        ("open", ("{real}", "a", os.O_WRONLY), "open('a')"),
        ("open", ("{real}", "r+", os.O_RDWR), "open('r+')"),
        ("open", ("{real}", None, os.O_WRONLY | os.O_CREAT), "open"),
        ("os.rename", ("{real}.tmp", "{real}", None, None), "os.rename onto it"),
        ("os.rename", ("{real}", "/elsewhere/capabilities.json", None, None), "away from it"),
        ("os.remove", ("{real}", None), "os.remove"),
        ("open", ("{copy}", "w", os.O_WRONLY), None),
        ("os.rename", ("{copy}.tmp", "{copy}", None, None), None),
        ("open", ("/elsewhere/capabilities.json", "w", os.O_WRONLY), None),
        ("open renamed", ("{real}", "w", os.O_WRONLY), "open('w')"),
        ("os.rename renamed", ("{real}.tmp", "{real}", None, None), "os.rename onto it"),
    ],
)
def test_a_write_to_the_real_ledger_is_named_and_a_read_is_not(event, args, hit, monkeypatch):
    cf = _conftest()
    # Whatever the real ledger's file is called (the variable may name any file), the guard sees it.
    other = Path(cf.REAL_LEDGER).with_name("renamed-ledger.json")
    if "renamed" in event:
        event = event.replace(" renamed", "")
        monkeypatch.setattr(cf, "REAL_LEDGER", other)
        monkeypatch.setattr(cf, "_REAL_KEYS", {os.path.abspath(other), os.path.realpath(other)})
        monkeypatch.setattr(cf, "_REAL_NAMES", (other.name,))
    paths = {"real": str(cf.REAL_LEDGER), "copy": str(cf.TEST_LEDGER)}
    filled = tuple(a.format(**paths) if isinstance(a, str) else a for a in args)
    found = cf.ledger_write(event, filled)
    if hit is None:
        assert found is None
    else:
        assert found is not None and hit in found


def test_a_charged_report_fails_and_is_counted(monkeypatch):
    cf = _conftest()
    monkeypatch.setattr(cf, "_LEDGER_WRITERS", [])
    report = pytest.TestReport(
        nodeid="t.py::test_x",
        location=("t.py", 0, "test_x"),
        keywords={},
        outcome="passed",
        longrepr=None,
        when="call",
    )
    cf._LEDGER_HITS.append("os.rename onto it")
    cf._charge_ledger(report)
    assert report.outcome == "failed" and "REAL capability ledger" in str(report.longrepr)
    assert cf._LEDGER_HITS == []
    cf._count_ledger_writer(report)
    assert cf._LEDGER_WRITERS == ["t.py::test_x"]


def test_the_summary_prints_zero_and_says_when_it_is_not_isolated():
    cf = _conftest()
    drained = cf.ledger_summary_line(0)
    assert drained.endswith(f"tests that tried to write the real ledger {cf.REAL_LEDGER}: 0")
    assert "NOT ISOLATED, why" in cf.ledger_summary_line(0, not_isolated="why")
    # verify.py parses "<n> passed/failed/..." anywhere in the output: the line must not look like it.
    pattern = r"\d+ (passed|failed|errors?|skipped|xfailed|xpassed)"
    assert not re.search(pattern, drained) and not re.search(pattern, cf.ledger_summary_line(3))


def test_end_to_end_a_real_session_fails_the_writer_and_lets_the_copy_be_written(tmp_path):
    """A child pytest session with this conftest, whose real ledger is a file of this test's: a raw
    write to it is refused and fails that test, even when the code swallows the refusal; a write
    through `capabilities.REG` lands in the copy and passes; the real file never changes."""
    real = tmp_path / "runtime" / "capabilities.json"
    real.parent.mkdir()
    original = '{"capabilities": {}, "schema_version": 1}\n'
    real.write_text(original)
    tests = tmp_path / "checkout" / "tests"
    tests.mkdir(parents=True)
    (tests / "conftest.py").write_text(CONFTEST.read_text())
    (tests / "test_child.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "import capabilities\n\n\n"
        "def test_writes_the_real_ledger():\n"
        "    Path(os.environ['CHILD_REAL']).write_text('{}')\n\n\n"
        "def test_swallows_the_refusal():\n"
        "    try:\n"
        "        Path(os.environ['CHILD_REAL']).write_text('{}')\n"
        "    except OSError:\n"
        "        pass\n\n\n"
        "def test_writes_through_capabilities():\n"
        "    assert capabilities.REG != Path(os.environ['CHILD_REAL'])\n"
        "    capabilities.save({}, capabilities.REG)\n"
    )
    cf = _conftest()
    env = {**os.environ, "PYTHONPATH": str(SRC), "CHILD_REAL": str(real)}
    env[cf.LEDGER_ENV] = str(real)
    env.pop(cf.REAL_LEDGER_ENV)  # a fresh session on a machine whose ledger is `real`
    env.pop("PYTEST_ADDOPTS", None)
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-rA", "-p", "no:cacheprovider", "tests"],
        cwd=tests.parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    out = proc.stdout + proc.stderr
    outcomes = {}
    for line in out.splitlines():
        word, _, rest = line.partition(" ")
        if word in ("PASSED", "FAILED", "ERROR"):
            outcomes[rest.split(" - ")[0]] = word
    assert outcomes == {
        "tests/test_child.py::test_writes_the_real_ledger": "FAILED",
        "tests/test_child.py::test_swallows_the_refusal": "FAILED",
        "tests/test_child.py::test_writes_through_capabilities": "PASSED",
    }, out[-3000:]
    assert "REAL capability ledger" in out
    assert f"tests that tried to write the real ledger {real}: 2" in out
    assert real.read_text() == original
