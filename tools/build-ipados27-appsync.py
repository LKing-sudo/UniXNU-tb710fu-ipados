#!/usr/bin/env python3
"""Build the iPadOS 27 (24A446) AppSync runtime and a test IPA on macOS.

Mounts the pinned 24A446 OS disk image read-only, runs UniXNU's
scripts/appsync/build.py (the owner-signed adapter dylib, the ldid signer
library, unixnu-appinst and the patched installd, backboardd,
MobileInstallationHelperService and SpringBoard copies), keeps only the files
that differ from the OS image (the runtime is union-mounted over the sealed
system paths, so unchanged bundle resources come from the OS), and adds them
to the userland output tree (OUT/appsync/...) and its manifest.json.

A tiny unsigned arm64e test IPA is written to OUT/appsync-inbox/Tb710fuTest.ipa;
the board's app inbox daemon installs it on first boot through AppSync.
"""
import argparse
import hashlib
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROFILE = 'ipados-27.0.1-24A446'
HELPER = ('System/Library/PrivateFrameworks/MobileInstallation.framework/XPCServices/'
          'com.apple.MobileInstallationHelperService.xpc')
CORESERVICES = 'System/Library/CoreServices'
TEST_APP = 'Tb710fuTest.app'
TEST_IPA = 'appsync-inbox/Tb710fuTest.ipa'
MACHO_MAGIC = (b'\xcf\xfa\xed\xfe', b'\xce\xfa\xed\xfe', b'\xca\xfe\xba\xbe', b'\xca\xfe\xba\xbf')

TEST_SOURCE = r'''
#import <UIKit/UIKit.h>

@interface Tb710fuTestDelegate : UIResponder <UIApplicationDelegate>
@property (strong, nonatomic) UIWindow *window;
@end

@implementation Tb710fuTestDelegate
- (BOOL)application:(UIApplication *)application didFinishLaunchingWithOptions:(NSDictionary *)options
{
    self.window = [[UIWindow alloc] initWithFrame:UIScreen.mainScreen.bounds];
    UIViewController *controller = [[UIViewController alloc] init];
    controller.view.backgroundColor = UIColor.systemGreenColor;
    UILabel *label = [[UILabel alloc] initWithFrame:CGRectMake(0, 0, 360, 90)];
    label.text = @"TB710FU AppSync OK";
    label.textAlignment = NSTextAlignmentCenter;
    label.font = [UIFont boldSystemFontOfSize:26];
    label.numberOfLines = 2;
    label.autoresizingMask = UIViewAutoresizingFlexibleWidth | UIViewAutoresizingFlexibleTopMargin |
                             UIViewAutoresizingFlexibleBottomMargin;
    [controller.view addSubview:label];
    self.window.rootViewController = controller;
    [self.window makeKeyAndVisible];
    return YES;
}
@end

int main(int argc, char *argv[])
{
    @autoreleasepool {
        return UIApplicationMain(argc, argv, nil, NSStringFromClass(Tb710fuTestDelegate.class));
    }
}
'''


