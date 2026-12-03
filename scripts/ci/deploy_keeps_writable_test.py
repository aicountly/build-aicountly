#!/usr/bin/env python3
"""Runs the "Deploy API" and migrate steps' own shell from deploy-production.yml against a throwaway folder.

`ssh` is replaced by a stand-in that runs the remote command locally. api/writable and api/.env must keep
their inode, mode, time and content; stale code must go; an interrupted deploy must lose nothing and be
completed by the next one.
"""
import os, pathlib, shutil, stat, subprocess, sys, tempfile
import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
WF = yaml.safe_load((REPO / ".github/workflows/deploy-production.yml").read_text(encoding="utf-8"))
STEPS = {s.get("name"): s.get("run") for s in WF["jobs"]["deploy"]["steps"]}
DEPLOY = STEPS["Deploy API (server-php → public_html/api)"]
MIGRATE = STEPS["Migrate database and seed superadmin"]
failures = []


def check(ok, what):
    print(("  ok   " if ok else "  FAIL ") + what)
    if not ok:
        failures.append(what)


def put(path, text, mode=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    if mode:
        path.chmod(mode)


class Server:
    def __init__(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.home, self.src, self.bin = self.tmp / "home", self.tmp / "src", self.tmp / "bin"
        self.root = self.home / "public_html"
        self.api = self.root / "api"
        self.api.mkdir(parents=True)
        release = {"index.php": "new", ".htaccess": "new", "spark": "new", ".env.example": "new", "app/New.php": "new",
                   "vendor/codeigniter4/framework/x.php": "new", "tests/T.php": "never",
                   "bin/ops/find-php.sh": "echo /bin/true", "writable/uploads/.gitkeep": "never", ".env": "never"}
        for name, text in release.items():
            put(self.src / "server-php" / name, text)
        put(self.bin / "ssh", """#!/bin/bash
[ "$1" = -T ] && shift; shift
cd "$FAKE_HOME" || exit 1
[ -n "${FAIL_UPLOAD:-}" ] && { head -c 40 | bash -c "$1"; exit; }
exec bash -c "$*"
""", 0o755)
        # Dies on the Nth rename, as a killed session or a full disk would.
        put(self.bin / "mv", """#!/bin/bash
n=$(( $(cat "$COUNT" 2>/dev/null || echo 0) + 1 )); echo $n > "$COUNT"
[ -n "${DIE_AT:-}" ] && [ "$n" -ge "$DIE_AT" ] && exit 1
PATH=/usr/bin:/bin exec mv "$@"
""", 0o755)

    def seed(self):
        for name, text in {"index.php": "old", "app/Old.php": "old", "tests/T.php": "old", ".htaccess": "old",
                           ".env.bak.2026-01-01": "backup"}.items():
            put(self.api / name, text)
        put(self.api / ".env", "SECRET", 0o600)
        put(self.api / "writable/uploads/a/b.pdf", "upload", 0o640)
        put(self.api / "writable/session/s1", "session", 0o600)
        put(self.api / "writable/ops/beat.json", "beat")
        (self.api / "writable/uploads").chmod(0o2770)

    def state(self):
        out = []
        for p in [self.api / ".env", self.api / ".env.bak.2026-01-01", self.api / "writable", *sorted((self.api / "writable").rglob("*"))]:
            st = p.lstat()
            out.append((str(p.relative_to(self.api)), st.st_ino, st.st_mode, st.st_uid, st.st_mtime_ns,
                        p.read_text() if p.is_file() else ""))
        return out

    def run(self, script, **extra):
        count = self.tmp / "count"
        count.unlink(missing_ok=True)
        env = {**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}", "FAKE_HOME": str(self.home), "COUNT": str(count),
               "DEPLOY_ROOT": "public_html", "SUPER_ADMIN_EMAIL": "", "SUPER_ADMIN_PASSWORD": "", **extra}
        return subprocess.run(["bash", "-e", "-o", "pipefail", "-c", script], cwd=self.src, env=env, capture_output=True, text=True)

    def released(self, what="release"):
        check((self.api / "app/New.php").exists() and (self.api / "index.php").read_text() == "new", f"{what}: new code in place")
        check(not (self.api / "app/Old.php").exists() and not (self.api / "tests").exists(), f"{what}: stale code and tests gone")
        check(not list(self.root.glob(".api.*")) and not (self.root / "api.tgz").exists(), f"{what}: nothing left beside api/")


print("normal deploy, twice, then the migrate step")
s = Server(); s.seed(); before = s.state()
for _ in (1, 2):
    r = s.run(DEPLOY); check(r.returncode == 0, "deploy succeeded " + r.stderr)
    check(s.state() == before, "writable, .env and its backup: same inode, mode, owner, time and content")
s.released()
r = s.run(MIGRATE); check(r.returncode == 0, "migrate step succeeded " + r.stderr)
check(all(x[:4] == y[:4] for x, y in zip(before[3:], [e for e in s.state()[3:] if e[0] in {b[0] for b in before}])), "migrate step changes no mode")

print("every point an interrupted switch can stop at")
n = 0
for at in range(1, 40):
    s = Server(); s.seed(); before = s.state()
    r = s.run(DEPLOY, DIE_AT=str(at))
    if r.returncode == 0:
        break
    n = at
    if s.state() != before or s.run(DEPLOY).returncode != 0 or s.state() != before or not (s.api / "app/New.php").exists():
        check(False, f"interrupted at rename {at}")
check(n >= 5, f"stopped at each of {n} renames: runtime state intact, next deploy completes")
s.run(DEPLOY); s.released("after interruption")

print("upload cut short")
s = Server(); s.seed(); before = s.state()
check(s.run(DEPLOY, FAIL_UPLOAD="1").returncode != 0, "refused")
check(s.state() == before and (s.api / "app/Old.php").exists(), "nothing changed")

print("no .env on the server")
s = Server(); s.seed(); (s.api / ".env").unlink()
check(s.run(DEPLOY).returncode != 0 and (s.api / "app/Old.php").exists(), "refused before any change")

print("writable is a symlink")
s = Server(); s.seed(); shared = s.home / "shared"; shutil.move(str(s.api / "writable"), str(shared)); os.symlink(shared, s.api / "writable")
check(s.run(DEPLOY).returncode == 0 and (s.api / "writable").is_symlink() and (shared / "uploads/a/b.pdf").exists(), "link and target kept")
print("writable is a dangling symlink")
s = Server(); s.seed(); shutil.rmtree(s.api / "writable"); os.symlink(s.home / "gone", s.api / "writable")
check(s.run(DEPLOY).returncode != 0 and (s.api / "app/Old.php").exists(), "refused before any change")

check(WF["concurrency"]["cancel-in-progress"] is False, "a running deploy is never cancelled")
print("FAILED" if failures else "All deploy checks passed.")
sys.exit(1 if failures else 0)
