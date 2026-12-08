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
