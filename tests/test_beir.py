import numpy as np

from musafir.search import beir


def test_graded_ndcg_rewards_the_most_relevant_document_first():
    grades = {"a": 2, "b": 1}
    assert np.isclose(beir.graded_ndcg(["a", "b"], grades), 1.0)
    assert beir.graded_ndcg(["b", "a"], grades) < 1.0
    assert beir.graded_ndcg(["x", "y"], grades) == 0.0
    assert beir.graded_ndcg(["a"], {}) == 0.0  # no judged documents: nothing to find


def test_qrels_keep_only_relevant_judgements(tmp_path):
    path = tmp_path / "test.tsv"
    path.write_text("query-id\tcorpus-id\tscore\nq1\td1\t1\nq1\td2\t0\nq2\td3\t2\n")
    assert beir.read_qrels(path) == {"q1": {"d1": 1}, "q2": {"d3": 2}}
