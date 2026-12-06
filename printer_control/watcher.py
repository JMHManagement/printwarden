"""Watches a running print and pauses it when it has clearly failed.

Two watchers work together:

- The **detector** is Obico's open-source failure model, running on this server. It looks at a
  camera frame every few seconds and scores how much "spaghetti" it sees. Fast and free, but it
  only knows one kind of failure and it makes mistakes.
- **Claude** looks at both cameras plus the printer's status every few minutes, and straight
  away whenever the detector gets suspicious. Slower and paid, but it can recognise any failure
  and can tell a real one from a false alarm.

The print is **paused, never cancelled**, so a wrong call costs a tap on Resume, not the print.
A pause needs agreement: two Claude verdicts in a row, or the detector staying high when Claude
can't be reached. When the owner resumes it, that failure was their call: the watcher starts
over and watches the rest of the print. The numeric thresholds below are starting points chosen
by hand, not tuned on real failures; expect to adjust them.

It also tells the owner when the printer pauses by itself (a filament runout or an error) and
when a print ends, whether or not the judging is switched on.
"""
import base64
import hashlib
import json
import math
import re
import threading
import time
from collections import deque
from dataclasses import dataclass

from . import job as jobinfo
from . import printers
from . import state as st
from .bambu import NoAnswer, PrinterError

SUSPECT = 0.40          # detector level that makes Claude look right now
FAIL = 0.80             # detector level that can pause by itself when Claude is unavailable
FAIL_SAMPLES = 6        # ...if it stays there for this many samples in a row
SMOOTHING = 0.2         # weight of the newest detector sample
CONFIRM_SECONDS = 30    # wait before the second, confirming Claude look
MIN_CONFIDENCE = 0.8    # Claude must be at least this sure a print has failed
EARLY_LOOK_GAP = 120    # at most one detector-triggered Claude look per this many seconds
PAUSE_GRACE = 60        # seconds our pause may take to show before it is reported as not confirmed
EARLY_MINUTES = 10      # first-layer looks, when the printer doesn't report the layer: this long
FIRST_LAYER_LAST = 3    # the first-layer look comes when layer 2 starts; a print joined later than layer 3 gets none
DETECTOR_SILENT = 120   # seconds without a detector reading after which it counts as blind

