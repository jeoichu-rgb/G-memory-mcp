"""Authorize Claude Code Read only for attachments in the active Omni turn."""

import json
import os
import sys
from urllib.request import Request, urlopen


def main() -> int:
    try:
        hook = json.load(sys.stdin)
        if hook["tool_name"] == "Read":
            request = Request(
                "http://127.0.0.1:3000/thunder-model/read-attachment",
                data=json.dumps({"path": hook["tool_input"]["file_path"]}).encode(),
                headers={
                    "Authorization": "Bearer " + os.environ["ANTHROPIC_AUTH_TOKEN"],
                    "Content-Type": "application/json",
                },
            )
            with urlopen(request, timeout=2) as response:
                if json.load(response).get("allowed") is True:
                    return 0
    except (KeyError, OSError, ValueError, TypeError):
        pass
    print("Read is limited to images uploaded in this Omni message.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
