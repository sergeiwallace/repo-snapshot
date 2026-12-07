import sys

from repo_snapshot._foundation import run_cmd_sync


def test_timeout_keeps_the_last_output_so_a_slow_run_can_be_diagnosed():
    code = "import sys,time; print('progress 42%', file=sys.stderr, flush=True); time.sleep(30)"
    res = run_cmd_sync([sys.executable, "-c", code], timeout=2)
    assert res.timed_out
    assert res.returncode == 124
    assert "timed out after 2" in res.err
    assert "progress 42%" in res.err
