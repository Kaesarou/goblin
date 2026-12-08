import os
from pathlib import Path
import re
import subprocess

import pytest


@pytest.mark.parametrize("filename", ["deploy_release.sh", "deploy_alpaca_release.sh"])
@pytest.mark.parametrize("free,used,expected", [
    (5242880, 84, 0), (5242879, 70, 75), (8000000, 85, 75),
])
def test_disk_reserve_fails_before_deployment(tmp_path, filename, free, used, expected):
    script = Path(__file__).resolve().parents[2] / "scripts" / filename
    source = script.read_text()
    function = re.search(r"^check_disk_reserve\(\) \{.*?^\}", source, re.M | re.S).group()
    fake = tmp_path / "df"
    fake.write_text("#!/bin/sh\nprintf '%s\\n' 'Filesystem 1024-blocks Used Available Capacity Mounted' "
                    f"'/dev/test 40000000 20000000 {free} {used}% /'\n")
    fake.chmod(0o755)
    result = subprocess.run(["bash", "-c", 'set -Eeuo pipefail\napp_dir=/opt/test\n' + function
                             + "\ncheck_disk_reserve"],
                            env={**os.environ, "PATH": str(tmp_path) + ":" + os.environ["PATH"]},
                            capture_output=True)
    assert result.returncode == expected
    assert source.index("\ncheck_disk_reserve\n") < source.index('docker pull "$image"')
    assert source.index('docker pull "$image"\ncheck_disk_reserve') < source.index("prepared_compose stop")


@pytest.mark.parametrize("filename,broker", [
    ("deploy_release.sh", "etoro_demo"), ("deploy_alpaca_release.sh", "alpaca_demo"),
])
@pytest.mark.parametrize("mode,expected", [
    ("ok", 0), ("old-unit", 75), ("partial", 75), ("verify-failed", 75),
    ("sudo-denied", 75),
])
def test_archive_gate_blocks_before_stop(tmp_path, filename, broker, mode, expected):
    script = Path(__file__).resolve().parents[2] / "scripts" / filename
    source = script.read_text()
    function = re.search(r"^check_research_archive\(\) \{.*?^\}", source, re.M | re.S).group()
    fake = tmp_path / "systemctl"
    fake.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$CALLS"\n'
        'if [ "$1" = show ]; then\n'
        '  if [ "$MODE" = old-unit ]; then echo ExecStart=publisher; else echo "argv[]=publisher --require-complete ;"; fi\n'
        'elif [ "$2" = goblin-log-publisher.service ] && [ "$MODE" = partial ]; then exit 75\n'
        'elif [ "$2" != goblin-log-publisher.service ] && [ "$MODE" = verify-failed ]; then exit 1\n'
        'fi\n'
    )
    fake.chmod(0o755)
    sudo = tmp_path / "sudo"
    sudo.write_text(
        "#!/bin/sh\n"
        'test "$#" -eq 4 && test "$1" = -n && test "$2" = /usr/bin/systemctl '
        '&& test "$3" = start || exit 99\n'
        'if [ "$MODE" = sudo-denied ]; then exit 1; fi\n'
        'shift 2\n'
        'exec systemctl "$@"\n'
    )
    sudo.chmod(0o755)
    calls = tmp_path / "calls"
    result = subprocess.run(["bash", "-c", "set -Eeuo pipefail\n" + function
                             + "\ncheck_research_archive " + broker],
                            env={**os.environ, "PATH": str(tmp_path) + ":" + os.environ["PATH"],
                                 "CALLS": str(calls), "MODE": mode}, capture_output=True)
    assert result.returncode == expected
    assert source.index("\ncheck_research_archive " + broker) < source.index("prepared_compose stop")
    actual = calls.read_text()
    assert ("start goblin-log-publisher.service" in actual) == (mode not in ("old-unit", "sudo-denied"))
    assert ("start goblin-log-verify-active@" + broker + ".service" in actual) == (mode in ("ok", "verify-failed"))
