#!/usr/bin/env python3
"""Build the TB710FU early screen-stage marker archive (diagnostic only).

The archive is compiled with the actual XNU C compile record, linked into the
kernel with -force_load and invalidates the kernel link output whenever its
digest changes, so a changed StageMark.c always reaches the linked kernel.
"""
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'build/tb710fu-stage'
RECORD = ROOT / 'build/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837/osfmk/DEVELOPMENT/startup.o.json'
SOURCES = ('StageMark.c',)


def package_dir():
    candidates = [ROOT / 'kits/tb710fu/Tb710fuStage', ROOT / 'package/Tb710fuStage']
    device = os.environ.get('UNIXNU_DEVICE')
    if device:
        candidates.append(Path(device) / 'package/Tb710fuStage')
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    raise SystemExit('Tb710fuStage package is missing')


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def rel(path):
    try:
        return str(Path(path).resolve().relative_to(ROOT))
    except ValueError:
        return str(path)


def link_input(identity):
    records = ROOT / 'build/xnu/ios-obj/DEVELOPMENT_ARM64_BCM2837'
    target = records / 'mach.development.bcm2837.unstripped.noctf'
    stamp = records / '.tb710fu-stage-link-input.json'
    for path in (target, stamp):
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise SystemExit('Stage link target/input must be an ordinary generated file')
    source = ROOT / '.cache/xnu-work'
    revision = subprocess.check_output(['git', '-C', str(source), 'rev-parse', 'HEAD'], text=True).strip()
    if revision != identity['xnu_revision']:
        raise SystemExit('Stage prepared XNU source differs from the device lock')
    saved = json.dumps(identity, indent=2) + '\n'
    previous = stamp.read_text() if stamp.is_file() else ''
    changed = previous != saved
    existed = target.is_file()
    if changed:
        target.unlink(missing_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', dir=records,
                                             prefix=stamp.name + '.', delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(saved)
            os.replace(temporary, stamp)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
    return {**identity, 'input_changed': changed, 'link_target': str(target),
            'link_target_removed': changed and existed, 'kernel_link_completed': False}


def compile_command(record, source, output, package):
    arguments = record['arguments']
    command = []
    index = 0
    replaced = False
    while index < len(arguments):
        value = arguments[index]
        if value == record['file']:
            command.append(str(source))
            replaced = True
        elif value == '-o':
            command.extend(['-o', str(output)])
            index += 1
        elif value in ('-MF', '-MT', '-MQ', '-MJ'):
            index += 1
        elif value in ('-MD', '-MMD', '-MP'):
            pass
        elif value == '-Xclang' and arguments[index + 1].startswith('-W'):
            index += 1
        elif not value.startswith('-W'):
            command.append(value)
        index += 1
    if not replaced:
        raise SystemExit('XNU C compilation record does not contain its source argument')
    command += ['-Wall', '-Wextra', '-Werror', '-mgeneral-regs-only',
                '-I', str(package), '-MD', '-MF', str(output.with_suffix('.d'))]
    target = __import__('kernel_target')
    command = [f'--target={target.TRIPLE}' if v.startswith('--target=') else v for v in command]
    return command


def main():
    if not RECORD.is_file():
        raise SystemExit(f'{RECORD} missing; build the minimal XNU kernel first')
    record = json.loads(RECORD.read_text().strip().rstrip(','))
    target = __import__('kernel_target')
    device = Path(os.environ['UNIXNU_DEVICE']).resolve() if os.environ.get('UNIXNU_DEVICE') else ROOT
    lock = json.loads((device / 'upstream.lock.json').read_text())
    flags = shlex.split(os.environ.get('XNU_EXTRA_CFLAGS', ''))
    link_flags = shlex.split(os.environ.get('XNU_EXTRA_LD_ARCHIVES', ''))
    archive = OUT / 'libTb710fuStage.a'
    if '-DXNU_TB710FU_STAGE=1' not in flags:
        raise SystemExit('Stage marker requires its explicit XNU hook macro')
    if link_flags.count('-Wl,-force_load,' + str(archive)) != 1:
        raise SystemExit('Select the exact stage archive once in EXTRA_LD_ARCHIVES')
    package = package_dir()
    OUT.mkdir(parents=True, exist_ok=True)
    for stale in (archive, OUT / 'build-report.json', OUT / 'archive-link-input.json'):
        stale.unlink(missing_ok=True)
    objects = []
    for name in SOURCES:
        source = package / name
        if not source.is_file():
            raise SystemExit(f'{source} missing')
        output = OUT / (source.stem + '.o')
        command = compile_command(record, source, output, package)
        (OUT / (source.stem + '.command.json')).write_text(json.dumps(
            {'directory': record['directory'], 'arguments': command}, indent=2) + '\n')
        result = subprocess.run(command, cwd=record['directory'], text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        (OUT / (source.stem + '.log')).write_text(result.stdout)
        if result.returncode:
            raise SystemExit(result.stdout[-6000:])
        target.check_object(output.read_bytes(), source.name)
        objects.append(output)
    archive.unlink(missing_ok=True)
    subprocess.run(['xcrun', 'ar', 'rcs', archive, *objects], check=True)
    report = {
        'archive': rel(archive),
        'archive_sha256': sha(archive),
        'objects': {name: sha(OUT / (Path(name).stem + '.o')) for name in SOURCES},
        'sources': {rel(package / name): sha(package / name) for name in SOURCES},
        'framework_revision': lock['unixnu']['commit'],
        'xnu_revision': lock['xnu_commit'],
        'diagnostic_only': True,
        'linked_into_kernel': False,
    }
    (OUT / 'build-report.json').write_text(json.dumps(report, indent=2) + '\n')
    identity = {'archive': rel(archive), 'archive_sha256': sha(archive),
                'framework_revision': lock['unixnu']['commit'], 'xnu_revision': lock['xnu_commit'],
                'recipe_sha256': sha(Path(__file__)), 'selected_link_flags': link_flags,
                'startup_cflags': flags}
    (OUT / 'archive-link-input.json').write_text(json.dumps(
        {**link_input(identity), 'archive_report_sha256': sha(OUT / 'build-report.json')}, indent=2) + '\n')
    print(archive)


if __name__ == '__main__':
    main()
