"""篮子按代码拉取多日范围；任务级磁盘缓存供原日分区审核发布链路读取。"""

import json
import os
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from functools import partial

from ...collection_protocol import CollectionCancelled
from ...execution import run_operation
from ...logging_config import log_event
from ..tushare_cn_stock.stock_basic import CollectionError

MAX_OFFSET = 100000


def write_progress(root, completed, total, stage="fetching_codes"):
    path = root / "progress.json"
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps({"stage": stage, "completed": completed, "total": total}, ensure_ascii=False),
        encoding="utf-8",
    )
    os.replace(temporary, path)


def check_cancel(context):
    if context.cancel_requested and context.cancel_requested():
        raise CollectionCancelled("采集已取消，已完成代码缓存保留")


def request_page(api, context, params, fields):
    from . import pcf

    check_cancel(context)
    return pcf._request(api, context.token, params, fields)


def fetch_range(api, context, code, start, end, fields):
    from . import pcf

    rows, seen = [], set()
    offset = 0
    while offset <= MAX_OFFSET:
        check_cancel(context)
        page = run_operation(
            "tushare_cn_etf",
            pcf._page_operation(api),
            partial(
                request_page,
                api,
                context,
                {
                    "ts_code": code,
                    "start_date": start.strftime("%Y%m%d"),
                    "end_date": end.strftime("%Y%m%d"),
                    "limit": pcf.PAGE_SIZES[api],
                    "offset": offset,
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
                day = date.fromisoformat(row["trade_date"])
            except (TypeError, ValueError, KeyError) as error:
                raise CollectionError("篮子返回无效交易日期") from error
            if row.get("ts_code") != code or not start <= day <= end:
                raise CollectionError("篮子接口未按代码或日期范围过滤，拒绝发布")
            keys.append((day, code, row.get("con_code")))
        if len(set(keys)) != len(keys) or seen.intersection(keys):
            break
        seen.update(keys)
        rows.extend(page)
        offset += len(page)
    # 不能简单去重：丢弃该范围的分页结果，改查互不重叠的子范围。
    if start == end:
        raise CollectionError(f"{api} {code} {start} 单日分页重复或超过上限，拒绝发布")
    middle = start + (end - start) // 2
    return fetch_range(api, context, code, start, middle, fields) + fetch_range(
        api, context, code, middle + timedelta(days=1), end, fields
    )


def cached_day(api, context, day, fields):
    from . import pcf

    # 年度任务仅拉取一次代码全集；重试任务转移缓存后继续使用已完成代码。
    start, end = context.range_start, context.range_end
    root = context.staging_dir.parent / "_range_cache" / api
    root.mkdir(parents=True, exist_ok=True)
    path = root / "rows.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS codes (code TEXT PRIMARY KEY, done INTEGER)")
        db.execute("""CREATE TABLE IF NOT EXISTS rows (
            day TEXT, code TEXT, component TEXT, payload TEXT,
            PRIMARY KEY(day, code, component)) WITHOUT ROWID""")
        signature = json.dumps([str(start), str(end), fields, pcf.load_api_url()], sort_keys=True)
        saved = db.execute("SELECT value FROM meta WHERE key='signature'").fetchone()
        if saved and saved[0] != signature:
            raise CollectionError("篮子范围缓存与当前参数不一致，请新建任务")
        if not saved:
            check_cancel(context)
            codes = pcf._basket_codes(context.token, ".SH" if "sh" in api else ".SZ")
            db.executemany("INSERT INTO codes VALUES (?, 0)", [(code,) for code in codes])
            db.execute("INSERT INTO meta VALUES ('signature', ?)", (signature,))
            db.commit()
        codes = db.execute("SELECT code, done FROM codes ORDER BY code").fetchall()
        write_progress(root, sum(done for _code, done in codes), len(codes))
        for index, (code, done) in enumerate(codes):
            check_cancel(context)
            if done:
                continue
            rows = fetch_range(api, context, code, start, end, fields)
            check_cancel(context)
            # 代码数据和完成标记同事务：失败不留下半只 ETF。
            db.executemany(
                "INSERT INTO rows VALUES (?, ?, ?, ?)",
                [
                    (
                        date.fromisoformat(row["trade_date"]).isoformat(),
                        code,
                        row["con_code"],
                        json.dumps(row, ensure_ascii=False),
                    )
                    for row in rows
                ],
            )
            db.execute("UPDATE codes SET done=1 WHERE code=?", (code,))
            db.commit()
            write_progress(root, index + 1, len(codes))
            if index % 25 == 0 or index + 1 == len(codes):
                log_event(
                    "etf_pcf_range_progress",
                    job_id=context.job_id,
                    run_id=context.run_id,
                    dataset_id=f"tushare.cn.etf.{api}",
                    completed=index + 1,
                    total=len(codes),
                    start_date=str(start),
                    end_date=str(end),
                )
        write_progress(root, len(codes), len(codes), "publishing_dates")
        return [
            json.loads(r[0])
            for r in db.execute(
                "SELECT payload FROM rows WHERE day=? ORDER BY code, component", (day,)
            )
        ], len(codes)
