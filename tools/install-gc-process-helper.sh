#!/usr/bin/env bash
# Install only the optional read-only process observer. Run as the ordinary GUI user.
set -euo pipefail
umask 077

if (( EUID == 0 )); then
  echo "Run this installer as the ordinary Codex-GUI user, without sudo." >&2
  exit 1
fi
if [[ "${1:-}" == "--help" && $# == 1 ]]; then
  echo "Usage: bash tools/install-gc-process-helper.sh [--check]"
  echo "Review app/gc_processes.py first. --check performs local preflight only."
  exit 0
fi
if (( $# > 1 )) || [[ $# == 1 && "$1" != "--check" ]]; then
  echo "Usage: bash tools/install-gc-process-helper.sh [--check]" >&2
  exit 2
fi

GUI_INSTALL_CHECK=0
if [[ "${1:-}" == "--check" ]]; then GUI_INSTALL_CHECK=1; fi
GUI_INSTALL_REPO="$(cd -- "$(/usr/bin/dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
GUI_INSTALL_UID="$(/usr/bin/id -u)"
GUI_INSTALL_SOURCE="$GUI_INSTALL_REPO/app/gc_processes.py"
GUI_INSTALL_DEST="/usr/local/libexec/codex-gui/proc_observer.py"
GUI_INSTALL_RULE="/etc/sudoers.d/codex-gui-proc-observer-$GUI_INSTALL_UID"

for GUI_INSTALL_COMMAND in /usr/bin/python3 /usr/bin/install /usr/bin/mktemp /usr/bin/sudo /usr/sbin/visudo; do
  if [[ ! -x "$GUI_INSTALL_COMMAND" ]]; then
    echo "Required system command is missing: $GUI_INSTALL_COMMAND" >&2
    exit 1
  fi
done

GUI_INSTALL_STAGE="$(/usr/bin/mktemp -d /var/tmp/codex-gui-proc-helper.XXXXXXXX)"
trap '/usr/bin/rm -rf -- "$GUI_INSTALL_STAGE"' EXIT

# No checkout code is executed here. Freeze the reviewed source in a private
# staging directory, compile it without execution, and validate destination paths.
/usr/bin/python3 -I -S - "$GUI_INSTALL_SOURCE" "$GUI_INSTALL_STAGE" "$GUI_INSTALL_DEST" "$GUI_INSTALL_RULE" "$GUI_INSTALL_UID" <<'PY'
import ast
import hashlib
import os
import stat
import sys
from pathlib import Path

source, staging, destination, rule = (Path(value) for value in sys.argv[1:5])
uid = int(sys.argv[5])
if uid <= 0 or uid != os.getuid():
    raise SystemExit("Invalid installing user")
for path in (source, *source.parents):
    if path.is_symlink():
        raise SystemExit(f"Source has a symlink component: {path}")
fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
with os.fdopen(fd, "rb") as stream:
    info = os.fstat(stream.fileno())
    if not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, uid) or info.st_mode & 0o022:
        raise SystemExit("Source must be a regular file owned by you/root, without group/other write access")
    content = stream.read(512 * 1024 + 1)
if len(content) > 512 * 1024:
    raise SystemExit("Unexpectedly large helper source")
ast.parse(content, filename=str(source))

for target in (destination, rule):
    for path in (*reversed(target.parents), target):
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        except PermissionError:
            raise SystemExit(
                f"Cannot inspect {path}; check parent traversal permissions with namei -l {target}"
            )
        expected = stat.S_ISREG if path == target else stat.S_ISDIR
        if info.st_uid != 0 or info.st_mode & 0o022 or not expected(info.st_mode):
            raise SystemExit(f"Installation path must be root-owned, non-symlink and not group/other writable: {path}")
        if path != target and not os.access(path, os.X_OK):
            raise SystemExit(f"Cannot traverse {path}; inspect its permissions with namei -l {target}")

with (staging / "proc_observer.py").open("xb") as stream:
    stream.write(content)
with (staging / "sudoers").open("x") as stream:
    stream.write("# Optional Codex-GUI read-only process observer; no arbitrary Python arguments.\n")
    stream.write(f"#{uid} ALL=(root) NOPASSWD: NOSETENV: /usr/bin/python3 -I -S {destination}\n")
with (staging / "disabled-sudoers").open("x") as stream:
    stream.write("# Codex-GUI process helper permission disabled after a failed configuration check.\n")
print(f"Source: {source}\nSHA-256: {hashlib.sha256(content).hexdigest()}")
print(f"Helper: {destination} (root:root, 0644)\nSudoers: {rule} (root:root, 0440)")
print("Only the fixed observer command is authorized. No GUI, database, GC setting or deletion is run.")
PY

# Validate the new exact-command rule before making any privileged change.
/usr/sbin/visudo -c -f "$GUI_INSTALL_STAGE/sudoers"
if (( GUI_INSTALL_CHECK )); then
  echo "Preflight passed. No privileged commands or persistent changes were made."
  exit 0
fi

/usr/bin/sudo /usr/sbin/visudo -c
if [[ ! -d /usr/local/libexec/codex-gui ]]; then
  /usr/bin/sudo /usr/bin/install -d -o root -g root -m 0755 -- /usr/local/libexec/codex-gui
fi
if [[ ! -d /etc/sudoers.d ]]; then
  /usr/bin/sudo /usr/bin/install -d -o root -g root -m 0755 -- /etc/sudoers.d
fi
/usr/bin/sudo /usr/bin/install -o root -g root -m 0644 -- "$GUI_INSTALL_STAGE/proc_observer.py" "$GUI_INSTALL_DEST"

# Check the installed copy and its trusted parents before installing permission.
/usr/bin/python3 -I -S - "$GUI_INSTALL_STAGE/proc_observer.py" "$GUI_INSTALL_DEST" <<'PY'
import stat
import sys
from pathlib import Path

source, destination = map(Path, sys.argv[1:])
for path in (destination, *destination.parents):
    info = path.lstat()
    expected = stat.S_ISREG if path == destination else stat.S_ISDIR
    if info.st_uid != 0 or info.st_mode & 0o022 or not expected(info.st_mode):
        raise SystemExit(f"Installed helper path is not trusted: {path}")
if source.read_bytes() != destination.read_bytes():
    raise SystemExit("Installed helper differs from the staged source; permission was not installed")
PY

/usr/bin/sudo /usr/bin/install -o root -g root -m 0440 -- "$GUI_INSTALL_STAGE/sudoers" "$GUI_INSTALL_RULE"
if ! /usr/bin/sudo /usr/sbin/visudo -c; then
  /usr/bin/sudo /usr/bin/install -o root -g root -m 0440 -- "$GUI_INSTALL_STAGE/disabled-sudoers" "$GUI_INSTALL_RULE"
  echo "Sudoers verification failed; this helper's permission has been disabled." >&2
  exit 1
fi
echo "Installed. Opt in separately when launching the GUI: CODEX_GUI_GC_PROCESS_HELPER=1 ./run.sh"
