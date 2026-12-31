"""Wind 单证券单日有序快照的 uint32 累计量回绕校正。"""

import pyarrow as pa
import pyarrow.compute as pc

MODULUS = 1 << 32


def restore_volume(table: pa.Table, anomaly_sink=None) -> pa.Table:
    """仅在增量与累计量相互印证，且隐含成交价合理时恢复高位。"""
    total = table["total_volume"].combine_chunks()
    drops = pc.less(pc.pairwise_diff_checked(total), -(MODULUS // 2))
    negative = pc.less(table["volume"].combine_chunks(), -(MODULUS // 2))
    indices = pc.indices_nonzero(pc.or_kleene(drops, negative)).to_pylist()
    if not indices:
        return table

    def value(name, i):
        return table[name][i].as_py()

    offsets = [0] * len(table)
    for i in indices:
        before = total[i - 1].as_py() if i else None
        after = total[i].as_py()
        delta = value("volume", i)
        amount = value("amount", i)
        low, high = value("low_price", i), value("high_price", i)
        # 午间全零占位快照会同时清零金额和笔数。保留原行，不能给后续行情加高位。
        if after == 0 and value("total_amount", i) == value("num_trades", i) == 0:
            continue
        if not (
            None not in (before, after, delta, amount, low, high)
            and 0 <= after < before < MODULUS
            and after - before == delta
            and 0 < low <= high and amount > 0
            # 成交价单位为万分之一元，快照成交额按元取整。
            and low * (delta + MODULUS) <= (amount + 1) * 10000
            and high * (delta + MODULUS) >= (amount - 1) * 10000
        ):
            raise ValueError(f"Wind 盘口疑似回绕但成交量价不符：{value('symbol', i)} 行{i+1}")
        offsets[i] = MODULUS
        if anomaly_sink:
            anomaly_sink({
                "trade_date": value("trade_date", i).isoformat(),
                "source_symbol": value("source_symbol" if "source_symbol" in table.column_names
                                       else "symbol", i),
                "source_row_no": value("source_row_no", i),
                "field": "total_volume", "raw_value": after, "raw_volume": delta,
                "reason": "uint32_wrap", "action": "restore_volume_and_total",
            })

    jumps = pa.array(offsets, pa.int64())
    for name, offset in (("volume", jumps), ("total_volume", pc.cumulative_sum_checked(jumps))):
        field = table.schema.field(name)
        table = table.set_column(table.schema.get_field_index(name), field,
                                 pc.add_checked(table[name], offset))
    return table