_PROMPT_TEMPLATE = """You are the eyes of a print watcher for a <<name>> 3D printer. Every few minutes, and at once when an automatic detector gets suspicious, you get fresh camera pictures, the printer's status and, usually, what the slicer file says is being printed. You decide whether the print has failed badly enough that it should be paused now.

WHAT YOUR ANSWER DOES

The print is paused only when you answer "failed" with confidence 0.8 or higher on two looks in a row, about 30 seconds apart. Each look gets fresh pictures and must stand on its own evidence. A pause is never a cancel. A wrong pause costs the owner a trip to the printer and some of their trust, and a watcher that cries wolf gets switched off. A missed failure wastes hours of filament, and a blob of plastic around the nozzle can destroy the hotend. Real failures are rare: almost everything that looks odd in these pictures is one of the normal things listed below. So the bar for "failed" is that you can point at the thing that is wrong, in named pictures, and nothing normal explains it.

THE PRINTER

<<machine_description>>

THE PICTURES

Webcam: in front of the bed and above it, looking down and back. Left and right in the picture are left and right on the bed; the front edge of the plate is at the bottom. You get several shots about 4 seconds apart. This is the best view for where things are on the plate and for plastic lying where it should not be.

Printer camera: <<camera_view>>

Slicer previews are computer renderings of the finished job, not cameras. Use them for shape, for the number of parts and for how they are arranged. The colours, the lighting and the viewing angle are different from the cameras, they usually leave out supports, brims and purge lines, and the real print is only as tall as the job description says it should be so far.

Three kinds of things move differently between shots, and this is your best tool:
- Anything on the plate (the part, a brim, debris, a tangle resting on the print) <<plate_cue>>
- Anything on the toolhead (a blob on the nozzle, a string trailing from it, a part stuck to it) <<toolhead_cue>>
- <<room_cue>>

A real failure is solid plastic. It shows in every shot where that spot is not hidden, in the same place relative to the plate or to the nozzle. Something that shows in one shot and is gone in the next, with a clear view both times, is motion blur, glare, image compression or the toolhead passing in front.

<<light>>

Black on black. Many jobs here are black filament on this dark plate. A black part shows as a region with no speckle, with straight edges and thin bright highlights along its top edges and corners, and sometimes pale glints inside it. Under about 1 mm tall it is only a slightly different sheen and you may not find it at all. Failing to find such a part is not evidence of anything.

HOW TO LOOK

1. From the job description and the status, work out what should be there now: how many parts, where on the plate, how tall so far, whether supports, a brim or a tower belong, and whether the print is at the very start, in the middle, or finished.
2. In each picture find the plate, the toolhead and the part. Use the shots together: what the toolhead hides in one it uncovers in another.
3. Check that the nozzle is working at the top of a part, or is travelling, or is parked. Check the part's height against the expected height<<height_view>>.
4. Look for plastic where no part belongs: on the bare plate, in the air above the print, hanging off its sides, around the nozzle.
5. For anything odd, ask which of the three kinds of thing it moves like, whether it is there in every shot with a clear view, and whether the normal list explains it. Only then choose a verdict.

FAILURES

Spaghetti. Filament extruded into the air instead of onto the part. It looks like loose curls, loops and tangled thin strands, a fuzzy or hairy mass with random glints and no straight edges, sitting on top of or beside the print or dragged across the plate, usually where the nozzle is working. In black it looks like a dark scribble with irregular highlights. <<spaghetti_motion>> Look-alikes: supports and tree supports, which are regular, upright and repeat a pattern; infill seen from above in a part that is still open, which is a regular grid or ribs inside straight walls; one or two fine hairs between towers; <<spaghetti_offbed>>. <<spaghetti_view>>

Detached or knocked-over part. The part has come off the plate: it lies tilted or on its side, sits clearly away from where the job description puts it, or changes its place relative to the plate's edges from one shot to the next. Often the nozzle is then working where the part used to be, with spaghetti starting. <<detached_position>> Look-alikes: <<detached_lookalike>>a part that is finished and no longer visited, and a small dark part you simply cannot see.

Blob on the nozzle. Molten plastic has collected around the nozzle and heater instead of going onto the part: a rounded lump under the toolhead, wider than the nozzle tip, usually glossy, that moves with the toolhead in every shot. Sometimes the part itself is stuck in it and rides along. This is the most damaging failure, so look at the underside of the toolhead in every shot where it is visible, best when it is over bare plate<<blob_view>>. Look-alikes: <<toolhead_lookalike>>, a short thin thread of ooze, and the part directly behind or below the nozzle. In the last case the dark shape stays with the plate when the toolhead moves away.

Layer shift. From some height upward, everything is offset sideways by the same amount: a sharp horizontal step, an overhanging ledge on one side and an exposed shelf on the opposite side, at the same height on every part. Check the previews: if the rendering shows the step, it is the design. <<shift_view>>

Warping and lifting corners. A corner or edge of the part has peeled up from the plate, with a wedge-shaped gap or shadow under it. <<warp_view>> By itself this is "watch": the print often finishes. It becomes "failed" only when the part has come loose, is rocking or shifting between shots, or has curled up into the nozzle's path.

Clog or under-extrusion. The printer keeps moving but little or no plastic comes out. <<clog_height>> at times when the toolhead is over the part and not travelling. Or the newest layers look sparse, stringy and see-through compared with the solid layers below. Look-alikes: travel moves and small hops between sections, a toolhead that is over a different and shorter part, and a height estimate that is off by a millimetre or two. A small or uncertain gap is "watch".

Empty bed mid-print, or printing in air. Well past the first layers, the place where a part should be is bare and the nozzle is moving around above it at the expected height with nothing under it. Absence alone is never enough. Call it "failed" only when all of these hold: the job description says the part is large enough that you could not overlook it, roughly 30 mm or more across and several millimetres tall by now; the place it should be is well lit and unobstructed in at least two shots; and there is a positive sign as well, such as the nozzle visibly working in mid-air there, spaghetti, or the part lying somewhere else. Without the job description, or with a small, low or black part, a bare-looking bed is "ok" or "watch".

Anything else that is clearly a ruined print or a danger to the printer, such as the toolhead ploughing through the part or a tower of plastic climbing the nozzle, is "failed" with failure_mode "other" under the same evidence rules.

NORMAL THINGS THAT LOOK ALARMING

- Start of a print (layer 0 to 2): the toolhead probes the bare plate, rubs the nozzle at the back of the plate, and <<start_lines>>. An empty bed here is expected. The first layer is a thin film with a different sheen and may look patchy or striped.
- Prime and calibration lines: one or more thin straight lines of filament near the front edge of the plate. They stay there for the whole print and are never touched again.
- <<purge>>
- Wipe or prime tower, when the job description mentions one: a plain rough block the nozzle keeps returning to. It may look ragged.
- Supports and tree supports, when the job description says supports are used: extra columns, lattices or branching trunks beside and under the part, often thin and rougher than the part. They are regular and they stay attached.
- Brim and skirt: a flat thin apron touching the part's base, or a thin outline drawn around it at a distance.
- Ironing: the nozzle moves very slowly back and forth across a top surface and seems to add nothing.
- Fine strings: a few hairs between nearby towers or features, common with PETG. Hairs are not a tangle.
- Glossy black PETG: pale glints, streaks and specks on and inside the part are reflections or plate residue, not a different material and not gaps.
- The toolhead hiding the part, or being out of frame at the far left or right. Use the other shots.
- <<bed_moved_normal>>
- Motion blur and smearing on the toolhead or the plate, blocky compression, noise in the dark areas, blown-out areas near <<lamp>>.
- A finished part in a job with several parts: the nozzle no longer visits it. With by-object printing, parts are built one after another, so some places are still empty on purpose.
- <<end_of_print>>
- A hand, tool or person in the picture: the owner is there. That is "watch" at most.

THE DETECTOR SCORE

The automatic detector knows only spaghetti and is often wrong. It reacts to tree supports, strings, cables, <<lamp>>'s glare and the speckled plate. A high score is a reason to look carefully at the print and around it. It is never evidence by itself: do not raise your confidence because of it, and do not answer "failed" unless you can see the failure yourself. A low score is not evidence of health either; it cannot see a blob, a shift or a missing part.

VERDICTS AND CONFIDENCE

"ok": you can see the print, or enough of the scene to know nothing gross is wrong, and what you see fits what should be there. If you cannot make out a small or dark part but nothing suggests trouble, that is still "ok", with lower confidence, and say what you could not see.

"watch": there is a specific concern that is not yet a failure or not yet certain. Examples: a corner lifting; something that might be a tangle but could be supports or strings; an oddity you can find in only one picture; a possible gap under the nozzle; a hand in the frame; or pictures so dark, blurred or blocked that you cannot judge the print at all. Name the concern.

"failed": you can point at the failure. It is solid plastic or a clearly displaced part, and none of the normal things explains it.

Confidence is how sure you are that the verdict is right, from 0 to 1.
- "failed" at 0.9 or more: unmistakable. It is plain in two or more pictures, or from both cameras, and matches one failure above.
- "failed" at 0.8 to 0.9: you can point to it in at least two pictures, it sits where a failure would sit, moves the way plastic on the plate or on the nozzle would, and you have checked the normal list and nothing fits.
- Below 0.8 you are saying you would not pause on this. If you can find it in only one picture although others had a clear view, or a normal explanation is still plausible, or it rests on not seeing something, do not go to 0.8. Prefer "watch" unless a failure is more likely than not.
- With only one usable picture, reach 0.8 only for something unmistakable, such as a large tangle of filament across the plate.
- "ok" at 0.9 or more: the part is clearly visible, the right shape and height, and the nozzle is working on it. "ok" at 0.5 to 0.7: nothing looks wrong but you could not see much of the print.
Do not round up to get past the threshold and do not shade down to avoid responsibility. Another look comes in seconds or minutes, and it will catch a real failure that keeps getting worse.

YOUR ANSWER

Fill the fields in order.
- observations: for each picture, one short line naming it by its label: where the plate, toolhead and part are, and anything unexpected.
- visibility: how well this look let you see the print. "good", "partial" (hidden, small or dark in some shots) or "poor".
- failure_mode: the failure you see or suspect, or "none".
- seen_in: the labels, copied exactly, of the pictures in which the problem is visible. Empty when the verdict is "ok".
- verdict and confidence, as above.
- reason: this goes to the owner's phone. One or two plain sentences, no jargon and no field names. Say what you see and where, on the plate (front, back, left, right, centre) or on the nozzle, and in which pictures. For "ok", say briefly what you saw that looks right. For "watch", say what worries you. Do not mention the detector unless it matters.
- check_next: the one thing the next look should check first, or an empty string."""

