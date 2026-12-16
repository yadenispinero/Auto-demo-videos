"""Tests of `video.py all` (state file, resume, --from/--force, "next") and `video.py review`.

No browser, Odoo or Google account needed: the heavy steps are replaced by fakes that write their files.
The review test makes a short clip with ffmpeg and is skipped without it. Run: python3 -m unittest discover tests
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("VIDEO_CONFIG", os.path.join(ROOT, "config.example.json"))
if shutil.which("ffmpeg"):
    os.environ.setdefault("FFMPEG", shutil.which("ffmpeg"))

import video  # noqa: E402


def scene(n, note, chapter):
    return {"name": f"t1-0{n}-part", "path": "/odoo", "chapter": chapter,
            "steps": [{"wait": 1}, {"note": note, "after": 4}, {"clear": True, "after": 6}]}


SPEC = {
    "title": "Test video", "lang": "en", "subtitles": ["es"],
    "demo": {"base": "http://127.0.0.1:9", "db": "demo_test", "rebuild": "rebuild.sh"},
    "out": "clips", "final": "final",
    "scenes": [scene(1, {"en": "First note.", "es": "Primera nota."}, {"en": "One", "es": "Uno"}),
               scene(2, {"en": "Second note.", "es": "Segunda nota."}, {"en": "Two", "es": "Dos"}),
               scene(3, {"en": "Third note.", "es": "Tercera nota."}, {"en": "Three", "es": "Tres"})],
}


class Fakes:
    """The heavy steps, writing the files the real ones write. Calls are logged as 'step' or 'record <scene>'."""

    def __init__(self, folder):
        self.folder, self.calls, self.fail_on, self.interrupt_on = folder, [], None, None

    def path(self, *parts):
        return os.path.join(self.folder, *parts)

    def demo(self, args):
        self.calls.append("demo")
        return {"errors": [], "warnings": []}

    def record(self, args):
        name = args.only[0]
        if name == self.interrupt_on:
            raise KeyboardInterrupt
        self.calls.append("record " + name)
        if name == self.fail_on:
            return {"errors": ['element not found: {"click": "Save"}'], "warnings": []}
        os.makedirs(self.path("clips"), exist_ok=True)
        open(self.path("clips", name + ".mp4"), "w").close()
        with open(self.path("clips", name + ".notes.json"), "w") as f:
            json.dump({"scene": name, "lang": "en", "seconds": 11, "notes": []}, f)
        return {"errors": [], "warnings": [], "clips": [{"scene": name, "seconds": 11.0}]}

    def files(self, step, *names):
        self.calls.append(step)
        os.makedirs(self.path("final"), exist_ok=True)
        for name in names:
            open(self.path("final", name), "w").close()
        return {"errors": [], "warnings": []}

    def subtitles(self, args):
        return self.files("subtitles", "t1.es.srt", "t1.chapters.json")

    def build(self, args):
        res = self.files("build", "t1.mp4", "t1.thumb.jpg")
        return {**res, "video": self.path("final", "t1.mp4"), "thumbnail": self.path("final", "t1.thumb.jpg")}

    def review(self, args):
        res = self.files("review", "t1.review.jpg", "t1.review.txt")
        return {**res, "sheet": self.path("final", "t1.review.jpg"), "report": self.path("final", "t1.review.txt")}


class AllTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.mkdtemp()
        self.spec_path = os.path.join(self.folder, "t1.json")
        self.write_spec(SPEC)
        with open(os.path.join(self.folder, "rebuild.sh"), "w") as f:
            f.write("echo rebuild\n")
        self.fakes = Fakes(self.folder)
        self.odoo_up = True
        patches = [mock.patch.object(video, "run_demo", self.fakes.demo),
                   mock.patch.object(video, "run_record", self.fakes.record),
                   mock.patch.object(video, "run_subtitles", self.fakes.subtitles),
                   mock.patch.object(video, "run_build", self.fakes.build),
                   mock.patch.object(video, "run_review", self.fakes.review),
                   mock.patch.object(video, "odoo_answers", lambda base: self.odoo_up),
                   mock.patch.object(video, "log", lambda *a: None)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        shutil.rmtree(self.folder, ignore_errors=True)

    def write_spec(self, spec):
        with open(self.spec_path, "w") as f:
            json.dump(spec, f)

    def run_all(self, from_step=None, force=False):
        self.fakes.calls = []
        return video.run_all(argparse.Namespace(spec=self.spec_path, from_step=from_step, force=force, port=9334))

    def state(self):
        with open(os.path.join(self.folder, "final", "t1.state.json")) as f:
            return json.load(f)

    def test_first_run_does_every_step_and_ends_in_human_review(self):
        result = self.run_all()
        self.assertEqual(result["errors"], [])
        self.assertEqual(self.fakes.calls, ["demo", "record t1-01-part", "record t1-02-part", "record t1-03-part",
                                            "subtitles", "build", "review"])
        state = self.state()
        self.assertEqual(sorted(state["scenes"]), ["t1-01-part", "t1-02-part", "t1-03-part"])
        self.assertEqual(sorted(state["steps"]), sorted(video.STEPS))
        sheet, report = (os.path.join(self.folder, "final", n) for n in ("t1.review.jpg", "t1.review.txt"))
        self.assertEqual(result["next"], f"human review: open {sheet} and {report}")
        self.assertTrue(result["resume"].endswith(f"video.py all {self.spec_path}"))

    def test_second_run_skips_everything_unchanged(self):
        self.run_all()
        result = self.run_all()
        self.assertEqual(self.fakes.calls, [])
        self.assertTrue(result["steps"]["demo"].startswith("skipped"))
        self.assertTrue(result["next"].startswith("human review: open "))

    def test_interrupted_record_resumes_from_the_missing_scene(self):
        self.fakes.interrupt_on = "t1-02-part"
        result = self.run_all()
        self.assertEqual(self.fakes.calls, ["demo", "record t1-01-part"])
        self.assertEqual(result["failed_step"], "record")
        self.assertEqual(result["next"], result["resume"])
        self.assertIn("interrupted during record t1-02-part", result["errors"][0])
        self.assertEqual(list(self.state()["scenes"]), ["t1-01-part"])
        self.fakes.interrupt_on = None
        result = self.run_all()
        self.assertEqual(result["errors"], [])
        # Odoo still answers and the demo did not change: no rebuild, which would undo what scene 1 changed.
        self.assertEqual(self.fakes.calls, ["record t1-02-part", "record t1-03-part", "subtitles", "build", "review"])

    def test_failed_scene_says_what_to_fix_and_how_to_go_on(self):
        self.fakes.fail_on = "t1-03-part"
        result = self.run_all()
        self.assertFalse(result["errors"] == [])
        self.assertEqual(result["failed_step"], "record")
        self.assertIn("t1-03-part (scenes[2] of", result["errors"][0])
        self.assertIn("element not found", result["errors"][0])
        self.assertEqual(result["next"], "fix what 'errors' says, then run: " + result["resume"])
        self.assertNotIn("subtitles", self.fakes.calls)

    def test_changed_scene_is_recorded_again_alone(self):
        self.run_all()
        spec = json.loads(json.dumps(SPEC))
        spec["scenes"][1]["steps"][1]["note"]["en"] = "Second note, longer."
        self.write_spec(spec)
        self.run_all()
        self.assertEqual(self.fakes.calls, ["record t1-02-part", "subtitles", "build", "review"])

    def test_subtitle_text_change_does_not_record_again(self):
        self.run_all()
        spec = json.loads(json.dumps(SPEC))
        spec["scenes"][0]["steps"][1]["note"]["es"] = "Primera nota, corregida."
        spec["scenes"][0]["chapter"]["es"] = "Uno bis"
        self.write_spec(spec)
        self.run_all()
        self.assertEqual(self.fakes.calls, ["subtitles", "build", "review"])

    def test_badge_added_earlier_records_later_scenes_again(self):
        self.run_all()
        spec = json.loads(json.dumps(SPEC))
        spec["scenes"][0]["steps"].insert(0, {"badge": True, "at_css": ".x"})
        self.write_spec(spec)
        self.run_all()
        # Badges are numbered through the video: scenes 2 and 3 would show other numbers if they had badges,
        # so their hash changes too.
        self.assertEqual(self.fakes.calls[:3], ["record t1-01-part", "record t1-02-part", "record t1-03-part"])

    def test_youtube_text_change_redoes_nothing(self):
        self.run_all()
        self.write_spec({**SPEC, "youtube_title": "A title", "youtube_description": "A description."})
        self.run_all()
        self.assertEqual(self.fakes.calls, [])

    def test_deleted_clip_is_recorded_again(self):
        self.run_all()
        os.remove(os.path.join(self.folder, "clips", "t1-03-part.mp4"))
        self.run_all()
        self.assertEqual(self.fakes.calls, ["record t1-03-part", "subtitles", "build", "review"])

    def test_deleted_final_video_is_built_again(self):
        self.run_all()
        os.remove(os.path.join(self.folder, "final", "t1.mp4"))
        self.run_all()
        self.assertEqual(self.fakes.calls, ["build", "review"])

    def test_from_step_redoes_that_step_and_later_ones(self):
        self.run_all()
        self.run_all(from_step="build")
        self.assertEqual(self.fakes.calls, ["build", "review"])
        self.run_all(from_step="record")
        self.assertEqual(self.fakes.calls, ["record t1-01-part", "record t1-02-part", "record t1-03-part",
                                            "subtitles", "build", "review"])

    def test_force_redoes_every_step(self):
        self.run_all()
        self.run_all(force=True)
        self.assertEqual(self.fakes.calls, ["demo", "record t1-01-part", "record t1-02-part", "record t1-03-part",
                                            "subtitles", "build", "review"])

    def test_interrupted_forced_run_resumes_with_a_plain_all(self):
        self.run_all()
        self.fakes.interrupt_on = "t1-02-part"
        self.run_all(from_step="record")
        self.fakes.interrupt_on = None
        self.run_all()
        self.assertEqual(self.fakes.calls, ["record t1-02-part", "record t1-03-part", "subtitles", "build", "review"])

    def test_demo_runs_again_when_odoo_is_down(self):
        self.run_all()
        os.remove(os.path.join(self.folder, "clips", "t1-01-part.mp4"))
        self.odoo_up = False
        self.run_all()
        self.assertEqual(self.fakes.calls[0], "demo")

    def test_demo_script_change_rebuilds_the_demo(self):
        self.run_all()
        os.remove(os.path.join(self.folder, "clips", "t1-01-part.mp4"))
        with open(os.path.join(self.folder, "rebuild.sh"), "a") as f:
            f.write("echo more data\n")
        self.run_all()
        self.assertEqual(self.fakes.calls[:2], ["demo", "record t1-01-part"])

    def test_no_rebuild_script_and_odoo_down_is_an_error_with_the_fix(self):
        spec = json.loads(json.dumps(SPEC))
        del spec["demo"]["rebuild"]
        self.write_spec(spec)
        self.odoo_up = False
        result = self.run_all()
        self.assertEqual(result["failed_step"], "demo")
        self.assertIn("Odoo is not answering at http://127.0.0.1:9", result["errors"][0])
        self.assertEqual(self.fakes.calls, [])

    def test_spec_error_stops_at_check(self):
        spec = json.loads(json.dumps(SPEC))
        del spec["scenes"][0]["steps"][1]["note"]["es"]
        self.write_spec(spec)
        result = self.run_all()
        self.assertEqual(result["failed_step"], "check")
        self.assertIn("scenes[0].steps[1].note: missing the es text", result["errors"][0])
        self.assertEqual(self.fakes.calls, [])

    def test_unreadable_state_file_starts_again(self):
        os.makedirs(os.path.join(self.folder, "final"))
        with open(os.path.join(self.folder, "final", "t1.state.json"), "w") as f:
            f.write("{not json")
        result = self.run_all()
        self.assertEqual(result["errors"], [])
        self.assertTrue(any("not a state file" in w for w in result["warnings"]))
        self.assertEqual(len(self.state()["scenes"]), 3)


class CommandLineTest(unittest.TestCase):
    def test_last_line_is_json_with_next_and_resume(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        spec = os.path.join(folder, "t1.json")
        with open(spec, "w") as f:
            f.write("{broken")
        run = subprocess.run([sys.executable, os.path.join(ROOT, "video.py"), "all", spec], capture_output=True, text=True)
        self.assertEqual(run.returncode, 1)
        result = json.loads(run.stdout.strip().splitlines()[-1])
        self.assertEqual(result["command"], "all")
        self.assertFalse(result["ok"])
        self.assertIn("then run: ", result["next"])
        self.assertIn(" all ", result["resume"])


class ChapterRulesTest(unittest.TestCase):
    def marks(self, *seconds, first_at_zero=True):
        scenes, start = [], 3.0
        for k, s in enumerate(seconds):
            scenes.append({"scene": f"s{k}", "start": start, "seconds": s, "chapter": f"C{k}"})
            start += s
        if not first_at_zero:
            scenes[0]["chapter"] = None
        return video.chapter_marks(scenes, start, 4.0)

    def test_good_chapters(self):
        marks = self.marks(10, 12, 8)
        self.assertEqual([m["start"] for m in marks], [0.0, 13.0, 25.0])
        self.assertEqual(marks[-1]["seconds"], 12.0)  # the closing belongs to the last chapter
        self.assertEqual(video.chapter_problems(marks, "en"), [])

    def test_each_rule(self):
        self.assertTrue(any("at 0:00" in p for p in video.chapter_problems(self.marks(10, 12, 12, 12, first_at_zero=False), "en")))
        self.assertTrue(any("3 or more" in p for p in video.chapter_problems(self.marks(12, 12), "en")))
        problems = video.chapter_problems(self.marks(12, 5, 12), "en")
        self.assertEqual(len(problems), 1)
        self.assertIn("scene s1", problems[0])


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
class ReviewTest(unittest.TestCase):
    def test_contact_sheet_and_report(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, True)
        spec_path = os.path.join(folder, "t1.json")
        spec = json.loads(json.dumps(SPEC))
        del spec["demo"]["rebuild"]
        with open(spec_path, "w") as f:
            json.dump(spec, f)
        os.makedirs(os.path.join(folder, "clips"))
        for k, sc in enumerate(spec["scenes"]):
            clip = os.path.join(folder, "clips", sc["name"] + ".mp4")
            subprocess.run([os.environ["FFMPEG"], "-loglevel", "error", "-f", "lavfi", "-i",
                            "testsrc=size=640x360:rate=30:duration=6", "-pix_fmt", "yuv420p", clip], check=True)
            end = 1.5 if k == 1 else 5.0  # the second note is on screen 0.5 s only
            with open(clip[:-4] + ".notes.json", "w") as f:
                json.dump({"scene": sc["name"], "lang": "en", "seconds": 6,
                           "notes": [{"text": sc["steps"][1]["note"]["en"], "start": 1.0, "end": end}]}, f)
        spec, errors, _, info = video.check_spec(spec_path)
        self.assertEqual(errors, [])
        made = video.review_video(spec_path, spec, info)
        self.assertEqual(made["errors"], [])
        self.assertTrue(os.path.isfile(made["sheet"]))
        self.assertEqual(len(os.listdir(made["frames"])), 3)
        notes = [n for sc in made["scenes"] for n in sc["notes"]]
        self.assertEqual([n["readable"] for n in notes], [True, False, True])
        self.assertTrue(any(p.startswith("scenes[1].steps[1].note: on screen 0.5 s") for p in made["problems"]))
        # 3 chapters of 6 s: each one too short for YouTube
        self.assertEqual(sum("YouTube needs 10 s or more" in p for p in made["problems"]), 3)
        with open(made["report"]) as f:
            report = f.read()
        self.assertIn("[SHORT]", report)
        self.assertIn("approves nothing", report)


if __name__ == "__main__":
    unittest.main()
