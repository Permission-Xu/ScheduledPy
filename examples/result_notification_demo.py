from __future__ import annotations

import json
import os
from datetime import date, datetime
from pathlib import Path


def write_scheduled_py_result(data: dict) -> None:
    result_file = os.environ.get("SCHEDULED_PY_RESULT_FILE")
    if not result_file:
        return
    Path(result_file).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> int:
    rows = [{"sku": "A001"}, {"sku": "A002"}, {"sku": "A003"}]
    print(f"Downloaded {len(rows)} rows")

    write_scheduled_py_result(
        {
            "data_name": "库存数据",
            "fetch_date": date.today().isoformat(),
            "fetch_time": datetime.now().strftime("%H:%M"),
            "row_count": len(rows),
            "message": "示例任务执行完成",
        }
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
