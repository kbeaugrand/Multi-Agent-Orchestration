"""The page that writes the vault, as a container entrypoint (#229)."""

from __future__ import annotations

import sys

from ..vaultrequest import main

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
