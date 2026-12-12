"""SIGINT is observable through the ordinary CLI boundary."""

import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from mona import cli
from mona.contracts.cli import loads_envelope


@pytest.mark.parametrize("command", (("search", "SRR123456"), ("sync", "--offline")))
def test_sigint_writes_a_single_failure_and_exits_130(command, tmp_path):
    script = """
import signal
import sys
from mona import cli

def wait_for_signal(*_):
    print('ready', file=sys.stderr, flush=True)
    signal.pause()

cli._dispatch = wait_for_signal
raise SystemExit(cli.main())
"""
    environment = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[2] / "src"))
    with subprocess.Popen(
        (sys.executable, "-c", script, *command, "--json"),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=tmp_path, env=environment, text=True,
    ) as process:
        try:
            assert process.stderr.readline() == "ready\n"
            process.send_signal(signal.SIGINT)
            stdout, stderr = process.communicate(timeout=5)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate()
    assert process.returncode == 130
    assert not stderr and len(stdout.splitlines()) == 1
    report = loads_envelope(stdout)
    assert report.exit_status == 130
    assert report.operation.value == command[0]
    assert report.status == "failed"
    assert report.diagnostics[0].code == "interrupted"
    assert report.delta is None


def test_interrupt_while_initializing_parser_is_also_structured(monkeypatch, capsys):
    def interrupted():
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "make_parser", interrupted)
    assert cli.main(["--json", "status"]) == 130
    output = capsys.readouterr()
    assert not output.err
    report = loads_envelope(output.out)
    assert report.operation == "invocation"
    assert report.status == "failed"
    assert report.diagnostics[0].code == "interrupted"
