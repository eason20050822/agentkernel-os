import asyncio
import json

import pytest

from backend.kernel.cache import Hit, SemanticCache

NS = {"scope": "team.A", "version": "v1"}
QUERY = "summarize the latest deployment logs"


@pytest.mark.parametrize(
    ("original", "request_text"),
    [
        ("  ＨELLO,   World! ", "hello,\tWORLD?"),
        ("请 分析 API   响应时间。", "请分析ＡＰＩ响应时间！"),
        ("请查 ２４ 小时内的错误", "请查24小时内的错误?"),
        ("DON’T delete this", "don't delete this."),
        ("好", "好！"),
    ],
)
def test_normalized_exact_hits(original: str, request_text: str) -> None:
    cache = SemanticCache(threshold=1)
    cache.put(original, None, **NS)
    assert cache.lookup(request_text, **NS) == Hit(None, 1.0)
    assert cache.snapshot()["exact_hits"] == 1


@pytest.mark.parametrize(
    ("original", "alternative"),
    [
        (QUERY, QUERY + " please"),
        ("分析生产环境最近的部署错误并汇总原因", "请分析生产环境最近的部署错误并汇总原因"),
        (
            "compare the last 24 hours of response data",
            "compare the last 24 hours of response data please",
        ),
    ],
)
def test_similar_queries_return_scores_and_respect_threshold(
    original: str, alternative: str
) -> None:
    cache = SemanticCache()
    cache.put(original, "result", **NS)
    match = cache.lookup(alternative, **NS)
    assert match is not None and match.value == "result"
    assert 0.9 <= match.similarity < 1
    for threshold, expected in [(match.similarity, match), (1, None)]:
        other = SemanticCache(threshold=threshold)
        other.put(original, "result", **NS)
        assert other.lookup(alternative, **NS) == expected


def test_nearest_candidate_wins_and_ties_use_recency() -> None:
    cache = SemanticCache(threshold=0.2)
    cache.put("abcdefghij", "left", **NS)
    cache.put("bcdefghijk", "right", **NS)
    cache.put("abcdefgh", "worse", **NS)
    assert cache.lookup("bcdefghij", **NS) == Hit("right", 14 / 15)
    assert cache.lookup("abcdefghij", **NS) == Hit("left", 1.0)
    assert cache.lookup("bcdefghij", **NS) == Hit("left", 14 / 15)


def test_exact_and_fuzzy_matches_are_strictly_scoped_and_versioned() -> None:
    cache = SemanticCache(threshold=0)
    cache.put(QUERY, "ours", **NS)
    for scope, version in (("team.a", "v1"), ("team.A", "V1"), ("team", "A.v1")):
        for text in (QUERY, QUERY + " please"):
            assert cache.lookup(text, scope=scope, version=version) is None
        cache.put(QUERY, "theirs", scope=scope, version=version)
    assert cache.lookup(QUERY, **NS) == Hit("ours", 1.0)
    assert cache.lookup(QUERY + " please", **NS).value == "ours"
    assert cache.snapshot()["size"] == 4


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("for 15 days", "for 16 days"),
        ("for 15 days", "for days"),
        ("for two days", "for three days"),
        ("from 12 to 42", "from 42 to 12"),
        ("1, 2, 2", "1, 2"),
        ("-10", "+10"),
        ("负10", "10"),
        ("0.25", "025"),
        (".25", "25"),
        ("20%", "20"),
        ("<= 10", ">= 10"),
        ("24 ms", "24 s"),
        ("二十分钟", "三十分钟"),
        ("二十分钟", "二十小时"),
        ("24小时", "24分钟"),
        ("two hours", "two minutes"),
        ("请备份", "请勿备份"),
        ("已经完成", "还没完成"),
        ("允许删除", "不允许删除"),
        ("无需审核", "需要审核"),
        ("please retry", "please do not retry"),
        ("can restart", "can't restart"),
        ("never delete", "delete"),
        ("with backup", "without backup"),
        ("do not stop and restart", "stop and do not restart"),
    ],
)
def test_sensitive_changes_block_fuzzy_hits_even_at_zero_threshold(a: str, b: str) -> None:
    cache = SemanticCache(threshold=0)
    first = f"{QUERY} {a}"
    second = f"{QUERY} {b}"
    cache.put(first, "first", **NS)
    assert cache.lookup(second, **NS) is None
    cache.put(second, "second", **NS)
    assert cache.lookup(first, **NS) == Hit("first", 1.0)
    assert cache.lookup(second, **NS) == Hit("second", 1.0)


def test_blank_short_unrelated_and_ambiguous_queries() -> None:
    cache = SemanticCache(threshold=0)
    for blank in ("", "   ", "！？ 。", "///"):
        cache.put(blank, "ignore", **NS)
        assert cache.lookup(blank, **NS) is None
    assert cache.snapshot()["size"] == cache.snapshot()["puts"] == 0
    cache.put("abc", "short", **NS)
    assert cache.lookup("abc", **NS) == Hit("short", 1.0)
    assert cache.lookup("abcd", **NS) is None
    cache.put("aaaa", "repeated", **NS)
    assert cache.lookup("aaaaa", **NS) is None
    assert cache.lookup(" unrelated ", **NS) is None


def test_ttl_is_absolute_and_expiry_precedes_lru_eviction() -> None:
    now = 100.0
    cache = SemanticCache(capacity=2, ttl=3, clock=lambda: now)
    cache.put(QUERY, "old", **NS)
    now += 1
    cache.put("newer", "live", **NS)
    now += 1.999
    assert cache.lookup(QUERY + " please", **NS).value == "old"
    now = 103
    cache.put("newest", "fresh", **NS)
    assert cache.lookup(QUERY, **NS) is None
    assert cache.lookup("newer", **NS) == Hit("live", 1.0)
    assert cache.snapshot()["evictions"] == 0
    assert cache.snapshot()["expirations"] == 1
    now = 106
    assert cache.snapshot()["size"] == 0
    assert cache.snapshot()["expirations"] == 3