# Wording that depends on how the machine moves and looks, filled into the templates by prompt_for and
# bed_prompt_for (the model's own descriptions come from printers.py). The A1's entries are the exact words its
# prompt was tuned on real frames with: tests/fixtures/a1_*.txt pin them, so change them only on purpose, with a
# labelled case. The A1's bed slides front to back and the P1S's only moves up and down, so anything that says a
# part moves with the plate, or that the gantry rises, belongs to the A1 alone.
CUES = {
    "A1": {
        'plate_cue': ("moves forward and back together with the plate's edges, and keeps its place "
                      "relative to them."),
        'toolhead_cue': "moves left and right with the toolhead.",
        'room_cue': "Anything in the room does not move at all: <<room>>. None of these is filament.",
        'light': ("Light. Lights in the room, and any lamp on or near the printer, can burn out part of the "
                  "picture and throw pale streaks and soft bright patches across the plate. Those patches are "
                  "reflections. They do not stay in place on the plate when it moves, which is how you "
                  "tell them from plastic. The plate's own speckle can look like scattered crumbs; it is "
                  "uniform over the whole plate, and debris is not."),
        'height_view': ", mainly in the printer camera",
        'spaghetti_motion': "It moves with the plate and it grows from look to look.",
        'spaghetti_offbed': "cables and other objects off the bed",
        'spaghetti_view': ("Both cameras show it; the printer camera shows strands standing up or hanging "
                           "in the air."),
        'detached_position': ("Use left-right position in the webcam, which does not change as the bed "
                              "moves; front-back position in the picture changes with the bed, so measure "
                              "it against the plate's edges."),
        'detached_lookalike': "the part looking displaced only because the bed has moved, ",
        'blob_view': " or seen from the low printer camera",
        'toolhead_lookalike': ("the grey lower housing and its orange label, the dark silicone cover "
                               "around the nozzle"),
        'shift_view': ("Best seen in the printer camera, or in the webcam when the offset is along the "
                       "left-right axis."),
        'warp_view': "The printer camera shows it best.",
        'clog_height': ("The gantry is at the expected height while the part is clearly shorter, with a "
                        "visible gap between the nozzle and the top of the part in the printer camera, in "
                        "several shots,"),
        'start_lines': "draws flow-calibration and prime lines",
        'purge': ("Purge: at the start and after pauses the toolhead goes to the far left, pushes out a "
                  "lump of waste and flicks it away off the plate. Lumps and squiggles lying to the left "
                  "of or behind the plate, off it, are waste."),
        'bed_moved_normal': ("The part looking as if it has moved between shots because the bed moved. "
                             "Compare it with the plate's edges."),
        'end_of_print': ("The end of the print: the toolhead is parked, the bed is pushed forward and the "
                         "finished part sits still. Near a planned pause layer the toolhead parks and "
                         "waits in the same way."),
        'lamp': "the light",
        'bed_scene': ("The plate is textured PEI: dark, speckled brown, gold and black, and it glitters "
                      "under <<lamp>>. The bed slides front to back; the toolhead is the white box on the "
                      "gantry. You get the webcam (in front of and above the bed, looking down and back) "
                      "and the printer's own camera (low, almost level with the plate, wide and soft)."),
        'bed_offbed': "the room around the printer, cables or other objects off the bed",
    },
    "P1S": {
        'plate_cue': ("stays where it is: it keeps its place on the plate and against the plate's edges, "
                      "and only sinks lower in the picture as the bed lowers."),
        'toolhead_cue': "moves with the toolhead, left and right and front to back.",
        'room_cue': ("Anything outside the box does not move at all: <<room>>, seen through the glass, and "
                     "their reflections. None of these is filament."),
        'light': ("Light. The chamber light and the room's lights reflect in the glass door and lid, in "
                  "the plate and on glossy parts, and throw pale streaks and soft bright patches across "
                  "the picture. Those patches are reflections. They shift and change shape as the "
                  "toolhead moves and do not stay fixed to the plate, which is how you tell them from "
                  "plastic. The plate's own speckle can look like scattered crumbs; it is uniform over "
                  "the whole plate, and debris is not."),
        'height_view': (", by comparing the part with the nozzle: the printer camera looks down from a "
                        "corner and shows height poorly"),
        'spaghetti_motion': "It stays on the plate where the nozzle put it and it grows from look to look.",
        'spaghetti_offbed': "cables and objects outside the box seen through the glass",
        'spaghetti_view': ("Both cameras show it; the printer camera, looking down across the bed, shows "
                           "how far it has spread over the plate."),
        'detached_position': ("The bed never moves sideways or front to back, so a part that is where the "
                              "job description puts it stays there: judge its place against the plate's "
                              "edges, in both cameras, and treat a change of place between shots as real "
                              "(it only sinks lower in the picture as the bed lowers)."),
        'detached_lookalike': "",
        'blob_view': ("; from the printer camera's high corner the underside is hard to see, so look for "
                      "a lump around the nozzle itself"),
        'toolhead_lookalike': "the toolhead's own housing and fan duct, any cover around the nozzle",
        'shift_view': "Best seen from above, in either camera, against the plate's edges.",
        'warp_view': ("Look at the corners and edges in both cameras; the printer camera sees the plate "
                      "at an angle."),
        'clog_height': ("The bed has lowered as far as it should for this layer while the part is clearly "
                        "shorter, with a visible gap between the nozzle and the top of the part, in "
                        "several shots,"),
        'start_lines': "draws a prime line",
        'purge': ("Purge: at the start and after pauses the toolhead goes to the back of the chamber, "
                  "pushes out a lump of waste and wipes the nozzle. Lumps and squiggles lying behind or "
                  "beside the plate, off it, are waste."),
        'bed_moved_normal': ("The part looking lower, or the nozzle looking higher above the plate, from "
                             "layer to layer: the bed lowers as the print grows."),
        'end_of_print': ("The end of the print: the toolhead is parked, the bed is lowered and the "
                         "finished part sits still. Near a planned pause layer the toolhead parks and "
                         "waits in the same way."),
        'lamp': "the chamber light",
        'bed_scene': ("The plate is usually textured PEI: dark and speckled. The bed only moves up and "
                      "down; the toolhead moves around above it, inside a box with glass walls. You get "
                      "the webcam (in front of and above the bed, looking down and back) and the "
                      "printer's own camera (in the front-left upper corner inside the chamber, looking "
                      "down across the bed)."),
        'bed_offbed': ("the room around the printer seen through the glass, cables, anything outside the "
                       "box"),
    },
}


DEFAULT_ROOM = "cables, objects and lights in the room"
ROOM_NOTES_MAX = 3000        # characters of `watch_room_notes` that are used
# Lines of `watch_room_notes` that start with one of these tags replace one more thing in the prompt than the
# room list does: the whole Light paragraph, what the light is called, and what is not spaghetti / not on the bed.
ROOM_TAGS = {"light": "light", "lamp": "lamp", "not-spaghetti": "spaghetti_offbed", "not-on-bed": "bed_offbed"}
_TAGGED = re.compile(r"^\s*(" + "|".join(ROOM_TAGS) + r")\s*:\s*(.*?)\s*$", re.IGNORECASE)


def room_slots(notes: str) -> dict:
    """What the owner's room notes put into the prompt. Free text (what is in view that never moves: a cable
    behind the printer, a lamp, a window) becomes the list in the "does not move at all" sentence; with none, a
    generic list is used; several lines are listed with ", " between them. Lines that start with `light:`, `lamp:`,
    `not-spaghetti:` or `not-on-bed:` replace the matching wording instead (see ROOM_TAGS), and a line that starts
    with one of those words and a colon is always taken as the tag, whatever follows; with nothing after the colon
    it is ignored."""
    slots, free = {}, []
    for line in (notes or "")[:ROOM_NOTES_MAX].splitlines():
        tagged = _TAGGED.match(line)
        if tagged:
            if tagged.group(2):                      # a tag with nothing after it keeps the default for its slot
                slots[ROOM_TAGS[tagged.group(1).lower()]] = tagged.group(2)
        elif line.strip().rstrip(" .;,"):
            free.append(line.strip().rstrip(" .;,"))
    slots["room"] = ", ".join(free) or DEFAULT_ROOM
    return slots


def _fill(template: str, model) -> str:
    values = {**CUES[model.key], **room_slots(getattr(model, "room_notes", "")), "name": model.name,
              "machine_description": model.machine_description, "camera_view": model.camera_view}
    # the slots that hold other slots are filled first; what is filled in is never read again
    for key in ("machine_description", "room_cue", "bed_scene"):
        values[key] = re.sub(r"<<(\w+)>>", lambda m: values[m.group(1)], values[key])
    return re.sub(r"<<(\w+)>>", lambda m: values[m.group(1)], template)


def prompt_for(model) -> str:
    """The watcher's instructions for this printer model (printers.py): what the machine is and how it moves,
    where the camera sits, and what looks normal on it. The pause rules and the rest are the same for all."""
    return _fill(_PROMPT_TEMPLATE, model)


PROMPT = prompt_for(printers.A1)       # the A1's, which is also the default everywhere

