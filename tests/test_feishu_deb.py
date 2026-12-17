from contextlib import contextmanager, nullcontext
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import official_apt


class DownloadedFeishuTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.directory = self.home / '.config/LarkShell/update/update_downloading'
        self.directory.mkdir(parents=True)

    def build(self, version, package='bytedance-feishu-stable', arch='amd64', resource=None):
        with tempfile.TemporaryDirectory() as work:
            control = Path(work) / 'DEBIAN'
            control.mkdir()
            (control / 'control').write_text(f'Package: {package}\nVersion: {version}\n'
                                             f'Architecture: {arch}\nMaintainer: Test <test@example.org>\n'
                                             'Description: Inert test package\n')
            if resource is not None:
                target = Path(work) / 'opt/bytedance/feishu/webcontent/resource.asar'
                target.parent.mkdir(parents=True)
                target.write_bytes(resource)
            archive = self.directory / 'test.deb'
            subprocess.run(['dpkg-deb', '--root-owner-group', '--build', work, str(archive)],
                           check=True, capture_output=True)
        checksum = hashlib.md5(archive.read_bytes(), usedforsecurity=False).hexdigest()
        path = self.directory / f'{checksum}-{"a" * 32}-2th.deb'
        return archive.rename(path)

    def test_status_selects_only_the_highest_valid_download_for_this_package(self):
        from feishu_deb import find_download
        self.build('1.0')
        self.build('2.0')
        wanted = self.build('2.10')
        self.build('10.0', arch='arm64')
        self.build('11.0', package='unrelated')
        incomplete = self.build('12.0')
        with incomplete.open('r+b') as stream:
            stream.truncate(incomplete.stat().st_size - 20)
        outside = self.build('13.0')
        outside.rename(self.home / outside.name)
        outside.symlink_to(self.home / outside.name)
        self.assertEqual(find_download(self.home, os.getuid(), '1.0', 'amd64'),
                         dict(downloaded=wanted.name, version='2.10'))
        self.assertEqual(find_download(self.home, os.getuid(), '2.10', 'amd64'), {})

    def test_candidate_is_rechecked_and_cannot_upgrade_other_packages(self):
        from feishu_deb import review
        downloaded = self.build('2.0')
        simulation = 'Inst bytedance-feishu-stable [1.0] (2.0 local-deb [amd64])\n'
        with patch('feishu_deb.installed_package', return_value=('1.0', 'amd64', False)), \
                patch('feishu_deb.backend.run', return_value=simulation) as apt:
            with official_apt.workdir() as work:
                plan = review(self.home, os.getuid(), downloaded.name, work)
                self.assertEqual(plan['previous'], '1.0')
                self.assertEqual(plan['version'], '2.0')
                self.assertIn('--only-upgrade', apt.call_args.args[0])
            apt.return_value = simulation + 'Inst unrelated (1.0 stable [amd64])\n'
            with official_apt.workdir() as work, self.assertRaisesRegex(RuntimeError, '其他软件包'):
                review(self.home, os.getuid(), downloaded.name, work)

    def test_upgrade_repairs_a_mismatched_resource_using_the_approved_archive(self):
        from feishu_deb import apply, installed_resource, review

        original = b'resource from the approved 2.0 archive'
        download = self.build('2.0', resource=original)
        account_id = os.getuid() or 65534
        if os.getuid() == 0:
            os.chown(download, account_id, -1)
        installed = self.home / 'resource.asar'
        simulation = 'Inst bytedance-feishu-stable [1.0] (2.0 local-deb [amd64])\n'

        def install(*args):
            installed.write_bytes(b'resource from a different version')

        @contextmanager
        def test_directory():
            descriptor = os.open(self.home, os.O_RDONLY | os.O_DIRECTORY)
            try:
                yield descriptor
            finally:
                os.close(descriptor)

        def root_owned_resource(*args):
            digest, _, mode = installed_resource(*args)
            return digest, 0, mode

        with patch('feishu_deb.installed_package', return_value=('1.0', 'amd64', False)), \
                patch('feishu_deb.backend.run', return_value=simulation), \
                patch('feishu_deb.os.geteuid', return_value=0), \
                patch('feishu_deb.pwd.getpwuid', return_value=SimpleNamespace(
                    pw_uid=account_id, pw_dir=self.home)), \
                patch('feishu_deb.RESOURCE_PATH', installed), \
                patch('feishu_deb.resource_directory', test_directory), \
                patch('feishu_deb.installed_resource', root_owned_resource), \
                patch('feishu_deb.apt_pkg.SystemLock', nullcontext), \
                patch('official_apt.LOCK', self.home / 'update.lock'), \
                patch('official_apt.local_version', return_value='2.0'), \
                patch('official_apt.install_approved_archives', side_effect=install), \
                official_apt.workdir() as work:
            plan = review(self.home, account_id, download.name, work)
            apply(download.name, official_apt.plan_digest(plan), None)

        self.assertEqual(installed.read_bytes(), original)

    def test_resource_check_retries_a_transient_dpkg_lock(self):
        from feishu_deb import apt_pkg, resource_system_lock

        @contextmanager
        def busy():
            raise apt_pkg.Error('dpkg lock busy')
            yield

        with patch('feishu_deb.apt_pkg.SystemLock', side_effect=[busy(), nullcontext()]) as lock, \
                patch('feishu_deb.time.sleep'):
            with resource_system_lock():
                self.assertEqual(lock.call_count, 2)
