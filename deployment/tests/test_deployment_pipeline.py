#!/usr/bin/env python3
"""End-to-end and edge-case tests for deployment/preflight.sh, deploy.sh, rollback.sh, and manifest.json."""

from __future__ import annotations

import hashlib
import io
import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
DEPLOYMENT_DIR = REPO_ROOT / "deployment"
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

SHA_RE = re.compile(r"^sha256:[a-f0-9]{64}$")


def make_sha(label: str) -> str:
    return "sha256:" + hashlib.sha256(label.encode("utf-8")).hexdigest()


def make_commit(label: str) -> str:
    return hashlib.sha1(label.encode("utf-8")).hexdigest()


def find_bash() -> str:
    candidates: list[str] = []
    if os.name == "nt":
        git_exe = shutil.which("git")
        if git_exe:
            git_root = pathlib.Path(git_exe).resolve().parent.parent
            candidates.append(str(git_root / "usr" / "bin" / "bash.exe"))
            candidates.append(str(git_root / "bin" / "bash.exe"))
        candidates.extend(
            [
                r"C:\Program Files\Git\usr\bin\bash.exe",
                r"C:\Program Files\Git\bin\bash.exe",
                r"C:\Program Files (x86)\Git\usr\bin\bash.exe",
                r"C:\Program Files (x86)\Git\bin\bash.exe",
            ]
        )
    else:
        bash = shutil.which("bash")
        if bash:
            candidates.append(bash)
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    raise RuntimeError("Could not locate GNU bash executable for testing")


def to_posix_path(path: pathlib.Path) -> str:
    text = str(path.resolve())
    if os.name == "nt":
        drive, rest = os.path.splitdrive(text)
        if drive:
            return f"/{drive[0].lower()}{rest.replace(os.sep, '/')}"
    return text.replace(os.sep, "/")


def write_lf(path: pathlib.Path, content: str, executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.replace("\r\n", "\n").encode("utf-8"))
    if executable and os.name != "nt":
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def copy_lf(src: pathlib.Path, dst: pathlib.Path, executable: bool = False) -> None:
    write_lf(dst, src.read_text(encoding="utf-8"), executable=executable)


def write_tar_gz(target: pathlib.Path, files: dict[str, bytes]) -> None:
    with tarfile.open(target, "w:gz") as tf:
        for rel_path, data in files.items():
            info = tarfile.TarInfo(name=rel_path)
            info.size = len(data)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(data))


SITECUSTOMIZE_CODE = r"""
import errno
import io
import json
import os
import stat
import urllib.request

if not hasattr(os, "statvfs"):
    class _FakeStatVFS:
        f_bavail = 100 * 1024 * 1024
        f_frsize = 4096

    os.statvfs = lambda _path: _FakeStatVFS()

_lstat_rules_raw = os.environ.get("FAKE_LSTAT_RULES")
if _lstat_rules_raw:
    _lstat_rules = json.loads(_lstat_rules_raw)
    _orig_lstat = os.lstat

    class _FakeStatResult:
        def __init__(self, st_mode: int):
            self.st_mode = st_mode

    def _norm_key(p) -> str:
        return os.path.normcase(os.path.normpath(os.fspath(p)))

    _norm_rules = {_norm_key(k): v for k, v in _lstat_rules.items()}

    def _patched_lstat(path, *args, **kwargs):
        rule = _norm_rules.get(_norm_key(path))
        if rule is not None:
            if rule == "symlink":
                return _FakeStatResult(stat.S_IFLNK | 0o777)
            if rule == "eacces":
                raise PermissionError(errno.EACCES, "Permission denied", os.fspath(path))
            if rule == "eloop":
                raise OSError(errno.ELOOP, "Too many levels of symbolic links", os.fspath(path))
        return _orig_lstat(path, *args, **kwargs)

    os.lstat = _patched_lstat

_mock_release = os.environ.get("MOCK_GITHUB_RELEASE_JSON")
if _mock_release is not None:
    _orig_urlopen = urllib.request.urlopen

    class _FakeResp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()
            return False

    def _patched_urlopen(req, *args, **kwargs):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if url.startswith("https://api.github.com/repos/jason22016/mx-admin/releases/tags/v"):
            if _mock_release == "__FAIL__":
                raise RuntimeError("mocked release lookup failure")
            return _FakeResp(_mock_release.encode("utf-8"))
        return _orig_urlopen(req, *args, **kwargs)

    urllib.request.urlopen = _patched_urlopen
"""


