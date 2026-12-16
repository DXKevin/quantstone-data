"""离线验证深市旧版转换产物；全行结构/排序/守恒，按来源行号抽样核对原始字段。"""
import argparse
import json
import struct
import subprocess
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

BASE_FIELDS = (
    'pre_close_px', 'open_px', 'high_px', 'low_px', 'last_px', 'num_trades',
    'total_volume_trade', 'total_value_trade', 'total_long_position', 'pe_ratio_1',
    'pe_ratio_2', 'end_of_day_marker', 'total_offer_qty', 'weighted_avg_offer_px',
    'total_bid_qty', 'weighted_avg_bid_px',
)
DEPTH_FIELDS = (
    tuple(f'offer_price_{i}' for i in range(10, 0, -1))
    + tuple(f'bid_price_{i}' for i in range(1, 11))
    + tuple(f'offer_qty_{i}' for i in range(1, 11))
    + tuple(f'bid_qty_{i}' for i in range(1, 11))
    + ('bid_num_orders_1', 'bid_shown_orders_1', 'bid_order_queue_1',
       'offer_num_orders_1', 'offer_shown_orders_1', 'offer_order_queue_1')
)


def milliseconds(raw):
    return ((raw // 10000000) * 3600000 + (raw // 100000 % 100) * 60000
            + (raw // 1000 % 100) * 1000 + raw % 1000)


def verify(root, source):
    review = json.loads((root / 'review.json').read_text())
    day = date.fromisoformat(review['trade_date'])
    epoch = (day - date(1970, 1, 1)).days * 86400000
    samples = defaultdict(dict)
    result = {}
    for ki, kind in enumerate(('stock', 'etf')):
        path = root / f'l2_depth_{kind}.parquet'
        reader = pq.ParquetFile(path)
        count, statuses, prior = 0, Counter(), None
        for batch in reader.iter_batches(batch_size=16384):
            assert len(batch.schema) == 76
            a = {n: batch.column(batch.schema.get_field_index(n)) for n in batch.schema.names}
            assert a['trade_date'].null_count == 0
            assert pc.all(pc.equal(a['trade_date'], pa.scalar(day))).as_py()
            codes = a['symbol'].to_numpy(zero_copy_only=False)
            code_nums = np.asarray(codes, dtype=np.int64)
            sends = a['send_time'].cast(pa.int64()).to_numpy(zero_copy_only=False)
            raw_gen = pc.coalesce(a['base_raw_generated_time'], a['depth_raw_generated_time'])
            raw_gen = raw_gen.cast(pa.int64()).to_numpy(zero_copy_only=False)
            raw_send = pc.coalesce(a['base_raw_send_time'], a['depth_raw_send_time'])
            raw_send = raw_send.cast(pa.int64()).to_numpy(zero_copy_only=False)
            assert np.array_equal(sends, epoch + milliseconds(raw_send * 1000))
            valid_gen = pc.invert(pc.is_null(a['generated_time'])).to_numpy(zero_copy_only=False)
            assert np.array_equal(valid_gen, raw_gen != 0)
            actual_gen = pc.fill_null(a['generated_time'].cast(pa.int64()), 0).to_numpy()
            assert np.array_equal(actual_gen[valid_gen],
                                  (epoch + milliseconds(raw_gen))[valid_gen])
            # 严格递增，包含批次边界，排除重复键与关联膨胀。
            if len(code_nums):
                first = (int(code_nums[0]), int(sends[0]), int(raw_gen[0]))
                assert prior is None or prior < first
                greater = ((code_nums[1:] > code_nums[:-1])
                           | ((code_nums[1:] == code_nums[:-1]) & (sends[1:] > sends[:-1]))
                           | ((code_nums[1:] == code_nums[:-1]) & (sends[1:] == sends[:-1])
                              & (raw_gen[1:] > raw_gen[:-1])))
                assert greater.all()
                prior = (int(code_nums[-1]), int(sends[-1]), int(raw_gen[-1]))
            st = a['match_status'].to_pylist()
            statuses.update(st)
            assert set(st) <= {'matched', 'base_only', 'depth_only'}
            for side, missing_status, payload in (
                ('base', 'depth_only', BASE_FIELDS), ('depth', 'base_only', DEPTH_FIELDS),
            ):
                missing = np.array([v == missing_status for v in st])
                for field in (side + '_source_file', side + '_source_row_no',
                              side + '_raw_generated_time', side + '_raw_send_time'):
                    nulls = pc.is_null(a[field]).to_numpy(zero_copy_only=False)
                    assert np.array_equal(nulls, missing), field
                for field in payload:
                    nulls = pc.is_null(a[field]).to_numpy(zero_copy_only=False)
                    assert nulls[missing].all(), field
                numbers = pc.fill_null(a[side + '_source_row_no'], 0).to_numpy()
                selected = np.flatnonzero(
                    (numbers > 0) & ((numbers == 1) | (numbers % 100003 == 0))
                )
                for i in selected:
                    values = {name: col[int(i)].as_py() for name, col in a.items()}
                    name = values[side + '_source_file']
                    line = values[side + '_source_row_no']
                    assert line not in samples[name], '来源行被重复输出'
                    samples[name][line] = (side, values)
            both = np.array([v == 'matched' for v in st])
            for name in ('raw_generated_time', 'raw_send_time'):
                left = pc.fill_null(a['base_' + name], '0').cast(pa.int64()).to_numpy()
                right = pc.fill_null(a['depth_' + name], '0').cast(pa.int64()).to_numpy()
                assert np.array_equal(left[both], right[both])
            count += batch.num_rows
        expected = dict(zip(review['status_order'], review['counts'][ki], strict=True))
        assert all(statuses[k] == n for k, n in expected.items())
        assert count == review['output_rows'][ki] == reader.metadata.num_rows
        base_rows = sum(x['selected'][ki] for x in review['inputs'] if x['side'] == 0)
        depth_rows = sum(x['selected'][ki] for x in review['inputs'] if x['side'] == 1)
        assert statuses['matched'] + statuses['base_only'] == base_rows
        assert statuses['matched'] + statuses['depth_only'] == depth_rows
        result[kind] = {'rows': count, 'counts': dict(statuses), 'size_bytes': path.stat().st_size}
        print(kind, result[kind], flush=True)
    checked = 0
    for name, wanted in samples.items():
        process = subprocess.Popen(['7z', 'x', '-so', '-pcninfo', str(source / name)],
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        seen = set()
        try:
            for line_no, raw in enumerate(process.stdout, 1):
                if line_no not in wanted:
                    continue
                side, values = wanted[line_no]
                cols = raw.decode().rstrip('\r\n').split('\t')
                assert cols[:4] == [review['trade_date'], values[side + '_raw_send_time'],
                                    values['symbol'], values[side + '_raw_generated_time']]
                names = BASE_FIELDS if side == 'base' else DEPTH_FIELDS
                assert len(cols) == len(names) + 4
                for field, original in zip(names, cols[4:], strict=True):
                    actual = values[field]
                    if isinstance(actual, str):
                        assert actual == original, (name, line_no, field)
                    elif actual is None:
                        assert original == '', (name, line_no, field)
                    elif isinstance(actual, float):
                        assert struct.pack('d', actual) == struct.pack('d', float(original)), field
                    else:
                        assert actual == int(original), field
                seen.add(line_no)
            assert process.wait() == 0, name
            assert seen == set(wanted)
            checked += len(seen)
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait()
    result['raw_rows_sampled'] = checked
    result['trade_date'] = review['trade_date']
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output_day', type=Path)
    parser.add_argument('source_day', type=Path)
    parser.add_argument('--report', type=Path, required=True)
    args = parser.parse_args()
    report = verify(args.output_day, args.source_day)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps(report, ensure_ascii=False), flush=True)
