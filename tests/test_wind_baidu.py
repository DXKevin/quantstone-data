import json
from datetime import date
from types import SimpleNamespace

import pytest

from quantstone_data.collectors.wind_l2_sz import baidu


@pytest.mark.parametrize("style", ["json", "locals", "yun"])
@pytest.mark.parametrize("wrapped", [False, True])
def test_share_page_formats(style, wrapped):
    entries = [{"path": "/202603", "isdir": 1}]
    data = {"uk": 1, "shareid": 2, "file_list": {"list": entries} if wrapped else entries}
    payload = json.dumps(data)
    page = {
        "json": f"<script type='application/json' id='locals-data'>\n{payload}\n</script>",
        "locals": f"<script>locals.mset({payload});</script>",
        "yun": f"<script>yunData.setData({payload});</script>",
    }[style]
    assert baidu.parse_share_page(page)["file_list"] == entries


@pytest.mark.parametrize("data", [{}, {"errno": -9}, {"uk": 1, "shareid": 2}, []])
def test_share_page_rejects_incomplete_metadata(data):
    with pytest.raises(RuntimeError, match="元数据不完整"):
        baidu.parse_share_page(f'<script id="locals-data">{json.dumps(data)}</script>')


def test_share_page_rejects_login_page():
    with pytest.raises(RuntimeError, match="无法解析"):
        baidu.parse_share_page("<html>请登录</html>")


def test_archive_search_skips_other_months(monkeypatch):
    def item(path, directory):
        return SimpleNamespace(
            path=path, is_dir=directory, is_file=not directory, uk=1, share_id=2, bdstoken="test"
        )

    roots = [item("/root/202612", True), item("/root/202603", True)]
    wanted = item("/root/202603/20260324.7z", False)
    calls = []

    def children(api, path, *args):
        calls.append(path)
        return [wanted]

    monkeypatch.setattr(baidu, "shared_paths", lambda *args: roots)
    monkeypatch.setattr(baidu, "_load_library", lambda: (None, None, None, None, children))
    api = SimpleNamespace(access_shared=lambda *args, **kwargs: None)
    assert (
        baidu._find_shared_archive(api, "https://example.test", date(2026, 3, 24), "test") is wanted
    )
    assert calls == ["/root/202603"]
