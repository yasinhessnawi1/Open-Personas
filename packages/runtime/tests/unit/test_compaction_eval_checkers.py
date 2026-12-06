"""The compaction eval's answer checkers and task fixtures (R9-335).

The checkers decide whether a run succeeded, so they are pinned on both sides: the
ground truth of every task passes its own checker, and a near miss (one id short, one
extra, a wrong number) fails it. The fixtures must be deterministic and must put the
fields a task needs past the pruner's 400-character head, or the eval measures nothing.
"""

from __future__ import annotations

import re

import pytest

from tools.compaction_eval.checkers import (
    RECORD_ID_PATTERN,
    answer_section,
    check_contains_all,
    check_int,
    check_pattern_set,
    check_word_set,
    has_answer_marker,
)
from tools.compaction_eval.records import FACT_PATTERN, NEXT_PATTERN
from tools.compaction_eval.tasks import REGIONS, TASK_SPECS, TaskSpec, all_tasks, build_task


class TestAnswerSection:
    def test_reads_after_the_last_marker(self) -> None:
        assert answer_section("draft ANSWER: 1\nfinal answer: 2").strip() == "2"

    def test_whole_output_without_a_marker(self) -> None:
        assert answer_section("the total is 12") == "the total is 12"

    def test_empty_and_none(self) -> None:
        assert answer_section(None) == ""
        assert answer_section("") == ""


class TestAnswerMarker:
    def test_present(self) -> None:
        assert has_answer_marker("[FINAL] Answer: 12")

    def test_absent(self) -> None:
        assert not has_answer_marker("the total is 12")
        assert not has_answer_marker(None)


class TestCheckInt:
    def test_exact_value(self) -> None:
        assert check_int("[FINAL] ANSWER: 4512", 4512)

    def test_thousands_separator(self) -> None:
        assert check_int("ANSWER: 4,512 credits", 4512)

    def test_wrong_value_fails(self) -> None:
        assert not check_int("ANSWER: 4511", 4512)

    def test_no_number_fails(self) -> None:
        assert not check_int("ANSWER: I could not finish", 4512)
        assert not check_int(None, 4512)


class TestCheckPatternSet:
    def test_any_order_and_separator(self) -> None:
        out = "ANSWER: FLG-2222; FLG-1111"
        assert check_pattern_set(out, {"FLG-1111", "FLG-2222"}, RECORD_ID_PATTERN)

    def test_missing_member_fails(self) -> None:
        wanted = {"FLG-1111", "FLG-2222"}
        assert not check_pattern_set("ANSWER: FLG-1111", wanted, RECORD_ID_PATTERN)

    def test_extra_member_fails(self) -> None:
        out = "ANSWER: FLG-1111, FLG-2222, FLG-3333"
        assert not check_pattern_set(out, {"FLG-1111", "FLG-2222"}, RECORD_ID_PATTERN)

    def test_only_the_answer_section_counts(self) -> None:
        out = "I opened FLG-3333 first.\nANSWER: FLG-1111"
        assert check_pattern_set(out, {"FLG-1111"}, RECORD_ID_PATTERN)


class TestWordChecks:
    def test_word_set_exact(self) -> None:
        assert check_word_set("ANSWER: agder, Troms", ["Agder", "Troms"], REGIONS)

    def test_word_set_extra_fails(self) -> None:
        assert not check_word_set("ANSWER: Agder, Troms, Hedmark", ["Agder", "Troms"], REGIONS)

    def test_contains_all(self) -> None:
        assert check_contains_all("ANSWER: Marigold 0a1b2c3d", ["marigold", "0a1b2c3d"])
        assert not check_contains_all("ANSWER: marigold", ["marigold", "0a1b2c3d"])


class TestTasks:
    def test_there_are_ten_tasks_of_mixed_length(self) -> None:
        tasks = all_tasks()
        assert len(tasks) == 10
        assert len({t.task_id for t in tasks}) == 10
        assert sum(1 for t in tasks if t.hops + 1 <= 10) >= 3  # short: up to 10 steps
        assert sum(1 for t in tasks if t.hops + 1 >= 15) >= 4  # long: 15 steps and more
        assert all(t.hops + 1 <= 17 for t in tasks)  # inside production's 20-step cap

    @pytest.mark.parametrize("spec", TASK_SPECS, ids=lambda s: s.task_id)
    def test_ground_truth_passes_its_own_checker(self, spec: TaskSpec) -> None:
        task = build_task(spec)
        assert task.check(f"[FINAL] ANSWER: {task.expected}")

    @pytest.mark.parametrize("spec", TASK_SPECS, ids=lambda s: s.task_id)
    def test_losing_the_first_quarter_changes_the_answer(self, spec: TaskSpec) -> None:
        task = build_task(spec)
        early = set(task.chain[: max(1, task.hops // 4)])
        without_early = {rid: f for rid, f in task.fields.items() if rid not in early}
        assert not task.check(f"[FINAL] ANSWER: {task.solve(without_early)}")

    def test_generation_is_deterministic(self) -> None:
        first = build_task(TASK_SPECS[0])
        second = build_task(TASK_SPECS[0])
        assert first.records == second.records
        assert first.expected == second.expected

    @pytest.mark.parametrize("spec", TASK_SPECS, ids=lambda s: s.task_id)
    def test_records_are_large_with_fields_past_the_pruned_head(self, spec: TaskSpec) -> None:
        task = build_task(spec)
        for index, rid in enumerate(task.chain):
            text = task.records[rid]
            assert len(text) >= 3500
            fact = FACT_PATTERN.search(text)
            assert fact is not None
            assert fact.start() > 400
            pointer = NEXT_PATTERN.search(text)
            assert pointer is not None
            expected_next = task.chain[index + 1] if index + 1 < task.hops else "none"
            assert pointer.group(1) == expected_next

    def test_filler_never_looks_like_an_answer_token(self) -> None:
        for task in all_tasks():
            for rid, text in task.records.items():
                ids = set(re.findall(RECORD_ID_PATTERN, text))
                assert ids <= set(task.chain), rid
                for region in REGIONS:
                    mentioned = re.search(rf"\b{region}\b", text) is not None
                    stated = task.fields[rid].get("region") == region
                    assert mentioned == stated, (rid, region)

    def test_unknown_task_id_is_refused(self) -> None:
        with pytest.raises(ValueError, match="unknown task id"):
            all_tasks(("no_such_task",))
