from auditor import server_tag

def test_outcome_refuse_resets_outcome() -> None:
    o = server_tag.Outcome(repo="demo", level="nightly")
    o.outcome = "tagged"
    o.tag = "nightly-2026-12-09"
    o.tag_object = "abc"
    o.refuse("ci_not_green", "CI failed")
    assert o.outcome == "refused"
    assert not o.tagged
    assert o.tag == ""
    assert o.tag_object == ""
    assert o.codes == ["ci_not_green"]
