"""把已验证的101列样本无损升级为正式102列；原文件只读，拒绝覆盖。"""
import argparse
import json
from importlib.resources import files
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from quantstone_data.field_types import arrow_type


def upgrade(source: Path, target: Path):
    fields = json.loads(files('quantstone_data.converters')
                        .joinpath('zhongtai_sz_depth_schema.json').read_text())
    schema = pa.schema([pa.field(f['name'], arrow_type(f['data_type']), f['nullable'])
                        for f in fields])
    reader = pq.ParquetFile(source)
    original = pa.schema([pa.field(f.name, pa.timestamp('ms') if pa.types.is_timestamp(f.type)
                                  else f.type, f.nullable) for f in schema][:101])
    if reader.schema_arrow != original:
        raise ValueError('只允许已验证的101列timestamp[ms]样本')
    target.parent.mkdir(parents=True, exist_ok=True)
    # 独占创建；失败文件保留供检查，不覆盖已有产物。
    count = 0
    with target.open('xb') as stream, pq.ParquetWriter(
        stream, schema, compression='zstd', compression_level=3,
    ) as writer:
        for batch in reader.iter_batches(batch_size=262144):
            columns = [col.cast(schema.field(i).type) for i, col in enumerate(batch.columns)]
            columns.append(pa.array(range(count + 1, count + batch.num_rows + 1), type=pa.int64()))
            writer.write_batch(pa.RecordBatch.from_arrays(columns, schema=schema))
            count += batch.num_rows
    # 重新读回逐批比较全部原字段（时间降回ms）；不是只检查行数。
    output = pq.ParquetFile(target)
    for before, after in zip(reader.iter_batches(batch_size=65536),
                             output.iter_batches(batch_size=65536), strict=True):
        for i, col in enumerate(before.columns):
            if not col.equals(after.column(i).cast(col.type)):
                raise ValueError(f'读回内容不一致：{before.schema.names[i]}')
    if count != output.metadata.num_rows:
        raise ValueError('行数不一致')
    return count


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    parser.add_argument('target', type=Path)
    args = parser.parse_args()
    print(upgrade(args.source, args.target))
