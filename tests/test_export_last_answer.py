"""An export waits for the last answer to its 查询 and skips the export when that answer has no data.

Anhui 售电公司结算总体情况 (publication_d8e2441bb7cdbad9): the disclosure watch waited 47-60 s for every export
from 11-16 to 11-27 and recorded network_error. The 11-27 probe showed one 查询 answered twice
(fineReport/selectSdgsZtQk: data null, then the row) and the page building the xlsx itself from what it shows:
after both answers the export downloaded in 0.3 s. A month whose last answer holds no data has no file to give.
"""
import asyncio
import json
import unittest

from pmos.browser.transport import _answer_has_no_data, _none_has_data, _settle_answers
from pmos.faults import Fault
from pmos.validate import EMPTY_QUERY_TYPE, Response, evaluate


class NoData(unittest.TestCase):
    def test_empty_data(self):
        for data in (None, [], {}, "", {"list": [], "total": 0}):
            self.assertTrue(_answer_has_no_data(json.dumps({"status": 0, "data": data}).encode()), data)

    def test_rows_or_another_shape_export(self):
        self.assertFalse(_answer_has_no_data(json.dumps({"status": 0, "data": [{"序号": 1}]}).encode()))
        self.assertFalse(_answer_has_no_data(json.dumps({"status": 0}).encode()), "no data key")
        self.assertFalse(_answer_has_no_data(json.dumps([1, 2]).encode()), "not a mapping")
        self.assertFalse(_answer_has_no_data(b"PK\x03\x04"), "not json")

    def test_skipped_only_when_no_answer_has_data(self):
        """2.65: a spec without path takes every XHR of its frame; an unrelated empty one coming last made
        publication_912b and publication_1ea2 (rows on every look before) "empty" on 2026-11-27."""
        row = json.dumps({"status": 0, "data": [{"序号": 1}]}).encode()
        none = json.dumps({"status": 0, "data": None}).encode()
        other = json.dumps({"status": 0, "data": []}).encode()
        self.assertFalse(_none_has_data([row, other]))   # the report's rows, then an unrelated empty answer
        self.assertFalse(_none_has_data([none, row]))    # d8e2: first null, then the row
        self.assertFalse(_none_has_data([b"PK\x03\x04"]))
        self.assertFalse(_none_has_data([]))
        self.assertTrue(_none_has_data([none, none]))    # a month not yet published
        self.assertTrue(_none_has_data([other]))

    def test_the_outcome_is_empty_only_for_a_success(self):
        outcome = evaluate({"kind": "excel"}, Response(200, EMPTY_QUERY_TYPE, b'{"status": 0, "data": null}'))
        self.assertEqual((outcome.result, outcome.extension, outcome.detail),
                         ("empty", ".json", {"basis": "query_answer_empty"}))
        with self.assertRaises(Fault):
            evaluate({"kind": "excel"}, Response(500, EMPTY_QUERY_TYPE, b"{}"))

    def test_a_business_error_with_no_data_is_not_empty(self):
        """2.59: Anhui's odd HTTP 200 with business status 500 carries data null too: it stays a failure."""
        cases = ((b'{"status": 500, "message": "x", "data": null}', "unexpected_business_status"),
                 (b'{"status": 40302, "data": null}', "permission_denied"),
                 (b'{"status": 401, "data": null}', "auth_expired"))
        for body, code in cases:
            with self.assertRaises(Fault) as caught:
                evaluate({"kind": "excel"}, Response(200, EMPTY_QUERY_TYPE, body))
            self.assertEqual(caught.exception.code, code)
        outcome = evaluate({"kind": "excel"}, Response(200, EMPTY_QUERY_TYPE, b'{"code": "200", "data": []}'))
        self.assertEqual((outcome.result, outcome.business_status), ("empty", "200"))


class LastAnswer(unittest.IsolatedAsyncioTestCase):
    async def test_waits_for_a_second_answer_then_for_quiet(self):
        answers = ["first"]
        loop = asyncio.get_running_loop()

        async def later():
            await asyncio.sleep(0.3)
            answers.append("second")
        task = asyncio.ensure_future(later())
        started = loop.time()
        await _settle_answers(answers, quiet=0.4, limit=5)
        await task
        self.assertEqual(answers, ["first", "second"])
        self.assertGreaterEqual(loop.time() - started, 0.7)

    async def test_a_page_that_keeps_answering_is_left_at_the_limit(self):
        answers = []
        stop = asyncio.Event()

        async def chatter():
            while not stop.is_set():
                answers.append(1)
                await asyncio.sleep(0.05)
        task = asyncio.ensure_future(chatter())
        loop = asyncio.get_running_loop()
        started = loop.time()
        await _settle_answers(answers, quiet=0.3, limit=0.6)
        stop.set()
        await task
        self.assertLess(loop.time() - started, 1.0)


if __name__ == "__main__":
    unittest.main()
