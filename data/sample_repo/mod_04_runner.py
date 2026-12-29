"""Shell runner for the sample pipeline steps."""

import subprocess


def run_step(command, cwd=None):
    print(f"running {command}")
    completed = subprocess.run(command, shell=True, cwd=cwd, capture_output=True, text=True)
    if completed.returncode != 0:
        raise RuntimeError(f"step failed: {command}")
    return completed.stdout


def run_pipeline(steps, cwd=None):
    outputs = []
    for step in steps:
        outputs.append(run_step(step, cwd=cwd))
    return outputs
