"""python -m unittest ai/train/test_common.py -v   (ใช้เฉพาะไลบรารีมาตรฐาน รันได้โดยไม่มี GPU)"""
import hashlib
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
TMP = tempfile.TemporaryDirectory()
os.environ.update({f"HW_{k}": f"{TMP.name}/{k}" for k in ("RESULTS", "PHASE", "HIDDEN", "DATA", "WORK", "MERGED")})
sys.path[:0] = [str(HERE.parent), str(HERE)]
import prepare_data  # noqa: E402
import train  # noqa: E402
from common import hw, prompt  # noqa: E402


def mock(name: str) -> dict:
    """answer ตามรูปแบบจำลองในหัวข้อ 4 ของโจทย์: n<net_c>_v<vat_c>_g<gross_c>_m<M> (g0 = gross เป็น null)"""
    m = re.match(r"^n(\d+)_v(\d+)_g(\d+)_m(\d+)", name) or re.match(r"^n(\d+)_v(\d+)_g(\d+)_m(\d+)", "n10000_v700_g10700_m0")
    net, vat, gross, miss = (int(x) for x in m.groups())
    out = {k: (None if i < miss else "MOCK") for i, k in enumerate(hw.TEXT_FIELDS)}
    out.update(net_c=net, vat_c=vat, gross_c=gross or None, conf_pct=90)
    return out


class Nonce(unittest.TestCase):
    def test_seed_and_tag(self):
        self.assertEqual(hw.SEED, 3910826723)
        self.assertEqual(hw.SEED, int(hashlib.sha256(b"ougysy083t6n").hexdigest()[:8], 16))
        self.assertEqual(hw.TAG, "hw-13b-ougysy")

    def test_order(self):
        ids = [f"i{n}" for n in range(50)]
        want = sorted(ids, key=lambda i: hashlib.sha256(f"ougysy083t6n:{i}".encode()).hexdigest())
        self.assertEqual(hw.order(reversed(ids)), want)
        self.assertNotEqual(want, ids)


class Money(unittest.TestCase):
    def test_examples_from_problem(self):
        """ตัวอย่างการแปลงในหัวข้อ 2 ของโจทย์"""
        self.assertEqual(hw.to_cents("$ 192,81"), 19281)
        self.assertEqual(hw.to_cents("$ 8 825,67"), 882567)

    def test_more(self):
        for v, want in [("$1 000,00", 100000), (" 575,67 ", 57567), ("$ 10,5", 1050), ("12", 1200), ("0,005", 1),
                        ("0,004", 0), ("$\u00a01 234,56", 123456), (19281, 1928100), ("-5,00", -500)]:
            with self.subTest(v):
                self.assertEqual(hw.to_cents(v), want)
        for v in (None, "", "$", "abc", "1,234.56", "1e3", "nan", "12,3,4", True, [1]):
            with self.subTest(v):
                self.assertIsNone(hw.to_cents(v))


class Parse(unittest.TestCase):
    def test_parse(self):
        text = ('{"invoice_no": " 40378170 ", "invoice_date": "10/15/2012", "seller": "Patel, Thompson and Montgomery", '
                '"client": "", "net": "$ 8 250,00", "vat": "$ 575,67", "gross": "$ 8 825,67"}')
        self.assertEqual(hw.parse_model_text(text), {
            "invoice_no": "40378170", "invoice_date": "10/15/2012", "seller": "Patel, Thompson and Montgomery",
            "client": None, "net_c": 825000, "vat_c": 57567, "gross_c": 882567})
        self.assertEqual(hw.parse_model_text('```json\n{"gross": null}\n```')["gross_c"], None)
        for bad in ("", "not json", "[1, 2]", '{"gross": "1"', None):
            self.assertIsNone(hw.parse_model_text(bad))

    def test_conf_pct(self):
        self.assertEqual(hw.conf_pct([-0.10536]), 90)  # ค่าที่ mock ตอบ (DESIGN หัวข้อ 5)
        self.assertEqual(hw.conf_pct([0.0, 0.0]), 100)
        self.assertEqual(hw.conf_pct([-0.05, -0.05536]), 90)
        self.assertEqual(hw.conf_pct([-50.0]), 0)
        self.assertEqual(hw.conf_pct([]), 0)

    def test_main_value_logprobs(self):
        toks = ['{"', 'gross', '":', ' "', '$', ' ', '8', ' ', '825', ',', '67', '"}']
        text = "".join(toks)
        lp = [{"token": t, "logprob": -0.01 * i} for i, t in enumerate(toks)]
        got = hw.main_value_logprobs(text, lp)
        self.assertEqual([g["token"] for g in got], ['$', ' ', '8', ' ', '825', ',', '67'])
        self.assertEqual(hw.main_value_span('{"gross": null}'), (10, 14))
        self.assertEqual(hw.main_value_logprobs('{"net": "1"}', lp), [])


