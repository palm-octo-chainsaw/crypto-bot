"""The last step of the release workflow: a pod that comes up and then crashes must fail the release."""
import os
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest

WORKFLOWS = Path(__file__).parent.parent / ".github" / "workflows"

# A clock that only moves when the step sleeps, and a pod whose state is the last one in $POD that it has reached.
CLUSTER = r"""
clock=0
date() { echo "$clock"; }
sleep() { clock=$((clock + $1)); }
kubectl() {
  local at state pod phase ready restarts out="${*: -1}"
  while read -r at state; do [ "$at" -gt "$clock" ] || pod=$state; done <<< "$POD"
  [ "$pod" != "unreachable" ] || return 1
  read -r phase ready restarts <<< "$pod"
  out=${out#jsonpath=}
  out=${out//"{.items[0].status.phase}"/$phase}
  out=${out//"{.items[0].status.containerStatuses[0].ready}"/$ready}
  echo "${out//"{.items[0].status.containerStatuses[0].restartCount}"/$restarts}"
}
"""


def _last_step(workflow):
    text = (WORKFLOWS / workflow).read_text()
    return dedent(text.split("- name: Verify container status\n")[1].split("run: |\n")[1])


@pytest.mark.parametrize("pod, passes", [
    pytest.param(["0 Running true 0"], True, id="stays up"),
    pytest.param(["0 Running true 0", "5 Running false 0", "8 Running true 1"], False, id="crashes while starting"),
    pytest.param(["0 Running true 0", "70 Running true 1"], False, id="crashes after a minute"),
    pytest.param(["0 Running true 2"], False, id="has crashed before the first look"),
    pytest.param(["0 Running false 0"], False, id="never ready"),
    pytest.param(["0 Pending", "25 Running true 0"], True, id="ready a little later"),
    pytest.param(["0 Running true 0", "15 unreachable", "35 Running true 0"], True, id="cluster out of reach for a moment"),
])
def test_a_release_passes_only_if_its_pod_stays_up(pod, passes):
    result = subprocess.run(["/bin/bash", "-e", "-c", CLUSTER + _last_step("docker-publish.yml")],
                            env={**os.environ, "POD": "\n".join(pod)}, capture_output=True, text=True, timeout=20)

    assert (result.returncode == 0) == passes, result.stdout + result.stderr
    assert ("::error::" in result.stdout) != passes


def test_the_smoke_run_tries_the_same_step():
    def commands(workflow):
        return [line for line in _last_step(workflow).splitlines() if not line.strip().startswith("#")]

    assert commands("verify-smoke.yml") == commands("docker-publish.yml")
