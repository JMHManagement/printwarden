"""Which filament goes in which slot: the AMS mapping rules. Pure (no network, no files beyond the sliced 3MF's
slice_info.config), so every rule is tested directly.

A sliced file says which filaments a plate uses (type, colour, grams). The printer says what is in each AMS slot and
on the external spool. `choose` pairs them, either as the owner says (`slots`) or by itself when it can do so
without guessing, and refuses with the candidates listed when it can't: a print that starts on the wrong filament
wastes a plate, so an unclear choice is the owner's to make.

Slot names are what the printer's screen shows: A1..D4 (unit letter, slot 1-4) and Ext for the external spool.
The number Bambu puts on the wire for an AMS slot is unit*4 + slot (0-15), the same one `tray_now` uses.
"""
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field

from . import state as st

EXT = "Ext"
LABEL = re.compile(r"[A-D][1-4]")
LOW_PERCENT = 10        # a spool with less than this left is worth a mention before a print
UNUSED = -1             # ams_mapping for a project filament the plate doesn't use (and for the external spool)
UNSET = 255             # ams_mapping2's ams_id and slot_id for the same


@dataclass(frozen=True)
class Filament:
    """A filament a plate prints with. `index` counts from 0 and is the filament's place in the project's list
    (slice_info's id minus 1): it is what ams_mapping is indexed by."""
    index: int
    type: str
    color: str | None = None        # "#RRGGBB"
    grams: float | None = None

    @property
    def label(self) -> str:
        """"Filament 1 (PLA #FF0000)": how the messages name it. People count from 1."""
        return f"Filament {self.index + 1} ({' '.join(x for x in (self.type, self.color) if x)})"


@dataclass
class Plan:
    """The answer of `choose`. When ok, `assignments` pairs each used filament with its slot; `use_ams` and
    `ams_mapping` are what start_print sends (an external-spool plan keeps today's False and ""). When not ok,
    `problems` say why and what to do, and `candidates` (project filament index -> slots that would fit) say what
    the owner can pick from."""
    ok: bool = False
    use_ams: bool = False
    ams_mapping: list | str = ""
    assignments: list = field(default_factory=list)       # [(Filament, "A2" | "Ext")]
    problems: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    candidates: dict = field(default_factory=dict)
    filaments: list = field(default_factory=list)         # the filaments the plate uses, in project order

    @property
    def slots(self) -> list[str]:
        """The slot of each used filament, in filament order."""
        return [slot for _, slot in self.assignments]

    @property
    def ams_mapping2(self) -> list[dict]:
        """The same mapping as {"ams_id", "slot_id"} pairs, the form newer Bambu firmware reads (Bambu Studio sends it
        beside ams_mapping). [] when nothing is mapped to the AMS."""
        return mapping2(self.ams_mapping) if isinstance(self.ams_mapping, list) else []


