from __future__ import annotations

import datetime as dt
import os
import time
from pathlib import Path


def main() -> int:
    time.sleep(2)
    output = Path("downloaded_data.txt")
    output.write_text(
        "\n".join(
            [
                "demo download complete",
                f"time={dt.datetime.now().isoformat(sep=' ', timespec='seconds')}",
                f"job_id={os.environ.get('SCHEDULED_PY_JOB_ID', '')}",
            ]
        ),
        encoding="utf-8",
    )
    print(f"Wrote {output.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

