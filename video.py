"""Prepare a demo video of an Odoo module, from the spec to the folder YouTube picks up. Guide: README.md.

Usage: python3 video.py <command> <spec.json> [options]

Commands:
  new     <spec.json>  create a spec skeleton (with --lang, --subtitles, --product, --plan-row, --base, --db)
  check   <spec.json>  validate the spec against spec.schema.json and the video rules, without recording
  demo    <spec.json>  rebuild the demo database and start Odoo in the spec's language (--lang to change it)
  record  <spec.json>  check, then record the scenes on the demo Odoo of the spec's "demo" block
                       (--only <scene> repeatable, --frames keeps the frames, --base/--db override the spec,
                        --lang/--out for a take in another language in another folder)
  subtitles <spec.json> <final>/<video>.<lang>.srt per subtitle language + <video>.chapters.json, from the notes'
                       timings of the recorded clips (scenes one after the other, as in the final video)
  cards   <spec.json>  opening, closing and thumbnail from the product's identity (products CSV, see config.json)
  build   <spec.json>  <final>/<video>.mp4 (opening + scenes in order + closing, 1920x1080 30 fps H.264, silent AAC,
                       +faststart), <video>.thumb.jpg (1280x720, < 2 MB) and the subtitles above. Opening and closing are
                       generated from the product's identity or, with "clip", an mp4 made elsewhere (e.g. a video editor)
  review  <spec.json>  <final>/<video>.review.jpg (contact sheet: one frame 1 s after each note appears) and
                       <video>.review.txt (length of each scene, notes on screen long enough to be read, chapters
                       against YouTube's rules). A person looks at them and approves: review approves nothing
  drive   <spec.json>  copy the final files to the video's folder in Drive (spec "drive_folder", inside drive.videos_folder):
                       new version of the files already there (same link), --dry-run shows the plan,
                       --move-old [name] moves the other files of the folder to a subfolder; never deletes
                       and, with a plan sheet in config.json, sets the type of the spec's plan_row and writes
                       "youtube_description" in its post column (--replace-post if it already has another text)
  all     <spec.json>  check, demo (only if needed), record, subtitles, build and review in a row; resumable:
                       <final>/<video>.state.json keeps what is finished with the hash of its part of the spec, and
                       a new run skips it while unchanged (record goes scene by scene). --from <step> redoes that
                       step and the later ones, --force every step. Its JSON adds "next" and "resume"

Output contract (for agents and scripts):
  - progress goes to stderr; the LAST line on stdout is one JSON object:
    {"ok": bool, "command": ..., "spec": ..., "errors": [...], "warnings": [...], ...command data}
  - exit code 0 = ok, 1 = errors (see "errors"), 2 = usage problem.
  - all and review add "next": the exact command to run next, "human review: open <files>" when only a person's
    approval is left, or "fix what 'errors' says, then run: <command>"; all also adds "resume": the command that
    continues after an interruption.
"""

import argparse
import hashlib
import json
import re
import os
import shlex
import subprocess
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEMA_PATH = os.path.join(HERE, "spec.schema.json")


def log(*parts):
    print(*parts, file=sys.stderr, flush=True)


def finish(result, code=None):
    result.setdefault("errors", [])
    result.setdefault("warnings", [])
    result["ok"] = not result["errors"] and code in (None, 0)
    print(json.dumps(result, ensure_ascii=False))
    sys.exit(code if code is not None else (0 if result["ok"] else 1))


# ---------------------------------------------------------------- check

def load_schema():
    with open(SCHEMA_PATH) as f:
        return json.load(f)


def where(path):
    out = ""
    for p in path:
        out += f"[{p}]" if isinstance(p, int) else (f".{p}" if out else p)
    return out or "(spec)"


def schema_errors(schema, data, sub=None, prefix=""):
    """Schema errors as readable strings; sub = a $defs key to validate data against."""
    try:
        from jsonschema import Draft202012Validator
    except ImportError:
        return [], ["jsonschema is not installed (pip install jsonschema): only the video rules were checked"]
    target = {"$defs": schema["$defs"], "$ref": f"#/$defs/{sub}"} if sub else schema
    errors = []
    for e in sorted(Draft202012Validator(target).iter_errors(data), key=lambda e: list(e.absolute_path)):
        place = where(list(e.absolute_path))
        if prefix:
            place = prefix if place == "(spec)" else f"{prefix}.{place}"
        errors.append(f"{place}: {e.message}")
    return errors, []


def text_errors(text, langs, place):
    """A localized text must have the recording language and every subtitle language."""
    if text is None:
        return []
    if isinstance(text, str):
        return [] if len(langs) == 1 else [f"{place}: plain text, but the video has subtitles: write it as "
                                            f"{{{', '.join(repr(l) + ': ...' for l in langs)}}}"]
    missing = [l for l in langs if l not in text]
    return [f"{place}: missing the {', '.join(missing)} text"] if missing else []