def test_overwrite_renews_expiry_and_recency_without_consuming_capacity() -> None:
    now = 0.0
    cache = SemanticCache(capacity=2, ttl=5, clock=lambda: now)
    cache.put("first", 1, **NS)
    cache.put("second", 2, **NS)
    now = 4
    cache.put("FIRST!", 3, **NS)
    assert cache.snapshot()["size"] == 2
    assert cache.snapshot()["evictions"] == 0
    cache.put("third", 4, **NS)
    assert cache.lookup("second", **NS) is None
    now = 5
    assert cache.lookup("first", **NS) == Hit(3, 1.0)
    now = 9
    assert cache.lookup("first", **NS) is None
    assert cache.snapshot()["expirations"] == 2
    assert cache.snapshot()["evictions"] == 1


@pytest.mark.parametrize("read", [QUERY, QUERY + " please"])
def test_hit_promotes_original_key_in_global_lru(read: str) -> None:
    cache = SemanticCache(capacity=2)
    cache.put(QUERY, False, **NS)
    cache.put("beta", 1, scope="other", version="v1")
    assert cache.lookup(read, **NS).value is False
    cache.put("gamma", 2, **NS)
    assert cache.lookup("beta", scope="other", version="v1") is None
    assert cache.lookup(QUERY, **NS) == Hit(False, 1.0)
    assert cache.snapshot()["evictions"] == 1


def test_metrics_are_live_json_and_do_not_leak_values_or_queries() -> None:
    cache = SemanticCache()
    assert cache.snapshot()["hit_rate"] == 0
    cache.put(QUERY, object(), **NS)
    cache.lookup(QUERY, **NS)
    cache.lookup(QUERY + " please", **NS)
    cache.lookup("unrelated", **NS)
    stats = cache.snapshot()
    assert stats["puts"] == stats["size"] == 1
    assert stats["lookups"] == 3
    assert stats["hits"] == 2
    assert stats["misses"] == stats["semantic_hits"] == stats["exact_hits"] == 1
    assert stats["hit_rate"] == pytest.approx(2 / 3)
    assert QUERY not in json.dumps(stats, allow_nan=False)
    stats["hits"] = 100
    assert cache.snapshot()["hits"] == 2


@pytest.mark.parametrize(
    ("name", "invalid"),
    [
        ("capacity", 0),
        ("capacity", True),
        ("capacity", 0.5),
        ("ttl", -1),
        ("ttl", 0),
        ("ttl", float("inf")),
        ("ttl", float("nan")),
        ("threshold", -0.001),
        ("threshold", 1.001),
        ("threshold", float("nan")),
    ],
)
def test_invalid_configurations(name: str, invalid: float) -> None:
    with pytest.raises(ValueError, match=name):
        SemanticCache(**{name: invalid})


async def test_shared_cache_on_one_event_loop() -> None:
    cache = SemanticCache(capacity=32)

    async def round_trip(i: int) -> None:
        scope = str(i)
        cache.put(QUERY, i, scope=scope, version="v1")
        await asyncio.sleep(0)
        assert cache.lookup(QUERY + " please", scope=scope, version="v1").value == i

    await asyncio.gather(*(round_trip(i) for i in range(32)))
    assert cache.snapshot()["semantic_hits"] == 32


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("Change the file /tmp/Input.txt", "Change the file /tmp/input.txt"),
        ("字段 tenantID", "字段 tenantId"),
        ("对象存储中查找键 Logo.png", "对象存储中查找键 logo.png"),
        ("说明类 Parser 的继承结构", "说明类 parser 的继承结构"),
        ("查看后端 Gateway 的吞吐量", "查看后端 gateway 的吞吐量"),
        ("read the mixin Task.Result", "read the mixin task.Result"),
        ("主机容量 50 MB", "主机容量 50 Mb"),
        ("指标吞吐为40Mbps", "指标吞吐为40MBps"),
        ("筛选状态为已停用", "筛选状态为已启用"),
        ("将西区切换到东区", "将东区切换到西区"),
        ("grant role to owner", "revoke role from owner"),
        ("run green after blue", "run blue after green"),
        ("do not promote but check", "promote but do not check"),
    ],
)
def test_ordered_content_separates_literal_and_semantic_change(first, second):
    prefix = "Summarize this incident, keep the same reporting format and attribution. "
    cache = SemanticCache(threshold=0)
    cache.put(prefix + first, "old", **NS)
    assert cache.lookup(prefix + second, **NS) is None


def test_keyword_guard_and_courtesy_words_preserve_meaning():
    cache = SemanticCache()
    cache.put("authenticated", False, **NS)
    assert cache.lookup("unauthenticated", **NS) is None
    cache.put("显示未完成任务的数量", "seven", **NS)
    assert cache.lookup("请显示未完成任务的数量", **NS).value == "seven"
    assert cache.lookup("显示已完成任务的数量", **NS) is None


def test_eviction_and_expiry_cannot_leave_searchable_secondary_keys():
    now = 0.0
    cache = SemanticCache(capacity=4, ttl=3, clock=lambda: now)
    for i in range(30):
        cache.put(f"显示上周区域 {i} 的响应延迟", i, **NS)
    assert len(cache._groups) == 4
    assert cache.lookup("请显示上周区域 3 的响应延迟", **NS) is None
    assert cache.lookup("请显示上周区域 29 的响应延迟", **NS).value == 29
    now = 3
    assert cache.snapshot()["size"] == 0
    assert not cache._groups
