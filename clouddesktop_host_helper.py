"""Host-only helper: expose/revoke one fixed Instabox private port."""
import argparse
import json
import os
import re
import shutil
import socket
import socketserver
import stat
import subprocess
from pathlib import Path
from urllib.parse import urlsplit, parse_qs

MACHINE = "hikka"
PORT = "8766"
CLI = shutil.which("instabox")


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(5)
        try:
            command = self.rfile.readline(64).strip()
            if command == b"publish":
                args = ["port", "publish", MACHINE, PORT, "--private", "--rotate-token"]
            elif command == b"revoke":
                args = ["port", "unpublish", MACHINE, PORT]
            else:
                raise ValueError("Unknown operation")
            result = subprocess.run([CLI] + args, capture_output=True, text=True,
                                    timeout=40, stdin=subprocess.DEVNULL)
            if result.returncode:
                raise ValueError("Instabox CLI failed; check host login and port settings")
            reply = {"ok": True}
            if command == b"publish":
                for candidate in re.findall(r"https://[^\s<>\"']+", result.stdout + "\n" + result.stderr):
                    u = urlsplit(candidate)
                    if (u.hostname and u.hostname.endswith(".instabox.tech")
                            and u.hostname.startswith(PORT + "-")
                            and not u.username and not u.password and not u.fragment
                            and u.port in (None, 443) and parse_qs(u.query).get("_token")):
                        reply["url"] = candidate
                        break
                if "url" not in reply:
                    # Do not leave a publication whose access link we could not verify.
                    subprocess.run([CLI, "port", "unpublish", MACHINE, PORT],
                                   capture_output=True, timeout=40, stdin=subprocess.DEVNULL)
                    raise ValueError("CLI did not return a private token URL")
        except Exception as exc:
            reply = {"ok": False, "error": str(exc) if isinstance(exc, ValueError) else type(exc).__name__}
        try:
            self.wfile.write(json.dumps(reply).encode("utf-8") + b"\n")
        except OSError:
            pass


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime", required=True)
    args = parser.parse_args()
    if not CLI or os.geteuid() == 0:
        raise SystemExit("Run as the non-root Instabox CLI user")
    directory = Path(args.runtime) / "clouddesktop-access"
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_uid != os.geteuid() or directory.stat().st_mode & 0o077:
        raise SystemExit("Socket directory must be owned by the CLI user with mode 700")
    path = directory / "control.sock"
    if path.exists() or path.is_symlink():
        if not stat.S_ISSOCK(path.lstat().st_mode) or path.lstat().st_uid != os.geteuid():
            raise SystemExit("Unexpected existing socket path")
        with socket.socket(socket.AF_UNIX) as probe:
            try:
                probe.connect(str(path))
            except ConnectionRefusedError:
                path.unlink()
            else:
                raise SystemExit("Helper already running")
    os.umask(0o077)
    with socketserver.UnixStreamServer(str(path), Handler) as server:
        os.chmod(str(path), 0o600)
        print("CloudDesktop access helper ready", flush=True)
        try:
            server.serve_forever()
        finally:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