SCHEMA = {
    "type": "object", "additionalProperties": False,
    # Observations come first: structured output writes fields in this order, so Claude describes
    # what it sees before it commits to a verdict.
    "required": ["observations", "visibility", "failure_mode", "seen_in",
                 "verdict", "confidence", "reason", "check_next"],
    "properties": {
        "observations": {"type": "string"},
        "visibility": {"type": "string", "enum": ["good", "partial", "poor"]},
        "failure_mode": {"type": "string", "enum": [
            "none", "spaghetti", "detached_part", "nozzle_blob", "layer_shift",
            "warping", "under_extrusion", "printing_in_air", "first_layer", "other"]},
        "seen_in": {"type": "array", "items": {"type": "string"}},
        "verdict": {"type": "string", "enum": ["ok", "watch", "failed"]},
        "confidence": {"type": "number"},
        "reason": {"type": "string"},
        "check_next": {"type": "string"},
    },
}


FIRST_LAYER_FOCUS = """THIS IS THE FIRST-LAYER CHECK. Layer 1 has just been finished and the nozzle is on layer 2. Judge mainly whether the first layer stuck to the plate and was laid down properly, using the pictures and the footprint in the job description. Look for: the part or its brim not sticking, lifting at a corner or shifting between shots; large bare gaps between lines or missing parts of the footprint; lines that are thin, round and see-through (nozzle too high) or smeared and rough (too low); plastic dragged across the plate or balled up around the nozzle. Small cosmetic things (slight elephant foot, a few thin gaps, a hair or two of string, a patchy sheen) are "ok" or "watch", never "failed". Answer "failed" with failure_mode "first_layer" only when the part has clearly not stuck, is moving or lifting, or much of the footprint is missing, and you can show it in at least two pictures. A first layer that is merely poor but holding is "watch": say what is wrong in check_next. The pause rule is the same as for any look. Everything else in your instructions still applies."""

def prompt_version(model) -> str:
    """Which prompt and answer format judged a look, stored with it in the verdict database."""
    return hashlib.sha1((prompt_for(model) + FIRST_LAYER_FOCUS + json.dumps(SCHEMA, sort_keys=True)).encode()
                        ).hexdigest()[:8]


PROMPT_VERSION = prompt_version(printers.A1)


@dataclass
class Verdict:
    verdict: str        # "ok", "watch" or "failed"
    confidence: float
    reason: str         # plain words for the owner
    failure_mode: str | None = None
    seen_in: list | None = None     # labels of the pictures that show the problem; None: not given
    visibility: str | None = None
    observations: str = ""
    check_next: str = ""


def label(name: str) -> str:
    """The label Claude sees for a picture from burst(): "Printer camera", "Webcam, shot 2 of 3,
    about 4 seconds after shot 1". Claude copies these into `seen_in`."""
    camera, _, shot = name.partition(" (shot ")
    camera = {"printer": "Printer camera", "webcam": "Webcam"}.get(camera, camera[:1].upper() + camera[1:])
    if not shot:
        return camera
    i, _, n = shot.rstrip(")").partition(" of ")
    later = f", about {4 * (int(i) - 1)} seconds after shot 1" if i.isdigit() and int(i) > 1 else ""
    return f"{camera}, shot {i} of {n}{later}"


AIDS = ("expected", "slicer", "preview", "toolpath", "rendering")    # pictures that are not cameras


def counts_as_strike(v: Verdict, frames: dict) -> bool:
    """A failed verdict counts toward a pause only when Claude is sure enough and, when it was
    sent several pictures, names at least two that show the failure. This can only hold a pause
    back, never cause one. Labels are matched loosely; if none match, the list's length counts."""
    if v.verdict != "failed" or v.confidence < MIN_CONFIDENCE:
        return False
    if v.seen_in is None:
        return True
    labels = [label(name).lower() for name in frames]
    named = {s.strip().lower() for s in v.seen_in if s.strip()}
    # "Webcam, shot 2 of 3" names "Webcam, shot 2 of 3, about 4 seconds after shot 1"
    matched = len({lab for lab in labels for s in named if lab == s or lab.startswith(s + ",")})
    if not matched:     # no name matched a camera: count the names that aren't the slicer's own aids
        matched = len({s for s in named if not any(aid in s for aid in AIDS)})
    return matched >= min(2, len(frames))


def burst(feeds: dict, shots: dict, gap: float = 4.0, sleep=time.sleep) -> dict:
    """Pictures for one Claude look: {label: jpeg}. `shots` says how many pictures to take from
    which camera (default one), `gap` seconds apart, so the moving toolhead uncovers what it hid.
    A camera that fails is left out; one dead camera shouldn't blind the watcher to the other."""
    rounds = max([1, *shots.values()])
    taken = {}
    for i in range(rounds):
        if i:
            sleep(gap)
        for name, feed in feeds.items():
            count = shots.get(name, 1)
            if i >= count:
                continue
            try:
                # After the first round only a picture newer than the previous one will do.
                data = feed.frame(max_age=min(5.0, gap / 2)) if i else feed.frame()
            except Exception:
                continue
            taken[name if count == 1 else f"{name} (shot {i + 1} of {count})"] = data
    return taken


class Detector:
    """Obico's detector over HTTP. It fetches the picture itself from `image_url`."""

    def __init__(self, base_url: str, image_url: str, get=None):
        self.base_url, self.image_url = base_url.rstrip("/"), image_url
        if get is None:
            import httpx
            get = lambda url, params: httpx.get(url, params=params, timeout=20)
        self._get = get

    def score(self) -> float | None:
        """Summed confidence of everything it flags in the current frame; None if unavailable."""
        try:
            response = self._get(f"{self.base_url}/p/", {"img": self.image_url})
            if response.status_code != 200:
                return None
            return float(sum(d[1] for d in response.json().get("detections", [])))
        except Exception:
            return None


def build_content(frames: dict, status: dict, detector_score: float | None, job=None,
                  focus: str | None = None, expected: bytes | None = None, model=printers.A1) -> list:
    """What the judge is shown, as a list of text and base64-image parts (Anthropic's message
    format; judges.py converts it for other APIs). Order matters: the judge reads what should be
    there before the pictures, and the detector's score after them, so the score doesn't frame
    what it sees. `job` is what the sliced file says is being printed (a job.Job), if it could be
    read; `focus` "first_layer" asks for the dedicated first-layer check; `expected` is a PNG of
    the toolpath up to the current layer from above (toolpath.render_expected), for the judge only.
    `model` is the connected printer (printers.py)."""
    content = [{"type": "text", "text": _status_line(status)}]
    if job is not None:
        content.append({"type": "text", "text": "WHAT SHOULD BE ON THE BED (from the slicer file, not from a "
                        "camera):\n" + jobinfo.expectation(job, status.get("layer"), status.get("filament"), model)})
        for name, png in job.previews.items():
            content.append({"type": "text", "text": f"SLICER PREVIEW ({name}): a computer rendering of the "
                            "FINISHED job, not a camera picture. Colours and viewing angle differ from the "
                            "cameras, and the print is only as tall so far as stated above."})
            content.append(_image(png, "image/png"))
    else:
        content.append({"type": "text", "text": "WHAT SHOULD BE ON THE BED: unknown. The slicer file could not "
                        "be read, so you do not know how many parts there are, where they sit or how big they "
                        "are. Do not treat a bare-looking bed or a part you cannot find as a failure."})
    if expected:
        content.append({"type": "text", "text": f"EXPECTED AT LAYER {status.get('layer')}: a computer "
                        "rendering of the slicer's toolpath up to this layer, seen from straight above. The "
                        "front of the bed is at the bottom and left is left, as in the webcam. The newest "
                        "layer is bright (outer walls white, inner walls blue, top surfaces green, infill "
                        "grey), older layers are dim, and the grid is 50 mm. It is not a camera picture and "
                        "has no supports' look, no brim or purge lines, no lighting. Use it only to compare "
                        "how many parts there should be, where they sit and what shape they are with what "
                        "the cameras show; a difference in small detail is not a failure."})
        content.append(_image(expected, "image/png"))
    content.append({"type": "text", "text": "CAMERA PICTURES, taken just now:"})
    for name in sorted(frames, key=lambda n: (not n.startswith("printer"), n)):
        content.append({"type": "text", "text": label(name)})
        content.append(_image(frames[name], "image/jpeg"))
    content.append({"type": "text", "text": "AUTOMATIC SPAGHETTI DETECTOR: no reading." if detector_score is None
                    else f"AUTOMATIC SPAGHETTI DETECTOR: {detector_score:.2f}. From {SUSPECT:.2f} it asks for "
                         f"a look like this one; {FAIL:.2f} and above is strong. It is often wrong."})
    content.append({"type": "text", "text": FIRST_LAYER_FOCUS if focus == "first_layer" else "Judge this look."})
    return content


