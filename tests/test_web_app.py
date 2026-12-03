from fastapi.routing import APIRoute
from starlette.routing import Mount
from starlette.staticfiles import StaticFiles

from quantstone_data.main import create_app


def test_app_mounts_built_web_after_api_routes(tmp_path) -> None:
    web_dist = tmp_path / "web-dist"
    web_dist.mkdir()
    (web_dist / "index.html").write_text("<h1>QuantStone Data</h1>", encoding="utf-8")

    app = create_app(
        f"sqlite:///{tmp_path / 'test.db'}",
        data_root=tmp_path / "data",
        web_dist=web_dist,
    )
    health_index = next(
        index
        for index, route in enumerate(app.routes)
        if isinstance(route, APIRoute) and route.path == "/health"
    )
    web_index, web_route = next(
        (index, route)
        for index, route in enumerate(app.routes)
        if isinstance(route, Mount) and route.path == ""
    )

    assert health_index < web_index
    assert isinstance(web_route.app, StaticFiles)
    assert web_route.app.directory == web_dist.resolve()