class Rules(unittest.TestCase):
    def test_boundary_table_and_test_cases(self):
        """ตารางค่าขอบหัวข้อ 5 และ Test Case หัวข้อ 9 ของโจทย์"""
        for name, want in [
            ("n10000_v700_g10700_m0", "OK"), ("n10000_v700_g10701_m0", "OK"), ("n10000_v700_g10702_m0", "ALERT"),
            ("n10000_v700_g10698_m0", "ALERT"),
            ("n934579_v65420_g999999_m0", "OK"), ("n934579_v65421_g1000000_m0", "WARN"),
            ("n934579_v65422_g1000001_m0", "WARN"),
            ("n10000_v700_g10700_m1", "WARN"), ("n10000_v700_g10700_m2", "ALERT"),
            ("n0_v0_g0_m0", "INVALID"), ("n1_v0_g1_m0", "OK"), ("n2_v0_g2_m0", "OK"),
            ("n934579_v65421_g1000000_m2", "ALERT"), ("n10000_v700_g0_m2", "INVALID"),
            ("scan.jpg", "OK"), ("n10000_v700_g10700_m0_a.jpg", "OK"),
        ]:
            with self.subTest(name):
                self.assertEqual(hw.evaluate_status(mock(name)), want)

    def test_r1_needs_all_three_and_r4_nonpositive(self):
        a = {**mock("n10000_v700_g10700_m0"), "net_c": None}
        self.assertEqual(hw.evaluate_status({**a, "gross_c": 99999}), "OK")
        self.assertEqual(hw.evaluate_status({**mock("n0_v0_g1_m0"), "gross_c": -5}), "INVALID")
        self.assertEqual(hw.evaluate_status({**mock("n10000_v700_g10700_m4")}), "ALERT")

    def test_worst(self):
        self.assertEqual(hw.worst(["OK", "WARN", "INVALID", "ALERT"]), "INVALID")
        self.assertEqual(hw.worst([]), "OK")


class Metrics(unittest.TestCase):
    def test_example_from_problem(self):
        """ตัวอย่างคำนวณด้วยมือในหัวข้อ 6 ของโจทย์ (5 ใบ)"""
        truths = [{"invoice_no": f"N{i}", "invoice_date": f"D{i}", "gross_c": 1000 + i} for i in range(5)]
        answers = [dict(t) for t in truths]
        answers[2]["invoice_no"] = "X"
        answers[3]["invoice_date"] = "X"
        answers[4]["gross_c"] = 1
        self.assertEqual(hw.metrics(truths, answers), {"n": 5, "acc_invoice_no": 80.0, "acc_invoice_date": 80.0,
                                                       "acc_gross": 80.0, "acc_all": 40.0})

    def test_null_answer_and_strip(self):
        truths = [{"invoice_no": "1", "invoice_date": "d", "gross_c": 5}] * 2
        m = hw.metrics(truths, [{"invoice_no": " 1 ", "invoice_date": "d", "gross_c": 5}, None])
        self.assertEqual((m["acc_invoice_no"], m["acc_all"]), (50.0, 50.0))

    def test_rounding_and_zero(self):
        self.assertEqual(hw.pct1(1, 16), 6.3)  # 6.25 ปัดครึ่งขึ้น (round() ของ Python ได้ 6.2)
        self.assertEqual(hw.pct1(1, 3), 33.3)
        self.assertEqual(hw.pct1(2, 3), 66.7)
        self.assertIsNone(hw.pct1(0, 0))

    def test_length_mismatch(self):
        with self.assertRaises(ValueError):
            hw.metrics([{"invoice_no": "1"}], [])


class Target(unittest.TestCase):
    GT = json.dumps({"gt_parse": {
        "header": {"invoice_no": "40378170", "invoice_date": "10/15/2012",
                   "seller": "Patel, Thompson and Montgomery 356 Kyle Vista New James, MA 46228",
                   "client": "Jackson, Odonnell and Jackson 267 John Track Suite 841 Jenniferville, PA 98601",
                   "seller_tax_id": "958-74-3511", "iban": "GB77WRBQ31965128414006"},
        "items": [], "summary": {"total_net_worth": "$ 8 250,00", "total_vat": "$ 575,67", "total_gross_worth": " $ 8 825,67"}}})

    def test_target_order_and_text_amounts(self):
        t = json.loads(hw.target_text(self.GT))
        self.assertEqual(list(t), list(hw.FIELDS))
        self.assertEqual((t["net"], t["gross"]), ("$ 8 250,00", "$ 8 825,67"))
        self.assertTrue(t["seller"].endswith("MA 46228"))  # ค่าเต็มตาม ground_truth

    def test_truth_matches_parse_of_target(self):
        truth = hw.truth_from_ground_truth(self.GT)
        self.assertEqual(truth, hw.parse_model_text(hw.target_text(self.GT)))
        self.assertEqual((truth["net_c"], truth["vat_c"], truth["gross_c"]), (825000, 57567, 882567))
        self.assertEqual(hw.evaluate_status(truth), "OK")


