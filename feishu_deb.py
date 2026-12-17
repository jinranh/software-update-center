"""Review an update package downloaded by the local Feishu client."""
from contextlib import ExitStack, contextmanager
import fcntl
import hashlib
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile

import apt_pkg
import backend


PACKAGE = 'bytedance-feishu-stable'
DOWNLOAD_DIR = Path('.config/LarkShell/update/update_downloading')
DOWNLOAD_NAME = re.compile(r'(?P<checksum>[0-9a-f]{32})-[0-9a-f]{32}(?:-[a-zA-Z0-9_-]+)?\.deb')
ARCHIVE_NAME = 'feishu-update.deb'
RESOURCE_MEMBER = 'opt/bytedance/feishu/webcontent/resource.asar'
RESOURCE_PATH = Path('/') / RESOURCE_MEMBER
# APT must acquire the staged local file for its dpkg hook to see the file path.
INSTALL = ['/usr/bin/apt-get', '-o', 'DPkg::Lock::Timeout=180', '--no-remove',
           '--no-install-recommends', '--only-upgrade',
           '-o', 'Dir::Etc::sourcelist=/dev/null', '-o', 'Dir::Etc::sourceparts=-',
           '-o', 'Dir::Cache::pkgcache=', '-o', 'Dir::Cache::srcpkgcache=']


def installed_package():
    try:
        status, wanted, version, arch = backend.run([
            '/usr/bin/dpkg-query', '-W',
            '-f', '${db:Status-Status}\t${db:Status-Want}\t${Version}\t${Architecture}',
            PACKAGE,
        ]).split('\t')
    except (RuntimeError, ValueError):
        return '', '', False
    return (version, arch, wanted == 'hold') if status == 'installed' else ('', '', False)


@contextmanager
def download_directory(home):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        directory = os.open(home, flags)
        stack.callback(os.close, directory)
        for component in DOWNLOAD_DIR.parts:
            directory = os.open(component, flags, dir_fd=directory)
            stack.callback(os.close, directory)
        yield directory


@contextmanager
def open_download(directory, filename, uid):
    match = DOWNLOAD_NAME.fullmatch(filename)
    if not match:
        raise RuntimeError('安装包文件名与飞书下载格式不符。')
    descriptor = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(descriptor, 'rb') as stream:
        entry = os.fstat(descriptor)
        if not stat.S_ISREG(entry.st_mode) or entry.st_uid != uid:
            raise RuntimeError('飞书安装包必须是当前用户拥有的普通文件。')
        yield stream, match['checksum']


def metadata(stream):
    descriptor = stream.fileno()
    result = subprocess.run([
        '/usr/bin/dpkg-deb', '--show', '--showformat=${Package}\t${Version}\t${Architecture}',
        f'/proc/self/fd/{descriptor}',
    ], pass_fds=(descriptor,), capture_output=True, text=True, timeout=10, check=True)
    return result.stdout.split('\t')


def verified_bytes(stream, checksum, destination=None):
    filename_digest = hashlib.md5(usedforsecurity=False)
    approved_digest = hashlib.sha256()
    stream.seek(0)
    for chunk in iter(lambda: stream.read(1024 * 1024), b''):
        filename_digest.update(chunk)
        if destination is not None:
            destination.write(chunk)
            approved_digest.update(chunk)
    if filename_digest.hexdigest() != checksum:
        raise RuntimeError('飞书安装包还在下载或内容校验失败。')
    return approved_digest.hexdigest()


def find_download(home, uid, installed, arch):
    newest = installed
    candidate = {}
    try:
        with download_directory(home) as directory:
            for filename in sorted(os.listdir(directory)):
                if not DOWNLOAD_NAME.fullmatch(filename):
                    continue
                try:
                    with open_download(directory, filename, uid) as (stream, checksum):
                        package, version, architecture = metadata(stream)
                        if (package == PACKAGE and architecture == arch
                                and apt_pkg.version_compare(version, newest) > 0):
                            verified_bytes(stream, checksum)
                            candidate = dict(downloaded=filename, version=version)
                            newest = version
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                    continue
    except OSError:
        pass
    return candidate


