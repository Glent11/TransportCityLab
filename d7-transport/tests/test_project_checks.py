import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def run_check(script):
    result = subprocess.run(
        ["bash", str(ROOT / "scripts" / script)],
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=180,
    )
    assert result.returncode == 0, (
        f"{script} завершился с ошибкой.\n"
        f"STDOUT:\n{result.stdout}\n"
        f"STDERR:\n{result.stderr}"
    )


def test_privacy_check():
    run_check("check-privacy.sh")


def test_bus_check():
    run_check("check-bus.sh")
