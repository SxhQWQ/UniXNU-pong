#!/usr/bin/env python3
"""Decrypt the macOS window images and sign the root policy fixtures in-repo.

Runs on a macOS runner before the first `unixnu build` so the engine root
policy preflight finds `device/scripts/policies/<profile>/<window>/`.
The AEA keys are captured in memory only; nothing secret is logged.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

PROFILE = 'macos-27.3-26C5035r'
WINDOWS = [
    ('OS', '141-22233-021.dmg', '84581E99-85BE-4957-AC53-2947E887B3E4'),
    ('SystemOS', '141-22145-021.dmg', '6678E466-2F88-4C56-9408-DC7361BAA0BA'),
    ('App', '141-22106-021.dmg', 'F2AEA010-C8EB-4AF8-92A9-4B90781CD668'),
]


def run(cmd, **kw):
    return subprocess.run(cmd, text=True, capture_output=True, **kw)


def decrypt_aea(aea: Path, out: Path) -> None:
    record = Path(str(out) + '.json')
    source = json.loads(Path(str(aea) + '.json').read_text())
    if out.is_file() and record.is_file():
        data = json.loads(record.read_text())
        if data.get('aea_sha256') == source.get('sha256') and data.get('size') == out.stat().st_size:
            print(f'cached: {out.name}')
            return
    result = run(['ipsw', 'fw', 'aea', '--key', str(aea)])
    keys = [line.strip() for line in result.stdout.splitlines() if line.strip().startswith('base64:')]
    if result.returncode or len(keys) != 1:
        sys.exit(f'could not fetch the AEA key of {aea.name}: {result.stderr.strip()[-300:]}')
    partial = Path(str(out) + '.partial')
    result = run(['/usr/bin/aea', 'decrypt', '-i', str(aea), '-o', str(partial), '-key-value', keys[0]])
    if result.returncode:
        partial.unlink(missing_ok=True)
        sys.exit(f'aea decrypt of {aea.name} failed: {result.stderr.strip()[-300:]}')
    partial.rename(out)
    record.write_text(json.dumps({'aea_sha256': source['sha256'], 'size': out.stat().st_size}, indent=2) + '\n')
    print(f'decrypted: {out.name} ({out.stat().st_size} bytes)')


def main():
    if sys.platform != 'darwin':
        sys.exit('AEA decryption needs macOS (/usr/bin/aea)')
    core = Path(__file__).resolve().parents[2] / 'unixnu'
    ip = core / 'out/ipsw/26C5035r'
    if subprocess.run(['command', '-v', 'ipsw'], capture_output=True).returncode != 0:
        subprocess.run(['brew', 'install', 'blacktop/tap/ipsw'], check=True)
    images = {}
    for name, stem, volume in WINDOWS:
        aea = ip / (stem + '.aea')
        out = ip / stem
        if not aea.is_file() and not out.is_file():
            sys.exit(f'{stem}: neither {aea} nor {out} exists - run `unixnu fetch` and `unixnu ipsw fetch` first')
        if aea.is_file():
            decrypt_aea(aea, out)
        images[name] = out
    status = run(['./unixnu', 'status', '--json'], cwd=core)
    if status.returncode:
        sys.exit(f'unixnu status failed: {status.stderr.strip()[-300:]}')
    work = json.loads(status.stdout).get('output') or 'out/pong/macos-27.3-26C5035r/pong_macos'
    work_path = (core / work).resolve() if not Path(work).is_absolute() else Path(work)
    print('work dir:', work_path)
    output = Path(__file__).resolve().parents[1] / 'scripts' / 'policies' / PROFILE
    cmd = ['python3', str(core / 'scripts/make-root-policies.py'),
           '--tree', str(work_path), '--output', str(output)]
    for name, _, volume in WINDOWS:
        cmd.append(f'--window={name}={images[name]}:{volume}')
    result = run(cmd, cwd=core)
    sys.stdout.write(result.stdout)
    if result.returncode:
        sys.exit(result.stderr[-2000:] or 'make-root-policies failed')
    for path in sorted(output.rglob('*')):
        if path.is_file():
            print(path.relative_to(output.parent), path.stat().st_size)
    print('root policy fixtures ready:', output)


if __name__ == '__main__':
    main()
