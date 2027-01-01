#!/usr/bin/env python3
"""Install Homebrew formulas from published Intel (x86_64) macOS bottles on ghcr.io.

Homebrew stopped publishing Intel bottles for several formulas; plain `brew install`
then compiles llvm/openssl/rust from source until the CI job times out. This helper
walks Homebrew's public OCI registry tags newest-first, locates a published Intel
macOS bottle (sequoia/sonoma/ventura/...), downloads its layer by sha256, links it
into /usr/local/Cellar + /usr/local/opt + /usr/local/bin, rewrites @@HOMEBREW_*
install names, and recursively installs missing runtime bottle dependencies.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PREFIX = "/usr/local"
CELLAR = f"{PREFIX}/Cellar"
OPT = f"{PREFIX}/opt"
GHCR_API = "https://ghcr.io/v2/homebrew/core"


def ghcr_repo(formula):
    return formula.replace("@", "/")
PLAT_PRIORITY = ("sequoia", "sonoma", "ventura", "monterey", "big_sur", "all")
INDEX_ACCEPT = (
    "application/vnd.oci.image.index.v1+json, "
    "application/vnd.docker.distribution.manifest.list.v2+json, "
    "application/vnd.oci.image.manifest.v1+json"
)


def run(cmd, check=True, capture=False):
    return subprocess.run(cmd, check=check, capture_output=capture, text=True)


def ghcr_json(path, accept=None):
    headers = {"User-Agent": "unixnu-ci-bottle"}
    if accept:
        headers["Accept"] = accept
    cmd = ["curl", "-fsSL", "--retry", "3", "-H", "Authorization: Bearer QQ=="]
    if accept:
        cmd += ["-H", f"Accept: {accept}"]
    cmd.append(f"{GHCR_API}/{path}")
    out = subprocess.check_output(cmd, text=True)
    return json.loads(out)


def download_blob(name, digest, dest):
    url = f"{GHCR_API}/{ghcr_repo(name)}/blobs/sha256:{digest}"
    run([
        "curl", "-fsSL", "--retry", "3",
        "-H", "Authorization: Bearer QQ==",
        "-o", str(dest), url,
    ])
    h = hashlib.sha256()
    with open(dest, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    if h.hexdigest() != digest:
        raise RuntimeError(f"{name}: sha256 mismatch for {digest}: got {h.hexdigest()}")


def version_key(tag):
    base = tag.split("_")[0].split("-")[0]
    nums = [int(x) for x in re.findall(r"\d+", base)[:5]]
    while len(nums) < 5:
        nums.append(0)
    rev = tag.split("_", 1)[1] if "_" in tag else "0"
    rev_n = int(rev) if rev.isdigit() else 0
    return (nums, rev_n, tag)


def find_intel_bottle(name, max_tags=40):
    repo = ghcr_repo(name)
    tags = ghcr_json(f"{repo}/tags/list").get("tags", [])
    tags = [t for t in tags if re.match(r"^\d", t)]
    tags.sort(key=version_key, reverse=True)
    for tag in tags[:max_tags]:
        try:
            idx = ghcr_json(f"{repo}/manifests/{tag}", accept=INDEX_ACCEPT)
        except Exception as exc:
            print(f"{name} tag {tag}: manifest fetch failed: {exc}", flush=True)
            continue
        manifests = idx.get("manifests")
        if not manifests:
            # Single-platform manifest (rare)
            manifests = [idx]
        chosen = None
        for plat in PLAT_PRIORITY:
            for m in manifests:
                ref = (m.get("annotations") or {}).get("org.opencontainers.image.ref.name", "")
                arch = (m.get("platform") or {}).get("architecture")
                os_name = (m.get("platform") or {}).get("os")
                if ref == f"{tag}.{plat}":
                    chosen = m
                    break
            if chosen:
                break
        if not chosen:
            continue
        ann = chosen.get("annotations") or {}
        bottle_digest = ann.get("sh.brew.bottle.digest")
        bottle_size = int(ann.get("sh.brew.bottle.size") or 0)
        if not bottle_digest:
            # Fetch inner OCI manifest to get layer digest
            inner = ghcr_json(f"{repo}/manifests/{chosen['digest']}", accept=INDEX_ACCEPT)
            layers = inner.get("layers") or []
            if not layers:
                continue
            bottle_digest = layers[0]["digest"].split(":", 1)[-1]
        deps = []
        tab_raw = ann.get("sh.brew.tab")
        if tab_raw:
            try:
                tab = json.loads(tab_raw)
                for rd in tab.get("runtime_dependencies") or []:
                    fn = rd.get("full_name") or rd.get("name")
                    if fn:
                        deps.append(fn)
            except Exception as exc:
                print(f"{name} {tag}: tab parse warning: {exc}", flush=True)
        return {"tag": tag, "digest": bottle_digest, "size": bottle_size, "deps": deps}
    return None


def fix_macho_names(keg_dir):
    prefix_cellar = f"{CELLAR}/"
    for root, dirs, files in os.walk(keg_dir):
        for fn in files:
            p = Path(root) / fn
            if p.is_symlink() or not p.is_file():
                continue
            try:
                out = subprocess.check_output(["otool", "-L", str(p)], stderr=subprocess.DEVNULL, text=True)
            except Exception:
                continue
            lines = out.splitlines()[1:]
            old_new = []
            for line in lines:
                dep = line.strip().split(" ")[0]
                if not dep.startswith("@@HOMEBREW_"):
                    continue
                new = dep.replace("@@HOMEBREW_PREFIX@@", PREFIX).replace("@@HOMEBREW_CELLAR@@", CELLAR)
                old_new.append((dep, new))
            if not old_new:
                continue
            cmd = ["install_name_tool"]
            for dep, new in old_new:
                cmd += ["-change", dep, new]
            cmd.append(str(p))
            subprocess.run(["sudo", "chmod", "u+w", str(p)], check=False)
            r = subprocess.run(["sudo"] + cmd, capture_output=True, text=True)
            if r.returncode != 0:
                print(f"install_name_tool warning on {p}: {r.stderr.strip()[:120]}", flush=True)


def link_keg(name, keg_path):
    opt_path = Path(OPT) / name
    run(["sudo", "ln", "-sfn", str(keg_path), str(opt_path)])
    bin_dir = keg_path / "bin"
    run(["sudo", "mkdir", "-p", f"{PREFIX}/bin"])
    if bin_dir.is_dir():
        for f in sorted(bin_dir.iterdir()):
            if f.name.startswith(".") or f.is_dir():
                continue
            run(["sudo", "ln", "-sfn", str(f), f"{PREFIX}/bin/{f.name}"], check=False)


class Installer:
    def __init__(self, dry_run=False):
        self.dry_run = dry_run
        self.done = set()
        self.stack = set()

    def keg_present(self, formula):
        return (Path(OPT) / formula).exists()

    def install_formula(self, formula, force=False):
        if not force and self.keg_present(formula):
            print(f"bottle: {formula} keg already present ({OPT}/{formula})", flush=True)
            self.done.add(formula)
            return
        if formula in self.stack:
            raise RuntimeError(f"dependency cycle at {formula}")
        self.stack.add(formula)
        info = find_intel_bottle(formula)
        if not info:
            raise RuntimeError(f"no Intel macOS bottle found for {formula} in recent tags")
        print(f"bottle: {formula} selected {info['tag']} ({info['size']//1024} KiB), deps={info['deps']}", flush=True)
        if self.dry_run:
            self.stack.discard(formula)
            self.done.add(formula)
            return info
        for dep in info["deps"]:
            if not self.keg_present(dep):
                print(f"bottle: installing runtime dependency {dep} of {formula}", flush=True)
                self.install_formula(dep)
        self.stack.discard(formula)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            archive = tmp_p / "bottle.tar.gz"
            download_blob(formula, info["digest"], archive)
            run(["tar", "xzf", str(archive), "-C", tmp])
            # Bottle top-level directory is the formula name
            cand_root = tmp_p / formula
            if not cand_root.is_dir():
                roots = [p for p in tmp_p.iterdir() if p.is_dir()]
                if len(roots) != 1:
                    raise RuntimeError(f"{formula}: unexpected bottle layout {list(tmp_p.iterdir())}")
                cand_root = roots[0]
            verdirs = [p for p in cand_root.iterdir() if p.is_dir()]
            if not verdirs:
                raise RuntimeError(f"{formula}: bottle contains no version directory")
            verdir = verdirs[0]
            dest_parent = Path(CELLAR) / formula
            dest = dest_parent / verdir.name
            run(["sudo", "mkdir", "-p", str(dest_parent)])
            if dest.exists():
                run(["sudo", "rm", "-rf", str(dest)])
            run(["sudo", "mv", str(verdir), str(dest)])
            fix_macho_names(dest)
            link_keg(formula, dest)
        self.done.add(formula)
        print(f"bottle: {formula} installed -> {OPT}/{formula}", flush=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--check", action="append", default=[], help="command name required on PATH; if missing, infer or error")
    p.add_argument("--map", action="append", default=[], help="cmd=formula mapping for --check names not in default map")
    p.add_argument("--keg", action="append", default=[], help="ensure /usr/local/opt/FORMULA exists")
    p.add_argument("--formula", action="append", default=[], help="force install FORMULA from Intel bottle")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    default_map = {
        "dtc": "dtc", "fdtget": "dtc", "fdtput": "dtc",
        "mformat": "mtools", "mcopy": "mtools", "mtools": "mtools",
        "lzfse": "lzfse", "zstd": "zstd", "pkg-config": "pkgconf", "pkgconf": "pkgconf",
        "bison": "bison", "unifdef": "unifdef", "glslangValidator": "glslang",
        "cmake": "cmake", "ninja": "ninja",
    }
    for m in args.map:
        k, v = m.split("=", 1)
        default_map[k] = v

    inst = Installer(dry_run=args.dry_run)
    for f in args.keg:
        inst.install_formula(f, force=False)
    for f in args.formula:
        inst.install_formula(f, force=True)
    for cmd in args.check:
        if shutil.which(cmd):
            print(f"check: {cmd} -> {shutil.which(cmd)}", flush=True)
            continue
        formula = default_map.get(cmd)
        if not formula:
            raise SystemExit(f"check: {cmd} missing and no formula mapping")
        print(f"check: {cmd} missing, installing {formula} from Intel bottle", flush=True)
        inst.install_formula(formula, force=True)
        if not shutil.which(cmd):
            raise SystemExit(f"after installing {formula}, {cmd} is still not on PATH")


if __name__ == "__main__":
    main()