def review(home, uid, filename, scratch):
    from official_apt import changes_from_simulation

    previous, arch, held = installed_package()
    if not previous or held:
        raise RuntimeError('飞书未安装或已锁定版本，请重新检查。')
    archive = scratch / ARCHIVE_NAME
    try:
        with download_directory(home) as directory, \
                open_download(directory, filename, uid) as (stream, checksum):
            package, version, architecture = metadata(stream)
            if (package != PACKAGE or architecture != arch
                    or apt_pkg.version_compare(version, previous) <= 0):
                raise RuntimeError('选中的包不是适用于本机的飞书新版。')
            with archive.open('xb') as output:
                digest = verified_bytes(stream, checksum, output)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise RuntimeError('飞书安装包已移除、仍在下载，或无法读取。请重新检查。') from error
    # Review the copied file that will actually be installed.
    with archive.open('rb') as stream:
        if metadata(stream) != [package, version, architecture]:
            raise RuntimeError('读取期间飞书安装包已变化。请重新检查。')
    simulation = backend.run([*INSTALL, '--simulate', 'install', str(archive)])
    if (changes_from_simulation(simulation) != [(PACKAGE, previous, version, arch)]
            or any(line.startswith(('Remv ', 'Purg ')) for line in simulation.splitlines())):
        raise RuntimeError('本次更新还会变更其他软件包，请先解决飞书的依赖要求。')
    source = str(home / DOWNLOAD_DIR / filename)
    return dict(source=source, previous=previous, version=version, downloaded=filename, archives=[
        dict(package=package, previous=previous, version=version, arch=arch, uri=source,
             file=ARCHIVE_NAME, sha256=digest),
    ])


def stage_resource(archive, destination):
    staged = False
    try:
        with subprocess.Popen(['/usr/bin/dpkg-deb', '--fsys-tarfile', str(archive)],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
            with process.stdout as stream:
                with tarfile.open(fileobj=stream, mode='r|') as payload:
                    for member in payload:
                        if member.name.removeprefix('./') != RESOURCE_MEMBER:
                            continue
                        if staged or not member.isfile() or member.size == 0:
                            raise RuntimeError('飞书安装包中的共享资源条目无效。')
                        with payload.extractfile(member) as source, destination.open('xb') as target:
                            shutil.copyfileobj(source, target, length=1024 * 1024)
                        staged = True
                with open(os.devnull, 'wb') as discard:
                    shutil.copyfileobj(stream, discard, length=1024 * 1024)
            if process.wait():
                raise RuntimeError('无法读取飞书安装包中的共享资源。')
    except (OSError, tarfile.TarError) as error:
        raise RuntimeError('无法读取飞书安装包中的共享资源。') from error
    return staged


def verify_resource(expected, version):
    from official_apt import local_version, sha256_file

    target = RESOURCE_PATH
    digest = sha256_file(expected)
    try:
        existing = target.lstat()
    except FileNotFoundError:
        existing = None
    if existing is not None:
        if not stat.S_ISREG(existing.st_mode):
            raise RuntimeError('飞书已升级，但共享资源路径不是普通文件。')
        if sha256_file(target) == digest:
            return '已校验飞书共享资源。'
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix='.resource.asar-', delete=False) as copy:
            staged = Path(copy.name)
            try:
                with expected.open('rb') as source:
                    shutil.copyfileobj(source, copy, length=1024 * 1024)
                copy.flush()
                os.fchmod(copy.fileno(), 0o644)
                if sha256_file(staged) != digest or local_version(PACKAGE) != version:
                    raise RuntimeError('飞书版本或共享资源在恢复期间变化。')
                os.replace(staged, target)
            finally:
                staged.unlink(missing_ok=True)
        if sha256_file(target) != digest:
            raise RuntimeError('飞书共享资源恢复后校验失败。')
    except OSError as error:
        raise RuntimeError('飞书已升级，但无法恢复共享资源。') from error
    return '已从本次安装包恢复并校验飞书共享资源。'


def apply(filename, expected, runner):
    from official_apt import LOCK, install_approved_archives, local_version, plan_digest, workdir

    if os.geteuid() != 0:
        raise RuntimeError('需要本机管理员授权。')
    account = pwd.getpwuid(int(os.environ.get('SUDO_UID', '0')))
    if not account.pw_uid or not re.fullmatch('[0-9a-f]{64}', expected):
        raise RuntimeError('无效的飞书安装确认。')
    LOCK.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    with LOCK.open('a') as lock, workdir() as scratch:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        plan = review(Path(account.pw_dir), account.pw_uid, filename, scratch)
        if plan_digest(plan) != expected:
            raise RuntimeError('飞书安装包或已安装版本有变化。请返回窗口重新审查。')
        resource = scratch / 'resource.asar'
        has_resource = stage_resource(scratch / ARCHIVE_NAME, resource)
        install_approved_archives(scratch, plan['archives'], runner,
                                  [*INSTALL, 'install', str(scratch / ARCHIVE_NAME)])
        if local_version(PACKAGE) != plan['version']:
            raise RuntimeError('dpkg 未报告所选飞书版本已安装。')
        print(f"已核对飞书安装版本：{plan['version']}", flush=True)
        print(verify_resource(resource, plan['version']) if has_resource else
              '本次安装包未包含已知路径的飞书共享资源。', flush=True)