FAKE_DOCKER_PY = r"""
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile

STATE_PATH = pathlib.Path(os.environ["FAKE_DOCKER_STATE"])


def load_state():
    return json.loads(STATE_PATH.read_text(encoding="utf-8"))


def save_state(state):
    STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")


def sha_of(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_compose_file(path: pathlib.Path) -> dict:
    raw = path.read_text(encoding="utf-8")
    stripped = raw.lstrip()
    if stripped.startswith("{"):
        data = json.loads(raw)
        app = data["services"]["app"]
        env = {}
        for k, v in app.get("environment", {}).items():
            if v is None:
                env[k] = None
            else:
                env[k] = str(v).replace("$$", "$")
        return {"image": app.get("image"), "environment": env}
    # Minimal YAML parser for test docker-compose.yml and compose.install.yml
    result = {"image": None, "environment": {}}
    in_env = False
    for line in raw.splitlines():
        if not line.strip() or line.strip().startswith("#"):
            continue
        m_img = re.match(r"^\s+image:\s*(.+?)\s*$", line)
        if m_img:
            result["image"] = m_img.group(1).strip().strip("'\"")
            in_env = False
            continue
        if re.match(r"^\s+environment:\s*$", line):
            in_env = True
            continue
        if in_env:
            if re.match(r"^\s{0,4}\S", line):
                in_env = False
                continue
            m_list = re.match(r"^\s+-\s+(.+?)\s*$", line)
            if m_list:
                item = m_list.group(1).strip()
                if (item.startswith("'") and item.endswith("'")) or (item.startswith('"') and item.endswith('"')):
                    item = item[1:-1]
                if "=" in item:
                    k, v = item.split("=", 1)
                    result["environment"][k.strip()] = v.replace("$$", "$")
                else:
                    result["environment"][item.strip()] = None
                continue
            m_kv = re.match(r"^\s+([A-Za-z0-9_]+):\s*(.*?)\s*$", line)
            if m_kv:
                k, v = m_kv.group(1), m_kv.group(2)
                if v in ("null", "~", ""):
                    result["environment"][k] = None
                else:
                    if (v.startswith("'") and v.endswith("'")) or (v.startswith('"') and v.endswith('"')):
                        v = v[1:-1]
                    result["environment"][k] = v.replace("$$", "$")
    return result


def admin_file_hashes(files: dict[str, str]) -> str:
    lines = []
    for rel in sorted(files):
        digest = hashlib.sha256(files[rel].encode("utf-8")).hexdigest()
        lines.append(f"{digest}  admin/{rel}")
    return "\n".join(lines) + ("\n" if lines else "")


def find_image(state, ref):
    if ref in state["tags"]:
        ref = state["tags"][ref]
    return state["images"].get(ref)


def main():
    args = sys.argv[1:]
    state = load_state()

    if not args:
        sys.exit(2)

    cmd = args[0]

    if cmd == "inspect":
        fmt = None
        targets = []
        i = 1
        while i < len(args):
            if args[i] == "--format":
                fmt = args[i + 1]
                i += 2
            else:
                targets.append(args[i])
                i += 1

        if targets == ["mx-server"]:
            c = state["containers"].get("mx-server")
            if not c:
                print("Error: No such object: mx-server", file=sys.stderr)
                sys.exit(1)
            if fmt is None:
                print(json.dumps([c]))
                return
            if fmt == "{{.Image}}":
                print(c["Image"])
                return
            if fmt == "{{.State.Running}}":
                print("true" if c["State"]["Running"] else "false")
                return
            if fmt == "{{.State.Running}} {{.State.Paused}} {{.State.Restarting}} {{.State.Status}} {{.Image}}":
                st = c["State"]
                running = "true" if st.get("Running") else "false"
                paused = "true" if st.get("Paused") else "false"
                restarting = "true" if st.get("Restarting") else "false"
                status = st.get("Status", "running" if st.get("Running") else "exited")
                print(f"{running} {paused} {restarting} {status} {c['Image']}")
                return
            raise SystemExit(f"Unsupported mx-server format: {fmt}")

        if targets == ["mongo", "redis"]:
            for name in targets:
                c = state["containers"][name]
                if fmt == "{{.Name}} {{.Id}} {{.State.StartedAt}}":
                    print(f'{c["Name"]} {c["Id"]} {c["State"]["StartedAt"]}')
                else:
                    raise SystemExit(f"Unsupported db format: {fmt}")
            return

        if targets == ["mongo"] and fmt == "{{.Image}}":
            print(state["containers"]["mongo"]["Image"])
            return

        raise SystemExit(f"Unsupported docker inspect args: {args}")

    if cmd == "image" and len(args) >= 2 and args[1] == "inspect":
        fmt = None
        targets = []
        i = 2
        while i < len(args):
            if args[i] == "--format":
                fmt = args[i + 1]
                i += 2
            else:
                targets.append(args[i])
                i += 1
        img = find_image(state, targets[0])
        if not img:
            print(f"Error: No such image: {targets[0]}", file=sys.stderr)
            sys.exit(1)
        if fmt == "{{.Id}}":
            print(img["Id"])
            return
        if fmt == "{{.Size}}":
            print(str(img.get("Size", 50_000_000)))
            return
        print(json.dumps([img]))
        return

    if cmd == "commit":
        container_name, tag = args[1], args[2]
        c = state["containers"][container_name]
        state["commit_seq"] = state.get("commit_seq", 0) + 1
        snap_id = sha_of(f"snapshot:{tag}:{c['Id']}:{c['Image']}:{state['commit_seq']}")
        img = {
            "Id": snap_id,
            "Size": 50_000_000,
            "core_version": c["runtime"]["core_version"],
            "admin_version": c["runtime"]["admin_version"],
            "admin_files": dict(c["runtime"]["admin_files"]),
            "main_mjs": c["runtime"]["main_mjs"],
            "fail_health": c["runtime"].get("fail_health", False),
            "base_env": list(c["Config"]["Env"]),
        }
        state["images"][snap_id] = img
        state["tags"][tag] = snap_id
        save_state(state)
        print(snap_id)
        return

    if cmd == "save":
        tag = args[1]
        img = find_image(state, tag)
        if not img:
            print(f"Error: No such image: {tag}", file=sys.stderr)
            sys.exit(1)
        payload = json.dumps({"tag": tag, "image": img}).encode("utf-8")
        sys.stdout.buffer.write(payload)
        return

    if cmd == "load":
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        img = payload["image"]
        state["images"][img["Id"]] = img
        state["tags"][payload["tag"]] = img["Id"]
        save_state(state)
        print(f"Loaded image: {payload['tag']}")
        return

    if cmd == "build":
        tag = None
        ctx = None
        i = 1
        while i < len(args):
            if args[i] == "-t":
                tag = args[i + 1]
                i += 2
            elif args[i] == "--network":
                i += 2
            else:
                ctx = pathlib.Path(args[i])
                i += 1
        core_dir = ctx / "core"
        admin_dir = ctx / "admin"
        main_mjs = (core_dir / "main.mjs").read_text(encoding="utf-8")
        core_version = (core_dir / "version").read_text(encoding="utf-8").strip()
        admin_version = (admin_dir / "version").read_text(encoding="utf-8").strip()
        fail_health = (core_dir / "FAIL_HEALTH").exists()
        fail_admin_check = (core_dir / "FAIL_ADMIN_CHECK").exists()
        admin_files = {}
        for p in sorted(admin_dir.rglob("*")):
            if p.is_file():
                rel = p.relative_to(admin_dir).as_posix()
                admin_files[rel] = p.read_text(encoding="utf-8")
        img_id = sha_of(f"build:{tag}:{core_version}:{admin_version}:{sorted(admin_files.items())}:{main_mjs}")
        img = {
            "Id": img_id,
            "Size": 50_000_000,
            "core_version": core_version,
            "admin_version": admin_version,
            "admin_files": admin_files,
            "main_mjs": main_mjs,
            "fail_health": fail_health,
            "fail_admin_check": fail_admin_check,
            "base_env": list(state["base_image_env"]),
        }
        state["images"][img_id] = img
        state["tags"][tag] = img_id
        save_state(state)
        return

    if cmd == "run":
        # Disposable mongo container start
        if "-d" in args:
            name = args[args.index("--name") + 1]
            state["temp_containers"][name] = {"mongo_docs": []}
            save_state(state)
            print(f"cid-{name}")
            return
        # Ephemeral inspection/check run
        if "--entrypoint" in args:
            ep = args[args.index("--entrypoint") + 1]
            ep_idx = args.index("--entrypoint")
            img_ref = args[ep_idx + 2]
            img = find_image(state, img_ref)
            if not img:
                print(f"Error: No such image: {img_ref}", file=sys.stderr)
                sys.exit(1)
            if ep == "sh":
                if "INVALID_JS" in img["main_mjs"]:
                    sys.exit(1)
                sys.stdout.write(admin_file_hashes(img["admin_files"]))
                return
            if ep == "node":
                if "INVALID_JS" in img["main_mjs"]:
                    sys.exit(1)
                return
        raise SystemExit(f"Unsupported docker run args: {args}")

    if cmd == "rm":
        name = args[-1]
        state["temp_containers"].pop(name, None)
        save_state(state)
        return

    if cmd == "exec":
        rest = args[1:]
        if rest and rest[0] == "-i":
            rest = rest[1:]
        container = rest[0]
        sub = rest[1:]
        if container == "mx-server" and sub and sub[0] == "sh":
            c = state["containers"]["mx-server"]
            sys.stdout.write(admin_file_hashes(c["runtime"]["admin_files"]))
            return
        if container == "mongo":
            if sub[0] == "mongosh":
                print(json.dumps(state["mongo_docs"], sort_keys=True))
                return
            if sub[0] == "mongodump":
                import gzip
                raw = json.dumps(state["mongo_docs"], sort_keys=True).encode("utf-8")
                sys.stdout.buffer.write(gzip.compress(raw))
                return
        if container in state["temp_containers"]:
            if sub[0] == "mongosh" and "--eval" in sub:
                return
            if sub[0] == "mongorestore":
                import gzip
                data = gzip.decompress(sys.stdin.buffer.read()).decode("utf-8")
                state["temp_containers"][container]["mongo_docs"] = json.loads(data)
                save_state(state)
                return
            if sub[0] == "mongosh":
                print(json.dumps(state["temp_containers"][container]["mongo_docs"], sort_keys=True))
                return
        raise SystemExit(f"Unsupported docker exec args: {args}")

    if cmd == "compose":
        files = []
        i = 1
        subcmd = None
        while i < len(args):
            if args[i] == "--project-directory":
                i += 2
            elif args[i] == "-f":
                files.append(pathlib.Path(args[i + 1]))
                i += 2
            else:
                subcmd = args[i]
                break
        merged_image = None
        merged_env = {}
        for f in files:
            parsed = parse_compose_file(f)
            if parsed["image"] is not None:
                merged_image = parsed["image"]
            for k, v in parsed["environment"].items():
                merged_env[k] = v

        if subcmd == "config":
            print(json.dumps({"services": {"app": {"image": merged_image, "environment": merged_env}}}))
            return

        if subcmd == "up":
            img = find_image(state, merged_image)
            if not img:
                print(f"Error: No such image: {merged_image}", file=sys.stderr)
                sys.exit(1)
            base_env_dict = dict(x.split("=", 1) for x in img.get("base_env", []))
            for k, v in merged_env.items():
                if v is None:
                    base_env_dict.pop(k, None)
                else:
                    base_env_dict[k] = str(v)
            state["container_seq"] = state.get("container_seq", 1) + 1
            old = state["containers"]["mx-server"]
            new_cid = hashlib.sha256(f"cid:{merged_image}:{state['container_seq']}".encode("utf-8")).hexdigest()
            state["containers"]["mx-server"] = {
                "Id": new_cid,
                "Image": img["Id"],
                "State": {"Running": True, "Paused": False, "Restarting": False, "Status": "running"},
                "Config": {
                    "Env": [f"{k}={v}" for k, v in sorted(base_env_dict.items())],
                    "Entrypoint": old["Config"]["Entrypoint"],
                    "Cmd": old["Config"]["Cmd"],
                    "User": old["Config"]["User"],
                    "WorkingDir": old["Config"]["WorkingDir"],
                },
                "Mounts": old["Mounts"],
                "HostConfig": old["HostConfig"],
                "runtime": {
                    "core_version": img["core_version"],
                    "admin_version": img["admin_version"],
                    "admin_files": dict(img["admin_files"]),
                    "main_mjs": img["main_mjs"],
                    "fail_health": img.get("fail_health", False),
                    "fail_admin_check": img.get("fail_admin_check", False),
                },
            }
            save_state(state)
            return

        raise SystemExit(f"Unsupported docker compose subcommand: {args}")

    raise SystemExit(f"Unsupported docker command: {args}")


if __name__ == "__main__":
    main()
"""