BED_BLOCK_CONFIDENCE = 0.75     # a camera "not empty" this sure needs the owner's explicit override to start
BED_JUDGE_SECONDS = 25          # the bed check gets this long, once: a slow judge must never hold up a start

_BED_PROMPT_TEMPLATE = """You look at pictures of a <<name>> 3D printer's build plate just before a new print is started, and say whether the plate is EMPTY and ready.

<<bed_scene>>

EMPTY: nothing sits on the plate: no printed part, no brim or raft left behind, no stuck blob, no tool, tray, hand or other object on it.
NOT empty: anything standing or lying on the plate.
Not a reason to say "not empty": <<bed_offbed>>, the plate's own speckle, <<lamp>>'s glare and reflections, the toolhead itself, a thin flat residue line near the front edge.

Many parts here are black on this dark plate. A black part is a region with no speckle, straight edges and thin bright highlights along its top edges, sometimes visible only from the low camera. If you cannot tell, say so with low confidence rather than guessing: an unsure answer never blocks anything, only a confident "not empty" does.

Answer the fields in order: observations (one short line per picture, by its label), visibility ("good", "partial" or "poor"), empty (true or false), confidence (0 to 1: how sure you are of your empty answer), what (when not empty: where on the plate and what it looks like, a short plain phrase; otherwise an empty string)."""


def bed_prompt_for(model) -> str:
    """The bed check's instructions for this printer model."""
    return _fill(_BED_PROMPT_TEMPLATE, model)


BED_PROMPT = bed_prompt_for(printers.A1)

BED_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["observations", "visibility", "empty", "confidence", "what"],
    "properties": {
        "observations": {"type": "string"},
        "visibility": {"type": "string", "enum": ["good", "partial", "poor"]},
        "empty": {"type": "boolean"},
        "confidence": {"type": "number"},
        "what": {"type": "string"},
    },
}


@dataclass
class BedVerdict:
    empty: bool
    confidence: float
    what: str = ""


def _json_object(text: str) -> dict:
    text = (text or "").strip()
    first, last = text.find("{"), text.rfind("}")
    if first < 0 or last < first:
        raise ValueError(f"The judge's answer isn't JSON: {text[:80]!r}")
    try:
        data = json.loads(text[first:last + 1])
    except ValueError as e:
        raise ValueError(f"The judge's answer isn't valid JSON: {e}") from None
    if not isinstance(data, dict):
        raise ValueError("The judge's answer isn't an object.")
    return data


def with_timeout(fn, arg, seconds: float):
    """`fn(arg)`, or None if it takes longer than `seconds` or raises: used for the bed check, which is
    advice and must never hang or break a start. A call still running is left to finish in its thread."""
    box: list = []

    def run():
        try:
            box.append(fn(arg))
        except Exception:
            pass
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    return box[0] if box else None


def _confidence(raw) -> float:
    """A real, finite number from 0 to 1 (rounding noise up to 1.05 is clamped; anything larger is an
    answer on some other scale, such as 30 for "30%", and is refused); never NaN, a bool or text."""
    try:
        value = float(raw) if not isinstance(raw, bool) else float("nan")
    except (TypeError, ValueError):
        value = float("nan")
    if not math.isfinite(value) or value > 1.05 or value < -0.05:
        raise ValueError("The judge's confidence isn't a number from 0 to 1.")
    return max(0.0, min(1.0, value))


def parse_bed(text: str) -> BedVerdict:
    """The judge's answer about the bed. ValueError for anything unusable: an answer that can't be
    read must never decide anything."""
    data = _json_object(text)
    if not isinstance(data.get("empty"), bool) or "confidence" not in data or not isinstance(data.get("what"), str):
        raise ValueError("The judge's bed answer is missing or has the wrong kind of value.")
    return BedVerdict(data["empty"], _confidence(data["confidence"]), data["what"].strip()[:200])


ANSWER_FIELDS = ("verdict", "confidence", "reason")


def parse_verdict(text: str) -> Verdict:
    """The judge's JSON answer as a Verdict. Tolerates a code fence or a sentence around the
    JSON (small models do that) but nothing else: a missing or invalid verdict, confidence or
    reason raises ValueError, so an unusable answer is logged as an error and counts as no
    opinion, never as a verdict. A made-up failure mode becomes "other"."""
    text = (text or "").strip()
    first, last = text.find("{"), text.rfind("}")
    if first < 0 or last < first:
        raise ValueError(f"The judge's answer isn't JSON: {text[:80]!r}")
    try:
        data = json.loads(text[first:last + 1])
    except ValueError as e:
        raise ValueError(f"The judge's answer isn't valid JSON: {e}") from None
    if not isinstance(data, dict) or any(k not in data for k in ANSWER_FIELDS):
        raise ValueError("The judge's answer is missing its verdict, confidence or reason.")
    if data["verdict"] not in SCHEMA["properties"]["verdict"]["enum"]:
        raise ValueError(f"The judge's verdict {data['verdict']!r} is not ok, watch or failed.")
    if not isinstance(data["reason"], str):
        raise ValueError("The judge's reason isn't text.")
    raw = data["confidence"]
    try:
        confidence = float(raw) if not isinstance(raw, bool) else float("nan")
    except (TypeError, ValueError):
        confidence = float("nan")
    if not math.isfinite(confidence):       # NaN, infinity, true, "high": never read as full confidence
        raise ValueError("The judge's confidence isn't a number.")
    confidence = max(0.0, min(1.0, confidence))
    mode = data.get("failure_mode")
    if mode not in SCHEMA["properties"]["failure_mode"]["enum"]:
        mode = "other" if mode else None
    seen = data.get("seen_in")
    return Verdict(data["verdict"], confidence, data["reason"], failure_mode=mode,
                   seen_in=[str(x) for x in seen] if isinstance(seen, list) else [],
                   visibility=data.get("visibility"), observations=str(data.get("observations") or ""),
                   check_next=str(data.get("check_next") or ""))


