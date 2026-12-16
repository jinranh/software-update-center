import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import official_apt


class DownloadedFeishuTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.directory = self.home / '.config/LarkShell/update/update_downloading'
        self.directory.mkdir(parents=True)

    def build(self, version, package='bytedance-feishu-stable', arch='amd64'):
        with tempfile.TemporaryDirectory() as work:
            control = Path(work) / 'DEBIAN'
            control.mkdir()
            (control / 'control').write_text(f'Package: {package}\nVersion: {version}\n'
                                             f'Architecture: {arch}\nMaintainer: Test <test@example.org>\n'
                                             'Description: Inert test package\n')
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