def sha(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


def run(*command, **kwargs):
    print('+ ' + ' '.join(str(part) for part in command), flush=True)
    subprocess.run([str(part) for part in command], check=True, **kwargs)


def os_image(unixnu, root):
    sys.path.insert(0, str(unixnu / 'scripts'))
    from unixnu.cli import parser as cli_parser
    from unixnu.config import Context
    from unixnu.ipsw import Ipsw
    context = Context(cli_parser().parse_args(['status', '-D', str(root), '--os', PROFILE]))
    return Ipsw(context).disk_image('OS')


def attach_image(image, work):
    mount = work / 'os-mount'
    mount.mkdir()
    command = ['hdiutil', 'attach', '-readonly', '-nobrowse', '-noverify', '-plist']
    try:
        output = subprocess.check_output(command + ['-mountpoint', str(mount), str(image)])
    except subprocess.CalledProcessError:
        # A multi-volume image rejects -mountpoint; let hdiutil pick the mount points.
        output = subprocess.check_output(command + [str(image)])
    attached = plistlib.loads(output)
    entities = attached.get('system-entities', [])
    mounts = [Path(entity['mount-point']) for entity in entities if entity.get('mount-point')]
    root = next((candidate for candidate in mounts if (candidate / 'sbin/launchd').is_file()), None)
    if root is None:
        detach_image(entities)
        raise SystemExit('mounted 24A446 OS image has no /sbin/launchd')
    return root, entities


def detach_image(entities):
    if not entities or not entities[0].get('dev-entry'):
        return
    device = entities[0]['dev-entry']
    for extra in ([], ['-force']):
        result = subprocess.run(['hdiutil', 'detach', *extra, device],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if result.returncode == 0:
            return


def build_test_ipa(out, work):
    sdk = subprocess.check_output(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'], text=True).strip()
    app = work / TEST_APP
    app.mkdir(parents=True)
    source = work / 'Tb710fuTest.m'
    source.write_text(TEST_SOURCE)
    binary = app / 'Tb710fuTest'
    run('xcrun', 'clang', '-target', 'arm64e-apple-ios27.0', '-isysroot', sdk, '-fobjc-arc', '-O2',
        '-Wall', '-Wextra', '-framework', 'UIKit', '-framework', 'Foundation', source, '-o', binary)
    subprocess.run(['codesign', '--remove-signature', str(binary)],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    info = {
        'CFBundleIdentifier': 'org.unixnu.tb710futest',
        'CFBundleExecutable': 'Tb710fuTest',
        'CFBundleName': 'Tb710fuTest',
        'CFBundleDisplayName': 'TB710FU Test',
        'CFBundleVersion': '1',
        'CFBundleShortVersionString': '1.0',
        'CFBundlePackageType': 'APPL',
        'CFBundleSupportedPlatforms': ['iPhoneOS'],
        'MinimumOSVersion': '27.0',
        'LSRequiresIPhoneOS': True,
        'UIDeviceFamily': [1, 2],
        'UIRequiredDeviceCapabilities': ['arm64'],
        'UILaunchScreen': {},
        'UISupportedInterfaceOrientations': ['UIInterfaceOrientationPortrait',
                                             'UIInterfaceOrientationLandscapeLeft',
                                             'UIInterfaceOrientationLandscapeRight'],
    }
    (app / 'Info.plist').write_bytes(plistlib.dumps(info, fmt=plistlib.FMT_XML))
    ipa = out / TEST_IPA
    ipa.parent.mkdir(parents=True, exist_ok=True)
    binary.chmod(0o755)
    with zipfile.ZipFile(ipa, 'w', zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(app.rglob('*')):
            if path.is_file():
                archive.write(path, 'Payload/' + TEST_APP + '/' + path.relative_to(app).as_posix())
    print(f'test IPA {ipa} ({ipa.stat().st_size} B)')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--unixnu', type=Path, required=True)
    parser.add_argument('--root', type=Path, default=ROOT)
    parser.add_argument('--out', type=Path, required=True, help='userland output directory with manifest.json')
    parser.add_argument('--os-image', type=Path)
    args = parser.parse_args()

    unixnu = args.unixnu.resolve()
    out = args.out.resolve()
    manifest_path = out / 'manifest.json'
    if not manifest_path.is_file():
        raise SystemExit(f'userland manifest missing: {manifest_path}')
    manifest = json.loads(manifest_path.read_text())
    image = args.os_image.resolve() if args.os_image else os_image(unixnu, args.root.resolve())

    with tempfile.TemporaryDirectory(prefix='ipados27-appsync-') as temporary:
        work = Path(temporary)
        root, entities = attach_image(image, work)
        try:
            build_dir = work / 'appsync'
            run(sys.executable, unixnu / 'scripts/appsync/build.py', '--os-root', root, '--output', build_dir)
            report = json.loads((build_dir / 'report.json').read_text())
            include = []
            filtered = []
            for path in sorted(build_dir.rglob('*')):
                if not path.is_file():
                    continue
                relative = path.relative_to(build_dir).as_posix()
                if relative == 'report.json':
                    continue
                if relative.startswith('lib/') or relative.startswith('libexec/'):
                    include.append(relative)
                elif relative.startswith('helper/'):
                    original = root / HELPER / relative[len('helper/'):]
                    if original.is_file() and sha(original) == sha(path):
                        filtered.append(relative)
                    else:
                        include.append(relative)
                elif relative.startswith('coreservices/'):
                    original = root / CORESERVICES / relative[len('coreservices/'):]
                    if original.is_file() and sha(original) == sha(path):
                        filtered.append(relative)
                    else:
                        include.append(relative)
                else:
                    raise SystemExit('unexpected AppSync output: ' + relative)
        finally:
            detach_image(entities)
            if args.os_image is None:
                # Free the downloaded OS image before the artifact upload; a later run re-fetches it.
                for stale in (image, Path(str(image) + '.json'), Path(str(image) + '.aea'),
                              Path(str(image) + '.aea.json')):
                    stale.unlink(missing_ok=True)

        target = out / 'appsync'
        if target.exists():
            shutil.rmtree(target)
        target.mkdir(parents=True)
        cdhashes = {}
        for relative in include:
            source = build_dir / relative
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
            destination.chmod(0o755 if relative in report['files'] or os.access(source, os.X_OK) else 0o644)
            key = 'appsync/' + relative
            manifest['files'][key] = {'sha256': sha(destination), 'bytes': destination.stat().st_size}
            entry = report['files'].get(relative)
            if entry:
                cdhashes[key] = entry['cdhash']
            else:
                with destination.open('rb') as stream:
                    if stream.read(4) in MACHO_MAGIC:
                        raise SystemExit('included Mach-O has no reported CDHash: ' + relative)
        (out / 'appsync-service.json').write_text(json.dumps(report, indent=2) + '\n')
        manifest['cdhashes'].update(cdhashes)
        manifest['appsync'] = {
            'target': report.get('target'),
            'build': report.get('build'),
            'scope': report.get('scope'),
            'dynamic_user_trust': report.get('dynamic_user_trust'),
            'signature_repair': report.get('signature_repair'),
            'cdhashes': cdhashes,
            'included': include,
            'filtered_unchanged': len(filtered),
        }
        build_test_ipa(out, work)
        manifest['files'][TEST_IPA] = {
            'sha256': sha(out / TEST_IPA), 'bytes': (out / TEST_IPA).stat().st_size}
        manifest_path.write_text(json.dumps(manifest, indent=2) + '\n')
        print(f'AppSync runtime: {len(include)} files included ({len(filtered)} unchanged bundle files filtered), '
              f'{len(cdhashes)} CDHashes added')


if __name__ == '__main__':
    main()
