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
    volume_adjustments = [0] * len(table)
    amount_adjustments = [0] * len(table)
    for i in indices:
        before = total[i - 1].as_py() if i else None
        after = total[i].as_py()
        delta = value("volume", i)
        amount = value("amount", i)
        low, high = value("low_price", i), value("high_price", i)
        # 午间全零占位快照会同时清零金额和笔数。保留原行，不能给后续行情加高位。
        if after == 0 and value("total_amount", i) == value("num_trades", i) == 0:
            continue
        raw_amount = amount
        raw_delta = delta
        # 有些日包把回绕边界的增量截成零。仅在累计金额、笔数也支持成交时推算。
        if delta == 0 and i and before is not None and after is not None:
            previous_amount, current_amount = value("total_amount", i - 1), value("total_amount", i)
            previous_count, current_count = value("num_trades", i - 1), value("num_trades", i)
            if (None not in (previous_amount, current_amount, previous_count, current_count)
                    and current_count > previous_count and current_amount > previous_amount
                    and amount in (0, current_amount - previous_amount)):
                amount = current_amount - previous_amount
                delta = after - before
        if not (
            None not in (before, after, delta, amount, low, high)
            and 0 <= after < before < MODULUS
            and after - before == delta < -(MODULUS // 2)
            and 0 < low <= high and amount > 0
            # 成交价单位为万分之一元，快照成交额按元取整。
            and low * (delta + MODULUS) <= (amount + 1) * 10000
            and high * (delta + MODULUS) >= (amount - 1) * 10000
        ):
            raise ValueError(f"Wind 盘口疑似回绕但成交量价不符：{value('symbol', i)} 行{i+1}")
        offsets[i] = MODULUS
        volume_adjustments[i] = MODULUS + delta - raw_delta
        amount_adjustments[i] = amount - raw_amount
        if anomaly_sink:
            anomaly_sink({
                "trade_date": value("trade_date", i).isoformat(),
                "source_symbol": value("source_symbol" if "source_symbol" in table.column_names
                                       else "symbol", i),
                "source_row_no": value("source_row_no", i),
                "field": "total_volume", "raw_value": after, "raw_volume": raw_delta,
                "raw_amount": raw_amount,
                "reason": "uint32_wrap", "action": "restore_volume_and_total",
            })

    jumps = pa.array(offsets, pa.int64())
    corrections = {
        "volume": pa.array(volume_adjustments, pa.int64()),
        "total_volume": pc.cumulative_sum_checked(jumps),
    }
    if any(amount_adjustments):
        corrections["amount"] = pa.array(amount_adjustments, pa.int64())
    # 部分日包回绕证券全天增量为零。只对已确认回绕且累计值完整的序列推导。
    for name, cumulative in (("volume", "total_volume"), ("amount", "total_amount")):
        if name not in corrections or table[name].null_count or table[cumulative].null_count:
            continue
        if not pc.all(pc.equal(table[name], 0)).as_py():
            continue
        values = table[cumulative].combine_chunks()
        if cumulative in corrections:
            values = pc.add_checked(values, corrections[cumulative])
        increments = pc.fill_null(pc.pairwise_diff_checked(values), values[0])
        if pc.min(increments).as_py() < 0:
            raise ValueError("Wind 盘口累计序列回落，不能推导全天增量")
        corrections[name] = increments
    for name, offset in corrections.items():
        field = table.schema.field(name)
        table = table.set_column(table.schema.get_field_index(name), field,
                                 pc.add_checked(table[name], offset))
    return table