FAKE_CURL_PY = r"""
import json
import os
import pathlib
import sys

state = json.loads(pathlib.Path(os.environ["FAKE_DOCKER_STATE"]).read_text(encoding="utf-8"))
url = sys.argv[-1]

if url == "http://127.0.0.1:2333/api/v2":
    c = state["containers"]["mx-server"]
    if not c["State"]["Running"] or c["runtime"].get("fail_health"):
        sys.exit(22)
    print(json.dumps({"name": "mx-space", "version": c["runtime"]["core_version"]}))
    sys.exit(0)

if url == "http://127.0.0.1:2333/proxy/qaqdmin":
    c = state["containers"]["mx-server"]
    if not c["State"]["Running"] or c["runtime"].get("fail_health") or c["runtime"].get("fail_admin_check"):
        sys.exit(22)
    print(c["runtime"]["admin_files"]["index.html"])
    sys.exit(0)

if url == "http://127.0.0.1:2323/api/healthz":
    print(json.dumps({"ok": True}))
    sys.exit(0)

print(f"Unexpected curl URL: {url}", file=sys.stderr)
sys.exit(22)
"""


FAKE_PM2_PY = r"""
import json
import os
import pathlib

state = json.loads(pathlib.Path(os.environ["FAKE_DOCKER_STATE"]).read_text(encoding="utf-8"))
print(json.dumps(state["pm2"]))
"""


