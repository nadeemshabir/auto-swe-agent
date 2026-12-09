from latency import percentile, summarize


def test_summary_of_a_window():
    assert summarize([120, 80, 100, 95, 105]) == {
        "count": 5, "mean": 100.0, "p95": 120, "max": 120,
    }


def test_median_is_the_50th_percentile():
    assert percentile([5, 1, 4, 2, 3], 50) == 3
