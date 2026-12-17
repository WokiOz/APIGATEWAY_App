"""Sonde du conteneur : ``python -m apigw.healthcheck`` (code de sortie 0 = sain)."""

import os
import sys
import urllib.request


def main() -> int:
    url = f"http://127.0.0.1:{os.environ.get('PORT', '18007')}/health"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # jamais via un proxy
    try:
        with opener.open(url, timeout=4) as response:
            return 0 if response.status == 200 else 1
    except Exception:
        return 1


if __name__ == "__main__":
    sys.exit(main())
