from __future__ import annotations

import os
import webbrowser
from threading import Timer

import uvicorn


def main() -> None:
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8787"))
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise SystemExit("For security, the dashboard only binds to loopback. Set HOST=127.0.0.1.")
    print(f"Solana Pilot is starting at http://127.0.0.1:{port}")
    print("Keep this terminal open while the bot runs. Press Ctrl+C to stop it.")
    if os.getenv("OPEN_BROWSER", "1") != "0":
        Timer(1.5, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()
    uvicorn.run("trader.app:app", host=host, port=port, reload=False, access_log=False)


if __name__ == "__main__":
    main()
