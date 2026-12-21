use std::fs::File;
use std::sync::Arc;

use arrow::array::{Date32Array, RecordBatch, StringArray};
use arrow::datatypes::{DataType, Field, Schema};
use httpmock::prelude::*;
use parquet::arrow::ArrowWriter;
use quantstone_sdk::{DownloadOptions, Format, QuantStoneClient, QuantStoneError, ReadOptions};

fn parquet_fixture() -> Vec<u8> {
    let schema = Arc::new(Schema::new(vec![
        Field::new("trade_date", DataType::Date32, false),
        Field::new("ts_code", DataType::Utf8, false),
    ]));
    let batch = RecordBatch::try_new(
        schema.clone(),
        vec![
            Arc::new(Date32Array::from(vec![20448])),
            Arc::new(StringArray::from(vec!["000001.SZ"])),
        ],
    )
    .unwrap();
    let mut output = Vec::new();
    let mut writer = ArrowWriter::try_new(&mut output, schema, None).unwrap();
    writer.write(&batch).unwrap();
    writer.close().unwrap();
    output
}

fn client(server: &MockServer) -> QuantStoneClient {
    QuantStoneClient::new(format!("{}/api/v1", server.base_url())).unwrap()
}

#[test]
fn datasets_filters_to_active() {
    let server = MockServer::start();
    server.mock(|when, then| {
        when.method(GET).path("/api/v1/datasets");
        then.status(200)
            .header("content-type", "application/json")
            .body(r#"[{"id":"active","status":"active"},{"id":"draft","status":"draft"}]"#);
    });

    let items = client(&server).datasets().unwrap();
    assert_eq!(items.len(), 1);
    assert_eq!(items[0]["id"], "active");
}

#[test]
fn contracts_returns_complete_contracts() {
    let server = MockServer::start();
    server.mock(|when, then| {
        when.method(GET)
            .path("/api/v1/datasets/contracts")
            .query_param("active_only", "true");
        then.status(200)
            .header("content-type", "application/json")
            .body(r#"[{"id":"active","schema":{"primary_key":["ts_code"]}}]"#);
    });

    let items = client(&server).contracts().unwrap();
    assert_eq!(items.len(), 1);
    assert_eq!(items[0]["schema"]["primary_key"][0], "ts_code");
}

#[test]
fn read_returns_typed_arrow_table() {
    let server = MockServer::start();
    let body = parquet_fixture();
    server.mock(|when, then| {
        when.method(GET)
            .path("/api/v1/datasets/tushare.cn.stock.daily/download")
            .query_param("start", "2026-11-24")
            .query_param("end", "2026-11-24")
            .query_param("ts_code", "000001.SZ")
            .query_param("format", "parquet");
        then.status(200)
            .header("content-type", "application/octet-stream")
            .body(&body);
    });

    let table = client(&server)
        .read(
            "tushare.cn.stock.daily",
            &ReadOptions::new()
                .start("2026-11-24")
                .end("2026-11-24")
                .filter("ts_code", "000001.SZ"),
        )
        .unwrap();
    assert_eq!(table.num_rows(), 1);
    assert_eq!(table.schema().field(1).name(), "ts_code");
    assert_eq!(
        table.batches()[0]
            .column(1)
            .as_any()
            .downcast_ref::<StringArray>()
            .unwrap()
            .value(0),
        "000001.SZ"
    );
}

#[test]
fn download_writes_selected_format() {
    let server = MockServer::start();
    server.mock(|when, then| {
        when.method(GET)
            .path("/api/v1/datasets/tushare.cn.stock.daily/download")
            .query_param("format", "csv")
            .query_param("trade_date", "2026-11-24");
        then.status(200)
            .body("trade_date,ts_code\n2026-11-24,000001.SZ\n");
    });
    let directory = tempfile::tempdir().unwrap();
    let target = directory.path().join("data.csv");
    let written = client(&server)
        .download(
            "tushare.cn.stock.daily",
            &target,
            &DownloadOptions::new()
                .filter("trade_date", "2026-11-24")
                .format(Format::Csv),
        )
        .unwrap();
    assert_eq!(written, target);
    assert_eq!(
        std::fs::read_to_string(target).unwrap(),
        "trade_date,ts_code\n2026-11-24,000001.SZ\n"
    );
}

#[test]
fn api_error_detail_is_preserved() {
    let server = MockServer::start();
    server.mock(|when, then| {
        when.method(GET)
            .path("/api/v1/datasets/test/download")
            .query_param("format", "parquet");
        then.status(422)
            .header("content-type", "application/json")
            .body(r#"{"detail":"至少填写一个主键"}"#);
    });

    let error = client(&server)
        .read("test", &ReadOptions::new())
        .unwrap_err();
    assert_eq!(error.to_string(), "至少填写一个主键");
}

#[test]
fn intraday_bounds_reach_server_for_read_and_download() {
    let server = MockServer::start();
    let body = parquet_fixture();
    let mock = server.mock(|when, then| {
        when.method(GET)
            .path("/api/v1/datasets/test/download")
            .query_param("start", "2026-03-23")
            .query_param("time_field", "event_time")
            .query_param("time_start", "93000000")
            .query_param("time_end", "93100000")
            .query_param("symbol", "302132");
        then.status(200).body(&body);
    });
    let c = client(&server);
    assert_eq!(
        c.read(
            "test",
            &ReadOptions::new()
                .start("2026-03-23")
                .time_field("event_time")
                .time_start(93000000)
                .time_end(93100000)
                .filter("symbol", "302132")
        )
        .unwrap()
        .num_rows(),
        1
    );
    let directory = tempfile::tempdir().unwrap();
    c.download(
        "test",
        directory.path().join("out.parquet"),
        &DownloadOptions::new()
            .start("2026-03-23")
            .time_field("event_time")
            .time_start(93000000)
            .time_end(93100000)
            .filter("symbol", "302132"),
    )
    .unwrap();
    mock.assert_calls(2);
}

#[test]
fn multi_security_projection_read_and_download() {
    let server = MockServer::start();
    let mock = server.mock(|when, then| {
        when.method(GET)
            .path("/api/v1/datasets/demo/download")
            .query_param("symbol", "A")
            .query_param("symbol", "C")
            .query_param("columns", "symbol")
            .query_param("columns", "trade_date")
            .query_param("start", "2024-01-02")
            .query_param("time_start", "93000000");
        then.status(200).body(parquet_fixture());
    });
    let client = client(&server);
    let options = ReadOptions::new()
        .start("2024-01-02")
        .filter_in("symbol", ["A", "C"])
        .columns(["symbol", "trade_date"])
        .time_start(93000000);
    client.read("demo", &options).unwrap();
    let tmp = tempfile::tempdir().unwrap();
    client
        .download(
            "demo",
            tmp.path().join("out.parquet"),
            &DownloadOptions::new()
                .start("2024-01-02")
                .filter_in("symbol", ["A", "C"])
                .columns(["symbol", "trade_date"])
                .time_start(93000000),
        )
        .unwrap();
    mock.assert_calls(2);
    for invalid in [
        ReadOptions::new().filter_in("symbol", Vec::<String>::new()),
        ReadOptions::new().columns(Vec::<String>::new()),
    ] {
        assert!(matches!(
            client.read("demo", &invalid),
            Err(QuantStoneError::InvalidOptions(_))
        ));
    }
    // 同一字段后一次builder调用替换先前值，避免隐藏的交集/并集。
    let changed = options.filter("symbol", "B");
    assert!(!changed.filter_sets.contains_key("symbol"));
}

#[test]
fn local_read_filters_files_without_downloading_rows() {
    use arrow::array::{Float64Array, Int32Array};
    use serde_json::json;
    let server = MockServer::start();
    let root = tempfile::tempdir().unwrap();
    let lease_id = "11111111111111111111111111111111";
    let relative = format!(".local_reads/{lease_id}/0.parquet");
    let path = root.path().join(&relative);
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    let schema = Arc::new(Schema::new(vec![
        Field::new("trade_date", DataType::Date32, false),
        Field::new("symbol", DataType::Utf8, false),
        Field::new("event_time", DataType::Int32, true),
        Field::new("close", DataType::Float64, false),
    ]));
    let batch = RecordBatch::try_new(
        schema.clone(),
        vec![
            Arc::new(Date32Array::from(vec![
                19723, 19724, 19724, 19724, 19724, 19724,
            ])),
            Arc::new(StringArray::from(vec!["A", "A", "B", "C", "A", "A"])),
            Arc::new(Int32Array::from(vec![
                Some(93000000),
                Some(93000000),
                Some(93000000),
                Some(93000000),
                Some(93100000),
                None,
            ])),
            Arc::new(Float64Array::from(vec![10., 20., 30., 40., 50., 60.])),
        ],
    )
    .unwrap();
    let mut writer = ArrowWriter::try_new(File::create(&path).unwrap(), schema, None).unwrap();
    writer.write(&batch).unwrap();
    writer.close().unwrap();
    let manifest = json!({"version":1,"lease_id":lease_id,"columns":["close"],"files":[{
    "path":relative,"size_bytes":path.metadata().unwrap().len(),"row_groups":[0],
    "predicates":[
        {"field":"trade_date","op":"in","values":["2024-01-02"]},
        {"field":"symbol","op":"in","values":["A","C"]},
        {"field":"symbol","op":"regex","values":["^[AC]$"]},
        {"field":"event_time","op":">=","values":["93000000"]},
        {"field":"event_time","op":"<","values":["93100000"]}
    ]}]});
    let plan = server.mock(|when, then| {
        when.method(POST).path("/api/v1/datasets/demo/local-read");
        then.status(200).json_body(manifest.clone());
    });
    let renew = server.mock(|when, then| {
        when.method(POST)
            .path(format!("/api/v1/datasets/local-reads/{lease_id}/renew"));
        then.status(200).json_body(json!({"ok":true}));
    });
    let release = server.mock(|when, then| {
        when.method(DELETE)
            .path(format!("/api/v1/datasets/local-reads/{lease_id}"));
        then.status(200).json_body(json!({"released":true}));
    });
    let remote = server.mock(|when, then| {
        when.method(GET).path("/api/v1/datasets/demo/download");
        then.status(500);
    });
    let local = client(&server).local_mode(root.path());
    let result = local.read("demo", &ReadOptions::new()).unwrap();
    assert_eq!(result.num_rows(), 2);
    assert_eq!(result.num_columns(), 1);
    let values: Vec<f64> = result
        .batches()
        .iter()
        .flat_map(|b| {
            b.column(0)
                .as_any()
                .downcast_ref::<Float64Array>()
                .unwrap()
                .values()
                .to_vec()
        })
        .collect();
    assert_eq!(values, vec![20., 40.]);
    let target = root.path().join("export.parquet");
    local
        .download("demo", &target, &DownloadOptions::new())
        .unwrap();
    let reader = parquet::arrow::arrow_reader::ParquetRecordBatchReaderBuilder::try_new(
        File::open(target).unwrap(),
    )
    .unwrap()
    .build()
    .unwrap();
    assert_eq!(reader.map(|b| b.unwrap().num_rows()).sum::<usize>(), 2);
    local
        .download(
            "demo",
            root.path().join("export.csv"),
            &DownloadOptions::new().format(Format::Csv),
        )
        .unwrap();
    assert!(
        std::fs::read_to_string(root.path().join("export.csv"))
            .unwrap()
            .starts_with("close\n")
    );
    let mut empty_manifest = manifest.clone();
    empty_manifest["files"][0]["row_groups"] = json!([]);
    let empty = server.mock(|when, then| {
        when.method(POST).path("/api/v1/datasets/empty/local-read");
        then.status(200).json_body(empty_manifest);
    });
    let empty_table = local.read("empty", &ReadOptions::new()).unwrap();
    assert_eq!(empty_table.num_rows(), 0);
    assert_eq!(empty_table.schema().field(0).name(), "close");
    empty.assert_calls(1);
    // Local failure still releases the lease and never falls back to HTTP data downloads.
    std::fs::remove_file(path).unwrap();
    assert!(local.read("demo", &ReadOptions::new()).is_err());
    plan.assert_calls(4);
    renew.assert_calls(5);
    release.assert_calls(5);
    remote.assert_calls(0);
}