class FakeServerHarness:
    """Isolated temp environment simulating the production host for preflight.sh / deploy.sh / rollback.sh."""

    def __init__(self, bash_exe: str):
        self.bash_exe = bash_exe
        self.root = pathlib.Path(tempfile.mkdtemp(prefix="deploy_test_")).resolve()
        self.home = self.root / "home"
        self.tmp = self.root / "tmp"
        self.bin_dir = self.root / "bin"
        self.py_site = self.root / "pysite"
        self.state_path = self.root / "docker_state.json"

        self.home.mkdir(parents=True)
        self.tmp.mkdir(parents=True)
        self.bin_dir.mkdir(parents=True)
        self.py_site.mkdir(parents=True)

        # Write sitecustomize for python3 shim
        write_lf(self.py_site / "sitecustomize.py", SITECUSTOMIZE_CODE)

        # Write helper scripts into bin_dir
        write_lf(self.bin_dir / "fake_docker.py", FAKE_DOCKER_PY)
        write_lf(self.bin_dir / "fake_curl.py", FAKE_CURL_PY)
        write_lf(self.bin_dir / "fake_pm2.py", FAKE_PM2_PY)

        py_posix = to_posix_path(pathlib.Path(sys.executable))
        bin_posix = to_posix_path(self.bin_dir)

        write_lf(self.bin_dir / "python3", f'#!/usr/bin/env bash\nexec "{py_posix}" "$@"\n', executable=True)
        write_lf(
            self.bin_dir / "docker",
            f'#!/usr/bin/env bash\nexec "{py_posix}" "{bin_posix}/fake_docker.py" "$@"\n',
            executable=True,
        )
        write_lf(
            self.bin_dir / "curl",
            f'#!/usr/bin/env bash\nexec "{py_posix}" "{bin_posix}/fake_curl.py" "$@"\n',
            executable=True,
        )
        write_lf(
            self.bin_dir / "pm2",
            f'#!/usr/bin/env bash\nexec "{py_posix}" "{bin_posix}/fake_pm2.py" "$@"\n',
            executable=True,
        )
        write_lf(self.bin_dir / "flock", "#!/usr/bin/env bash\nexit 0\n", executable=True)
        # Keep sleep instant so failure/retry tests complete quickly without waiting 120s.
        write_lf(self.bin_dir / "sleep", "#!/usr/bin/env bash\nexit 0\n", executable=True)

        # Set up fake ~/mx-space/core and ~/shiro layout
        self.stage_root = self.tmp if os.name == "nt" else pathlib.Path("/tmp")
        self._staged_paths: list[pathlib.Path] = []
        self.compose_dir = self.home / "mx-space" / "core"
        self.data_dir = self.compose_dir / "data" / "mx-space"
        self.record_dir = self.data_dir / "site-deployment"
        self.shiro_dir = self.home / "shiro"
        self.backup_root = self.home / "site-update-backups"
        self.data_dir.mkdir(parents=True)
        self.shiro_dir.mkdir(parents=True)

        write_lf(
            self.compose_dir / "docker-compose.yml",
            "services:\n"
            "  app:\n"
            "    image: innei/mx-server:latest\n"
            "    environment:\n"
            "      - TZ=Asia/Shanghai\n"
            "      - NODE_ENV=production\n"
            "      - JWT_SECRET=s3cr3t$$with$$dollar\n",
        )
        write_lf(self.data_dir / "sample.txt", "hello")
        write_lf(self.shiro_dir / ".env", "NEXT_PUBLIC_API_URL=https://api.example.test/api/v2\n")
        write_lf(self.shiro_dir / "ecosystem.config.js", "module.exports = { apps: [{ name: 'shiro' }] }\n")
        release_dir = self.shiro_dir / "42" / "standalone" / "apps" / "web"
        release_dir.mkdir(parents=True)
        write_lf(release_dir / "server.js", "console.log('shiro')\n")
        write_lf(self.shiro_dir / "server.js", "console.log('shiro')\n")

        self.init_production_state()

    def init_production_state(
        self,
        core_version: str = "10.1.10",
        admin_version: str = "6.1.6",
        with_current_json: bool = True,
        with_legacy_image: bool = False,
        mx_running: bool = True,
        mx_paused: bool = False,
        mx_restarting: bool = False,
        mx_status: str | None = None,
    ) -> dict[str, str]:
        img_id = make_sha(f"prod-image:{core_version}:{admin_version}")
        base_env = [
            "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "NODE_ENV=production",
            "TZ=Asia/Shanghai",
            "JWT_SECRET=s3cr3t$with$dollar",
        ]
        container_env = list(base_env)
        if with_current_json:
            container_env.append("MX_ADMIN_DEPLOY_MANAGED=false")

        admin_files = {
            "index.html": f"<!doctype html><script>window.version = '{admin_version}';</script>",
            "version": f"{admin_version}\n",
            "assets/app.js": f"// admin {admin_version}\n",
        }
        images = {
            img_id: {
                "Id": img_id,
                "Size": 50_000_000,
                "core_version": core_version,
                "admin_version": admin_version,
                "admin_files": admin_files,
                "main_mjs": f"export const version = '{core_version}';\n",
                "fail_health": False,
                "base_env": base_env,
            }
        }
        tags = {"jason-core-private-updates:36267793799": img_id}

        legacy_id = make_sha("legacy-verification:36262517016")
        if with_legacy_image:
            images[legacy_id] = {
                "Id": legacy_id,
                "Size": 50_000_000,
                "core_version": "10.1.9",
                "admin_version": "6.1.5",
                "admin_files": admin_files,
                "main_mjs": "export const version = '10.1.9';\n",
                "fail_health": False,
                "base_env": base_env,
            }
            tags["jason-core-verification:36262517016"] = legacy_id
            if not with_current_json:
                img_id = legacy_id
                core_version = "10.1.9"
                admin_version = "6.1.5"

        state = {
            "base_image_env": base_env,
            "images": images,
            "tags": tags,
            "containers": {
                "mx-server": {
                    "Id": hashlib.sha256(b"initial-mx-server").hexdigest(),
                    "Image": img_id,
                    "State": {
                        "Running": mx_running,
                        "Paused": mx_paused,
                        "Restarting": mx_restarting,
                        "Status": mx_status
                        if mx_status is not None
                        else (
                            "paused"
                            if mx_paused
                            else ("restarting" if mx_restarting else ("running" if mx_running else "exited"))
                        ),
                    },
                    "Config": {
                        "Env": sorted(container_env),
                        "Entrypoint": ["docker-entrypoint.sh"],
                        "Cmd": ["node", "/app/main.mjs"],
                        "User": "",
                        "WorkingDir": "/app",
                    },
                    "Mounts": [
                        {
                            "Source": str(self.data_dir),
                            "Destination": "/root/.mx-space",
                            "RW": True,
                        }
                    ],
                    "HostConfig": {"PortBindings": {"2333/tcp": [{"HostIp": "127.0.0.1", "HostPort": "2333"}]}},
                    "runtime": {
                        "core_version": core_version,
                        "admin_version": admin_version,
                        "admin_files": admin_files,
                        "main_mjs": f"export const version = '{core_version}';\n",
                        "fail_health": False,
                    },
                },
                "mongo": {
                    "Name": "/mongo",
                    "Id": "mongo-cid-1",
                    "Image": make_sha("mongo:7"),
                    "State": {"StartedAt": "2026-01-01T00:00:00Z"},
                },
                "redis": {
                    "Name": "/redis",
                    "Id": "redis-cid-1",
                    "Image": make_sha("redis:7"),
                    "State": {"StartedAt": "2026-01-01T00:00:00Z"},
                },
            },
            "temp_containers": {},
            "mongo_docs": [{"_id": "1", "title": "Hello blog"}],
            "pm2": [
                {
                    "name": "shiro",
                    "pid": 12345,
                    "pm2_env": {
                        "pm_uptime": 1700000000000,
                        "restart_time": 0,
                        "pm_exec_path": str(self.shiro_dir / "server.js"),
                    },
                }
            ],
            "commit_seq": 0,
            "container_seq": 1,
        }
        self.save_docker_state(state)

        if self.record_dir.is_dir() and not self.record_dir.is_symlink():
            shutil.rmtree(self.record_dir)
        elif self.record_dir.exists() or self.record_dir.is_symlink():
            self.record_dir.unlink()
        if with_current_json:
            self.record_dir.mkdir(parents=True)
            write_lf(self.record_dir / "github-token", "fake-token-not-secret\n")
            write_lf(
                self.record_dir / "current.json",
                json.dumps(
                    {
                        "releaseSha": make_commit("release-36267793799"),
                        "manifest": {
                            "shiroi": {"version": "6.6.7", "commit": make_commit("shiroi-old")},
                            "core": {"version": core_version, "commit": make_commit("core-10.1.10")},
                            "admin": {"version": admin_version, "commit": make_commit("admin-6.1.6")},
                        },
                        "runId": 36267793799,
                        "imageId": img_id,
                        "rollbackBackup": "/root/site-update-backups/36267700000",
                    }
                ),
            )
        return {"image_id": img_id, "legacy_id": legacy_id}

    def load_docker_state(self) -> dict:
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def save_docker_state(self, state: dict) -> None:
        self.state_path.write_text(json.dumps(state, indent=2), encoding="utf-8")

    def build_env(
        self,
        mock_release_json: str | None = None,
        lstat_rules: dict[str, str] | None = None,
    ) -> dict[str, str]:
        env = os.environ.copy()
        existing_path = env.get("PATH", "")
        if os.name == "nt":
            bash_path = pathlib.Path(self.bash_exe).resolve()
            git_usr_bin = bash_path.parent if bash_path.parent.name == "bin" and bash_path.parent.parent.name == "usr" else bash_path.parent.parent / "usr" / "bin"
            env["PATH"] = f"{self.bin_dir};{git_usr_bin}"
            env["MSYS2_PATH_TYPE"] = "strict"
        else:
            env["PATH"] = f"{self.bin_dir}:{existing_path}"
        env["HOME"] = to_posix_path(self.home)
        env["TMP"] = str(self.tmp)
        env["TEMP"] = str(self.tmp)
        env["TMPDIR"] = to_posix_path(self.tmp)
        env["PYTHONPATH"] = str(self.py_site)
        env["FAKE_DOCKER_STATE"] = str(self.state_path)
        if lstat_rules:
            env["FAKE_LSTAT_RULES"] = json.dumps(lstat_rules)
        else:
            env.pop("FAKE_LSTAT_RULES", None)
        if mock_release_json is not None:
            env["MOCK_GITHUB_RELEASE_JSON"] = mock_release_json
        else:
            env["MOCK_GITHUB_RELEASE_JSON"] = json.dumps(
                {
                    "draft": False,
                    "prerelease": False,
                    "assets": [{"name": "release.zip", "state": "uploaded"}],
                }
            )
        return env

    def stage_preflight(self, run_id: str) -> pathlib.Path:
        incoming = self.stage_root / f"private-update-preflight-{run_id}"
        if incoming.exists():
            shutil.rmtree(incoming)
        incoming.mkdir(parents=True, exist_ok=True)
        self._staged_paths.append(incoming)
        for name in ("preflight.sh", "rollback.sh", "content-fingerprint.js"):
            copy_lf(DEPLOYMENT_DIR / name, incoming / name, executable=name.endswith(".sh"))
        return incoming

    def run_preflight(
        self,
        run_id: str,
        lstat_rules: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        incoming = self.stage_preflight(run_id)
        script = to_posix_path(incoming / "preflight.sh")
        return subprocess.run(
            [self.bash_exe, script, run_id],
            env=self.build_env(lstat_rules=lstat_rules),
            capture_output=True,
            text=True,
        )

    def stage_deploy(
        self,
        run_id: str,
        manifest: dict | None,
        fail_health: bool = False,
        fail_admin_check: bool = False,
        core_version_override: str | None = None,
        admin_version_override: str | None = None,
        raw_manifest_text: str | None = None,
    ) -> pathlib.Path:
        incoming = self.stage_root / f"site-deployment-{run_id}"
        if incoming.exists():
            shutil.rmtree(incoming)
        incoming.mkdir(parents=True, exist_ok=True)
        self._staged_paths.append(incoming)
        copy_lf(DEPLOYMENT_DIR / "deploy.sh", incoming / "deploy.sh", executable=True)
        copy_lf(DEPLOYMENT_DIR / "content-fingerprint.js", incoming / "content-fingerprint.js")
        if raw_manifest_text is not None:
            write_lf(incoming / "source-manifest.json", raw_manifest_text)
        else:
            write_lf(incoming / "source-manifest.json", json.dumps(manifest, indent=2) + "\n")
        write_lf(incoming / "release-sha", make_commit(f"deploy-repo-{run_id}") + "\n")
        write_lf(incoming / "github-token", "fake-token-not-secret\n")

        manifest_dict = manifest if isinstance(manifest, dict) else {}
        core_v = core_version_override or str(manifest_dict.get("core", {}).get("version", "10.1.11"))
        admin_v = admin_version_override or str(manifest_dict.get("admin", {}).get("version", "6.1.6"))

        core_files = {
            "main.mjs": f"export const version = '{core_v}';\n".encode("utf-8"),
            "version": f"{core_v}\n".encode("utf-8"),
        }
        if fail_health:
            core_files["FAIL_HEALTH"] = b"1\n"
        if fail_admin_check:
            core_files["FAIL_ADMIN_CHECK"] = b"1\n"
        write_tar_gz(incoming / "core.tar.gz", core_files)

        admin_files = {
            "index.html": f"<!doctype html><script>window.version = '{admin_v}';</script>".encode("utf-8"),
            "version": f"{admin_v}\n".encode("utf-8"),
            "assets/app.js": f"// admin {admin_v}\n".encode("utf-8"),
        }
        write_tar_gz(incoming / "admin.tar.gz", admin_files)

        checksum_files = [
            "admin.tar.gz",
            "core.tar.gz",
            "source-manifest.json",
            "release-sha",
            "deploy.sh",
            "content-fingerprint.js",
        ]
        lines = []
        for fname in checksum_files:
            digest = hashlib.sha256((incoming / fname).read_bytes()).hexdigest()
            lines.append(f"{digest}  {fname}")
        write_lf(incoming / "SHA256SUMS", "\n".join(lines) + "\n")
        return incoming

    def run_deploy(
        self,
        run_id: str,
        backup_id: str,
        manifest: dict | None,
        fail_health: bool = False,
        fail_admin_check: bool = False,
        mock_release_json: str | None = None,
        raw_manifest_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        incoming = self.stage_deploy(
            run_id,
            manifest,
            fail_health=fail_health,
            fail_admin_check=fail_admin_check,
            raw_manifest_text=raw_manifest_text,
        )
        script = to_posix_path(incoming / "deploy.sh")
        return subprocess.run(
            [self.bash_exe, script, run_id, backup_id],
            env=self.build_env(mock_release_json=mock_release_json),
            capture_output=True,
            text=True,
        )

    def run_rollback(self, backup_id: str) -> subprocess.CompletedProcess[str]:
        script = to_posix_path(self.backup_root / backup_id / "rollback.sh")
        return subprocess.run(
            [self.bash_exe, script],
            env=self.build_env(),
            capture_output=True,
            text=True,
        )

    def cleanup(self) -> None:
        for path in self._staged_paths:
            shutil.rmtree(path, ignore_errors=True)
        shutil.rmtree(self.root, ignore_errors=True)


class DeploymentPipelineTests(unittest.TestCase):
    bash_exe: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.bash_exe = find_bash()

    def setUp(self) -> None:
        self.harness = FakeServerHarness(self.bash_exe)

    def tearDown(self) -> None:
        self.harness.cleanup()

    # --- Static / Repo integrity checks ---

    def test_shell_scripts_have_valid_bash_syntax(self) -> None:
        for name in ("preflight.sh", "deploy.sh", "rollback.sh"):
            tmp_script = self.harness.tmp / f"syntax_{name}"
            copy_lf(DEPLOYMENT_DIR / name, tmp_script)
            proc = subprocess.run(
                [self.bash_exe, "-n", to_posix_path(tmp_script)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, f"bash -n failed for {name}: {proc.stderr}")

    def test_manifest_json_matches_schema_and_live_shiroi_baseline(self) -> None:
        manifest = json.loads((DEPLOYMENT_DIR / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(set(manifest), {"core", "admin", "shiroi"})
        for name, item in manifest.items():
            self.assertRegex(item["commit"], r"^[a-f0-9]{40}$", name)
            self.assertRegex(item["version"], r"^[0-9]+\.[0-9]+\.[0-9]+$", name)

        deploy_yml = (WORKFLOWS_DIR / "deploy.yml").read_text(encoding="utf-8")
        refs = re.findall(r"ref:\s*'([a-f0-9]{40})'", deploy_yml)
        self.assertTrue(refs, "Expected pinned shiroi refs in deploy.yml")
        self.assertEqual(set(refs), {manifest["shiroi"]["commit"]})

        build_hash = (REPO_ROOT / "build_hash").read_text(encoding="utf-8").strip()
        self.assertTrue(manifest["shiroi"]["commit"].startswith(build_hash))

    def test_deploy_sh_no_longer_hardcodes_old_shiroi_commit(self) -> None:
        deploy_sh = (DEPLOYMENT_DIR / "deploy.sh").read_text(encoding="utf-8")
        self.assertNotIn("6047be878d039a93d750037ea5b46c73e97b32e5", deploy_sh)

    def test_site_deploy_workflow_manifest_parser_accepts_manifest_json(self) -> None:
        workflow = (WORKFLOWS_DIR / "site-deploy.yml").read_text(encoding="utf-8")
        match = re.search(r"python3 - <<'PYMANIFEST'\r?\n(.*?)\r?\n\s*PYMANIFEST", workflow, re.S)
        self.assertIsNotNone(match, "Could not locate PYMANIFEST block in site-deploy.yml")
        script = "\n".join(line[10:] if line.startswith(" " * 10) else line for line in match.group(1).splitlines())
        gh_output = self.harness.tmp / "github_output.txt"
        gh_output.write_text("", encoding="utf-8")
        env = os.environ.copy()
        env["GITHUB_OUTPUT"] = str(gh_output)
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        manifest = json.loads((DEPLOYMENT_DIR / "manifest.json").read_text(encoding="utf-8"))
        output_text = gh_output.read_text(encoding="utf-8")
        self.assertIn(f"shiroi_sha={manifest['shiroi']['commit']}", output_text)
        self.assertIn(f"core_sha={manifest['core']['commit']}", output_text)
        self.assertIn(f"admin_sha={manifest['admin']['commit']}", output_text)
        self.assertIn(f"core_version={manifest['core']['version']}", output_text)
        self.assertIn(f"admin_version={manifest['admin']['version']}", output_text)

    # --- Preflight baseline tests ---

    def test_preflight_succeeds_against_current_json_without_legacy_image(self) -> None:
        res = self.harness.run_preflight("1001")
        self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")
        self.assertIn("PASS: backup 1001", res.stdout)

        backup = self.harness.backup_root / "1001"
        self.assertEqual((backup / "status").read_text(encoding="utf-8").strip(), "verified")
        self.assertEqual((backup / "record-dir-existed").read_text(encoding="utf-8").strip(), "yes")
        self.assertTrue((backup / "record-before" / "current.json").is_file())
        self.assertTrue((backup / "record-before" / "github-token").is_file())

        rollback_cfg = json.loads((backup / "compose.rollback.yml").read_text(encoding="utf-8"))
        env = rollback_cfg["services"]["app"]["environment"]
        self.assertEqual(env["MX_ADMIN_DEPLOY_MANAGED"], "false")
        self.assertEqual(env["JWT_SECRET"], "s3cr3t$$with$$dollar")

    def test_preflight_succeeds_with_legacy_fallback_when_current_json_absent(self) -> None:
        self.harness.init_production_state(with_current_json=False, with_legacy_image=True)
        res = self.harness.run_preflight("1002")
        self.assertEqual(res.returncode, 0, f"stdout={res.stdout}\nstderr={res.stderr}")
        self.assertEqual((self.harness.backup_root / "1002" / "record-dir-existed").read_text().strip(), "no")

    def test_preflight_succeeds_after_rollback_to_verified_snapshot(self) -> None:
        res1 = self.harness.run_preflight("1101")
        self.assertEqual(res1.returncode, 0, res1.stderr)

        rb = self.harness.run_rollback("1101")
        self.assertEqual(rb.returncode, 0, rb.stderr)

        # mx-server now runs the docker-commit snapshot ID, while current.json retains the prior imageId.
        current_record = json.loads((self.harness.record_dir / "current.json").read_text(encoding="utf-8"))
        state = self.harness.load_docker_state()
        self.assertNotEqual(state["containers"]["mx-server"]["Image"], current_record["imageId"])

        res2 = self.harness.run_preflight("1102")
        self.assertEqual(res2.returncode, 0, f"stdout={res2.stdout}\nstderr={res2.stderr}")

        # Chained second rollback: snap_1102 -> snap_1101 -> current.json imageId
        rb2 = self.harness.run_rollback("1102")
        self.assertEqual(rb2.returncode, 0, rb2.stderr)
        res3 = self.harness.run_preflight("1103")
        self.assertEqual(res3.returncode, 0, f"stdout={res3.stdout}\nstderr={res3.stderr}")

    def test_preflight_succeeds_after_legacy_rollback_without_current_json(self) -> None:
        self.harness.init_production_state(with_current_json=False, with_legacy_image=True)
        res1 = self.harness.run_preflight("1201")
        self.assertEqual(res1.returncode, 0, res1.stderr)
        rb = self.harness.run_rollback("1201")
        self.assertEqual(rb.returncode, 0, rb.stderr)
        self.assertFalse((self.harness.record_dir / "current.json").exists())

        res2 = self.harness.run_preflight("1202")
        self.assertEqual(res2.returncode, 0, f"stdout={res2.stdout}\nstderr={res2.stderr}")

    def test_preflight_rejects_unmanaged_mismatched_image(self) -> None:
        state = self.harness.load_docker_state()
        rogue_id = make_sha("rogue-unmanaged-image")
        state["containers"]["mx-server"]["Image"] = rogue_id
        self.harness.save_docker_state(state)

        res = self.harness.run_preflight("1301")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("does not match accepted baseline", res.stderr)
        self.assertFalse((self.harness.backup_root / "1301").exists())

    def test_preflight_rejects_verified_snapshot_from_unrelated_baseline(self) -> None:
        # Create a verified backup whose lineage leads to an OLD image, not current.json's imageId.
        other_snap = make_sha("snap-from-old-release")
        other_before = make_sha("old-release-image")
        bdir = self.harness.backup_root / "9001"
        bdir.mkdir(parents=True)
        write_lf(bdir / "status", "verified\n")
        write_lf(bdir / "snapshot-image-id", other_snap + "\n")
        write_lf(bdir / "core-before.json", json.dumps([{"Image": other_before}]))

        state = self.harness.load_docker_state()
        state["containers"]["mx-server"]["Image"] = other_snap
        self.harness.save_docker_state(state)

        res = self.harness.run_preflight("1302")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("does not match accepted baseline", res.stderr)

    def test_preflight_rejects_unverified_backup_snapshot(self) -> None:
        current_id = json.loads((self.harness.record_dir / "current.json").read_text())["imageId"]
        unverified_snap = make_sha("unverified-snap")
        bdir = self.harness.backup_root / "9002"
        bdir.mkdir(parents=True)
        write_lf(bdir / "status", "failed\n")
        write_lf(bdir / "snapshot-image-id", unverified_snap + "\n")
        write_lf(bdir / "core-before.json", json.dumps([{"Image": current_id}]))

        state = self.harness.load_docker_state()
        state["containers"]["mx-server"]["Image"] = unverified_snap
        self.harness.save_docker_state(state)

        res = self.harness.run_preflight("1303")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("does not match accepted baseline", res.stderr)

    def test_preflight_rejects_corrupt_or_invalid_current_json_without_legacy_fallback(self) -> None:
        # Even if legacy image exists and matches mx-server, corrupt current.json MUST NOT fall back!
        self.harness.init_production_state(with_current_json=False, with_legacy_image=True)
        self.harness.record_dir.mkdir(parents=True, exist_ok=True)

        bad_payloads = [
            "{not valid json",
            "[]",
            "{}",
            json.dumps({"imageId": "not-a-sha"}),
            json.dumps({"imageId": "sha256:UPPERCASE" + "0" * 55}),
            json.dumps({"imageId": 12345}),
        ]
        for idx, payload in enumerate(bad_payloads, start=1):
            write_lf(self.harness.record_dir / "current.json", payload)
            res = self.harness.run_preflight(f"140{idx}")
            self.assertNotEqual(res.returncode, 0, f"Expected failure for payload={payload!r}")
            self.assertFalse((self.harness.backup_root / f"140{idx}").exists())

        # Directory at current.json path must also fail without fallback
        (self.harness.record_dir / "current.json").unlink()
        (self.harness.record_dir / "current.json").mkdir()
        res_dir = self.harness.run_preflight("1499")
        self.assertNotEqual(res_dir.returncode, 0)
        self.assertIn("not a regular file", res_dir.stderr)

    def test_preflight_rejects_missing_current_json_and_missing_legacy_image(self) -> None:
        self.harness.init_production_state(with_current_json=False, with_legacy_image=False)
        res = self.harness.run_preflight("1501")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Missing", res.stderr)
        self.assertFalse((self.harness.backup_root / "1501").exists())

    def test_preflight_rejects_stopped_mx_server(self) -> None:
        self.harness.init_production_state(mx_running=False)
        res = self.harness.run_preflight("1502")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("not running", res.stderr)
        self.assertFalse((self.harness.backup_root / "1502").exists())

    def test_preflight_tolerates_corrupt_peer_backups_and_cycles(self) -> None:
        res1 = self.harness.run_preflight("1601")
        self.assertEqual(res1.returncode, 0, res1.stderr)
        rb = self.harness.run_rollback("1601")
        self.assertEqual(rb.returncode, 0, rb.stderr)

        # Add corrupt/cyclic peer backup dirs in backup_root
        corrupt = self.harness.backup_root / "9901"
        corrupt.mkdir()
        write_lf(corrupt / "status", "verified\n")
        write_lf(corrupt / "snapshot-image-id", make_sha("c1") + "\n")
        write_lf(corrupt / "core-before.json", "{bad json")

        cyc1 = self.harness.backup_root / "9902"
        cyc2 = self.harness.backup_root / "9903"
        cyc1.mkdir()
        cyc2.mkdir()
        a_sha, b_sha = make_sha("cycle-a"), make_sha("cycle-b")
        write_lf(cyc1 / "status", "verified\n")
        write_lf(cyc1 / "snapshot-image-id", a_sha + "\n")
        write_lf(cyc1 / "core-before.json", json.dumps([{"Image": b_sha}]))
        write_lf(cyc2 / "status", "verified\n")
        write_lf(cyc2 / "snapshot-image-id", b_sha + "\n")
        write_lf(cyc2 / "core-before.json", json.dumps([{"Image": a_sha}]))

        # Non-numeric directory should be ignored
        (self.harness.backup_root / "notes").mkdir()

        res2 = self.harness.run_preflight("1602")
        self.assertEqual(res2.returncode, 0, f"stdout={res2.stdout}\nstderr={res2.stderr}")

    # --- End-to-end deploy + rollback + multi-release tests ---

    def test_full_e2e_consecutive_bugfix_releases_with_updated_shiroi_commits(self) -> None:
        # Release 1: Core 10.1.10 -> 10.1.11, Admin 6.1.6 -> 6.1.7, Shiroi at f84c873e...
        pf1 = self.harness.run_preflight("2001")
        self.assertEqual(pf1.returncode, 0, f"pf1 failed:\n{pf1.stdout}\n{pf1.stderr}")

        manifest_1 = {
            "shiroi": {"version": "6.6.7", "commit": "f84c873ee3dd272ba8e20f4221bc3c2f78561115"},
            "core": {"version": "10.1.11", "commit": make_commit("core-10.1.11")},
            "admin": {"version": "6.1.7", "commit": make_commit("admin-6.1.7")},
        }
        dp1 = self.harness.run_deploy("2002", "2001", manifest_1)
        self.assertEqual(dp1.returncode, 0, f"dp1 failed:\n{dp1.stdout}\n{dp1.stderr}")
        self.assertIn("PASS: original UI/private update source installed", dp1.stdout)
        self.assertEqual((self.harness.home / "site-deployments" / "2002" / "result.txt").read_text().strip(), "success")
        self.assertEqual((self.harness.home / "site-deployments" / "2002" / "rollback-drill.txt").read_text().strip(), "verified")

        current_after_1 = json.loads((self.harness.record_dir / "current.json").read_text(encoding="utf-8"))
        state_after_1 = self.harness.load_docker_state()
        self.assertEqual(current_after_1["runId"], 2002)
        self.assertEqual(current_after_1["imageId"], state_after_1["containers"]["mx-server"]["Image"])
        self.assertEqual(current_after_1["manifest"], manifest_1)
        self.assertEqual(state_after_1["containers"]["mx-server"]["runtime"]["core_version"], "10.1.11")
        self.assertEqual(state_after_1["containers"]["mx-server"]["runtime"]["admin_version"], "6.1.7")

        # Release 2: consecutive bugfix deploy Core 10.1.11 -> 10.1.12, new Shiroi bugfix commit
        pf2 = self.harness.run_preflight("2003")
        self.assertEqual(pf2.returncode, 0, f"pf2 failed:\n{pf2.stdout}\n{pf2.stderr}")

        manifest_2 = {
            "shiroi": {"version": "6.6.8", "commit": make_commit("shiroi-6.6.8-bugfixes")},
            "core": {"version": "10.1.12", "commit": make_commit("core-10.1.12")},
            "admin": {"version": "6.1.7", "commit": make_commit("admin-6.1.7")},
        }
        dp2 = self.harness.run_deploy("2004", "2003", manifest_2)
        self.assertEqual(dp2.returncode, 0, f"dp2 failed:\n{dp2.stdout}\n{dp2.stderr}")

        current_after_2 = json.loads((self.harness.record_dir / "current.json").read_text(encoding="utf-8"))
        state_after_2 = self.harness.load_docker_state()
        self.assertEqual(current_after_2["runId"], 2004)
        self.assertEqual(current_after_2["imageId"], state_after_2["containers"]["mx-server"]["Image"])
        self.assertEqual(state_after_2["containers"]["mx-server"]["runtime"]["core_version"], "10.1.12")

    def test_e2e_failed_deploy_auto_rollback_does_not_deadlock_next_preflight_and_deploy(self) -> None:
        pf1 = self.harness.run_preflight("3001")
        self.assertEqual(pf1.returncode, 0, pf1.stderr)

        manifest_bad = {
            "shiroi": {"version": "6.6.7", "commit": "f84c873ee3dd272ba8e20f4221bc3c2f78561115"},
            "core": {"version": "10.1.11", "commit": make_commit("core-bad")},
            "admin": {"version": "6.1.6", "commit": make_commit("admin-6.1.6")},
        }
        dp_bad = self.harness.run_deploy("3002", "3001", manifest_bad, fail_admin_check=True)
        self.assertNotEqual(dp_bad.returncode, 0)
        self.assertIn("ROLLBACK VERIFIED", dp_bad.stdout)
        self.assertEqual((self.harness.home / "site-deployments" / "3002" / "result.txt").read_text().strip(), "failed")

        # After auto-rollback, mx-server runs snapshot 3001 while current.json was restored to 10.1.10 imageId.
        state_rb = self.harness.load_docker_state()
        self.assertEqual(state_rb["containers"]["mx-server"]["runtime"]["core_version"], "10.1.10")

        # A fresh preflight + fixed deploy must succeed cleanly without manual server intervention!
        pf2 = self.harness.run_preflight("3003")
        self.assertEqual(pf2.returncode, 0, f"pf2 after rollback failed:\n{pf2.stdout}\n{pf2.stderr}")

        manifest_good = {
            "shiroi": {"version": "6.6.7", "commit": "f84c873ee3dd272ba8e20f4221bc3c2f78561115"},
            "core": {"version": "10.1.11", "commit": make_commit("core-good")},
            "admin": {"version": "6.1.6", "commit": make_commit("admin-6.1.6")},
        }
        dp_good = self.harness.run_deploy("3004", "3003", manifest_good)
        self.assertEqual(dp_good.returncode, 0, f"dp_good failed:\n{dp_good.stdout}\n{dp_good.stderr}")
        self.assertEqual(
            self.harness.load_docker_state()["containers"]["mx-server"]["runtime"]["core_version"],
            "10.1.11",
        )

    def test_deploy_rejects_malformed_source_manifest(self) -> None:
        pf = self.harness.run_preflight("4001")
        self.assertEqual(pf.returncode, 0, pf.stderr)

        valid_commit = make_commit("valid")
        bad_manifests = [
            # Missing shiroi key
            {
                "core": {"version": "10.1.11", "commit": valid_commit},
                "admin": {"version": "6.1.6", "commit": valid_commit},
            },
            # Extra unexpected key
            {
                "shiroi": {"version": "6.6.7", "commit": valid_commit},
                "core": {"version": "10.1.11", "commit": valid_commit},
                "admin": {"version": "6.1.6", "commit": valid_commit},
                "extra": {"version": "1.0.0", "commit": valid_commit},
            },
            # Short / invalid commit SHA
            {
                "shiroi": {"version": "6.6.7", "commit": "f84c873e"},
                "core": {"version": "10.1.11", "commit": valid_commit},
                "admin": {"version": "6.1.6", "commit": valid_commit},
            },
            # Uppercase hex commit SHA
            {
                "shiroi": {"version": "6.6.7", "commit": valid_commit.upper()},
                "core": {"version": "10.1.11", "commit": valid_commit},
                "admin": {"version": "6.1.6", "commit": valid_commit},
            },
            # Invalid semver
            {
                "shiroi": {"version": "6.6", "commit": valid_commit},
                "core": {"version": "10.1.11", "commit": valid_commit},
                "admin": {"version": "6.1.6", "commit": valid_commit},
            },
            # Non-ASCII digits in version
            {
                "shiroi": {"version": "٦.٦.٧", "commit": valid_commit},
                "core": {"version": "10.1.11", "commit": valid_commit},
                "admin": {"version": "6.1.6", "commit": valid_commit},
            },
            # Non-string version
            {
                "shiroi": {"version": 667, "commit": valid_commit},
                "core": {"version": "10.1.11", "commit": valid_commit},
                "admin": {"version": "6.1.6", "commit": valid_commit},
            },
        ]

        initial_cid = self.harness.load_docker_state()["containers"]["mx-server"]["Id"]
        for idx, manifest in enumerate(bad_manifests, start=1):
            res = self.harness.run_deploy(f"410{idx}", "4001", manifest)
            self.assertNotEqual(res.returncode, 0, f"Expected failure for manifest #{idx}: {manifest}")
            # Production must not have been touched
            self.assertEqual(self.harness.load_docker_state()["containers"]["mx-server"]["Id"], initial_cid)

    def test_e2e_core_upgrade_after_dashboard_button_admin_update(self) -> None:
        # Simulate Admin updated to 6.1.7 via the dashboard button (writable container layer only;
        # mx-server Image ID and current.json remain at the prior 10.1.10 / 6.1.6 deploy record).
        state = self.harness.load_docker_state()
        state["containers"]["mx-server"]["runtime"]["admin_version"] = "6.1.7"
        state["containers"]["mx-server"]["runtime"]["admin_files"] = {
            "index.html": "<!doctype html><script>window.version = '6.1.7';</script>",
            "version": "6.1.7\n",
            "assets/app.js": "// button-installed admin 6.1.7\n",
        }
        self.harness.save_docker_state(state)

        pf = self.harness.run_preflight("6001")
        self.assertEqual(pf.returncode, 0, f"pf failed:\n{pf.stdout}\n{pf.stderr}")

        manifest = {
            "shiroi": {"version": "6.6.7", "commit": "f84c873ee3dd272ba8e20f4221bc3c2f78561115"},
            "core": {"version": "10.1.11", "commit": make_commit("core-10.1.11-after-btn-admin")},
            "admin": {"version": "6.1.7", "commit": make_commit("admin-6.1.7")},
        }
        dp = self.harness.run_deploy("6002", "6001", manifest)
        self.assertEqual(dp.returncode, 0, f"dp failed:\n{dp.stdout}\n{dp.stderr}")
        self.assertEqual(
            self.harness.load_docker_state()["containers"]["mx-server"]["runtime"]["core_version"],
            "10.1.11",
        )
        self.assertEqual(
            self.harness.load_docker_state()["containers"]["mx-server"]["runtime"]["admin_version"],
            "6.1.7",
        )

    def test_deploy_still_rejects_stale_backup_if_production_changed_after_preflight(self) -> None:
        pf = self.harness.run_preflight("5001")
        self.assertEqual(pf.returncode, 0, pf.stderr)

        # Simulate intervening production change after preflight
        state = self.harness.load_docker_state()
        state["containers"]["mx-server"]["Id"] = hashlib.sha256(b"intervening-change").hexdigest()
        self.harness.save_docker_state(state)

        manifest = {
            "shiroi": {"version": "6.6.7", "commit": "f84c873ee3dd272ba8e20f4221bc3c2f78561115"},
            "core": {"version": "10.1.11", "commit": make_commit("core-10.1.11")},
            "admin": {"version": "6.1.6", "commit": make_commit("admin-6.1.6")},
        }
        dp = self.harness.run_deploy("5002", "5001", manifest)
        self.assertNotEqual(dp.returncode, 0)
        self.assertIn("Production changed after backup", dp.stderr)

    def test_preflight_rejects_non_directory_record_dir_without_legacy_fallback(self) -> None:
        # Even when legacy verification image is running, a non-directory at site-deployment MUST fail closed.
        self.harness.init_production_state(with_current_json=False, with_legacy_image=True)
        write_lf(self.harness.record_dir, "corrupt-file-not-a-dir\n")

        res = self.harness.run_preflight("7001")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("not a regular directory", res.stderr)
        self.assertFalse((self.harness.backup_root / "7001").exists())

    def test_preflight_rejects_missing_current_json_when_github_token_exists(self) -> None:
        # If github-token exists without current.json, private updates were already installed; never fall back to legacy.
        self.harness.init_production_state(with_current_json=False, with_legacy_image=True)
        self.harness.record_dir.mkdir(parents=True, exist_ok=True)
        write_lf(self.harness.record_dir / "github-token", "existing-token\n")

        res = self.harness.run_preflight("7002")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("refusing legacy baseline fallback", res.stderr)
        self.assertFalse((self.harness.backup_root / "7002").exists())

    def test_preflight_rejects_non_regular_github_token(self) -> None:
        (self.harness.record_dir / "github-token").unlink()
        (self.harness.record_dir / "github-token").mkdir()

        res = self.harness.run_preflight("7003")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Deployment credential is not a regular file", res.stderr)
        self.assertFalse((self.harness.backup_root / "7003").exists())

    def test_preflight_rejects_paused_and_restarting_mx_server(self) -> None:
        # Docker reports State.Running=true for paused containers; preflight must still reject them.
        self.harness.init_production_state(mx_running=True, mx_paused=True, mx_status="paused")
        res_paused = self.harness.run_preflight("7004")
        self.assertNotEqual(res_paused.returncode, 0)
        self.assertIn("not running", res_paused.stderr)
        self.assertFalse((self.harness.backup_root / "7004").exists())

        self.harness.init_production_state(mx_running=True, mx_restarting=True, mx_status="restarting")
        res_restarting = self.harness.run_preflight("7005")
        self.assertNotEqual(res_restarting.returncode, 0)
        self.assertIn("not running", res_restarting.stderr)
        self.assertFalse((self.harness.backup_root / "7005").exists())

    def test_preflight_rejects_symlinks_and_lstat_oserrors_without_fallback(self) -> None:
        # Simulated POSIX lstat edge cases executed through real preflight.sh (works on Windows and POSIX).
        current_path = self.harness.record_dir / "current.json"
        token_path = self.harness.record_dir / "github-token"

        # 1. Symlink at current.json pointing to an existing regular file must still be rejected.
        res_sym_cur = self.harness.run_preflight("7101", lstat_rules={str(current_path): "symlink"})
        self.assertNotEqual(res_sym_cur.returncode, 0)
        self.assertIn("Deployment record is not a regular file", res_sym_cur.stderr)
        self.assertFalse((self.harness.backup_root / "7101").exists())

        # 2. Symlink at record_dir must be rejected even if legacy image is running.
        self.harness.init_production_state(with_current_json=False, with_legacy_image=True)
        self.harness.record_dir.mkdir(parents=True, exist_ok=True)
        res_sym_dir = self.harness.run_preflight("7102", lstat_rules={str(self.harness.record_dir): "symlink"})
        self.assertNotEqual(res_sym_dir.returncode, 0)
        self.assertIn("not a regular directory", res_sym_dir.stderr)

        # 3. EACCES and ELOOP inspecting current.json must fail closed, never falling back to legacy image.
        res_eacces = self.harness.run_preflight("7103", lstat_rules={str(current_path): "eacces"})
        self.assertNotEqual(res_eacces.returncode, 0)
        self.assertIn("Failed to inspect", res_eacces.stderr)

        res_eloop = self.harness.run_preflight("7104", lstat_rules={str(current_path): "eloop"})
        self.assertNotEqual(res_eloop.returncode, 0)
        self.assertIn("Failed to inspect", res_eloop.stderr)

        # 4. Symlink at github-token must be rejected.
        self.harness.init_production_state(with_current_json=True)
        res_sym_tok = self.harness.run_preflight("7105", lstat_rules={str(token_path): "symlink"})
        self.assertNotEqual(res_sym_tok.returncode, 0)
        self.assertIn("Deployment credential is not a regular file", res_sym_tok.stderr)

        # 5. Symlinked metadata file inside backup_root must be ignored by snapshot lineage tracing.
        current_id = json.loads(current_path.read_text(encoding="utf-8"))["imageId"]
        snap_id = make_sha("symlinked-backup-snap")
        bdir = self.harness.backup_root / "9050"
        bdir.mkdir(parents=True)
        write_lf(bdir / "status", "verified\n")
        write_lf(bdir / "snapshot-image-id", snap_id + "\n")
        write_lf(bdir / "core-before.json", json.dumps([{"Image": current_id}]))

        state = self.harness.load_docker_state()
        state["containers"]["mx-server"]["Image"] = snap_id
        self.harness.save_docker_state(state)

        for inner in ("status", "snapshot-image-id", "core-before.json"):
            res_inner = self.harness.run_preflight("7106", lstat_rules={str(bdir / inner): "symlink"})
            self.assertNotEqual(res_inner.returncode, 0, f"Expected symlinked {inner} to be ignored")
            self.assertIn("does not match accepted baseline", res_inner.stderr)

        # 6. If the host supports real os.symlink (POSIX / Windows Developer Mode), also verify real symlinks.
        probe_target = self.harness.tmp / "symlink_probe_target"
        probe_link = self.harness.tmp / "symlink_probe_link"
        write_lf(probe_target, "ok")
        can_symlink = False
        try:
            os.symlink(probe_target, probe_link)
            can_symlink = True
        except OSError:
            can_symlink = False
        if can_symlink:
            self.harness.init_production_state(with_current_json=False, with_legacy_image=True)
            self.harness.record_dir.mkdir(parents=True, exist_ok=True)
            # Dangling symlink at current.json must not fall back to legacy image.
            os.symlink(self.harness.tmp / "does-not-exist", current_path)
            res_real_dangling = self.harness.run_preflight("7107")
            self.assertNotEqual(res_real_dangling.returncode, 0)
            self.assertIn("not a regular file", res_real_dangling.stderr)

            # Symlink pointing to a valid JSON file must also be rejected.
            current_path.unlink()
            valid_outside = self.harness.tmp / "outside_current.json"
            write_lf(valid_outside, json.dumps({"imageId": make_sha("legacy-verification:36262517016")}))
            os.symlink(valid_outside, current_path)
            res_real_target = self.harness.run_preflight("7108")
            self.assertNotEqual(res_real_target.returncode, 0)
            self.assertIn("not a regular file", res_real_target.stderr)

    def test_deploy_rejects_corrupt_json_source_manifest(self) -> None:
        pf = self.harness.run_preflight("7201")
        self.assertEqual(pf.returncode, 0, pf.stderr)

        initial_cid = self.harness.load_docker_state()["containers"]["mx-server"]["Id"]
        dp = self.harness.run_deploy("7202", "7201", None, raw_manifest_text="{not valid json\n")
        self.assertNotEqual(dp.returncode, 0)
        self.assertIn("Failed to parse source-manifest.json", dp.stderr)
        self.assertEqual(self.harness.load_docker_state()["containers"]["mx-server"]["Id"], initial_cid)

    def test_e2e_deploy_with_map_style_docker_compose_yml(self) -> None:
        # Default tests exercise list-style docker-compose.yml; also verify map-style environment syntax.
        write_lf(
            self.harness.compose_dir / "docker-compose.yml",
            "services:\n  app:\n    image: innei/mx-server:latest\n    environment:\n      TZ: Asia/Shanghai\n      NODE_ENV: production\n      JWT_SECRET: 's3cr3t$$with$$dollar'\n",
        )
        pf = self.harness.run_preflight("7301")
        self.assertEqual(pf.returncode, 0, pf.stderr)
        manifest = {
            "shiroi": {"version": "6.6.7", "commit": "f84c873ee3dd272ba8e20f4221bc3c2f78561115"},
            "core": {"version": "10.1.11", "commit": make_commit("core-map-compose")},
            "admin": {"version": "6.1.6", "commit": make_commit("admin-6.1.6")},
        }
        dp = self.harness.run_deploy("7302", "7301", manifest)
        self.assertEqual(dp.returncode, 0, f"dp failed:\n{dp.stdout}\n{dp.stderr}")


if __name__ == "__main__":
    unittest.main()
