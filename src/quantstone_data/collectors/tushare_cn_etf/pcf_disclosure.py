"""申赎清单：供应商按交易日期查询，本地按披露日期归档。"""

import json
import os
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from functools import partial

from ...execution import run_operation
from ..tushare_cn_stock.stock_basic import CollectionError
from .pcf_range import check_cancel, request_page, write_progress


def fetch_range(api, context, start, end, fields):
    from . import pcf

    rows, seen, offset = [], set(), 0
    while offset <= 100000:
        check_cancel(context)
        page = run_operation(
            "tushare_cn_etf",
            pcf._page_operation(api),
            partial(
                request_page,
                api,
                context,
                {
                    "start_date": start.strftime("%Y%m%d"),
                    "end_date": end.strftime("%Y%m%d"),
                    "offset": offset,
                    "limit": pcf.PAGE_SIZES[api],
                },
                fields,
            ),
            job_id=context.job_id,
        )
        if not page:
            return rows
        keys = []
        for row in page:
            try:
                trade = date.fromisoformat(row["trade_date"])
                ann = date.fromisoformat(row["ann_date"])
                code = row["ts_code"]
                if not code:
                    raise ValueError("missing code")
            except (ValueError, TypeError, KeyError) as error:
                raise CollectionError("申赎清单日期或主键缺失/无效") from error
            if not start <= trade <= end:
                raise CollectionError("申赎清单接口未按交易日期范围过滤，拒绝发布")
            keys.append((trade, code, ann))
        if len(set(keys)) != len(keys) or seen.intersection(keys):
            break
        seen.update(keys)
        rows.extend(page)
        offset += len(page)
    if start == end:
        raise CollectionError(f"{api} {start} 单日分页重复或超过上限，拒绝发布")
    middle = start + (end - start) // 2
    return fetch_range(api, context, start, middle, fields) + fetch_range(
        api, context, middle + timedelta(days=1), end, fields
    )


def cached_day(api, context, day, fields):
    from . import pcf

    lookback = int(os.environ.get("TUSHARE_PCF_DISCLOSURE_LOOKBACK_DAYS", "30"))
    if not 1 <= lookback <= 3660:
        raise CollectionError("TUSHARE_PCF_DISCLOSURE_LOOKBACK_DAYS 必须为 1—3660")
    start = context.range_start or date.fromisoformat(day)
    end = context.range_end or date.fromisoformat(day)
    source_start = start - timedelta(days=lookback)
    root = context.staging_dir.parent / "_range_cache" / api
    root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / "disclosure.sqlite")) as db:
        db.execute("CREATE TABLE IF NOT EXISTS meta (signature TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS chunks (start TEXT PRIMARY KEY)")
        db.execute("""CREATE TABLE IF NOT EXISTS rows (
            ann TEXT, trade TEXT, code TEXT, payload TEXT,
            PRIMARY KEY(ann, trade, code)) WITHOUT ROWID""")
        signature = json.dumps(
            ["ann_date", str(start), str(end), lookback, fields, pcf.load_api_url()]
        )
        saved = db.execute("SELECT signature FROM meta").fetchone()
        if saved and saved[0] != signature:
            raise CollectionError("申赎清单缓存与日期口径/参数不一致，请新建任务")
        if not saved:
            db.execute("INSERT INTO meta VALUES (?)", (signature,))
            db.commit()
        # 不按 ETF 逐只请求；全市场分段分页，每段完成后可断点恢复。
        cursor, completed = source_start, 0
        total = ((end - source_start).days // 31) + 1
        while cursor <= end:
            check_cancel(context)
            stop = min(cursor + timedelta(days=30), end)
            if not db.execute("SELECT 1 FROM chunks WHERE start=?", (str(cursor),)).fetchone():
                rows = fetch_range(api, context, cursor, stop, fields)
                check_cancel(context)
                db.executemany(
                    "INSERT INTO rows VALUES (?, ?, ?, ?)",
                    [
                        (
                            date.fromisoformat(row["ann_date"]).isoformat(),
                            date.fromisoformat(row["trade_date"]).isoformat(),
                            row["ts_code"],
                            json.dumps(row, ensure_ascii=False),
                        )
                        for row in rows
                        if start <= date.fromisoformat(row["ann_date"]) <= end
                    ],
                )
                db.execute("INSERT INTO chunks VALUES (?)", (str(cursor),))
                db.commit()
            completed += 1
            write_progress(root, completed, total, "fetching_trade_ranges")
            cursor = stop + timedelta(days=1)
        write_progress(root, total, total, "publishing_dates")
        return [
            json.loads(row[0])
            for row in db.execute(
                "SELECT payload FROM rows WHERE ann=? ORDER BY trade, code", (day,)
            )
        ], lookback
