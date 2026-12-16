import json

from quantstone_data.review_reports import (
    build_directory_import_review,
    write_collection_review,
)


def test_directory_import_review_contains_ready_partitions(tmp_path) -> None:
    manifest = {
        "files": [
            {
                "partition_key": "2026-11-18",
                "status": "ready",
                "row_count": 12,
                "errors": [],
            },
            {
                "partition_key": "2026-11-19",
                "status": "invalid",
                "row_count": 0,
                "errors": [{"rule": "missing_file"}],
            },
        ]
    }

    report = build_directory_import_review("demo.cn.stock.tick", manifest)
    relative_path = write_collection_review(tmp_path, "job-id", report)

    assert report["passed"] is True
    assert report["row_count"] == 12
    assert report["error_count"] == 0
    assert [item["partition_key"] for item in report["runs"]] == ["2026-11-18"]
    stored = json.loads((tmp_path / relative_path).read_text(encoding="utf-8"))
    assert stored == report


def test_directory_warnings_remain_visible_without_blocking():
    from quantstone_data.review_reports import build_directory_import_review
    from quantstone_data.reviewer_types import ReviewReport

    warning = {'rule': 'invalid_generated_time', 'count': 40, 'message': '保留原值，时间为空'}
    report = ReviewReport('test', True, 100, (), (warning,))
    assert report.as_dict()['warnings'] == [warning]
    result = build_directory_import_review('test', {'files': [{
        'status': 'ready', 'row_count': 100, 'errors': [], 'warnings': [warning],
        'partition_key': '2014-03-24',
    }]})
    assert result['passed'] and result['error_count'] == 0
    assert result['runs'][0]['warnings'] == [warning]
