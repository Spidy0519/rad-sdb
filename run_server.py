"""One-command launcher: starts FastAPI (:8000) and Django UI (:8080) clean (no demo data)."""

from __future__ import annotations

import os
import subprocess
import sys
import time


def main() -> None:
    repo_root = os.path.dirname(os.path.abspath(__file__))
    src_dir = os.path.join(repo_root, "src")
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing_pp}" if existing_pp else src_dir
    env.setdefault("UDB_API_URL", "http://127.0.0.1:8000")
    # Do NOT force UDB_STORAGE_MODE here so .env (e.g. separate for read-only DB users) is respected.

    api_proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "rad_sdb.apps.api.main:create_app",
            "--factory",
            "--host",
            "127.0.0.1",
            "--port",
            "8000",
            "--reload",
            "--reload-dir",
            "src",
        ],
        env=env,
    )
    time.sleep(1.5)
    ui_proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "rad_sdb.apps.dashboard.manage",
            "runserver",
            "127.0.0.1:8080",
        ],
        env=env,
    )

    print("\nRAD-SDB is running:")
    print("  Dashboard : http://127.0.0.1:8080")
    print("  API docs  : http://127.0.0.1:8000/docs")
    print("  Connect your database at http://127.0.0.1:8080/connections/")
    print("Press Ctrl+C to stop both servers.\n")

    try:
        api_proc.wait()
    except KeyboardInterrupt:
        pass
    finally:
        for proc in (ui_proc, api_proc):
            if proc.poll() is None:
                if sys.platform == "win32":
                    subprocess.run(
                        ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        check=False,
                    )
                else:
                    proc.terminate()


if __name__ == "__main__":
    main()
