"""校验 TuShare 分页响应，按返回字段还原记录。"""

from ...provider_http import post_json
from .stock_basic import CollectionError, load_api_url, raise_api_error


def request_page(context, api, params, fields, transport=post_json):
    body = transport(
        "tushare",
        load_api_url(),
        {
            "api_name": api,
            "token": context.token,
            "params": params,
            "fields": ",".join(fields),
        },
    )
    if body.get("code") != 0:
        raise_api_error(body, f"TuShare {api} 接口调用失败")
    data = body.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise CollectionError(f"{api} 返回的数据结构无效")
    names = data.get("fields")
    if (
        not isinstance(names, list)
        or any(not isinstance(x, str) for x in names)
        or len(names) != len(set(names))
        or set(fields) - set(names)
    ):
        raise CollectionError(f"{api} 返回字段缺失或重复")
    items = data["items"]
    if any(not isinstance(row, list) or len(row) != len(names) for row in items):
        raise CollectionError(f"{api} 返回行与字段数量不一致")
    more = data.get("has_more")
    if not items and more is True:
        raise CollectionError(f"{api} 空页却声明还有后续数据")
    return [dict(zip(names, row, strict=True)) for row in items], more
