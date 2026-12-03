"""AWS credential_process entry point used only by Terraform's scoped profile."""

from __future__ import annotations

import json
import os

from olf.infra.auth import aws_process_credentials


def main() -> None:
    # The credential_process protocol reads the credentials as JSON on stdout.
    print(json.dumps(aws_process_credentials(os.environ)))


if __name__ == "__main__":
    main()