def check_spec(spec_path, lang_override=None):
    """Returns (spec or None, errors, warnings, info). lang_override: record in another language than the spec's."""
    errors, warnings = [], []
    if not os.path.isfile(spec_path):
        return None, [f"spec not found: {spec_path}"], [], {}
    try:
        with open(spec_path) as f:
            spec = json.load(f)
    except json.JSONDecodeError as e:
        return None, [f"not valid JSON: {e}"], [], {}
    schema = load_schema()
    actions = {k[len("step_"):]: k for k in schema["$defs"] if k.startswith("step_")}

    # Whole spec, with steps checked one by one below (clearer messages than a oneOf).
    loose = json.loads(json.dumps(schema))
    loose["$defs"]["step"] = {"type": "object"}
    errs, warns = schema_errors(loose, spec)
    errors += errs
    warnings += warns
    if not isinstance(spec, dict) or not isinstance(spec.get("scenes"), list):
        return None, errors or ["the spec needs a 'scenes' list"], warnings, {}

    for i, scene in enumerate(spec["scenes"]):
        if not isinstance(scene, dict):
            continue
        for part in ("setup", "steps", "post"):
            for j, step in enumerate(scene.get(part) or []):
                place = f"scenes[{i}].{part}[{j}]"
                if not isinstance(step, dict):
                    continue
                found = [k for k in step if k in actions]
                if len(found) != 1:
                    errors.append(f"{place}: {'no action' if not found else 'several actions (' + ', '.join(found) + ')'} "
                                  f"- one of: {', '.join(sorted(actions))}")
                    continue
                errs, _ = schema_errors(schema, step, sub=actions[found[0]], prefix=place)
                errors += errs

    if spec.get("product"):
        sys.path.insert(0, HERE)
        import cards
        errors += [f"missing definition: {m}" for m in cards.audit(spec["product"])]

    lang = spec.get("lang", "es")
    subtitles = spec.get("subtitles", [])
    langs = [lang] + [l for l in subtitles if l != lang]
    if lang_override and lang_override != lang:
        if lang_override not in langs:
            langs.append(lang_override)
        lang = lang_override
    if spec.get("lang", "es") in subtitles:
        errors.append(f"subtitles: {spec.get('lang', 'es')} is the recording language; it needs no subtitles")

    names = [s.get("name") for s in spec["scenes"] if isinstance(s, dict)]
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        errors.append(f"scenes: repeated names {', '.join(dup)} (each name is a clip file)")
    stem = os.path.splitext(os.path.basename(spec_path))[0]
    odd = [n for n in names if n and not n.startswith(stem + "-")]
    if odd:
        warnings.append(f"scenes: names should start with '{stem}-' (the spec file name): {', '.join(odd)}")

    for i, scene in enumerate(spec["scenes"]):
        if not isinstance(scene, dict):
            continue
        for part in ("setup", "steps", "post"):
            for j, step in enumerate(scene.get(part) or []):
                if not isinstance(step, dict):
                    continue
                place = f"scenes[{i}].{part}[{j}]"
                if "note" in step:
                    errors += text_errors(step["note"], langs, place + ".note")
                    if part != "steps":
                        warnings.append(f"{place}: a note in '{part}' is not recorded")
                for key in ("click", "hover", "highlight", "type", "at", "arrow", "spotlight", "badge", "zoom"):
                    value = step.get(key)
                    if isinstance(value, dict) and lang not in value:
                        errors.append(f"{place}.{key}: no text in the recording language '{lang}' "
                                      f"(has {', '.join(value)}): write it as it appears on screen in that language")
                for mark in ("arrow", "spotlight", "badge", "zoom"):
                    if step.get(mark) is True and not step.get("at_css"):
                        errors.append(f"{place}: '{mark}': true needs 'at_css' (or give the element's text instead of true)")

    durations = [scene_seconds(scene, schema, lang) if isinstance(scene, dict) else 0 for scene in spec["scenes"]]
    chapters = []
    for i, scene in enumerate(spec["scenes"]):
        if isinstance(scene, dict) and "chapter" in scene:
            chapters.append(i)
            errors += text_errors(scene["chapter"], langs, f"scenes[{i}].chapter")
    if chapters:
        if chapters[0] != 0:
            errors.append("chapters: the first scene must have a chapter (YouTube's first chapter starts at 0:00)")
        if len(chapters) < 3:
            warnings.append(f"chapters: {len(chapters)} defined; YouTube shows chapters only with 3 or more")
        closing_s = closing_seconds(spec, os.path.dirname(os.path.abspath(spec_path)))
        for k, i in enumerate(chapters):
            stop = chapters[k + 1] if k + 1 < len(chapters) else len(spec["scenes"])
            secs = sum(durations[i:stop]) + (closing_s if stop == len(spec["scenes"]) else 0)
            if secs < 10:
                warnings.append(f"scenes[{i}].chapter: about {secs:.0f} s; YouTube wants chapters of 10 s or more "
                                "(longer 'after' or merge it with the next scene)")

    base_dir = os.path.dirname(os.path.abspath(spec_path))
    closing = spec.get("closing")
    if isinstance(closing, dict) and closing.get("image") and not os.path.isfile(os.path.join(base_dir, closing["image"])):
        errors.append(f"closing.image: {closing['image']} not found next to the spec")
    for key in ("intro", "closing"):
        part = spec.get(key)
        if isinstance(part, dict) and part.get("clip"):
            if not os.path.isfile(os.path.join(base_dir, part["clip"])):
                errors.append(f"{key}.clip: {part['clip']} not found next to the spec")
            if part.get("image"):
                errors.append(f"{key}: use either 'clip' or 'image', not both")
    if isinstance(spec.get("thumbnail"), str) and not os.path.isfile(os.path.join(base_dir, spec["thumbnail"])):
        errors.append(f"thumbnail: {spec['thumbnail']} not found next to the spec")
    if generated_screens(spec):
        sys.path.insert(0, HERE)
        import cards

        if not spec.get("product"):
            errors.append("intro/closing: generated from the product's identity, so the spec needs 'product'")
        else:
            try:
                product = cards.find_product(spec["product"])
                cards.logo_file(product["Logo"])
                cards.logo_file(product["entity"]["Video logo"])
            except cards.CardError as e:
                errors.append(f"product: {e}")
    if generated_intro(spec):
        feature = spec.get("feature")
        text = feature.get(spec.get("lang", "es"), "") if isinstance(feature, dict) else (feature or "")
        if not text.strip():
            errors.append("feature: missing. The opening screen shows, under the product name, the specific function the "
                          "video demonstrates (e.g. \"Create a project task from a vendor message\")")
        elif len(text) > 70:
            warnings.append(f"feature: {len(text)} characters; over about 60 it takes three lines on the opening screen")
        composition = str(spec.get("composition") or "A").upper()
        if composition not in ("A", "B", "C"):
            errors.append(f"composition: '{spec.get('composition')}' is not A (question), B (concept) or C (guide)")
        if spec.get("subline") and composition != "B":
            warnings.append("subline: only shown with composition B")
        if (spec.get("version") or spec.get("label")) and composition != "C":
            warnings.append("version/label: only shown with composition C")
        if composition == "C" and not spec.get("version"):
            warnings.append("version: composition C usually shows the Odoo version or module under the task")
    elif spec.get("product") and not isinstance(spec.get("intro"), dict):
        warnings.append("no 'intro' and a hand-made or missing closing: the video does not show the product's identity "
                        "(add \"intro\": {} and \"closing\": {} to generate them from the products CSV)")
    if not spec.get("demo"):
        warnings.append("demo: missing; 'record' then needs --base and --db")
    elif spec["demo"].get("rebuild") and not os.path.isfile(os.path.join(base_dir, spec["demo"]["rebuild"])):
        errors.append(f"demo.rebuild: {spec['demo']['rebuild']} not found next to the spec")
    if "lang" not in spec:
        warnings.append("lang: missing, 'es' assumed (the first language of the video)")
    todo = []

    def find_todo(value, path):
        if isinstance(value, str) and "TODO" in value:
            todo.append(where(path))
        elif isinstance(value, dict):
            for k, v in value.items():
                find_todo(v, path + [k])
        elif isinstance(value, list):
            for k, v in enumerate(value):
                find_todo(v, path + [k])

    find_todo(spec, [])
    if todo:
        errors.append(f"unfilled TODO in: {', '.join(todo)}")
    parts = os.path.abspath(spec_path).split(os.sep)
    if "worktrees" in parts or "repos" in parts:
        errors.append("the spec is inside a module repository: specs and demo data live in presentacion/, never in the repo")

    info = {"lang": lang, "subtitles": subtitles, "scenes": names, "chapters": len(chapters),
            "estimated_seconds": round(intro_seconds(spec, base_dir) + sum(durations) + closing_seconds(spec, base_dir), 1),
            "out": os.path.join(base_dir, spec.get("out", "clips"))}
    return spec, errors, warnings, info


def external_clip(spec, key, base):
    """Path of the "clip" of spec[key] ("intro" or "closing"): a video made elsewhere (e.g. exported from a video
    editor) that replaces the generated screen, or None."""
    part = spec.get(key)
    return os.path.join(base, part["clip"]) if isinstance(part, dict) and part.get("clip") else None


def part_seconds(spec, key, default, base):
    """Seconds of the opening/closing: the real length of its clip, else "seconds" (default for generated screens)."""
    part = spec.get(key)
    if not isinstance(part, dict):
        return 0.0
    clip = external_clip(spec, key, base)
    if clip and os.path.isfile(clip):
        return media_seconds(clip) or float(part.get("seconds", default))
    return float(part.get("seconds", default))


def closing_seconds(spec, base=""):
    return part_seconds(spec, "closing", 4, base)


def intro_seconds(spec, base=""):
    return part_seconds(spec, "intro", 3, base)


def generated_intro(spec):
    return isinstance(spec.get("intro"), dict) and not spec["intro"].get("clip")


def generated_closing(spec):
    closing = spec.get("closing")
    return isinstance(closing, dict) and not closing.get("image") and not closing.get("clip")


def generated_screens(spec):
    """True if the spec asks for screens made from the product's identity (a generated opening, or a closing with
    neither 'image' nor 'clip'). The thumbnail follows the generated opening or closing."""
    return generated_intro(spec) or generated_closing(spec)


def screens(spec_path, spec, info):
    """Renders opening, closing and thumbnail from the products CSV (see cards.py)."""
    sys.path.insert(0, HERE)
    import cards

    final = os.path.join(os.path.dirname(os.path.abspath(spec_path)), spec.get("final", "final"))
    return cards.build(spec_path, spec, info["out"], final, log=log)


def scene_seconds(scene, schema, lang):
    """Rough length of a recorded scene, from the steps' waits (schema defaults when not given)."""
    total = float(scene.get("lead", 0.5)) + float(scene.get("tail", 1.0))
    for step in scene.get("steps") or []:
        if not isinstance(step, dict):
            continue
        action = next((k for k in step if f"step_{k}" in schema["$defs"]), None)
        if not action or action == "goto":
            continue
        props = schema["$defs"][f"step_{action}"]["properties"]
        default = lambda key: float(props.get(key, {}).get("default", 0))
        if action == "wait":
            total += float(step["wait"]) if isinstance(step["wait"], (int, float)) else 0
            continue
        if action == "note" and "after" not in step:
            text = step["note"].get(lang, "") if isinstance(step["note"], dict) else str(step["note"])
            total += max(2.5, len(text) / 15)
            continue
        total += float(step.get("after", default("after")))
        if "move" in props:
            total += float(step.get("move", default("move")))
        if action == "type" and isinstance(step["type"], str):
            total += len(step["type"]) * float(step.get("delay", default("delay")))
    return total


# ---------------------------------------------------------------- subtitles and chapters

SRT_LINE = 42      # characters per subtitle line (usual limit for readability)
MIN_CUE = 1.0      # seconds a subtitle stays at least


