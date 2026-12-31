"""URLconf shapes that used to give an empty or unmatchable route table."""

from __future__ import annotations

import sqlite3

import pytest

from src.trellis.django_routes import DjangoRoutes, match_routes
from src.trellis.python_call_indexer import PythonCallGraphIndexer
from src.trellis.utils import get_code_graph_path

HEAD = """from django.conf.urls.i18n import i18n_patterns
from django.urls import path, re_path, include
from rest_framework.routers import DefaultRouter
from . import views
from .consts import KEY
router = DefaultRouter()
"""
VIEWS = """from rest_framework.decorators import action
def home(request): pass
def other(request): pass
class UserViewSet:
    def list(self, r): pass
    def retrieve(self, r): pass
    @action(detail=True, url_path=r'items/(?P<item>[0-9]+)')
    def item(self, r): pass
"""


@pytest.fixture
def build(tmp_path):
    def _build(urls, raw=None):
        files = {
            "app/__init__.py": b"",
            "app/views.py": VIEWS.encode(),
            "app/urls.py": raw or (HEAD + urls).encode(),
        }
        conn = sqlite3.connect(str(get_code_graph_path(tmp_path) / "index.db"))
        conn.execute("CREATE TABLE files (id INTEGER PRIMARY KEY, path TEXT)")
        (tmp_path / "app").mkdir()
        for rel, data in files.items():
            (tmp_path / rel).write_bytes(data)
            conn.execute("INSERT INTO files (path) VALUES (?)", (rel,))
        conn.commit()
        conn.close()
        indexer = PythonCallGraphIndexer(str(tmp_path))
        indexer.load()
        return DjangoRoutes(indexer, {}).build()

    return _build


def _paths(routes):
    return [r.path for r in routes]


def _match(routes, spec):
    return [r.path for r in match_routes(routes, spec)]


def test_urlpatterns_is_router_urls(build):
    routes = build("router.register('users', views.UserViewSet)\nurlpatterns = router.urls\n")
    assert _paths(routes)[:2] == ["users/", "users/<pk>/"]
    assert _match(routes, "GET /users/5/") == ["users/<pk>/"]


@pytest.mark.parametrize(
    "urls",
    [
        "urlpatterns = (path('home/', views.home), path('other/', views.other))\n",
        "urlpatterns = [path('home/', views.home, {KEY: 1}), path('other/', views.other)]\n",
        "extra = [path('other/', views.other)]\nurlpatterns = [path('home/', views.home), *extra]\n",
    ],
    ids=["tuple", "non-constant dict key", "starred"],
)
def test_plain_shapes(build, urls):
    assert _paths(build(urls)) == ["home/", "other/"]


@pytest.mark.parametrize(
    "urls",
    [
        "urlpatterns = i18n_patterns(path('home/', views.home), path('other/', views.other))\n",
        "urlpatterns = [path('home/', views.home)]\n"
        "urlpatterns += i18n_patterns(path('other/', views.other), prefix_default_language=False)\n",
        "urlpatterns = [path('home/', views.home)] + i18n_patterns(path('other/', views.other))\n",
        "urlpatterns = i18n_patterns(path('home/', views.home)) + [path('other/', views.other)]\n",
    ],
)
def test_i18n_patterns(build, urls):
    assert _paths(build(urls)) == ["home/", "other/"]


def test_i18n_routes_match_with_and_without_language(build):
    routes = build("urlpatterns = i18n_patterns(path('home/', views.home))\n")
    for url in ("/home/", "/en/home/", "/zh-hans/home/"):
        assert _match(routes, url) == ["home/"]
    assert _match(routes, "/shop/home/") == []


def test_utf8_bom(build):
    raw = b"\xef\xbb\xbf" + (HEAD + "urlpatterns = [path('home/', views.home)]\n").encode()
    assert _paths(build("", raw=raw)) == ["home/"]


def test_empty_router_prefix(build):
    routes = build(
        "router.register('', views.UserViewSet)\nurlpatterns = [path('api/', include(router.urls))]\n"
    )
    assert _paths(routes)[:2] == ["api/", "api/<pk>/"]
    assert _match(routes, "GET /api/") == ["api/"]
    assert _match(routes, "/api/5/") == ["api/<pk>/"]


def test_regex_router_prefix_and_action_path(build):
    routes = build(
        "router.register(r'stores/(?P<store_pk>[^/.]+)/users', views.UserViewSet)\n"
        "urlpatterns = [path('api/', include(router.urls))]\n"
    )
    assert _paths(routes) == [
        "api/stores/<store_pk>/users/",
        "api/stores/<store_pk>/users/<pk>/",
        "api/stores/<store_pk>/users/<pk>/items/<item>/",
    ]
    assert _match(routes, "/api/stores/3/users/7/") == ["api/stores/<store_pk>/users/<pk>/"]
    assert _match(routes, "/api/stores/3/users/7/items/9/")[0].endswith("items/<item>/")


def test_re_path_without_dollar_is_a_prefix_match(build):
    routes = build(
        "urlpatterns = [re_path(r'^legacy/', views.home), re_path(r'^exact/$', views.other)]\n"
    )
    assert _match(routes, "/legacy/foo/") == ["legacy/"]
    assert _match(routes, "/legacy/") == ["legacy/"]
    assert _match(routes, "/exact/foo/") == []