def mapping2(ams_mapping: list) -> list[dict]:
    """ams_mapping as ams_mapping2: tray n -> {"ams_id": n // 4, "slot_id": n % 4}; -1 -> 255 and 255 (Bambu Studio's
    SelectMachine.cpp get_ams_mapping_result, the "unset" pair)."""
    return [{"ams_id": UNSET, "slot_id": UNSET} if n < 0 else {"ams_id": n // 4, "slot_id": n % 4} for n in ams_mapping]


def color_of(value) -> str | None:
    """"#RRGGBB" from "#rrggbb" or "#RRGGBBAA"; None for anything else."""
    text = str(value or "").strip()
    found = re.fullmatch(r"#?([0-9A-Fa-f]{6})(?:[0-9A-Fa-f]{2})?", text)
    return f"#{found.group(1).upper()}" if found else None


def plate_filaments(z_or_path, plate: int = 1) -> list[Filament]:
    """The filaments plate `plate` prints with, from Metadata/slice_info.config, in project order. [] when the file
    doesn't say. `z_or_path` is an open ZipFile or a path."""
    if isinstance(z_or_path, zipfile.ZipFile):
        return _read(z_or_path, plate)
    try:
        with zipfile.ZipFile(z_or_path) as z:
            return _read(z, plate)
    except (OSError, zipfile.BadZipFile):
        return []


def _read(z: zipfile.ZipFile, plate: int) -> list[Filament]:
    try:
        root = ET.fromstring(z.read("Metadata/slice_info.config"))
    except (KeyError, ET.ParseError):
        return []
    found = []
    for p in root.findall("plate"):
        meta = {m.get("key"): m.get("value") for m in p.findall("metadata")}
        if meta.get("index", str(plate)) != str(plate):
            continue
        for f in p.findall("filament"):
            number = (f.get("id") or "")
            if not number.isdigit() or int(number) < 1:
                continue            # ids count from 1; anything else names no filament
            try:
                grams = float(f.get("used_g"))
            except (TypeError, ValueError):
                grams = None
            found.append(Filament(int(number) - 1, (f.get("type") or "").strip(), color_of(f.get("color")), grams))
        break
    return sorted(found, key=lambda f: f.index)


# ---------- the external spool, as today ----------

def external_problems(kind: str, spool: dict | None) -> list[str]:
    """Why a file sliced for `kind` can't print from the external spool `spool` (state.spool()): nothing set, or
    another type. The wording is what start_print has always said."""
    if spool is None:
        return ["The printer doesn't say what filament is on the external spool, so the file "
                "can't be checked against it. Set the spool's filament on the printer's screen "
                "or in Bambu Handy, then try again."]
    if spool["type"].upper() != kind.upper():
        return [f"It was sliced for {kind}, but the external spool is set to {spool['type']}."]
    return []


def too_many_for_external(count: int) -> str:
    return (f"It prints with {count} filaments, but only the one on the external spool is used "
            "(an AMS isn't supported).")


# ---------- choosing ----------

def normalise(label) -> str | None:
    """A slot name as the rules know it ("a2" -> "A2", "ext" -> "Ext"); None if it isn't one."""
    text = str(label or "").strip()
    if text.lower() == "ext":
        return EXT
    return text.upper() if LABEL.fullmatch(text.upper()) else None


def _order(label: str) -> int:
    return 99 if label == EXT else (ord(label[0]) - 65) * 4 + int(label[1]) - 1


def tray_number(label: str) -> int:
    """The number Bambu uses for an AMS slot: unit*4 + slot, so A1 is 0, A4 is 3, B1 is 4."""
    return _order(label)


def choose(used: list[Filament], state: dict, model, slots: list[str] | None = None,
           project_count: int | None = None) -> Plan:
    """Pair every filament a plate uses with a slot. `slots` (one per used filament, in filament order) is the
    owner's choice; without it the pairing is made only where it can't be wrong:
      - a slot holding the same type and exactly the same colour wins (the first in A1..D4 order, then the
        external spool: identical spools are interchangeable);
      - otherwise a single slot holding the type is taken, with a note that the colour differs;
      - several candidates, or none, refuse (the candidates are listed), and so do two filaments of different
        type or colour that would share one slot.
    The external spool is a candidate only for a plate with one filament, and never mixed with AMS slots.
    A model without an AMS, or one reporting none, can print from the external spool only.
    `project_count` is the number of filaments in the project, so ams_mapping is as long as Bambu Studio's."""
    used = sorted(used, key=lambda f: f.index)
    plan = Plan(filaments=used)
    if not used:
        plan.problems.append("It doesn't say which filament it prints with.")
        return plan
    for f in used:
        if not f.type:
            plan.problems.append(f"{f.label} doesn't say what type of filament it is.")
    if plan.problems:
        return plan
    machine = {s["slot"]: s for s in st.ams_slots(state)} if getattr(model, "ams", False) and st.has_ams(state) else {}
    spool = st.spool(state)
    if slots is not None:
        _explicit(plan, used, machine, spool, [normalise(s) if normalise(s) else str(s) for s in slots], model)
    elif not machine:
        _external_only(plan, used, spool)
    else:
        _auto(plan, used, machine, spool)
    if plan.problems:
        plan.ok, plan.use_ams, plan.ams_mapping, plan.assignments = False, False, "", []
        return plan
    _finish(plan, machine, spool, project_count)
    return plan


def _external_only(plan: Plan, used: list, spool) -> None:
    if len(used) > 1:
        plan.problems.append(too_many_for_external(len(used)))
        return
    plan.problems += external_problems(used[0].type, spool)
    plan.assignments = [(used[0], EXT)]
    plan.candidates = {used[0].index: [EXT]}


def _explicit(plan: Plan, used: list, machine: dict, spool, labels: list, model) -> None:
    if len(labels) != len(used):
        plan.problems.append(f"The plate prints with {len(used)} filament{'s' if len(used) != 1 else ''} but "
                             f"{len(labels)} slot{'s were' if len(labels) != 1 else ' was'} given: name one slot for "
                             "each filament, in filament order.")
        return
    bad = [str(s) for s in labels if s != EXT and not LABEL.fullmatch(str(s))]
    if bad:
        plan.problems.append(f"{', '.join(repr(b) for b in bad)} isn't a slot name. Use A1 to D4 (the unit's letter "
                             "and the slot's number on the printer's screen), or Ext for the external spool.")
        return
    if EXT in labels and len(set(labels)) > 1:
        plan.problems.append("The external spool can't be mixed with AMS slots in one print: use slots from the "
                             "AMS only, or the external spool alone.")
        return
    if EXT in labels and len(used) > 1:
        plan.problems.append(too_many_for_external(len(used)))
        return
    for f, label in zip(used, labels):
        if label == EXT:
            plan.problems += external_problems(f.type, spool)
            plan.candidates[f.index] = [EXT]
            continue
        if not getattr(model, "ams", False):
            plan.problems.append(f"This printer has no AMS, so slot {label} can't be used. Use Ext, the external spool.")
            continue
        if not machine:
            plan.problems.append(f"The printer isn't reporting an AMS, so slot {label} can't be used. Check that the "
                                 "AMS is connected and on, or use Ext, the external spool.")
            continue
        slot = machine.get(label)
        if slot is None:
            plan.problems.append(f"The printer reports no AMS unit {label[0]}, so slot {label} can't be used.")
        elif slot["empty"]:
            plan.problems.append(f"Slot {label} is empty: {f.label} needs {f.type}. Load it, or pick another slot.")
        elif not slot["type"]:
            plan.problems.append(f"Slot {label} holds a spool whose type isn't set: set it on the printer's screen "
                                 f"(or with set_spool_on_printer), since {f.label} needs {f.type}.")
        elif slot["type"].upper() != f.type.upper():
            plan.problems.append(f"{f.label} is {f.type}, but slot {label} holds {slot['type']}.")
    if not plan.problems:
        plan.assignments = list(zip(used, labels))
        _share_check(plan)


def _auto(plan: Plan, used: list, machine: dict, spool) -> None:
    single = len(used) == 1
    chosen = []
    for f in used:
        fits = [s for s in sorted(machine.values(), key=lambda s: s["index"])
                if not s["empty"] and s["type"] and s["type"].upper() == f.type.upper()]
        options = [(s["slot"], s["color"]) for s in fits]
        if single and spool is not None and spool["type"].upper() == f.type.upper():
            options.append((EXT, spool["color"]))
        plan.candidates[f.index] = [label for label, _ in options]
        exact = [label for label, color in options if f.color and color == f.color]
        if exact:
            chosen.append(exact[0])
        elif len(options) == 1:
            chosen.append(options[0][0])
        elif not options:
            where = "in the AMS or on the external spool" if single else "in the AMS"
            plan.problems.append(
                f"{f.label} needs {f.type}, but no {f.type} is loaded {where}. Load it and set its type on the "
                "printer's screen, then try again.")
        else:
            plan.problems.append(
                f"{f.label} could go in {', '.join(plan.candidates[f.index])} and none matches its colour. Say which "
                "to use with slots: one slot per filament, in filament order.")
    if plan.problems:
        return
    plan.assignments = list(zip(used, chosen))
    _share_check(plan, auto=True)


def _share_check(plan: Plan, auto: bool = False) -> None:
    """Two filaments that differ in type or colour must not land on one slot: one spool can't be both."""
    seen: dict = {}
    for f, label in plan.assignments:
        other = seen.setdefault(label, f)
        if other is not f and (other.type.upper(), other.color) != (f.type.upper(), f.color):
            plan.problems.append(
                f"{other.label} and {f.label} would both use slot {label}, but they are different filaments."
                + (" Say which slot each should use with slots, one per filament in filament order." if auto else
                   " Pick a different slot for one of them."))


def _finish(plan: Plan, machine: dict, spool, project_count: int | None) -> None:
    labels = plan.slots
    for f, label in plan.assignments:
        slot = machine.get(label) or (spool if label == EXT else None)
        if slot is None:
            continue
        color, remain = slot["color"], slot.get("remain_percent")
        if f.color and color and f.color != color:
            plan.notes.append(f"{f.label} is {f.color} but slot {label} holds {color}: the print will come out in "
                              "the slot's colour.")
        elif f.color and not color:
            plan.notes.append(f"Slot {label} has no colour set, so its colour can't be checked against {f.color}.")
        if remain is not None and remain < LOW_PERCENT:
            plan.notes.append(f"Slot {label} is nearly empty ({remain}% left): {f.label} may run out.")
    if labels == [EXT]:
        plan.ok, plan.use_ams, plan.ams_mapping = True, False, ""      # today's external-spool print, unchanged
        return
    length = max(project_count or 0, max(f.index for f, _ in plan.assignments) + 1)
    mapping = [UNUSED] * length
    for f, label in plan.assignments:
        mapping[f.index] = tray_number(label)
    plan.ok, plan.use_ams, plan.ams_mapping = True, True, mapping