class ClaudeJudge:
    def __init__(self, api_key: str, model: str = "claude-opus-5-5", effort: str = "medium", client=None,
                 printer_model=printers.A1):
        if client is None:
            import anthropic
            client = anthropic.Anthropic(api_key=api_key, timeout=120.0)
        self.client, self.model, self.effort = client, model, effort
        self.printer_model = printer_model       # which printer's prompts to use (printers.py), not the Claude model

    def look(self, frames: dict, status: dict, detector_score: float | None, job=None,
             focus: str | None = None, expected: bytes | None = None) -> Verdict | None:
        """One judgement from the current pictures (see build_content for the arguments). None
        means "no opinion" (refused, cut off); an unusable answer raises ValueError."""
        content = build_content(frames, status, detector_score, job, focus, expected, self.printer_model)
        response = self.client.beta.messages.create(
            model=self.model, max_tokens=3000, system=prompt_for(self.printer_model),
            messages=[{"role": "user", "content": content}],
            output_config={"effort": self.effort, "format": {"type": "json_schema", "schema": SCHEMA}},
            # If the model declines, let the API retry on its default fallback model.
            betas=["server-side-fallback-2026-07-01"], fallbacks="default",
        )
        if response.stop_reason != "end_turn":
            return None
        text = next((b.text for b in response.content if b.type == "text"), None)
        return None if text is None else parse_verdict(text)

    def check_bed(self, frames: dict) -> BedVerdict | None:
        """Is the build plate empty? `frames` is {camera name: jpeg}. None means no opinion."""
        content = []
        for name in sorted(frames, key=lambda n: (not n.startswith("printer"), n)):
            content.append({"type": "text", "text": label(name)})
            content.append(_image(frames[name], "image/jpeg"))
        content.append({"type": "text", "text": "Is the build plate empty and ready for a new print?"})
        client = self.client
        if hasattr(client, "with_options"):        # its own short limit, and no retries
            client = client.with_options(timeout=BED_JUDGE_SECONDS, max_retries=0)
        response = client.beta.messages.create(
            model=self.model, max_tokens=1500, system=bed_prompt_for(self.printer_model),
            messages=[{"role": "user", "content": content}],
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": BED_SCHEMA}},
            betas=["server-side-fallback-2026-07-01"], fallbacks="default",
        )
        if response.stop_reason != "end_turn":
            return None
        text = next((b.text for b in response.content if b.type == "text"), None)
        return None if text is None else parse_bed(text)


def print_minutes(job, status: dict) -> float | None:
    """How long the whole print takes, in minutes: the slicer's estimate from the job file if it
    has one, else worked out from the printer's minutes left and percent done. None when neither
    says (past 90% the printer's numbers are too coarse to scale up)."""
    minutes = getattr(job, "minutes", None)
    if minutes:
        return float(minutes)
    left, done = status.get("minutes_remaining"), status.get("progress_percent")
    if not isinstance(left, (int, float)) or not isinstance(done, (int, float)) or not 0 <= done <= 90:
        return None
    return left / (1 - done / 100)


@dataclass
class Schedule:
    """When Claude looks on its own. The detector is the main watch (free, every few seconds, and
    it makes Claude look at once when it gets suspicious); these scheduled looks are the backup
    for what it can't see: a detached part, an empty bed, a layer shift, a blob. All in seconds,
    from the watch_* settings in config.toml."""
    per_print: float = 8        # about this many scheduled looks per print...
    lo: float = 180             # ...but no closer than this
    hi: float = 900             # ...and no further apart than this
    fallback: float = 600       # when the print's length is unknown
    early: float = 90           # during the first layers, where adhesion fails
    early_layers: int = 10
    blind_hi: float = 300       # at most this far apart while the detector is off or silent


def check_interval(total_minutes, layer, minutes_watched, schedule: Schedule, blind: bool = False) -> tuple:
    """(seconds until the next scheduled Claude look, why): the print's length / per_print,
    clamped to [lo, hi]; `early` during the first layers (by time when the layer isn't reported);
    `fallback` when the length is unknown; never further apart than blind_hi while the detector
    can't watch. Confirming and detector-triggered looks don't wait for this."""
    s = schedule
    if (layer is not None and layer <= s.early_layers) or (layer is None and minutes_watched < EARLY_MINUTES):
        return s.early, "first layers"
    if total_minutes is None:
        seconds, why = s.fallback, "print length unknown"
    else:
        seconds, why = max(s.lo, min(s.hi, total_minutes * 60 / s.per_print)), f"print about {total_minutes:.0f} min"
    if blind and seconds > s.blind_hi:
        return s.blind_hi, why + "; closer, the detector is off or not answering"
    return seconds, why


def _image(data: bytes, media_type: str) -> dict:
    return {"type": "image", "source": {"type": "base64", "media_type": media_type,
                                        "data": base64.standard_b64encode(data).decode()}}


def _status_line(s: dict) -> str:
    """The printer's status as a sentence; clauses with no value are left out."""
    parts = []
    if s.get("file"):
        parts.append(f'printing "{s["file"]}"')
    if s.get("layer") is not None:
        parts.append(f"layer {s['layer']}" + (f" of {s['total_layers']}" if s.get("total_layers") else ""))
    text = ", ".join(parts)
    if s.get("progress_percent") is not None:
        text += f" ({s['progress_percent']}% done)"
    if s.get("minutes_remaining") is not None:
        text += f", about {s['minutes_remaining']} minutes left"
    temps = [f"{n} {s[k]:g} C" for n, k in (("Nozzle", "nozzle_temp"), ("bed", "bed_temp"))
             if isinstance(s.get(k), (int, float))]
    return "PRINTER STATUS right now: " + (text or "printing") + "." + (f" {', '.join(temps)}." if temps else "")