class Files(unittest.TestCase):
    def test_utc_ms(self):
        self.assertRegex(hw.utc_ms(), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")

    def test_phase(self):
        self.assertIsNone(hw.get_phase())
        hw.set_phase("train")
        self.assertEqual(hw.get_phase(), "train")
        with self.assertRaises(ValueError):
            hw.set_phase("training")

    def test_append_jsonl(self):
        p = Path(TMP.name) / "a" / "x.jsonl"
        for i in range(2):
            hw.append_jsonl(p, {"i": i, "ข้อความ": "ทดสอบ"})
        self.assertEqual([json.loads(x)["i"] for x in p.read_text(encoding="utf-8").splitlines()], [0, 1])

    def test_prompt_md(self):
        p = prompt.write_prompt_md()
        self.assertEqual(p, hw.RESULTS / "train" / "prompt.md")
        text = p.read_text(encoding="utf-8")
        self.assertIn(prompt.SYSTEM_PROMPT, text)
        self.assertIn(str(hw.IMAGE_SIZE), text)
        body = prompt.request_body("data:image/jpeg;base64,AA")
        self.assertEqual((body["model"], body["max_tokens"], body["temperature"], body["top_logprobs"]), ("invoice", 256, 0, 1))
        self.assertEqual(body["messages"][0], {"role": "system", "content": prompt.SYSTEM_PROMPT})


class Data(unittest.TestCase):
    def test_only_train_and_validation(self):
        self.assertEqual({k: (v[0], v[2]) for k, v in prepare_data.SOURCES.items()},
                         {"train": ("train", 425), "validation": ("val", 50)})
        files = ["data/train-00000-of-00001-a.parquet", "data/validation-00000-of-00001-b.parquet",
                 "data/test-00000-of-00001-c.parquet", "README.md"]
        self.assertEqual(prepare_data.pick_files(files, "data/train-"), files[:1])
        self.assertEqual(prepare_data.pick_files(files, "data/validation-"), files[1:2])
        for f in ("prepare_data.py", "train.py"):
            src = (HERE / f).read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"data/test|import datasets|from datasets|load_dataset\(|split=.test|test\.jsonl", src), f)

    def test_read_split_rejects_test(self):
        with self.assertRaises(ValueError):
            train.read_split("test")


class TrainHelpers(unittest.TestCase):
    def test_shard(self):
        a, b = train.shard(425, hw.SEED, 1, 0, 2), train.shard(425, hw.SEED, 1, 1, 2)
        self.assertEqual((len(a), len(b)), (212, 212))
        self.assertFalse(set(a) & set(b))
        self.assertEqual(a, train.shard(425, hw.SEED, 1, 0, 2))  # ซ้ำได้
        self.assertNotEqual(a, train.shard(425, hw.SEED, 2, 0, 2))  # แต่ละ epoch สุ่มใหม่
        self.assertEqual(sorted(train.shard(10, 0, 1, 0, 1)), list(range(10)))

    def test_steps_and_lr(self):
        self.assertEqual(train.steps_per_epoch(425, 2, 4), 53)
        self.assertEqual(train.steps_per_epoch(425, 1, 4), 107)
        self.assertAlmostEqual(train.lr_factor(0, 10, 100), 1 / 11)
        self.assertEqual(train.lr_factor(10, 10, 100), 1.0)
        self.assertEqual(train.lr_factor(100, 10, 100), 0.0)
        self.assertAlmostEqual(train.lr_factor(55, 10, 100), 0.5)

    def test_epochs_that_fit(self):
        self.assertEqual(train.epochs_that_fit(600, 1, 2400, 6), 4)
        self.assertEqual(train.epochs_that_fit(600, 1, 2400, 3), 3)
        self.assertEqual(train.epochs_that_fit(3000, 1, 2400, 4), 1)
        self.assertEqual(train.epochs_that_fit(0, 0, 2400, 4), 4)

    def test_select_best(self):
        h = [{"epoch": 1, "step": 53, "val_loss": 0.30, "val_metric": 70.0},
             {"epoch": 2, "step": 106, "val_loss": 0.20, "val_metric": 84.0},
             {"epoch": 3, "step": 159, "val_loss": 0.25, "val_metric": 84.0},
             {"epoch": 4, "step": 212, "val_loss": 0.10, "val_metric": 82.0}]
        self.assertEqual(train.select_best(h)["epoch"], 2)
        self.assertEqual(train.select_best([{**h[0], "val_metric": None}, h[0]])["val_metric"], 70.0)

    def test_log_heads(self):
        self.assertEqual(train.TRAIN_HEAD, ("tag", "ts_utc", "step", "epoch", "train_loss", "lr", "gpu_mem_mb"))
        self.assertEqual(train.VAL_HEAD, ("tag", "ts_utc", "epoch", "step", "val_loss", "val_metric"))
        self.assertLessEqual(train.PHASE_LIMIT_S, 55 * 60)

    def test_lora_target_language_only(self):
        pat = re.compile(train.LORA_TARGET)
        self.assertTrue(pat.fullmatch("model.language_model.layers.3.self_attn.q_proj"))
        self.assertTrue(pat.fullmatch("model.language_model.layers.27.mlp.down_proj"))
        self.assertIsNone(pat.fullmatch("model.visual.blocks.0.attn.qkv"))
        self.assertIsNone(pat.fullmatch("lm_head"))


if __name__ == "__main__":
    unittest.main()
