"""Exercise the installed helper and APT lock hook using inert Feishu DEBs."""
import hashlib
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
import tempfile


ROOT = Path('/usr/lib/software-update-center')
sys.path.insert(0, str(ROOT))
from feishu_deb import DOWNLOAD_DIR, PACKAGE, RESOURCE_PATH
from official_apt import local_version, plan_digest


def build_package(root, version, change_resource=False):
    control = root / version / 'DEBIAN'
    control.mkdir(parents=True)
    (control / 'control').write_text(
        f'Package: {PACKAGE}\nVersion: {version}\nArchitecture: amd64\n'
        'Maintainer: Test <test@example.org>\nDescription: Inert Feishu update fixture\n')
    resource = control.parent / RESOURCE_PATH.relative_to('/')
    resource.parent.mkdir(parents=True)
    resource.write_bytes(f'resource for {version}\n'.encode())
    if change_resource:
        postinst = control / 'postinst'
        postinst.write_text(f'#!/bin/sh\nset -e\nprintf "wrong version\\n" > {RESOURCE_PATH}\n')
        postinst.chmod(0o755)
    archive = root / f'{version}.deb'
    subprocess.run(['dpkg-deb', '--root-owner-group', '--build', str(control.parent), str(archive)],
                   check=True)
    return archive


def main():
    hosted_runner = (os.environ.get('GITHUB_ACTIONS') == 'true'
                     and os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted')
    if os.geteuid() != 0 or not (hosted_runner or Path('/.dockerenv').is_file()):
        raise SystemExit('Run only as root in a disposable test environment')
    if local_version(PACKAGE):
        raise SystemExit('The Feishu package must be absent before this test')
    user = pwd.getpwnam(os.environ.get('SUDO_USER', 'tester'))
    assert user.pw_uid != 0
    prefix = ['runuser', '-u', user.pw_name, '--', '/usr/bin/python3']
    with tempfile.TemporaryDirectory(prefix='suc-feishu-fixture-') as tmp:
        root = Path(tmp)
        subprocess.run(['dpkg', '-i', str(build_package(root, '1.0'))], check=True)
        package = build_package(root, '2.0', change_resource=True).read_bytes()
        directory = Path(user.pw_dir)
        for part in DOWNLOAD_DIR.parts:
            directory /= part
            if not directory.exists():
                directory.mkdir()
                os.chown(directory, user.pw_uid, user.pw_gid)
        checksum = hashlib.md5(package, usedforsecurity=False).hexdigest()
        download = directory / f'{checksum}-{"a" * 32}-2th.deb'
        download.write_bytes(package)
        os.chown(download, user.pw_uid, user.pw_gid)
        check = [*prefix, str(ROOT / 'official_apt.py'), 'status']
        row = json.loads(subprocess.check_output(check))['apps']['feishu']
        assert (row['installed'], row['version'], row['downloaded']) == ('1.0', '2.0', download.name), row
        plan = json.loads(subprocess.check_output([
            *prefix, str(ROOT / 'official_apt.py'), 'plan-downloaded', 'feishu', download.name,
        ]))
        command = [*prefix, str(ROOT / 'install.py'), 'a' * 32,
                   '--official', 'apply-downloaded', 'feishu', download.name, plan_digest(plan)]
        download.write_bytes(package + b'x')
        changed = subprocess.run(command, input='\n', text=True, stdout=subprocess.PIPE,
                                 stderr=subprocess.STDOUT, timeout=30)
        assert changed.returncode != 0 and '内容校验失败' in changed.stdout, changed.stdout
        assert local_version(PACKAGE) == '1.0'
        print('PASS changed archive rejected after authorization', flush=True)
        download.write_bytes(package)
        subprocess.run(command, input='y\n\n', text=True, check=True, timeout=90)
        assert local_version(PACKAGE) == '2.0'
        assert RESOURCE_PATH.read_bytes() == b'resource for 2.0\n'
        row = json.loads(subprocess.check_output(check))['apps']['feishu']
        assert row['installed'] == '2.0' and 'downloaded' not in row, row
        print('PASS downloaded Feishu upgraded, mismatched resource restored and update row cleared', flush=True)


if __name__ == '__main__':
    main()