def clock(seconds, srt=False):
    """0:00 for chapters (h:mm:ss past an hour), 00:00:00,000 for .srt."""
    if srt:
        ms = int(round(seconds * 1000))
        return "%02d:%02d:%02d,%03d" % (ms // 3600000, ms // 60000 % 60, ms // 1000 % 60, ms % 1000)
    s = int(seconds)
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def wrap(text, width=SRT_LINE):
    """One subtitle in at most two balanced lines: the break nearest the middle that keeps both lines short."""
    if len(text) <= width:
        return [text]
    words = text.split()
    best = None
    for i in range(1, len(words)):
        a, b = " ".join(words[:i]), " ".join(words[i:])
        score = max(len(a), len(b)) + (0 if a[-1] in ",:;." else 4)
        if best is None or score < best[0]:
            best = (score, [a, b])
    return best[1]


def split_cue(text, width=SRT_LINE):
    """A note longer than two lines -> consecutive pieces of at most two lines, cut after punctuation if possible."""
    words, pieces = text.split(), []
    n = -(-len(text) // (2 * width))
    while len(pieces) < n - 1:
        rest = " ".join(words)
        target = len(rest) / (n - len(pieces))
        best = None
        for i in range(1, len(words)):
            head = " ".join(words[:i])
            if len(head) > 2 * width:
                break
            score = abs(len(head) - target) - (12 if head[-1] in ",:;." else 0)
            if best is None or score < best[0]:
                best = (score, i)
        i = best[1] if best else len(words) // 2
        pieces.append(" ".join(words[:i]))
        words = words[i:]
    pieces.append(" ".join(words))
    return [p for p in pieces if p]


def timeline(spec_path, spec, info):
    """Scenes one after the other, as in the final video: [{"scene", "start", "seconds", "notes", "chapter"}].
    Reads <out>/<scene>.notes.json written by 'record'; errors if a scene is missing or out of date."""
    errors, scenes, start = [], [], intro_seconds(spec, os.path.dirname(os.path.abspath(spec_path)))
    for scene in spec["scenes"]:
        path = os.path.join(info["out"], scene["name"] + ".notes.json")
        if not os.path.isfile(path):
            errors.append(f"{scene['name']}: not recorded yet (no {os.path.basename(path)}): run 'record' first")
            continue
        with open(path) as f:
            rec = json.load(f)
        if rec.get("lang") != info["lang"]:
            errors.append(f"{scene['name']}: recorded in '{rec.get('lang')}', the spec says '{info['lang']}': record it again")
        # Only the recording language is in the picture: the other languages (subtitles) come from the spec as it is now.
        current = [st["note"] for st in scene.get("steps", []) if "note" in st]
        on_screen = lambda value: value.get(info["lang"]) if isinstance(value, dict) else value
        if [on_screen(n["text"]) for n in rec["notes"]] != [on_screen(v) for v in current]:
            errors.append(f"{scene['name']}: its notes in '{info['lang']}' changed after recording it: "
                          f"record it again (--only {scene['name']})")
            continue
        notes = [{**n, "text": text} for n, text in zip(rec["notes"], current)]
        # The clip's real length (what the final video adds up), else the recorder's.
        clip = os.path.join(info["out"], scene["name"] + ".mp4")
        seconds = (media_seconds(clip) if os.path.isfile(clip) else None) or rec["seconds"]
        scenes.append({"scene": scene["name"], "start": start, "seconds": round(seconds, 3), "notes": notes,
                       "chapter": scene.get("chapter"), "file": clip})
        start += seconds
    return scenes, round(start, 2), errors


def chapter_marks(scenes, total, closing):
    """YouTube chapters of the timeline: [{"scene", "title", "start", "seconds"}]. The first one includes the opening;
    the last one, the closing."""
    marks = [{"scene": sc["scene"], "title": sc["chapter"], "start": sc["start"]} for sc in scenes if sc["chapter"]]
    if marks and marks[0]["start"] == scenes[0]["start"]:
        marks[0]["start"] = 0.0
    ends = [m["start"] for m in marks[1:]] + [total + closing]
    for m, end in zip(marks, ends):
        m["seconds"] = round(end - m["start"], 2)
    return marks


def chapter_problems(marks, lang):
    """YouTube's chapter rules: the first one at 0:00, at least 3, each 10 s or more."""
    problems = []
    if marks and marks[0]["start"] > 0:
        problems.append("chapters: the first scene has no chapter; YouTube needs the first one at 0:00 "
                        "(add 'chapter' to scenes[0])")
    if marks and len(marks) < 3:
        problems.append(f"chapters: {len(marks)}; YouTube shows chapters only with 3 or more (add 'chapter' to more scenes)")
    for m in marks:
        if m["seconds"] < 10:
            problems.append(f"chapter '{text_in(m['title'], lang)}' (scene {m['scene']}) lasts {m['seconds']:.1f} s; "
                            "YouTube needs 10 s or more (longer 'after' in its scenes, or merge it with the next chapter)")
    return problems


def text_in(value, lang):
    """A spec text in one language: a plain string, or {"es": ..., "en": ...}."""
    return value.get(lang, "") if isinstance(value, dict) else (value or "")


def build_subtitles(spec_path, spec, info):
    """Writes <final>/<video>.<lang>.srt per subtitle language and <final>/<video>.chapters.json."""
    scenes, total, errors = timeline(spec_path, spec, info)
    warnings, files = [], []
    if errors:
        return {"errors": errors, "warnings": warnings}
    video = os.path.splitext(os.path.basename(spec_path))[0]
    final = os.path.join(os.path.dirname(os.path.abspath(spec_path)), spec.get("final", "final"))
    os.makedirs(final, exist_ok=True)
    text_of = lambda value, lang: value[lang] if isinstance(value, dict) else value
    for lang in info["subtitles"]:
        cues = []
        for sc in scenes:
            for n in sc["notes"]:
                begin, end = sc["start"] + n["start"], sc["start"] + n["end"]
                if end - begin < MIN_CUE:
                    end = begin + MIN_CUE
                pieces = split_cue(text_of(n["text"], lang))
                total_chars, span = sum(len(x) for x in pieces), end - begin
                for piece in pieces:
                    share = span * len(piece) / total_chars
                    cues.append((begin, begin + share, piece))
                    begin += share
        # A cue never runs into the next one.
        cues = [(b, min(e, cues[i + 1][0] - 0.04) if i + 1 < len(cues) else e, t) for i, (b, e, t) in enumerate(cues)]
        for b, e, t in cues:
            lines = wrap(t)
            if any(len(line) > SRT_LINE + 6 for line in lines):
                warnings.append(f"subtitle in {lang} has a long line (> {SRT_LINE + 6} characters): {t[:50]}…")
            if len(t) / max(e - b, 0.1) > 21:
                warnings.append(f"subtitle in {lang} goes fast ({len(t) / (e - b):.0f} characters/s, 17-21 is comfortable): "
                                f"{t[:50]}… (longer 'after' on that note)")
        path = os.path.join(final, f"{video}.{lang}.srt")
        with open(path, "w", encoding="utf-8") as f:
            for i, (b, e, t) in enumerate(cues, 1):
                f.write(f"{i}\n{clock(b, True)} --> {clock(e, True)}\n" + "\n".join(wrap(t)) + "\n\n")
        files.append(path)
    closing = closing_seconds(spec, os.path.dirname(os.path.abspath(spec_path)))
    marks = chapter_marks(scenes, total, closing)
    chapters = {}
    if marks:
        warnings += chapter_problems(marks, info["lang"])
        for lang in [info["lang"]] + info["subtitles"]:
            chapters[lang] = "\n".join(f"{clock(m['start'])} {text_of(m['title'], lang)}" for m in marks)
        path = os.path.join(final, f"{video}.chapters.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(chapters, f, ensure_ascii=False, indent=1)
            f.write("\n")
        files.append(path)
    else:
        warnings.append("no chapters in the spec: the description goes without chapters")
    return {"errors": [], "warnings": warnings, "files": files, "seconds": total, "closing": closing,
            "scenes": [{"scene": sc["scene"], "start": round(sc["start"], 2), "seconds": sc["seconds"]} for sc in scenes],
            "chapters": chapters}


def ffmpeg():
    sys.path.insert(0, HERE)
    import record as recorder

    recorder.FFMPEG = recorder.FFMPEG or recorder.find_ffmpeg()
    return recorder


def media_seconds(path):
    return ffmpeg().media_seconds(path)


# ---------------------------------------------------------------- build

W, H, FPS = 1920, 1080, 30
THUMB_MAX_BYTES = 2 * 1024 * 1024  # YouTube limit for thumbnails


def build_video(spec_path, spec, info, scenes, made=None):
    """final/<video>.mp4 = the clips one after the other + the closing image, with a silent audio track;
    final/<video>.thumb.jpg = the closing image at 1280x720 (or a frame of the last scene)."""
    rec = ffmpeg()
    if not rec.FFMPEG:
        return {"errors": ["ffmpeg not found (see README.md > Requirements)"], "warnings": []}
    errors, warnings = [], []
    base = os.path.dirname(os.path.abspath(spec_path))
    video = os.path.splitext(os.path.basename(spec_path))[0]
    final = os.path.join(base, spec.get("final", "final"))
    os.makedirs(final, exist_ok=True)
    missing = [sc["scene"] for sc in scenes if not os.path.isfile(sc["file"])]
    if missing:
        return {"errors": [f"clip not found for {', '.join(missing)}: run 'record' first"], "warnings": []}
    made = made or {}
    closing = spec.get("closing")
    closing_clip, intro_clip = external_clip(spec, "closing", base), external_clip(spec, "intro", base)
    closing_img = (None if closing_clip else
                   os.path.join(base, closing["image"]) if closing.get("image") else made.get("closing")) if closing else None
    closing_s = closing_seconds(spec, base)
    intro_img = None if intro_clip else made.get("opening") if spec.get("intro") is not None else None
    intro_s = intro_seconds(spec, base)
    if not closing:
        warnings.append("no 'closing' in the spec: the video ends on the last scene")

    inputs, chains = [], []
    fit = f"scale={W}:{H}:force_original_aspect_ratio=decrease,pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=white"
    still = lambda k: f"[{k}:v]fps={FPS},{fit},scale=out_range=tv,setsar=1,format=yuv420p[v{k}]"
    n = 0
    video_clip = lambda path: (inputs.extend(["-i", path]), chains.append(
        f"[{n}:v]fps={FPS},{fit},scale=out_range=tv,setsar=1,format=yuv420p[v{n}]"))
    if intro_clip:
        video_clip(intro_clip)
        n += 1
    elif intro_img:
        inputs += ["-loop", "1", "-framerate", str(FPS), "-t", f"{intro_s:.3f}", "-i", intro_img]
        chains.append(still(n))
        n += 1
    for sc in scenes:
        inputs += ["-i", sc["file"]]
        chains.append(f"[{n}:v]fps={FPS},{fit},setsar=1,format=yuv420p[v{n}]")
        n += 1
    if closing_clip:
        video_clip(closing_clip)
        n += 1
    elif closing_img:
        inputs += ["-loop", "1", "-framerate", str(FPS), "-t", f"{closing_s:.3f}", "-i", closing_img]
        chains.append(still(n))
        n += 1
    total = (intro_s if (intro_img or intro_clip) else 0) + sum(sc["seconds"] for sc in scenes) \
        + (closing_s if (closing_img or closing_clip) else 0)
    inputs += ["-f", "lavfi", "-t", f"{total:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
    graph = ";".join(chains) + ";" + "".join(f"[v{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[v]"
    out = os.path.join(final, f"{video}.mp4")
    run = subprocess.run([rec.FFMPEG, "-y", "-loglevel", "error", *inputs, "-filter_complex", graph,
                          "-map", "[v]", "-map", f"{n}:a", "-r", str(FPS), "-c:v", "libx264", "-preset", "slow",
                          "-crf", "18", "-pix_fmt", "yuv420p", "-color_range", "tv", "-c:a", "aac", "-b:a", "128k",
                          "-shortest", "-movflags", "+faststart", out], capture_output=True, text=True)
    if run.returncode:
        return {"errors": [f"ffmpeg failed joining the video: {run.stderr.strip()[-500:]}"], "warnings": warnings}
    got = media_seconds(out)
    if got is None or abs(got - total) > 0.3:
        errors.append(f"{out}: lasts {got} s, expected {total:.2f} s (opening + scenes + closing)")

    thumb = os.path.join(final, f"{video}.thumb.jpg")
    if isinstance(spec.get("thumbnail"), str):
        source = ["-i", os.path.join(base, spec["thumbnail"])]
    elif made.get("thumb_png") and not intro_clip:
        source = ["-i", made["thumb_png"]]
    elif intro_clip:
        source = ["-ss", f"{min(1.0, intro_s / 2):.2f}", "-i", intro_clip]
    elif closing_img:
        source = ["-i", closing_img]
    else:
        last = scenes[-1]
        source = ["-ss", f"{max(0.0, last['seconds'] - 1.5):.2f}", "-i", last["file"]]
    for quality in (2, 4, 6, 9):
        run = subprocess.run([rec.FFMPEG, "-y", "-loglevel", "error", *source, "-frames:v", "1", "-vf",
                              "scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2:color=white",
                              "-q:v", str(quality), thumb], capture_output=True, text=True)
        if run.returncode:
            errors.append(f"ffmpeg failed making the thumbnail: {run.stderr.strip()[-300:]}")
            break
        if os.path.getsize(thumb) < THUMB_MAX_BYTES:
            break
    else:
        errors.append(f"{thumb}: over 2 MB even at low quality; simplify the closing image")
    return {"errors": errors, "warnings": warnings, "video": out, "thumbnail": thumb,
            "video_seconds": round(got or 0, 2), "video_mb": round(os.path.getsize(out) / 1e6, 1)}


# ---------------------------------------------------------------- review

FRAME_AFTER = 1.0  # the contact sheet shows each note this many seconds after it appears
TILE_W, TILE_H, CAPTION_H, COLUMNS = 640, 360, 64, 3


def needs_seconds(text):
    """Seconds a note must stay to be read: the recorder's default for a note without "after"."""
    sys.path.insert(0, HERE)
    import record as recorder

    return recorder.note_seconds(text)


def review_files(spec_path, spec):
    """(contact sheet, timing report, folder of the frames) of a video."""
    base = os.path.dirname(os.path.abspath(spec_path))
    video = os.path.splitext(os.path.basename(spec_path))[0]
    final = os.path.join(base, spec.get("final", "final"))
    return (os.path.join(final, f"{video}.review.jpg"), os.path.join(final, f"{video}.review.txt"),
            os.path.join(final, f"{video}.review"))


def review_video(spec_path, spec, info):
    """Contact sheet (one frame per note, FRAME_AFTER s after it appears) and timing report: length of each scene,
    whether each note stays long enough to be read, and the chapters against YouTube's rules. Approves nothing."""
    scenes, total, errors = timeline(spec_path, spec, info)
    if errors:
        return {"errors": errors, "warnings": []}
    rec = ffmpeg()
    if not rec.FFMPEG:
        return {"errors": ["ffmpeg not found (see README.md > Requirements)"], "warnings": []}
    sheet, report, frames_dir = review_files(spec_path, spec)
    os.makedirs(frames_dir, exist_ok=True)
    lang, problems, rows = info["lang"], [], []
    index = {s["name"]: i for i, s in enumerate(spec["scenes"])}
    for sc in scenes:
        i = index[sc["scene"]]
        steps = [j for j, st in enumerate(spec["scenes"][i].get("steps") or []) if isinstance(st, dict) and "note" in st]
        sc["index"], sc["rows"] = i, []
        for k, n in enumerate(sc["notes"]):
            text = text_in(n["text"], lang)
            shown, needs = round(n["end"] - n["start"], 2), round(needs_seconds(text), 1)
            place = f"scenes[{i}].steps[{steps[k]}]"
            at = max(0.0, min(n["start"] + FRAME_AFTER, n["end"] - 0.1, sc["seconds"] - 0.1))
            frame = os.path.join(frames_dir, f"{sc['scene']}-{k + 1:02d}.jpg")
            run = subprocess.run([rec.FFMPEG, "-y", "-loglevel", "error", "-ss", f"{at:.2f}", "-i", sc["file"],
                                  "-frames:v", "1", "-vf", f"scale={TILE_W}:{TILE_H}", "-q:v", "3", frame],
                                 capture_output=True, text=True)
            if run.returncode or not os.path.isfile(frame):
                errors.append(f"{sc['file']}: ffmpeg could not take the frame at {at:.2f} s: {run.stderr.strip()[-300:]}")
                frame = None
            if shown < needs:
                problems.append(f"{place}.note: on screen {shown:.1f} s, needs {needs:.1f} s to be read "
                                f"({len(text)} characters): raise its 'after' by {needs - shown:.1f} s (or the 'after' of "
                                "the steps before the next note or 'clear'), then record that scene again")
            sc["rows"].append({"step": place, "text": text, "at": round(sc["start"] + n["start"], 2), "shown": shown,
                               "needs": needs, "readable": shown >= needs, "frame": frame})
        rows += sc["rows"]
    closing = closing_seconds(spec, os.path.dirname(os.path.abspath(spec_path)))
    marks = chapter_marks(scenes, total, closing)
    problems += chapter_problems(marks, lang) if marks else ["no chapters in the spec: the description goes without chapters"]
    if errors:
        return {"errors": errors, "warnings": []}
    warnings = []
    if rows:
        contact_sheet(sheet, os.path.splitext(os.path.basename(spec_path))[0], scenes)
    else:
        warnings.append("no notes in the recorded scenes: no contact sheet, only the timing report")
        sheet = None
    intro = intro_seconds(spec, os.path.dirname(os.path.abspath(spec_path)))
    lines = [f"Review of {os.path.basename(spec_path)}: {clock(total + closing)} in total "
             f"(opening {intro:.1f} s, scenes {total - intro:.1f} s, closing {closing:.1f} s)",
             f"Contact sheet: {sheet or 'none (no notes)'}", "", "Scenes and notes (time in the final video)"]
    for sc in scenes:
        lines.append(f"  {sc['scene']}  starts {clock(sc['start'])}, lasts {sc['seconds']:.1f} s"
                     + ("" if sc["rows"] else "  (no notes)"))
        for r in sc["rows"]:
            lines.append(f"    [{'ok' if r['readable'] else 'SHORT'}] {clock(r['at'])}  {r['shown']:.1f} s on screen "
                         f"(needs {r['needs']:.1f} s)  {r['text']}")
    lines += ["", "Chapters (YouTube: the first at 0:00, at least 3, each 10 s or more)"]
    lines += [f"  [{'ok' if m['seconds'] >= 10 else 'SHORT'}] {clock(m['start'])} {text_in(m['title'], lang)} "
              f"({m['seconds']:.1f} s)" for m in marks] or ["  none"]
    lines += ["", "Problems"] + [f"  - {p}" for p in problems] + (["  none"] if not problems else [])
    lines += ["", "Still for the person who approves: each note is read whole, does not hide what it explains, the cursor "
              "gets where it should and no mark is left floating. This report approves nothing."]
    with open(report, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return {"errors": [], "warnings": warnings + problems, "sheet": sheet, "report": report, "frames": frames_dir,
            "seconds": round(total + closing, 2),
            "scenes": [{"scene": sc["scene"], "start": round(sc["start"], 2), "seconds": sc["seconds"],
                        "notes": [{k: r[k] for k in ("step", "at", "shown", "needs", "readable")} for r in sc["rows"]]}
                       for sc in scenes],
            "chapters": [{"start": m["start"], "title": text_in(m["title"], lang), "seconds": m["seconds"]} for m in marks],
            "problems": problems}


def contact_sheet(path, title, scenes):
    """One tile per note (its frame and, under it, scene, time, seconds on screen and text), COLUMNS per row."""
    from PIL import Image, ImageDraw, ImageFont
    from config import SETTINGS, local_path

    try:
        font = ImageFont.truetype(local_path(SETTINGS["identity"].get("font")), 18)
        bold = ImageFont.truetype(local_path(SETTINGS["identity"].get("font")), 26)
    except OSError:
        font = bold = ImageFont.load_default()
    tiles = [(sc, r) for sc in scenes for r in sc["rows"]]
    rows = -(-len(tiles) // COLUMNS)
    top, gap = 56, 12
    sheet = Image.new("RGB", (COLUMNS * (TILE_W + gap) + gap, top + rows * (TILE_H + CAPTION_H + gap) + gap), "white")
    draw = ImageDraw.Draw(sheet)
    draw.text((gap, 14), f"{title}: one frame {FRAME_AFTER:.0f} s after each note appears", fill="black", font=bold)
    for k, (sc, r) in enumerate(tiles):
        x = gap + k % COLUMNS * (TILE_W + gap)
        y = top + k // COLUMNS * (TILE_H + CAPTION_H + gap)
        if r["frame"]:
            with Image.open(r["frame"]) as im:
                sheet.paste(im.convert("RGB").resize((TILE_W, TILE_H)), (x, y))
        color = "black" if r["readable"] else "#c00000"
        flag = "" if r["readable"] else f"  SHORT (needs {r['needs']:.1f} s)"
        draw.text((x, y + TILE_H + 4), f"{sc['scene']}  {clock(r['at'])}  {r['shown']:.1f} s{flag}", fill=color, font=font)
        text = r["text"] if len(r["text"]) <= 62 else r["text"][:60] + "…"
        draw.text((x, y + TILE_H + 30), text, fill="#333333", font=font)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    sheet.save(path, quality=85)


# ---------------------------------------------------------------- all (resumable)

STEPS = ("check", "demo", "record", "subtitles", "build", "review")
RUN_ENV = ("VIDEO_CONFIG", "VIDEO_CACHE", "VIDEO_WORKSPACE", "FFMPEG", "CHROME")  # passed on in "next" and "resume"
NOT_IN_VIDEO = ("$schema", "youtube_title", "youtube_description", "drive_folder", "plan_row")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:16]


def file_digest(path):
    """Hash of a file's bytes, None if it does not exist."""
    if not path or not os.path.isfile(path):
        return None
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()[:16]


def in_language(value, lang):
    """The spec as the recording sees it: texts given per language keep only the recording language, so a change in
    a subtitle language does not ask for a new recording."""
    if isinstance(value, dict):
        if lang in value and all(isinstance(k, str) and len(k) == 2 for k in value):
            return in_language(value[lang], lang)
        return {k: in_language(v, lang) for k, v in value.items()}
    if isinstance(value, list):
        return [in_language(v, lang) for v in value]
    return value


def step_hashes(spec_path, spec, info, state):
    """The hash of each step's part of the spec (and of the results it builds on): a finished step whose hash did not
    change is skipped. Recorded scenes come in with their take, so a scene recorded again redoes the rest."""
    base = os.path.dirname(os.path.abspath(spec_path))
    lang, badges, scenes = info["lang"], 0, {}
    for scene in spec["scenes"]:
        part = {k: v for k, v in scene.items() if k != "chapter"}
        # Step badges are numbered through the whole video: a badge added earlier renumbers this scene.
        scenes[scene["name"]] = digest({"scene": in_language(part, lang), "lang": lang, "badges_before": badges,
                                        "product": spec.get("product")})
        badges += sum(1 for st in scene.get("steps") or [] if isinstance(st, dict) and "badge" in st)
    demo = spec.get("demo") or {}
    clips = digest([state["scenes"].get(n) for n in scenes])
    timing = {k: spec.get(k) for k in ("lang", "subtitles", "scenes", "intro", "closing", "final", "out")}
    from config import SETTINGS, local_path

    identity = [file_digest(local_path(SETTINGS["identity"].get(k))) for k in ("products_csv", "entities_csv", "font")]
    extra = [file_digest(os.path.join(base, p)) if p else None for p in (
        (spec.get("intro") or {}).get("clip"), (spec.get("closing") or {}).get("clip"),
        (spec.get("closing") or {}).get("image"), spec.get("thumbnail") if isinstance(spec.get("thumbnail"), str) else None)]
    build = digest({"spec": {k: v for k, v in spec.items() if k not in NOT_IN_VIDEO}, "clips": clips,
                    "identity": identity, "files": extra})
    return {"check": digest(spec),
            "demo": digest({"demo": demo, "lang": lang,
                            "script": file_digest(os.path.join(base, demo["rebuild"])) if demo.get("rebuild") else None}),
            "scenes": scenes,
            "record": digest(scenes),
            "subtitles": digest({"spec": timing, "clips": clips}),
            "build": build,
            "review": digest({"spec": timing, "clips": clips, "build": state["steps"].get("build")})}


def state_file(spec_path, spec):
    base = os.path.dirname(os.path.abspath(spec_path))
    video = os.path.splitext(os.path.basename(spec_path))[0]
    return os.path.join(base, spec.get("final", "final"), f"{video}.state.json")


def load_state(path):
    """The state of a video, or a new one. Returns (state, warning)."""
    empty = {"steps": {}, "scenes": {}}
    if not os.path.isfile(path):
        return empty, None
    try:
        with open(path) as f:
            state = json.load(f)
        if isinstance(state.get("steps"), dict) and isinstance(state.get("scenes"), dict):
            return state, None
    except (json.JSONDecodeError, AttributeError):
        pass
    return empty, f"{path}: not a state file this tool wrote; starting again from the first step (it will be rewritten)"


def save_state(path, state):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.replace(tmp, path)  # never half written, even if interrupted


def done(entry, hash_, outputs=()):
    """A finished step (or scene) whose hash did not change and whose files are still there."""
    return bool(entry) and entry.get("hash") == hash_ and all(os.path.isfile(p) for p in outputs)


def mark(state, key, name, hash_, **extra):
    """A step or scene finished. "take" counts every result in the state: the later steps' hashes include it, so
    a result made again (even unchanged) makes them run again."""
    state["takes"] = state.get("takes", 0) + 1
    state[key][name] = {"hash": hash_, "done": time.strftime("%Y-%m-%dT%H:%M:%S"), "take": state["takes"], **extra}


def command_line(*words):
    """A command to copy and run as is: the environment variables the tool reads, then python3 video.py ..."""
    env = [f"{k}={shlex.quote(os.environ[k])}" for k in RUN_ENV if os.environ.get(k)]
    return " ".join(env + ["python3", shlex.quote(os.path.join(HERE, "video.py"))] + [shlex.quote(w) for w in words])


def odoo_answers(base):
    try:
        urllib.request.urlopen(base.rstrip("/") + "/web/login", timeout=5)
        return True
    except Exception:
        return False


def run_all(args):
    """check -> demo (only if needed) -> record (scene by scene) -> subtitles -> build -> review, skipping what is
    finished and unchanged (state file <final>/<video>.state.json). The result says the next thing to do."""
    spec_path = os.path.abspath(args.spec)
    resume = command_line("all", spec_path)
    result = {"command": "all", "spec": args.spec, "errors": [], "warnings": [], "steps": {}, "resume": resume}
    first = STEPS.index(args.from_step) if args.from_step else (1 if args.force else len(STEPS))
    current = "check"

    def fail(step, errors, scene=None):
        result.update(failed_step=step, next=f"fix what 'errors' says, then run: {resume}")
        result["errors"] += [f"{step}{' ' + scene if scene else ''}: {e}" for e in errors]
        return result

    def add_warnings(warnings):
        result["warnings"] += [w for w in warnings if w not in result["warnings"]]

    try:
        spec, errors, warnings, info = check_spec(spec_path)
        add_warnings(warnings)
        if errors:
            return fail("check", errors)
        path = state_file(spec_path, spec)
        state, warning = load_state(path)
        add_warnings([warning] if warning else [])
        result["state"] = path
        # --from / --force: forget those steps first, so an interruption still resumes with a plain 'all'.
        for step in STEPS[first:]:
            state["steps"].pop(step, None)
            if step == "record":
                state["scenes"] = {}
        hashes = step_hashes(spec_path, spec, info, state)
        mark(state, "steps", "check", hashes["check"])
        save_state(path, state)
        result["steps"]["check"] = "done"

        current = "demo"
        out = info["out"]
        clip_files = lambda name: (os.path.join(out, name + ".mp4"), os.path.join(out, name + ".notes.json"))
        todo = [s["name"] for s in spec["scenes"]
                if not done(state["scenes"].get(s["name"]), hashes["scenes"][s["name"]], clip_files(s["name"]))]
        demo = spec.get("demo") or {}
        if not todo:
            result["steps"]["demo"] = "skipped: nothing to record"
        elif not demo.get("base") or not demo.get("db"):
            return fail("demo", [f"the spec has no demo Odoo: add \"demo\": {{\"base\": ..., \"db\": ...}} to {spec_path}"])
        elif not done(state["steps"].get("demo"), hashes["demo"]) or not odoo_answers(demo["base"]):
            if not demo.get("rebuild"):
                if not odoo_answers(demo["base"]):
                    return fail("demo", [f"Odoo is not answering at {demo['base']} and the spec has no demo.rebuild: "
                                         f"start the demo database '{demo['db']}' there, or add demo.rebuild to {spec_path}"])
                result["steps"]["demo"] = "skipped: no demo.rebuild in the spec, Odoo answers"
            else:
                log(f"all · demo: rebuilding the demo database ({demo['rebuild']})…")
                res = run_demo(argparse.Namespace(spec=spec_path, lang=None))
                add_warnings(res["warnings"])
                if res["errors"]:
                    return fail("demo", res["errors"])
                mark(state, "steps", "demo", hashes["demo"])
                save_state(path, state)
                result["steps"]["demo"] = "done"
        else:
            result["steps"]["demo"] = "skipped: the demo did not change and Odoo answers"

        current = "record"
        recorded = []
        for k, name in enumerate(todo, 1):
            current = f"record {name}"
            log(f"all · record: scene {name} ({k} of {len(todo)})…")
            res = run_record(argparse.Namespace(spec=spec_path, only=[name], frames=False, base=None, db=None,
                                                port=args.port, lang=None, out=None))
            add_warnings(res["warnings"])
            if res["errors"]:
                index = next(i for i, s in enumerate(spec["scenes"]) if s["name"] == name)
                return fail("record", [e for e in res["errors"] if e != "the spec has errors: nothing was recorded"],
                            scene=f"{name} (scenes[{index}] of {spec_path})")
            clip = (res.get("clips") or [{}])[0]
            mark(state, "scenes", name, hashes["scenes"][name], seconds=clip.get("seconds"))
            save_state(path, state)
            recorded.append(name)
        hashes = step_hashes(spec_path, spec, info, state)  # later steps build on the new clips
        if todo or not done(state["steps"].get("record"), hashes["record"]):
            mark(state, "steps", "record", hashes["record"])
            save_state(path, state)
        result["steps"]["record"] = f"done: {', '.join(recorded)}" if recorded else "skipped: every scene recorded and unchanged"

        final = os.path.dirname(path)
        video = os.path.splitext(os.path.basename(spec_path))[0]
        outputs = {"subtitles": [os.path.join(final, f"{video}.{l}.srt") for l in info["subtitles"]],
                   "build": [os.path.join(final, f"{video}.mp4"), os.path.join(final, f"{video}.thumb.jpg")],
                   "review": [review_files(spec_path, spec)[1]]}
        runners = {"subtitles": run_subtitles, "build": run_build, "review": run_review}
        for step in ("subtitles", "build", "review"):
            current = step
            hashes = step_hashes(spec_path, spec, info, state)
            if done(state["steps"].get(step), hashes[step], outputs[step]):
                result["steps"][step] = "skipped: unchanged"
                continue
            log(f"all · {step}…")
            res = runners[step](argparse.Namespace(spec=spec_path))
            add_warnings(res["warnings"])
            if res["errors"]:
                return fail(step, res["errors"])
            files = {k: res[k] for k in ("video", "thumbnail", "sheet", "report") if res.get(k)}
            mark(state, "steps", step, hashes[step], **files)
            save_state(path, state)
            result["steps"][step] = "done"
    except KeyboardInterrupt:
        result["errors"].append(f"interrupted during {current}: what was finished is kept in the state file")
        result.update(failed_step=current.split()[0], next=resume)
        return result
    reviewed = state["steps"]["review"]
    result.update(video=state["steps"]["build"].get("video"), sheet=reviewed.get("sheet"), report=reviewed.get("report"))
    result["next"] = review_next(reviewed.get("sheet"), reviewed.get("report"))
    return result


def review_next(sheet, report):
    """The 'next' of a finished review: a person looks and approves (no command approves a video)."""
    return "human review: open " + (f"{sheet} and {report}" if sheet else report)


# ---------------------------------------------------------------- commands

def run_check(args):
    spec, errors, warnings, info = check_spec(args.spec)
    return {"command": "check", "spec": args.spec, "errors": errors, "warnings": warnings, **info}


def run_record(args):
    spec, errors, warnings, info = check_spec(args.spec, args.lang)
    result = {"command": "record", "spec": args.spec, "errors": errors, "warnings": warnings}
    if errors:
        result["errors"].insert(0, "the spec has errors: nothing was recorded")
        return result
    demo = spec.get("demo") or {}
    base, db = args.base or demo.get("base"), args.db or demo.get("db")
    if not base or not db:
        result["errors"].append("no demo Odoo: add a 'demo' block {base, db} to the spec or pass --base and --db")
        return result
    sys.path.insert(0, HERE)
    import record as recorder

    try:
        clips = recorder.record(args.spec, base, db, demo.get("login", "admin"), demo.get("password", "admin"),
                                args.only, args.frames, args.port, log=log, lang=args.lang, out=args.out)
    except recorder.RecordError as e:
        hint = f" (rebuild the demo with {demo['rebuild']})" if demo.get("rebuild") and "not answering" in str(e) else ""
        result["errors"].append(str(e) + hint)
        return result
    out = os.path.join(os.path.dirname(os.path.abspath(args.spec)), args.out) if args.out else info["out"]
    result.update(lang=args.lang or info["lang"], clips=clips, seconds=round(sum(c["seconds"] for c in clips), 2), out=out)
    return result


def run_demo(args):
    spec, errors, warnings, info = check_spec(args.spec, args.lang)
    result = {"command": "demo", "spec": args.spec, "errors": errors, "warnings": warnings}
    demo = (spec or {}).get("demo") or {}
    if not errors and not demo.get("rebuild"):
        errors.append("demo.rebuild: missing; add the script that rebuilds the database (e.g. grabar_v3.sh)")
    if errors:
        return result
    lang = args.lang or info["lang"]
    script = os.path.join(os.path.dirname(os.path.abspath(args.spec)), demo["rebuild"])
    log(f"rebuilding the demo in '{lang}' with {demo['rebuild']} (a few minutes)…")
    started = time.time()
    run = subprocess.run(["bash", script], env={**os.environ, "REC_LANG": lang, "REBUILD_ONLY": "1"},
                         stdout=sys.stderr, stderr=sys.stderr)
    if run.returncode:
        result["errors"].append(f"{demo['rebuild']} failed (exit {run.returncode}); see its output above")
        return result
    try:
        urllib.request.urlopen(demo["base"] + "/web/login", timeout=10)
    except Exception as e:
        result["errors"].append(f"Odoo is not answering at {demo['base']} after the rebuild: {e}")
        return result
    result.update(lang=lang, base=demo["base"], db=demo["db"], seconds=round(time.time() - started))
    return result


def cmd_new(args):
    if os.path.exists(args.spec):
        finish({"command": "new", "spec": args.spec, "errors": [f"{args.spec} already exists: edit it instead"]})
    stem = os.path.splitext(os.path.basename(args.spec))[0]
    subtitles = [s.strip() for s in (args.subtitles or "").split(",") if s.strip()]
    langs = [args.lang] + subtitles
    spec = {"$schema": os.path.relpath(SCHEMA_PATH, os.path.dirname(os.path.abspath(args.spec))),
            "title": args.title or "TODO: what the video shows",
            "product": args.product or "TODO_module",
            "feature": "TODO: the specific function the video demonstrates",
            "composition": "A",
            "lang": args.lang, "subtitles": subtitles}
    if args.plan_row:
        spec["plan_row"] = args.plan_row
    if args.drive_folder:
        spec["drive_folder"] = args.drive_folder
    spec["demo"] = {"base": args.base or "http://127.0.0.1:8096", "db": args.db or "TODO_db"}
    spec["out"] = "clips"
    spec["intro"] = {"seconds": 3}
    spec["closing"] = {"seconds": 4}
    spec["scenes"] = [{"name": f"{stem}-01-start", "path": "/odoo",
                       "chapter": {l: "TODO" for l in langs} if subtitles else "TODO",
                       "steps": [{"wait": 1}]}]
    os.makedirs(os.path.dirname(os.path.abspath(args.spec)), exist_ok=True)
    with open(args.spec, "w") as f:
        json.dump(spec, f, ensure_ascii=False, indent=1)
        f.write("\n")
    finish({"command": "new", "spec": args.spec, "warnings": ["fill the TODO values, then run: video.py check " + args.spec]})


def run_subtitles(args):
    spec, errors, warnings, info = check_spec(args.spec)
    result = {"command": "subtitles", "spec": args.spec, "errors": errors, "warnings": warnings}
    if errors:
        return result
    built = build_subtitles(args.spec, spec, info)
    result["errors"] += built.pop("errors")
    result["warnings"] += built.pop("warnings")
    result.update(built)
    return result


def run_build(args):
    spec, errors, warnings, info = check_spec(args.spec)
    result = {"command": "build", "spec": args.spec, "errors": errors, "warnings": warnings}
    if errors:
        return result
    scenes, total, errs = timeline(args.spec, spec, info)
    if errs:
        result["errors"] += errs
        return result
    made = {}
    if generated_screens(spec):
        sys.path.insert(0, HERE)
        import cards

        try:
            made = screens(args.spec, spec, info)
        except cards.CardError as e:
            result["errors"].append(f"screens: {e}")
            return result
        result.update(product=made["product"], entity=made["entity"], opening=made["opening"], closing=made["closing"])
    log(f"joining opening + {len(scenes)} scenes + closing ({total:.1f} s before the closing)…")
    built = build_video(args.spec, spec, info, scenes, made)
    result["errors"] += built.pop("errors")
    result["warnings"] += built.pop("warnings")
    result.update(built)
    if result["errors"]:
        return result
    subs = build_subtitles(args.spec, spec, info)
    result["errors"] += subs.pop("errors")
    result["warnings"] += subs.pop("warnings")
    result.update(subtitles=[f for f in subs.get("files", []) if f.endswith(".srt")],
                  chapters=subs.get("chapters"), scenes=subs.get("scenes"))
    return result


def run_cards(args):
    spec, errors, warnings, info = check_spec(args.spec)
    result = {"command": "cards", "spec": args.spec, "errors": errors, "warnings": warnings}
    if errors:
        return result
    sys.path.insert(0, HERE)
    import cards

    try:
        made = screens(args.spec, spec, info)
    except cards.CardError as e:
        result["errors"].append(str(e))
        return result
    result.update(made)
    return result


def final_files(spec_path, spec, info):
    """The files of final/ that the YouTube upload reads, in upload order; errors for the missing mp4."""
    base = os.path.dirname(os.path.abspath(spec_path))
    video = os.path.splitext(os.path.basename(spec_path))[0]
    final = os.path.join(base, spec.get("final", "final"))
    names = [f"{video}.mp4", f"{video}.thumb.jpg"] + [f"{video}.{lang}.srt" for lang in spec.get("subtitles", [])]
    names.append(f"{video}.chapters.json")
    errors, warnings, files = [], [], []
    for name in names:
        path = os.path.join(final, name)
        if os.path.isfile(path):
            files.append(path)
        elif name.endswith(".mp4"):
            errors.append(f"{path} not found: run 'build' first")
        elif name.endswith(".srt"):
            errors.append(f"{name} not in {final}: the spec has that subtitle language (run 'subtitles' or 'build')")
        else:
            warnings.append(f"{name} not in {final}: the video goes up without it (run 'build')")
    clips = [os.path.join(info["out"], sc["name"] + ".mp4") for sc in spec["scenes"]]
    newest = max((os.path.getmtime(c) for c in clips if os.path.isfile(c)), default=0)
    old = [os.path.basename(f) for f in files if os.path.getmtime(f) < newest]
    if old:
        warnings.append(f"{', '.join(old)} older than the clips: run 'build' again if a scene was re-recorded")
    return files, errors, warnings


def with_cta(spec, desc, lang):
    """The description with the call to action (identity.cta of config.json) in place of its line with the
    product's store link (or, without one, before the tags line). Lines with an e-mail address are left out:
    the call to action sends people to the entity's website."""
    from config import SETTINGS

    template = SETTINGS["identity"].get("cta", {}).get(lang) or SETTINGS["identity"].get("cta", {}).get("en")
    if not template or not spec.get("product"):
        return desc
    sys.path.insert(0, HERE)
    import cards

    product = cards.find_product(spec["product"])
    store, web = product["Store link"], product["entity"]["Web"]
    cta = template.format(store=store, entity=product["Entity"], web=web).strip()
    lines = desc.splitlines()
    at = next((i for i, l in enumerate(lines) if store in l), None)
    if at is None:  # no store line: before the tags line, or at the end
        at = next((i for i, l in enumerate(lines) if re.match(r"^(Etiquetas|Tags|Schlagw[öo]rter)\s*:", l.strip(), re.I)),
                  len(lines))
        lines.insert(at, "")
    lines[at:at + 1] = cta.splitlines()
    # The call to action points to the entity's website: support lines with an e-mail address go away.
    email = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
    return "\n".join(l for l in lines if l in cta.splitlines() or (store not in l and not email.search(l)))


def youtube_post(spec, lang):
    """Text for the post column: «H1: <title>» and the description with its call to action (the format the upload
    reads), plus the older texts this tool may have written there, which can be replaced without --replace-post."""
    title, desc = (spec.get("youtube_title") or "").strip(), (spec.get("youtube_description") or "").strip()
    if not (title and desc):
        return "", []
    # Ours: the description alone (older versions) or any text that starts with this title line.
    return f"H1: {title}\n{with_cta(spec, desc, lang)}", [desc, f"H1: {title}\n"]


def cmd_drive(args):
    spec, errors, warnings, info = check_spec(args.spec)
    result = {"command": "drive", "spec": args.spec, "errors": errors, "warnings": warnings}
    if errors:
        finish(result)
    sys.path.insert(0, HERE)
    import drive

    folder = drive.folder_id(args.folder or spec.get("drive_folder"))
    if not folder:
        row = f" of row {spec['plan_row']}" if spec.get("plan_row") else ""
        result["errors"].append("no Drive folder: put in the spec 'drive_folder' = the folder of the video inside "
                                "drive.videos_folder" + (row and f" (the media column{row} of the plan sheet)") +
                                ", or pass --folder")
        finish(result)
    files, errs, warns = final_files(args.spec, spec, info)
    result["errors"] += errs
    result["warnings"] += warns
    if errs:
        finish(result)
    try:
        client = drive.Drive(args.key, getattr(args, "as"))
        log(f"reading the folder in Drive as {client.email}" + (f" (acting as {client.subject})" if client.subject else "") + "…")
        todo = drive.plan(client, folder, files)
    except drive.DriveError as e:
        result["errors"].append(str(e))
        finish(result)
    result.update(folder=todo["folder_link"] or folder, path=todo["path"])
    loose = [o["name"] for o in todo["others"] if not o["folder"]]
    extra_mp4 = [n for n in loose if n.lower().endswith(".mp4")]
    if extra_mp4 and not args.move_old:
        result["errors"].append(f"the folder has other mp4 ({', '.join(extra_mp4)}): the YouTube upload needs only the "
                                "final one. Rerun with --move-old (moves the other files to a subfolder, deletes nothing)")
    elif loose and not args.move_old:
        result["warnings"].append(f"other files in the folder, left as they are: {', '.join(loose)}")
    result["plan"] = [{k: it[k] for k in ("name", "action", "mb")} for it in todo["upload"]]
    if args.move_old and loose:
        result["plan_move"] = {"to": args.move_old, "files": loose}
    row_todo = post_todo = None
    if drive.PLAN_SHEET:
        try:
            found = drive.find_row(client, folder, spec.get("plan_row"))
            result["row"] = found["row"]
            result["warnings"] += found["warnings"]
            errs, warns = drive.check_row(found, info["lang"], spec.get("subtitles", []))
            result["errors"] += errs
            result["warnings"] += warns
            row_todo = drive.plan_type(found)
            result["plan_sheet"] = {k: row_todo[k] for k in ("row", "column", "from", "to", "action")}
            text, ours = youtube_post(spec, info["lang"])
            if not text:
                result["errors"].append("the spec needs 'youtube_title' and 'youtube_description': 'drive' writes them in "
                                        "the post column of the row, where the YouTube upload takes them from")
            else:
                post_todo = drive.plan_post(found, text, args.replace_post, ours)
                result["plan_post"] = {k: post_todo[k] for k in ("row", "column", "action")}
                if post_todo["action"] == "kept":
                    result["errors"].append(f"«{post_todo['column']}» of row {post_todo['row']} already has another text: "
                                            "rerun with --replace-post to write the spec's title and description")
        except drive.DriveError as e:
            result["errors"].append(f"plan sheet: {e}")
    else:
        result["warnings"].append("no plan sheet in config.json: only the files are copied")
    if result["errors"] or args.dry_run:
        finish(result)
    try:
        log(f"copying {len(files)} files to {todo['path']}…")
        moved = drive.sync(client, todo, args.move_old, log)
    except drive.DriveError as e:
        result["errors"].append(str(e))
        result["uploaded"] = [{k: it.get(k) for k in ("name", "action", "id", "link")} for it in todo["upload"] if it.get("done")]
        finish(result)
    result["uploaded"] = [{k: it.get(k) for k in ("name", "action", "id", "link")} for it in todo["upload"]]
    if moved:
        result["moved"] = {"to": args.move_old, "files": moved}
    if row_todo:
        try:
            drive.set_type(client, row_todo)
            result["sheet"] = {k: row_todo[k] for k in ("row", "column", "from", "to", "action")}
            if row_todo["action"] == "set":
                log(f"row {row_todo['row']} of the plan sheet: «{row_todo['column']}» = {row_todo['to']}")
        except drive.DriveError as e:
            result["errors"].append(f"files uploaded, but «{row_todo['column']}» of row {row_todo['row']} could not "
                                    f"be changed to «{row_todo['to']}»: {e}. Change it by hand.")
    if post_todo:
        try:
            drive.set_type(client, post_todo)
            result["sheet_post"] = {k: post_todo[k] for k in ("row", "column", "action")}
            if post_todo["action"] == "set":
                log(f"row {post_todo['row']} of the plan sheet: «{post_todo['column']}» = youtube_title + youtube_description + call to action")
        except drive.DriveError as e:
            result["errors"].append(f"files uploaded, but «{post_todo['column']}» of row {post_todo['row']} could not be written: {e}. "
                                    "Paste the spec's title (as «H1: …») and description there by hand.")
    finish(result)


def run_review(args):
    spec, errors, warnings, info = check_spec(args.spec)
    result = {"command": "review", "spec": args.spec, "errors": errors, "warnings": warnings}
    if errors:
        result["next"] = f"fix what 'errors' says, then run: {command_line('review', os.path.abspath(args.spec))}"
        return result
    made = review_video(args.spec, spec, info)
    result["errors"] += made.pop("errors")
    result["warnings"] += made.pop("warnings")
    result.update(made)
    if result["errors"]:
        result["next"] = f"fix what 'errors' says, then run: {command_line('all', os.path.abspath(args.spec))}"
    else:
        result["next"] = review_next(result.get("sheet"), result["report"])
    return result


def command(run):
    """A command of the CLI: runs it and prints its result as the last line."""
    return lambda args: finish(run(args))


cmd_check, cmd_record, cmd_demo, cmd_subtitles, cmd_build, cmd_cards, cmd_review = map(
    command, (run_check, run_record, run_demo, run_subtitles, run_build, run_cards, run_review))


def cmd_all(args):
    import signal

    def stop(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)  # a stopped run (kill, timeout) still saves its state and says how to resume
    finish(run_all(args))


def main():
    parser = argparse.ArgumentParser(prog="video.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("check", help="validate a spec without recording")
    p.add_argument("spec")
    p.set_defaults(func=cmd_check)
    p = sub.add_parser("record", help="check, then record the scenes")
    p.add_argument("spec")
    p.add_argument("--only", action="append", help="scene name to record (repeatable)")
    p.add_argument("--frames", action="store_true", help="keep the frames folder (debug)")
    p.add_argument("--base", help="override demo.base")
    p.add_argument("--db", help="override demo.db")
    p.add_argument("--port", type=int, default=9334, help="Chrome debugging port")
    p.add_argument("--lang", help="record in this language instead of the spec's (the demo must be rebuilt in it: demo --lang)")
    p.add_argument("--out", help="output folder instead of the spec's 'out' (e.g. clips-en for a test take)")
    p.set_defaults(func=cmd_record)
    p = sub.add_parser("cards", help="opening, closing and thumbnail from the product's identity (products CSV), to review them")
    p.add_argument("spec")
    p.set_defaults(func=cmd_cards)
    p = sub.add_parser("build", aliases=["montar"], help="final mp4 (scenes + closing, silent audio), thumbnail, .srt and chapters.json")
    p.add_argument("spec")
    p.set_defaults(func=cmd_build)
    p = sub.add_parser("subtitles", help="write the .srt of each subtitle language and chapters.json from the recording")
    p.add_argument("spec")
    p.set_defaults(func=cmd_subtitles)
    p = sub.add_parser("demo", help="rebuild the demo database and start Odoo (runs demo.rebuild with REC_LANG)")
    p.add_argument("spec")
    p.add_argument("--lang", help="language of the demo instead of the spec's")
    p.set_defaults(func=cmd_demo)
    p = sub.add_parser("new", help="create a spec skeleton")
    p.add_argument("spec")
    p.add_argument("--lang", default="es", help="recording language")
    p.add_argument("--subtitles", help="subtitle languages, comma separated, e.g. en,de")
    p.add_argument("--product", help="module, e.g. my_module")
    p.add_argument("--title")
    p.add_argument("--plan-row", type=int)
    p.add_argument("--drive-folder", help="folder of the video in Drive (inside drive.videos_folder)")
    p.add_argument("--base")
    p.add_argument("--db")
    p.set_defaults(func=cmd_new)
    p = sub.add_parser("drive", help="copy the final files to the video's folder in Drive (spec drive_folder)")
    p.add_argument("spec")
    p.add_argument("--folder", help="folder link or id instead of the spec's drive_folder")
    p.add_argument("--key", help="service account key (JSON); default VIDEO_DRIVE_KEY or drive.key of config.json")
    p.add_argument("--as", help="act as this person (domain-wide delegation; default VIDEO_DRIVE_AS or drive.act_as)")
    p.add_argument("--move-old", nargs="?", const="previous", metavar="SUBFOLDER",
                   help="move the other files of the folder to this subfolder (default 'previous'); never deletes")
    p.add_argument("--replace-post", action="store_true",
                   help="write youtube_description in the post column even if the row already has another text there")
    p.add_argument("--dry-run", action="store_true", help="show what would be uploaded or moved, change nothing")
    p.set_defaults(func=cmd_drive)
    p = sub.add_parser("review", help="contact sheet (a frame 1 s after each note appears) and timing report")
    p.add_argument("spec")
    p.set_defaults(func=cmd_review)
    p = sub.add_parser("all", help="check, demo if needed, record, subtitles, build and review; resumes where it stopped")
    p.add_argument("spec")
    p.add_argument("--from", dest="from_step", choices=STEPS, help="redo this step and the later ones even if unchanged")
    p.add_argument("--force", action="store_true", help="redo every step (the demo database and every scene too)")
    p.add_argument("--port", type=int, default=9334, help="Chrome debugging port for record")
    p.set_defaults(func=cmd_all)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
