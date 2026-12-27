"""Start the gateway, control plane and workers together. Ctrl+C stops all three.

    docker compose up -d --wait
    uv run python scripts/dev.py

Set GATEWAY_PORT or CONTROL_PORT if 8000 or 8001 is taken.
"""

import os
import subprocess
import sys
import time

GATEWAY_PORT = os.environ.get("GATEWAY_PORT", "8000")
CONTROL_PORT = os.environ.get("CONTROL_PORT", "8001")
SERVICES = {
    "gateway": ["uvicorn", "--factory", "tomato.gateway.app:create_app", "--port", GATEWAY_PORT],
    "control": ["uvicorn", "--factory", "tomato.control.app:create_app", "--port", CONTROL_PORT],
    "worker": ["tomato.workers"],
}

# For local use, unless you say otherwise.
env = {"EVAL_HOOKS_ENABLED": "true",
       "GATEWAY_URL": f"http://127.0.0.1:{GATEWAY_PORT}"} | os.environ
running = {
    name: subprocess.Popen([sys.executable, "-m", *command], env=env)
    for name, command in SERVICES.items()
}
exit_code = 0
try:
    while not exit_code:
        for name, process in running.items():
            if process.poll() is not None:
                print(f"{name} stopped, so stopping the rest. See its error above. "
                      "Usual causes: Docker is not up, or the port is taken.")
                exit_code = 1
        time.sleep(0.5)
except KeyboardInterrupt:
    pass
finally:
    for process in running.values():
        process.terminate()
sys.exit(exit_code)