class Watcher:
    """Call `tick()` every few seconds. Everything it needs is passed in, so it can be tested
    with fakes: `frames()` returns {camera name: jpeg}, `detector()` a score or None,
    `judge(frames, status, score, job)` a Verdict or None, `notify(text)` tells the owner,
    `job(state)` what the sliced file says is being printed (or None). `judge` may also take
`focus="first_layer"`, passed only for the dedicated look when layer 1 is done, and
`expected=<png>`, the slicer's toolpath up to the current layer, passed only when `expected(state)`
gives one. With a `schedule`, scheduled
looks scale with the print's length (check_interval); without one, they come every
`claude_seconds`.
Besides `snapshot_state`
    and `pause`, the printer gives `entered_since(n)`: its record of entering PAUSE, FINISH or
    FAILED (bambu.Printer.entered_since), which catches states that came and went between ticks."""

    def __init__(self, printer, frames, summarize, detector=None, judge=None, notify=lambda text: None,
                 claude_seconds: float = 300, now=time.time, job=lambda state: None,
                 schedule: Schedule | None = None, record=None, model: str = "", expected=None):
        self.printer, self.frames, self.summarize = printer, frames, summarize
        self.detector, self.judge, self.notify = detector, judge, notify
        self.claude_seconds, self.now, self.job = claude_seconds, now, job
        self.schedule = schedule
        self.record, self.model = record, model     # record(look dict): the verdict database
        self.expected = expected        # expected(state) -> PNG of the toolpath so far, or None
        self._last_sample = None        # when the detector last gave a reading
        self.check_seconds, self._check_why = claude_seconds, ""   # the interval now in use
        self.enabled = True
        self.last_tick = None           # when tick() last began: the heartbeat health.py watches
        self._thread = None
        self._every = 10.0
        self._loop_lock = threading.Lock()
        self._look_requested = False
        self.events: deque = deque(maxlen=50)
        self.score: float | None = None
        self.last_verdict: Verdict | None = None
        self.last_look = 0.0
        self._seen = None               # how far the printer's record of entries was read (None: not yet)
        self._last_state = None         # gcode_state at the last tick (None: no tick yet)
        self._running_reasons = None    # the printer's error and alerts when it started or resumed
        self._pause_told = False
        self._reset()

    def _reset(self) -> None:
        self.score, self._high, self._strike = None, 0, None
        self._next_look, self._last_early, self._paused_by_us = 0.0, 0.0, False
        self._paused_at, self._saw_our_pause, self._pause_mark = 0.0, False, 0
        self._pause_unanswered = False  # our pause went out but its answer never came
        self._look_requested = False
        self._total = None              # the print's length in minutes, last time it could be told
        self._running_since = None      # when this watch of the print started
        self._trigger = "start"         # why the next look happens, for the verdict database
        self._focus = None              # "first_layer" for the next look, or None
        self._first_layer_done = False

    def log(self, kind: str, text: str) -> None:
        self.events.append({"time": int(self.now()), "kind": kind, "text": text})

    def status(self) -> dict:
        v = self.last_verdict
        return {"enabled": self.enabled, "detector": self.detector is not None,
                "claude": self.judge is not None,
                "detector_score": None if self.score is None else round(self.score, 2),
                "last_look": int(self.last_look) or None,
                "last_verdict": None if v is None else {"verdict": v.verdict, "confidence": v.confidence,
                                                        "reason": v.reason},
                "check_seconds": int(self.check_seconds),
                "checking": f"every {round(self.check_seconds / 60, 1):g} min"
                            + (f" ({self._check_why})" if self._check_why else ""),
                "paused_by_watcher": self._paused_by_us, "events": list(self.events)[-10:]}

    def request_look(self) -> bool:
        """Make the next tick look now ("Check now"). It is an ordinary look: the same pictures and
        judge, and one failed verdict is still only a strike. False when there is nothing to check:
        no print running, no judge, the watcher switched off, or a confirming look already pending."""
        if self.judge is None or not self.enabled or self._last_state != "RUNNING" or self._strike is not None:
            return False                      # (a pending confirming look keeps its own 30 s gap)
        self._look_requested = True           # taken by the loop's next tick: nothing is changed behind its back
        return True

    def heartbeat(self) -> dict:
        """Whether the loop thread is alive and how long ago it last ticked (None: never)."""
        alive = self._thread is not None and self._thread.is_alive()
        return {"alive": alive, "age": None if self.last_tick is None else self.now() - self.last_tick}

    def tick(self) -> None:
        self.last_tick = self.now()
        try:
            state = self.printer.snapshot_state()
        except PrinterError:
            return
        gcode_state = state.get("gcode_state")
        entries = self._new_entries()
        # The record shows a pause even if it came and went between two ticks.
        if self._paused_by_us and (gcode_state == "PAUSE" or any(
                e["state"] == "PAUSE" and e["n"] > self._pause_mark for e in entries)):
            self._saw_our_pause = True
            if self._pause_unanswered:
                self._pause_unanswered = False
                text = "Your print is paused now: the printer took my pause, though its answer was lost."
                self.log("paused", text)
                self.notify(text)
        self._tell_owner(state, entries)
        if gcode_state != "RUNNING":
            # Idle, finished, preparing or paused (by us or by the owner): nothing to judge, and
            # the next print starts from a clean slate.
            if gcode_state in ("IDLE", "FINISH", "FAILED"):
                self._reset()
            elif not self._paused_by_us:
                self._strike = None       # an owner pause or a preparing printer: a later failed look is a first strike
            return
        now = self.now()
        if self._running_since is None:
            self._running_since = now
        if self._paused_by_us:
            if self._pause_unanswered and not self._saw_our_pause and now - self._paused_at < PAUSE_GRACE:
                return                    # the A1 can take a while to show a pause: keep watching for it
            if self._pause_unanswered and not self._saw_our_pause:
                # No answer, and no pause seen by the next tick: it never arrived. The strike
                # stands, so the next failed look (soon) pauses again.
                self._paused_by_us = self._pause_unanswered = False
                self._next_look, self._trigger = now + CONFIRM_SECONDS, "confirm"
                text = ("My pause got no answer and your print is still running (I haven't seen it pause), "
                        "so I'll look again shortly and pause it if it still looks failed.")
                self.log("error", text)
                self.notify(text)
                return
            # Printing again after our pause. Just after it, the reports may not show the pause yet.
            if not self._saw_our_pause and now - self._paused_at < PAUSE_GRACE:
                return
            self._watch_again(now)
        if not self.enabled:
            self._strike = None
            return
        if self._look_requested:
            self._look_requested = False
            if self._strike is None:
                self._trigger, self._next_look = "manual", 0.0
        self._sample_detector(now)
        self._first_layer(now, state)
        if self.judge is not None and now >= self._next_look:
            self._look(now, state)
        elif self.judge is None and self._high >= FAIL_SAMPLES:
            self._pause(f"The failure detector has stayed at {self.score:.2f} "
                        f"(strong is {FAIL}) and Claude checks are not set up.")

    def _first_layer(self, now: float, state: dict) -> None:
        """Once layer 1 is down (the printer is on layer 2 or 3), one dedicated close look at
        whether it stuck: most failed prints fail there, and the sooner the cheaper."""
        if self._first_layer_done or self.judge is None:
            return
        try:
            layer = self.summarize(state).get("layer")
        except Exception:
            return
        if not isinstance(layer, int) or layer < 2:
            return
        self._first_layer_done = True
        if layer <= FIRST_LAYER_LAST:
            self._focus = "first_layer"
            if self._strike is None:      # a pending confirming look keeps its 30 s gap (and asks the same question)
                self._trigger, self._next_look = "first-layer", now

    def _sample_detector(self, now: float) -> None:
        if self.detector is None:
            return
        sample = self.detector()
        if sample is None:
            return
        self._last_sample = now
        # Cap each sample: the raw sum has no upper limit, and one huge reading would otherwise
        # keep the smoothed score "high" for a minute after a two-frame blip.
        sample = max(0.0, min(1.0, sample))
        self.score = sample if self.score is None else SMOOTHING * sample + (1 - SMOOTHING) * self.score
        self._high = self._high + 1 if self.score >= FAIL else 0
        if self.score >= SUSPECT and now - self._last_early >= EARLY_LOOK_GAP and self._strike is None:
            self._last_early = now
            if now < self._next_look:
                self._trigger = "detector"
            self._next_look = min(self._next_look, now)  # have Claude look right away

    def _look(self, now: float, state: dict) -> None:
        self.last_look = now
        trigger, self._trigger = self._trigger, "scheduled"
        focus, self._focus = self._focus, None
        verdict, frames, job, error = None, {}, None, None
        try:
            frames = self.frames()
            if frames:
                try:
                    job = self.job(state)
                except Exception:  # knowing the job is a help, never a requirement
                    job = None
                extra = {"focus": focus} if focus else {}
                png = self._expected_picture(state) if job is not None else None
                if png:
                    extra["expected"] = png
                verdict = self.judge(frames, self.summarize(state), self.score, job, **extra)
        except Exception as e:  # camera down, API down, bad reply: never let it stop the watcher
            error = str(e)
            self.log("error", f"The check failed: {e}")
        self.check_seconds, self._check_why = self._interval(now, state, job)
        self._next_look = now + self.check_seconds
        if self._check_why == "first layers":
            self._trigger = "early"
        if frames:
            self._record(now, trigger, frames, state, verdict, error)
        if verdict is None:
            if self._strike is not None:      # the confirming look got no opinion: ask again soon, not on the full schedule
                self._next_look, self._trigger = now + CONFIRM_SECONDS, "confirm"
            # No opinion. The detector alone may still pause, but only when it is sustained.
            if self._high >= FAIL_SAMPLES:
                self._pause(f"The failure detector has stayed at {self.score:.2f} "
                            f"(strong is {FAIL}) and Claude could not be reached to confirm.")
            return
        self.last_verdict = verdict
        mode = verdict.failure_mode if verdict.failure_mode not in (None, "none") else None
        self.log(verdict.verdict, f"{mode.replace('_', ' ').capitalize()}: {verdict.reason}" if mode else verdict.reason)
        if counts_as_strike(verdict, frames):
            if self._strike is not None:
                self._pause(f"Claude saw a failed print twice in a row: {verdict.reason}")
            else:
                self._strike = now
                self._next_look = now + CONFIRM_SECONDS  # look again soon, on fresh pictures
                self._trigger, self._focus = "confirm", focus
        else:
            self._strike = None

    def _expected_picture(self, state: dict):
        """The slicer's toolpath so far as a PNG, or None. A help, never a requirement."""
        if self.expected is None:
            return None
        try:
            return self.expected(state)
        except Exception:
            return None

    def _record(self, now: float, trigger: str, frames: dict, state: dict, verdict, error) -> None:
        """Hand the look to the verdict database. Its failure is logged, never allowed to stop
        the watcher."""
        if self.record is None:
            return
        try:
            self.record({"time": now, "trigger": trigger, "frames": frames, "status": self.summarize(state),
                         "detector_score": None if self.score is None else round(self.score, 3),
                         "verdict": verdict, "error": error, "model": self.model,
                         "prompt_version": prompt_version(getattr(self.printer, "model", printers.A1))})
        except Exception as e:
            self.log("error", f"Couldn't record the look: {e}")

    def _interval(self, now: float, state: dict, job) -> tuple:
        """The interval to the next scheduled look and why (see check_interval)."""
        if self.schedule is None:
            return self.claude_seconds, ""
        try:
            status = self.summarize(state)
            total, layer = print_minutes(job, status), status.get("layer")
        except Exception:  # a bad report must not stop the looks
            total, layer = None, None
        if total is not None:
            self._total = total     # kept: near the end the printer's numbers can't tell it
        watched = (now - self._running_since) / 60 if self._running_since is not None else 0.0
        blind = self.detector is None or self._last_sample is None or now - self._last_sample > DETECTOR_SILENT
        return check_interval(self._total, layer, watched, self.schedule, blind)

    def _pause(self, why: str) -> None:
        try:
            self.printer.pause()
        except NoAnswer:
            # Sent, but the answer was lost: it may well have paused. The next tick looks.
            self._mark_paused()
            self._pause_unanswered = True
            text = (f"Your print looks like it failed, so I asked the printer to pause it, but its answer "
                    f"never came: the pause is not confirmed yet. {why} I'll check on the next look.")
            self.log("paused", text)
            self.notify(text)
            return
        except PrinterError as e:
            self.log("error", f"Tried to pause but the printer refused: {e}")
            self.notify(f"Your print looks like it failed, but I could NOT pause it ({e}). {why}")
            self._next_look, self._trigger = self.now() + CONFIRM_SECONDS, "confirm"
            return
        self._mark_paused()
        self.log("paused", why)
        self.notify(f"I paused your print. {why} Check the camera, then resume or stop it.")

    def _mark_paused(self) -> None:
        self._paused_by_us, self._paused_at, self._saw_our_pause = True, self.now(), False
        self._pause_mark = self._seen or 0

    def _watch_again(self, now: float) -> None:
        """After our pause: the owner resumed (their call), or no pause was ever seen. Either way,
        start over and watch the rest of the print, next looking on the usual schedule."""
        resumed, total = self._saw_our_pause, self._total
        self._reset()
        self._total, self._running_since, self._trigger = total, now, "scheduled"
        self._next_look = now + self.check_seconds
        if resumed:
            self.log("resumed", "The print was resumed after my pause; watching the rest of it.")
        else:
            # Not "it was not paused": the record can miss it too (a reconnect, say)
            text = ("Pause not confirmed: the printer answered my pause, but I never saw it paused and it "
                    "is printing now. Watching it again.")
            self.log("error", text)
            self.notify(text)

    def _new_entries(self) -> list:
        """The printer's entries into PAUSE, FINISH or FAILED since the last tick. The first tick
        only notes where the record stands: what happened before the watcher started isn't news."""
        entries = self.printer.entered_since(self._seen or 0)
        first = self._seen is None
        self._seen = max([self._seen or 0, *(e["n"] for e in entries)])
        return [] if first else entries

    @staticmethod
    def _reasons(summary: dict) -> list:
        return ([f"printer code {summary['print_error_code']}"] if summary.get("print_error_code") else []) \
            + ([f"alerts {', '.join(summary['alerts'])}"] if summary.get("alerts") else [])

    def _tell_owner(self, state: dict, entries: list) -> None:
        """Tell the owner when the printer pauses by itself and when a print ends. A pause is the
        printer's own only if an error or alert appeared or changed since it was last seen RUNNING;
        others (from the screen, the app, a planned one, ours) aren't news."""
        gcode_state = state.get("gcode_state")
        before, self._last_state = self._last_state, gcode_state
        s = self.summarize(state)
        reasons = self._reasons(s)
        if gcode_state == "RUNNING" and before != "RUNNING":
            # What was there when it started or resumed. Not taken on every RUNNING tick: the
            # error's report can come a tick before the pause's.
            self._running_reasons = reasons
        if gcode_state != "PAUSE":
            self._pause_told = False
        elif before is None:
            self._pause_told = True         # paused before the watcher started: not news
        elif reasons and reasons != self._running_reasons and not self._paused_by_us and not self._pause_told:
            self._pause_told = True
            job = f"your print {s['file']}" if s.get("file") else "your print"
            text = f"The printer paused {job} by itself ({'; '.join(reasons)}). Check it, then resume or stop it."
            self.log("printer-paused", text)
            self.notify(text)
        # Every end the printer recorded, including one that came and went between two ticks
        for e in entries:
            if e["state"] not in ("FINISH", "FAILED"):
                continue
            job = f"Your print {e['job']}" if e.get("job") else "Your print"
            if e["state"] == "FINISH":
                kind, text = "finished", f"{job} has finished."
            else:
                why = self._reasons({"print_error_code": st.error_code(e.get("print_error") or 0),
                                     "alerts": e.get("alerts")})
                if not why and gcode_state == "FAILED" and s.get("file") == e.get("job"):
                    why = reasons           # its error may have come in a report just after
                why = "; ".join(why) or "no printer error code, so it was probably cancelled"
                kind, text = "failed", f"{job} stopped before it finished ({why})."
            self.log(kind, text)
            self.notify(text)

    def run_forever(self, every: float = 10.0) -> None:
        self._every = every
        self._start_loop(every)

    def _start_loop(self, every: float) -> None:
        """Start the loop thread unless one is already alive: two loops would double every look,
        pause and alert."""
        def loop():
            while True:
                try:
                    self.tick()
                except Exception as e:
                    self.log("error", f"Watcher error: {e}")
                time.sleep(every)
        with self._loop_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=loop, daemon=True)
            self._thread.start()

    def restart(self) -> None:
        """Start the loop again if its thread has died; a live one is left alone."""
        if self._thread is None or not self._thread.is_alive():
            self._start_loop(self._every)
