"""Entry point of //:frizzle-phone, the same as the console script's."""

import sys

from frizzle_phone.__main__ import cli

if __name__ == "__main__":
    sys.argv[0] = "frizzle-phone"
    sys.exit(cli())
