import csv
import json
import math
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import build_corpus as b


class Rules(unittest.TestCase):
    def test_cleaning(self):
        self.assertEqual(b.clean("  步行  100米 [赞R]#旅行[话题]# @名字 "), "步行 100米")
        self.assertEqual(b.published("2099-01-01"), None)
        self.assertEqual(b.published(""), None)
        self.assertEqual(b.published("2026-02-28"), "2026-02-28")
        self.assertEqual(b.number("1,202.0"), 1202)
        self.assertIsNone(b.number(""))
        self.assertEqual(b.score(dict(likes=1, favorites=2, shares=3, comments=None)), 14)
        with self.assertRaises(ValueError):
            b.number("0.5")

    def test_round_up_and_tie(self):
        self.assertEqual(b.candidates([]), [])
        for n in range(1, 61):
            rows = [{"post_id": str(i).zfill(2), "score": 8} for i in reversed(range(n))]
            self.assertEqual(b.candidates(rows), rows[::-1][:math.ceil(0.3*n)])

    def test_duplicate_reasons(self):
        row = dict.fromkeys(b.FIELDS.values(), "")
        row.update(note_id="A", title="", published_at="", post_text="旅途"*25, tags="", vertical="travel")
        rows = [row, dict(row, post_text="游览"*21), dict(row, note_id="B", post_text="旅途"*25+"！")]
        ps, stats, missing, dupes = b.prepare(rows)
        self.assertEqual(list(ps), ["A"])
        self.assertEqual([r["reason"] for r in dupes], ["duplicate_id", "duplicate_body"])
        self.assertEqual(missing["shares"], 3)
        self.assertEqual(stats["clean"], 1)

    def test_no_ip_matching(self):
        self.assertEqual(list(b.hits({"A":dict(text="走走停停", title="", tags=[], ip_province="北京")})), [])


class Snapshot(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with b.RAW.open(encoding="utf-8-sig", newline="") as f:
            cls.raw = list(csv.DictReader(f))
        cls.meta = json.loads((b.OUT/"manifest.json").read_text(encoding="utf-8"))
        cls.pool, cls.pending = [
            [json.loads(s) for s in (b.OUT/name).read_text(encoding="utf-8").splitlines()]
            for name in ("community_pool.jsonl", "candidates.jsonl")]

    def test_conservation(self):
        counts = self.meta["flow"]
        self.assertEqual(counts["raw"], len(self.raw))
        self.assertEqual(counts["travel"], sum(r["vertical"] == "travel" for r in self.raw))
        self.assertEqual(counts["raw"], counts["travel"]+counts["other_vertical"])
        self.assertEqual(counts["travel"], sum(counts[k] for k in (
            "empty", "no_readable_text", "duplicate_id", "duplicate_body", "clean")))
        self.assertEqual((counts["raw"], counts["travel"], counts["clean"]), (10427, 1402, 1063))
        for k in ("likes", "favorites", "shares", "comments"):
            self.assertEqual(self.meta["missing_interactions_travel"][k]["count"], 0)
        with (b.OUT/"dedup.csv").open(encoding="utf-8-sig", newline="") as f:
            dupes = list(csv.DictReader(f))
        self.assertEqual(len(dupes), counts["duplicate_id"]+counts["duplicate_body"])
        lookup = {r["note_id"]:r for r in self.raw}
        for row in dupes:
            signatures = [re.sub(r"[\W_]", "", b.clean(lookup[row[k]]["post_text"]).lower())
                          for k in ["removed","retained"]]
            self.assertEqual(*signatures)

    def test_trace_and_scores(self):
        self.assertEqual(len(self.pool), 31)
        self.assertEqual(len({p["post_id"] for p in self.pool}), len(self.pool))
        self.assertEqual(len({p["text"] for p in self.pool}), len(self.pool))
        for p in self.pool:
            raw = self.raw[p["source_record"]-1]
            self.assertEqual(p["post_id"], "xhs:"+raw["note_id"])
            self.assertEqual(p["city"], "北京")
            self.assertEqual(raw["vertical"], "travel")
            self.assertIn(p["text"], b.clean(raw["post_text"]))
            self.assertEqual(p["published_at"], raw["published_at"])
            self.assertFalse(set(p) & {"note_url","ip_province","author_hash"})
            self.assertNotRegex(str(p), r"https?://|xsec_token|(?<!\d)1[3-9]\d{9}(?!\d)")
            actual = sum(float(raw[key] or 0)*w for key,w in (
                ("liked_count",1),("collected_count",2),("shared_count",3),("comments_count",1.5)))
            self.assertEqual(p["score"], actual)
        clipped, = [p for p in self.pool if "section_start" in p]
        self.assertIn("平谷",clipped["text"])
        self.assertNotIn("雾灵",str(clipped))
        self.assertFalse(any("摩尔曼斯克" in p["text"] for p in self.pool))

    def test_candidate_selection(self):
        order = sorted((-p["score"], p["post_id"]) for p in self.pool)
        actual = [(-p["score"],p["post_id"]) for p in self.pending]
        self.assertEqual(actual,order[:math.ceil(len(order)*0.3)])
        self.assertEqual(len(actual), 10)
        self.assertEqual(actual[-1][0], -5398.5)

    def test_city_selection(self):
        with (b.OUT/"city_evidence.csv").open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(len({(r["city"],r["post_id"]) for r in rows}),len(rows))
        for row in self.meta["city_rank"]:
            city = row["城市"]
            group = [x for x in rows if x["city"]==city]
            counts = [sum(bool(x[k]) for x in group) for k in b.AXES]
            self.assertEqual(counts,[row[h] for h in b.HEADERS])
            self.assertEqual(row["最弱项"], min(counts))
            self.assertEqual(row["有效帖"],len(group))
            if city=="北京":
                self.assertEqual({x["post_id"] for x in group}, {p["post_id"] for p in self.pool})
                self.assertEqual(counts, [14,7,14,11])
        self.assertEqual(self.meta["city_rank"][0]["城市"], "北京")

    def test_rebuild(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            b.build(out=dest)
            self.assertEqual(len(list(dest.iterdir())),7)
            self.assertFalse((dest/"tag_pool.jsonl").exists())
            for path in dest.iterdir():
                self.assertEqual(b.sha(path), b.sha(b.OUT/path.name), path.name)
