# SPDX-FileCopyrightText: 2026 Maximilian Golser and Simon Dorrer
# SPDX-FileCopyrightText: 2025 LibreLane Contributors
# SPDX-License-Identifier: Apache-2.0
"""LibreLane output: pad ring part of config.yaml, pad_cfg.tcl, chip_top.sv and bondplan PINOUT.

The generated ``pad_cfg.tcl`` replaces LibreLane's ``PAD_CFG`` script: instead of spreading
the pads evenly it places every IO cell and the power cut cell of each power split exactly
where the planner shows it, and then fills, connects and bonds the ring like the original
script. ``chip_top.sv`` instantiates these cells with the same instance names as the PAD_*
lists, so both always match.
"""

import json
import os
import re
from collections import Counter, OrderedDict
from pathlib import Path

from .. import __version__
from ..model.constants import CORE_PORT_SUFFIX, POWER_FUNCTIONS, SIDE_NAMES
from ..model.parse import BUS_RE, verilog_ident as _ident
from ..model.pdk import get_package, get_pdk
from .files import text_bytes, write_all

SIGNAL_FUNCTIONS = ("in", "out", "tri", "inout", "analog")
# LibreLane pad rows: side → (list name, row name, lists bottom→top for vertical rows)
ROWS = {"B": ("PAD_SOUTH", "IO_SOUTH"), "R": ("PAD_EAST", "IO_EAST"),
        "T": ("PAD_NORTH", "IO_NORTH"), "L": ("PAD_WEST", "IO_WEST")}
ROW_ORDER = ("B", "R", "T", "L")
# core-side net suffix per pin role
NET_SUFFIX = {"in": "p2c", "out": "c2p", "oe": "c2p_en", "analog": "padres"}
CORE_PORT_DIR = {"in": "input", "out": "output", "oe": "output", "analog": "inout"}

class PadNames:
    """Instance, port and net names of all pads (shared by every generated file)."""

    def __init__(self, layout):
        self.inst = {}     # pin no → instance name
        self.port = {}     # pin no → (base, index or None) of the top-level *_PAD port
        self.label = {}    # pin no → die pad label (port or rail net), as the bondplan sees it
        self.cut = {}      # index in layout.splits → instance of its power cut cell
        self.notes = []
        doms, seen_doms = Counter(_ident(sp.domain) for sp in layout.splits if sp.master), Counter()
        for k, sp in enumerate(layout.splits):
            if sp.master:  # two splits may start one domain
                ident = _ident(sp.domain)
                self.cut[k] = f"powercut_{ident}" + (f"_{seen_doms[ident]}" if doms[ident] > 1 else "")
                seen_doms[ident] += 1
        used_ports, shapes = set(), set()  # shapes: (base, plain) of the ports so far
        counts = Counter(_ident(p.name) for p in layout.pins)
        seen = Counter()
        for p in layout.pins:
            if not p.cell:
                continue
            ident = _ident(p.name)
            k = seen[ident]
            seen[ident] += 1
            self.inst[p.no] = f"pad_{ident}" + (f"_{k}" if counts[ident] > 1 else "")
            if p.function in POWER_FUNCTIONS:
                self.label[p.no] = p.nets[p.function]
                continue
            m = BUS_RE.match(p.name)
            base, index = (_ident(m.group(1)), int(m.group(2))) if m else (ident, None)
            key = (base, index)
            n = 2
            # a duplicate signal, or a single signal and a bus of one name, which one port cannot be: keep it unique
            while key in used_ports or (key[0], index is not None) in shapes:
                key = (f"{base}_{n}", index)
                n += 1
            if key != (base, index):
                why = "duplicate signal" if (base, index) in used_ports else \
                    f"{base} is also a {'bus' if index is None else 'single signal'}"
                self.notes.append(f"pin {p.no} {p.name}: {why}, port renamed to {key[0]}_PAD")
            used_ports.add(key)
            shapes.add((key[0], index is None))
            self.port[p.no] = key
            self.label[p.no] = f"{key[0]}_PAD" + (f"[{key[1]}]" if key[1] is not None else "")


def _require_pdk(layout):
    pdk = get_pdk(layout.pdk)
    if pdk is None:
        raise ValueError("select a PDK first: the LibreLane output needs IO cells")
    return pdk


def _row_pins(layout, side):
    """Pins with an IO cell on one side in LibreLane list order (left→right, bottom→top)."""
    pins = [p for p in layout.pins_on(side) if p.cell]
    key = (lambda p: p.x) if side in "TB" else (lambda p: p.y)
    return sorted(pins, key=key)


def _ring_low(layout, rc):
    """Lower/left edge of a ring cell or a power split along its row, die coordinates (origin lower-left)."""
    start = layout.start(rc.side)
    return start + rc.a if rc.side in "TB" else layout.die_height - (start + rc.b)


def _row_entries(layout, side, names):
    """``(instance, comment)`` of the cells of one side in LibreLane list order."""
    entries = []
    for p in _row_pins(layout, side):
        dom = f", domain {p.domain}" if p.domain else ""
        entries.append((p.x if side in "TB" else p.y, names.inst[p.no], f"pin {p.no} {p.name} ({p.cell}{dom})"))
    for rc in layout.ring_cells:
        if rc.side == side:
            entries.append((_ring_low(layout, rc) + (rc.b - rc.a) / 2, rc.name, f"{rc.master}, not a pad"))
    for k, sp in enumerate(layout.splits):
        if sp.side == side and k in names.cut:
            entries.append((_ring_low(layout, sp) + (sp.b - sp.a) / 2, names.cut[k],
                            f"{sp.master}, power split {sp.domain}, cuts {' and '.join(sp.cuts)}"))
    return [(inst, note) for _, inst, note in sorted(entries)]


def _header(comment, layout, pdk, source):
    src = f" from {source}" if source else ""
    return [f"{comment} Generated by PREP-IC {__version__}{src}. Do not edit by hand,",
            f"{comment} change the pad ring in PREP-IC and export again. PDK: {pdk.name}."]


# ---------------------------------------------------------------- config.yaml

def _macro_connections(layout, macros, primary):
    """``PDN_MACRO_CONNECTIONS`` entries of the macros whose domain is not on the ``primary`` pair of supplies."""
    out = []
    for m in macros:
        if m.placeholder or m.domain not in layout.domains:  # a domain no split starts has no nets
            continue
        vdd, vss = layout.rail("vdd", m.domain), layout.rail("vss", m.domain)
        if (vdd, vss) == primary:
            continue
        pins = m.cache.pins if m.cache else []
        pwr = [q.name for q in pins if q.use == "POWER"] or ["VDD"]
        gnd = [q.name for q in pins if q.use == "GROUND"] or ["VSS"]
        out += [f"{CORE_INSTANCE}.{m.name} {vdd} {vss} {pwr[min(i, len(pwr) - 1)]} {gnd[min(i, len(gnd) - 1)]}"
                for i in range(max(len(pwr), len(gnd)))]  # each pin in one line, a line takes one of each
    return out


def config_yaml(layout, source="", macros=()):
    pdk = _require_pdk(layout)
    names = PadNames(layout)
    W, Hh, m = layout.die_width, layout.die_height, layout.ring_depth + pdk.core_margin
    out = _header("#", layout, pdk, source)
    out += ["# Pad ring part of the LibreLane config.yaml (flow: Chip). Copy it into your config",
            "# and keep pad_cfg.tcl next to it.", "",
            f"DIE_AREA: [0, 0, {W:g}, {Hh:g}]",
            f"CORE_AREA: [{m:g}, {m:g}, {W - m:g}, {Hh - m:g}]   # IO ring {layout.ring_depth:g} µm + "
            f"{pdk.core_margin:g} µm for the core power ring", "",
            "# Places the IO cells exactly as planned (instead of spreading them evenly)",
            "PAD_CFG: dir::pad_cfg.tcl", ""]
    for side in ROW_ORDER:
        var = ROWS[side][0]
        order = "left to right" if side in "TB" else "bottom to top"
        entries = _row_entries(layout, side, names)
        out.append(f"# {SIDE_NAMES[side]} side, {order}")
        if not entries:
            out += [f"{var}: []", ""]
            continue
        out.append(f"{var}: [")
        width = max(len(inst) for inst, _ in entries) + 3
        for i, (inst, note) in enumerate(entries):
            item = f'"{inst}"' + ("," if i < len(entries) - 1 else "")
            out.append(f"    {item:<{width}}  # {note}")
        out += ["]", ""]
    domains = layout.domains
    pairs = list(dict.fromkeys((n["vdd"], n["vss"]) for d in domains for n in layout.nets_of_domain(d)))
    pads = Counter((p.nets["vdd"], p.nets["vss"]) for p in layout.pins)
    pairs.sort(key=lambda pair: -pads[pair])  # the pair of the most pads first, mostly that of the logic
    if len(domains) > 1:
        out += ["# Power domains: " + ", ".join(domains) + ". Supply nets of the IO ring:",
                "#   " + ", ".join(sorted(layout.supply_nets()))]
    if len(pairs) == 1:
        out += ["# Core supply nets of the IO ring", f"VDD_NETS: [{pairs[0][0]}]", f"GND_NETS: [{pairs[0][1]}]",
                'VERILOG_POWER_DEFINE: "USE_POWER_PINS"', ""]
    else:  # LibreLane pairs the two lists by index and takes the first pair for the standard cells
        out += ["# Choose the core supplies in pairs, the first pair powers the standard cells, e.g.:",
                f"# VDD_NETS: [{', '.join(v for v, _ in pairs)}]", f"# GND_NETS: [{', '.join(g for _, g in pairs)}]"]
        connections = _macro_connections(layout, macros, pairs[0])
        if connections:
            out += ["# A macro on another pair needs a line of its own,"
                    " or LibreLane ties its supply pins to the first:",
                    "# PDN_MACRO_CONNECTIONS:"] + [f'# - "{c}"' for c in connections]
        out += ["# LibreLane's PDN gives each further VDD net a core ring of its own. Fit the rings into the",
                f"# {pdk.core_margin:g} µm core margin, or keep a domain off the rings with straps in pdn_cfg.tcl.",
                'VERILOG_POWER_DEFINE: "USE_POWER_PINS"', ""]
    used = {p.cell for p in layout.pins} | {rc.master for rc in layout.ring_cells} | {sp.master for sp in layout.splits}
    skip = sorted(m for m in pdk.ignore_disconnected if m in used)
    if skip:  # a comment: a key here would replace the user's own list (logos, ID cells)
        out += ["# LibreLane's disconnected pin check has to skip these IO cells. Add them to",
                "# IGNORE_DISCONNECTED_MODULES in your config.yaml:"] + [f"# - {m}" for m in skip] + [""]
    ips = {}
    for p in layout.pins:
        spec = pdk.spec(p.function, p.variant) if p.cell else {}
        if "ip" in spec:
            ips[spec["master"]] = spec["ip"]
    for master, ip in sorted(ips.items()):
        views = ip["dir"] + "/final"
        out += [f"# {master} is no cell of the PDK: it is {ip['dir']} of {ip['source']}.",
                "# pad_cfg.tcl places it. Add its views to config.yaml as the IP's README says, next to the IO library's:",
                f"# - PAD_LEFS: {views}/lef/{master}.lef",
                f"# - PAD_VERILOG_MODELS: {views}/vh/{master}.vh",
                f"# - EXTRA_GDS: {views}/gds/{master}.gds",
                f"# - LIB: {views}/lib/{master}.lib in every corner, not EXTRA_LIBS, where Yosys loses its power ports", ""]
    for n in names.notes:
        out.append(f"# Note: {n}")
    return "\n".join(out).rstrip() + "\n"


# ---------------------------------------------------------------- pad_cfg.tcl

def pad_cfg_tcl(layout, source=""):
    pdk = _require_pdk(layout)
    names = PadNames(layout)

    def low(p):  # lower/left edge of the IO cell along its row, die coordinates (origin lower-left)
        return ((p.x if p.side in "TB" else p.y) - pdk.bondpad_shift(p.function, p.variant)
                - pdk.width_of(p.function, p.variant) / 2)

    pads = [(ROWS[s][1], names.inst[p.no], low(p)) for s in ROW_ORDER for p in _row_pins(layout, s)]
    pads += [(ROWS[rc.side][1], rc.name, _ring_low(layout, rc)) for rc in layout.ring_cells]
    pads += [(ROWS[sp.side][1], names.cut[k], _ring_low(layout, sp))
             for k, sp in enumerate(layout.splits) if k in names.cut]
    # cells that carry their own bond pad: row, instance, pad pin, supply pins
    own = [(ROWS[s][1], names.inst[p.no], pdk.spec(p.function, p.variant)["pins"]["pad"],
            [q for f in ("iovdd", "iovss", "vdd", "vss") for q in pdk.power_pins_of(p.function, p.variant).get(f, [])])
           for s in ROW_ORDER for p in _row_pins(layout, s) if pdk.outward_of(p.function, p.variant)]
    out = _header("#", layout, pdk, source)
    out += [
        "#",
        "# LibreLane PAD_CFG script, based on LibreLane's scripts/openroad/common/pad_cfg.tcl",
        "# (Copyright 2025 LibreLane Contributors, Apache-2.0). Differences: the pads are placed at",
        "# the planned positions, each power split places the power cut cell of the PDK so that",
        "# connect_by_abutment creates separate rails for the supplies it cuts, and every pin that",
        "# PAD_PLACE_IO_TERMINALS lists for a master gets a terminal, not only the first.",
        "",
        "source $::env(SCRIPTS_DIR)/openroad/common/set_global_connections.tcl",
        "set_global_connections",
        "",
        'puts "\\[INFO\\] Generating padring (PREP-IC)…"',
        "",
        "set db [ord::get_db]",
        "set block [ord::get_db_block]",
        "",
        "make_io_sites \\",
        "    -horizontal_site $::env(PAD_SITE_NAME) \\",
        "    -vertical_site $::env(PAD_SITE_NAME) \\",
        "    -corner_site $::env(PAD_CORNER_SITE_NAME) \\",
        "    -offset $::env(PAD_EDGE_SPACING) \\",
        "    -rotation_horizontal $::env(PAD_ROTATION_HORIZONTAL) \\",
        "    -rotation_vertical $::env(PAD_ROTATION_VERTICAL) \\",
        "    -rotation_corner $::env(PAD_ROTATION_CORNER)",
        "",
        "# row, instance, lower/left edge in µm (die coordinates): IO cells, ring cells and power cuts",
        "set prp_pads {",
    ]
    out += [f"    {{{row} {inst} {pos:g}}}" for row, inst, pos in pads]
    out += ["}", ""]
    if own:
        out += [f"# cells with their own bond pad, {pdk.bondpad_h:g} µm further out than the row: row, instance, pad pin, supply pins",
                "set prp_own_bondpad {"]
        out += [f"    {{{row} {inst} {pin} {{{' '.join(supplies)}}}}}" for row, inst, pin, supplies in own]
        out += ["}", ""]
    out += [
            "foreach pad $prp_pads {",
            "    lassign $pad row inst_name pos",
            '    if { [set inst [$block findInst $inst_name]] == "NULL" } {',
            '        puts stderr "\\[ERROR\\] No instance $inst_name found."',
            "        exit 1",
            "    }",
            "    place_pad -row $row -location $pos $inst_name -master [[$inst getMaster] getName]",
            "}",
            "",
            "place_corners $::env(PAD_CORNER)",
            "foreach row {IO_NORTH IO_SOUTH IO_WEST IO_EAST} {",
            "    place_io_fill -row $row {*}$::env(PAD_FILLERS)",
            "}",
            *([] if not own else [
                "# A cell with its own bond pad is drawn for the place of the bondpads, its rails sit that much further in.",
                "# place_pad leaves it FIRM in the row, so it is moved outward before connect_by_abutment.",
                "set dbu [$block getDefUnits]",
                "set die [$block getDieArea]",
                f"set near [expr {{round(($::env(PAD_EDGE_SPACING) - {pdk.bondpad_h:g}) * $dbu)}}]",
                "foreach pad $prp_own_bondpad {",
                "    lassign $pad row inst_name pin supplies",
                "    set inst [$block findInst $inst_name]",
                "    set box [$inst getBBox]",
                "    lassign [$inst getLocation] lx ly",
                "    set dx 0",
                "    set dy 0",
                "    switch -- $row {",
                "        IO_SOUTH { set dy [expr {$near - [$box yMin]}] }",
                "        IO_NORTH { set dy [expr {[$die yMax] - $near - [$box yMax]}] }",
                "        IO_WEST  { set dx [expr {$near - [$box xMin]}] }",
                "        IO_EAST  { set dx [expr {[$die xMax] - $near - [$box xMax]}] }",
                "    }",
                "    set moved [expr {abs($dx + $dy) / double($dbu)}]",
                f"    if {{ abs($moved - {pdk.bondpad_h:g}) > 0.001 }} {{",
                f'        puts stderr "\\[ERROR\\] $inst_name would move $moved µm outward, not {pdk.bondpad_h:g} µm: no cell for this ring."',
                "        exit 1",
                "    }",
                "    set status [$inst getPlacementStatus]",
                "    $inst setPlacementStatus PLACED",
                "    $inst setLocation [expr {$lx + $dx}] [expr {$ly + $dy}]",
                "    $inst setPlacementStatus $status",
                "}",
                ""]),
            'puts "\\[INFO\\] Connecting ring signals…"',
            "connect_by_abutment",
            "",
            *([] if not own else [
                "# An open IO supply ring shows in neither DRC, LVS nor timing",
                "foreach pad $prp_own_bondpad {",
                "    lassign $pad row inst_name pin supplies",
                "    set inst [$block findInst $inst_name]",
                "    foreach pin_name $supplies {",
                "        set iterm [$inst findITerm $pin_name]",
                '        if { $iterm eq "NULL" || $iterm eq "" || [$iterm getNet] eq "NULL" || [$iterm getNet] eq "" } {',
                '            puts stderr "\\[ERROR\\] $inst_name/$pin_name is on no net."',
                "            exit 1",
                "        }",
                "    }",
                "}",
                ""]),
            *([] if pdk.bondpad_inset is not None else [
                "if { [info exists ::env(PAD_BONDPAD_NAME)] } {",
                "    foreach pad $prp_pads {",
                "        lassign $pad row inst_name pos",
                *([] if not own else ["        if { [lsearch -exact -index 1 $prp_own_bondpad $inst_name] >= 0 } { continue }"]),
                "        set master_name [[[$block findInst $inst_name] getMaster] getName]",
                "        dict for {master_regex offset} $::env(PAD_BONDPAD_OFFSETS) {",
                "            if {[regexp $master_regex $master_name]} {",
                "                place_bondpad -bond $::env(PAD_BONDPAD_NAME) $inst_name -offset $offset",
                "            }",
                "        }",
                "    }",
                "}",
                ""]),
            *([] if not own else [
                "# place_bondpad creates the top-level terminal of the other pads",
                "foreach pad $prp_own_bondpad {",
                "    lassign $pad row inst_name pin supplies",
                "    place_io_terminals $inst_name/$pin",
                "}",
                ""]),
            "# A rectangle of a master, turned by the orientation of an instance (add its origin)",
            "proc prp_turned_rect {orient x1 y1 x2 y2} {",
            "    switch -- $orient {",
            "        R0    { return [list $x1 $y1 $x2 $y2] }",
            "        R90   { return [list [expr {-$y2}] $x1 [expr {-$y1}] $x2] }",
            "        R180  { return [list [expr {-$x2}] [expr {-$y2}] [expr {-$x1}] [expr {-$y1}]] }",
            "        R270  { return [list $y1 [expr {-$x2}] $y2 [expr {-$x1}]] }",
            "        MY    { return [list [expr {-$x2}] $y1 [expr {-$x1}] $y2] }",
            "        MX    { return [list $x1 [expr {-$y2}] $x2 [expr {-$y1}]] }",
            "        MXR90 { return [list $y1 $x1 $y2 $x2] }",
            "        MYR90 { return [list [expr {-$y2}] [expr {-$x2}] [expr {-$y1}] [expr {-$x1}]] }",
            "    }",
            '    error "unknown orientation $orient"',
            "}",
            "",
            "# Every shape of a pin as one more pin of the terminal of its net. FIRM like the shapes of",
            "# place_io_terminals, since pdngen drops PLACED terminal shapes of a power net.",
            "proc prp_add_terminal_shapes {inst pin_name} {",
            "    set name [$inst getName]/$pin_name",
            "    set iterm [$inst findITerm $pin_name]",
            '    if { $iterm eq "NULL" || $iterm eq "" } {',
            '        puts "\\[WARNING\\] $name does not exist, no terminal shape added."',
            "        return",
            "    }",
            "    set net [$iterm getNet]",
            '    if { $net eq "NULL" || $net eq "" } {',
            '        puts "\\[WARNING\\] $name is on no net, no terminal shape added."',
            "        return",
            "    }",
            "    set bterm [$net get1stBTerm]",
            '    if { $bterm eq "NULL" || $bterm eq "" } {',
            '        puts "\\[WARNING\\] Net [$net getName] has no terminal, no shape added for $name."',
            "        return",
            "    }",
            "    lassign [$inst getOrigin] ox oy",
            "    set bpin [odb::dbBPin_create $bterm]",
            "    foreach mpin [[$iterm getMTerm] getMPins] {",
            "        foreach box [$mpin getGeometry] {",
            "            set layer [$box getTechLayer]",
            '            if { $layer eq "NULL" || $layer eq "" } { continue }',
            "            lassign [prp_turned_rect [$inst getOrient] [$box xMin] [$box yMin] [$box xMax] [$box yMax]] x1 y1 x2 y2",
            "            odb::dbBox_create $bpin $layer [expr {$x1 + $ox}] [expr {$y1 + $oy}] [expr {$x2 + $ox}] [expr {$y2 + $oy}]",
            "        }",
            "    }",
            "    $bpin setPlacementStatus FIRM",
            '    puts "\\[INFO\\] Added the shapes of $name to terminal [$bterm getName]."',
            "}",
            "",
            "# The first pin PAD_PLACE_IO_TERMINALS lists for a master goes through place_io_terminals, as in LibreLane's",
            "# script, which makes one box on the top layer. Every further one adds all its shapes, so a supply pad can",
            "# carry its terminal on the bond pad and on the bus pin that the core ring reaches.",
            "if { [info exists ::env(PAD_PLACE_IO_TERMINALS)] } {",
            "    foreach pad $prp_pads {",
            "        lassign $pad row inst_name pos",
            *([] if not own else ["        if { [lsearch -exact -index 1 $prp_own_bondpad $inst_name] >= 0 } { continue }"]),
            "        set inst [$block findInst $inst_name]",
            "        set master_name [[$inst getMaster] getName]",
            "        set placed 0",
            "        foreach master_pin $::env(PAD_PLACE_IO_TERMINALS) {",
            "            lassign [split $master_pin /] check_master pin_name",
            "            if { $master_name ne $check_master } { continue }",
            "            if { $placed } {",
            "                prp_add_terminal_shapes $inst $pin_name",
            "            } else {",
            "                place_io_terminals $inst_name/$pin_name",
            "                set placed 1",
            "            }",
            "        }",
            "    }",
            "}",
            "",
            "remove_io_rows",
            ""]
    return "\n".join(out)


# ---------------------------------------------------------------- chip_top.sv

def _signals(layout, names, pdk):
    """Ordered signal ports: base → dict(indices, pins, roles, on_pad).

    ``roles`` maps each core role to the indices whose IO cell has it, in ``CORE_PORT_SUFFIX``
    order, since a bus may mix functions. Every core port spans the whole bus all the same, so a
    pad that changes function changes no port width. ``on_pad`` holds the roles wired to the pad
    pin itself.
    """
    sig = OrderedDict()
    for p in layout.pins:
        if p.no not in names.port:
            continue
        base, index = names.port[p.no]
        s = sig.setdefault(base, {"indices": [], "pins": [], "roles": {}, "on_pad": set()})
        if index is not None:
            s["indices"].append(index)
        s["pins"].append(p)
        pins = pdk.cell(p.function, p.drive, p.variant)[1]
        for r in pins:
            if r != "pad":
                s["roles"].setdefault(r, []).extend([] if index is None else [index])
                if pins[r] == pins.get("pad"):
                    s["on_pad"].add(r)
    for s in sig.values():
        s["roles"] = {r: s["roles"][r] for r in CORE_PORT_SUFFIX if r in s["roles"]}
    return sig


def _range(indices):
    return f"[{max(indices)}:{min(indices)}] " if indices else ""


def _missing(s, role):
    """Bits of the bus whose pad has no ``role``, highest first."""
    idx = s["indices"]
    return [k for k in range(max(idx), min(idx) - 1, -1) if k not in s["roles"][role]] if idx else []


def _runs(bits):
    """Bits (highest first) as runs: ``[(hi, lo), ...]``."""
    runs = []
    for k in bits:
        if runs and runs[-1][1] == k + 1:
            runs[-1] = (runs[-1][0], k)
        else:
            runs.append((k, k))
    return runs


NO_PAD = {"input": "no pad drives {}, tied to 0", "output": "no pad reads {}", "inout": "no pad connects {}"}


def _no_pad_note(direction, bits):
    """Comment on the core port bits without a pad of their role."""
    if not bits:
        return ""
    text = ", ".join(f"{hi}:{lo}" if hi != lo else str(hi) for hi, lo in _runs(bits))
    return NO_PAD[direction].format(f"bit{'s' * (len(bits) > 1)} {text}")


def _rails(layout):
    return layout.supply_nets(("iovdd", "iovss", "vdd", "vss"))


def _tied_pins(cell, inst):
    """Connections and wires of the pins a profile ties: a constant, ``None`` for open, ``@PIN`` for a net of this instance."""
    conns, wires = [], []
    for pin, value in cell.get("ties", {}).items():
        if value is None:
            conns.append(f".{pin}()")
        elif value.startswith("@"):
            net = f"{inst}_{value[1:]}"
            wires += [] if net in wires else [net]
            conns.append(f".{pin}({net})")
        else:
            conns.append(f".{pin}({value})")
    return conns, wires


def _supply_lines(power):
    """The supply connections of a cell without other pins, only with USE_POWER_PINS."""
    if not power:
        return []
    return ["`ifdef USE_POWER_PINS"] + [f"        {c}," for c in power[:-1]] + [f"        {power[-1]}", "`endif"]


def chip_top_sv(layout, source="", module="chip_top", core_module="chip_core"):
    pdk = _require_pdk(layout)
    names = PadNames(layout)
    sig = _signals(layout, names, pdk)
    rails = _rails(layout)
    out = _header("//", layout, pdk, source)
    out += ["// Top level: IO cells of the pad ring and the core. The pad ring itself (fillers,",
            "// corners, bondpads) is placed by LibreLane with pad_cfg.tcl.", "",
            "`default_nettype none", "", f"module {module} ("]
    ports = [f"    inout wire {_range(s['indices'])}{base}_PAD" for base, s in sig.items()]
    out.append("`ifdef USE_POWER_PINS")
    out += [f"    inout wire {r}," for r in rails[:-1]] + [f"    inout wire {rails[-1]}" + ("," if ports else "")]
    out.append("`endif")
    out += [line + ("," if i < len(ports) - 1 else "") for i, line in enumerate(ports)]
    out += [");", ""]

    for base, s in sig.items():
        for r in s["roles"]:
            net, missing = f"{base}_{NET_SUFFIX[r]}", _missing(s, r)
            if r in s["on_pad"]:  # one pin is the bond pad and the core side at once, as in the gf180mcu analog pad
                if missing:  # the core bits without such a pad get a net of their own, not another pad's
                    out.append(f"    wire {_range(missing)}{net};")
                continue
            out.append(f"    wire {_range(s['indices'])}{net};")
            if CORE_PORT_DIR[r] == "input":  # Yosys' check stops on a core input that nothing drives
                out += [f"    assign {net}[{k}] = 1'b0;  // no pad drives it" for k in missing]
    out.append("")

    for p in layout.pins:
        if not p.cell:
            continue
        master, pins = pdk.cell(p.function, p.drive, p.variant)
        pp = pdk.power_pins_of(p.function, p.variant)
        spec = pdk.spec(p.function, p.variant)
        power = [f".{pin}({p.nets[f]})" for f in ("iovdd", "iovss", "vdd", "vss") for pin in pp.get(f, [])]
        conns = []
        if p.no in names.port:
            base, index = names.port[p.no]
            idx = f"[{index}]" if index is not None else ""
            for role, pin in pins.items():
                if role != "pad" and pin == pins.get("pad"):
                    continue
                net = f"{base}_PAD{idx}" if role == "pad" else f"{base}_{NET_SUFFIX[role]}{idx}"
                invert = "~" if role in spec.get("active_low", ()) else ""
                conns.append(f".{pin}({invert}{net})")
        tie_conns, tie_wires = _tied_pins(spec, names.inst[p.no])
        conns += tie_conns
        out += [f"    wire {w};" for w in tie_wires]
        dom = f", domain {p.domain}" if p.domain else ""
        out += [f"    // pin {p.no}: {p.name} ({SIDE_NAMES[p.side].lower()}{dom})",
                "    (* keep *)", f"    {master} {names.inst[p.no]} ("]
        out.append("`ifdef USE_POWER_PINS")
        out += [f"        {c}," for c in power[:-1]] + [f"        {power[-1]}" + ("," if conns else "")]
        out.append("`endif")
        out += [f"        {c}" + ("," if i < len(conns) - 1 else "") for i, c in enumerate(conns)]
        out += ["    );", ""]

    for rc in layout.ring_cells:
        cell = next(c for c in pdk.ring_cells if c["name"] == rc.name)
        power = [f".{pin}({rc.nets[f]})" for f, pins in cell["power_pins"].items()
                 for pin in ([pins] if isinstance(pins, str) else pins)]
        out += [f"    // {rc.name}: ring cell, not a pad", "    (* keep *)", f"    {rc.master} {rc.name} ("]
        out += _supply_lines(power) + ["    );", ""]

    for k, sp in enumerate(layout.splits):  # the supplies a power cut does not cut run through it
        if k not in names.cut:
            continue
        pins = pdk.split_power_pins(sp.cuts)
        power = [f".{pin}({sp.nets[f]})" for f in ("iovdd", "iovss", "vdd", "vss") for pin in pins.get(f, [])]
        out += [f"    // power split {sp.domain}: cuts {' and '.join(sp.cuts)}, not a pad", "    (* keep *)",
                f"    {sp.master} {names.cut[k]} ("]
        out += _supply_lines(power) + ["    );", ""]

    core = []
    for base, s in sig.items():
        for r, idx in s["roles"].items():
            net = f"{base}_{NET_SUFFIX[r]}"
            if r in s["on_pad"]:  # the pad nets, and the own net of the bits whose pad lacks the role
                parts = []
                for k in range(max(s["indices"]), min(s["indices"]) - 1, -1) if _missing(s, r) else ():
                    name = f"{base}_PAD" if k in idx else net
                    if parts and parts[-1][0] == name:
                        parts[-1][2] = k
                    else:
                        parts.append([name, k, k])
                net = "{" + ", ".join(f"{n}[{hi}:{lo}]" if hi != lo else f"{n}[{hi}]" for n, hi, lo in parts) + "}" \
                    if parts else f"{base}_PAD"
            core.append(f".{base}{CORE_PORT_SUFFIX[r]}({net})")
    core_power = layout.supply_nets(("vdd", "vss"))
    out += [f"    {core_module} i_{core_module} ("]
    out.append("`ifdef USE_POWER_PINS")
    out += [f"        .{r}({r})," for r in core_power[:-1]] + [f"        .{core_power[-1]}({core_power[-1]})" + ("," if core else "")]
    out.append("`endif")
    out += [f"        {c}" + ("," if i < len(core) - 1 else "") for i, c in enumerate(core)]
    out += ["    );", "", "endmodule", "", "`default_nettype wire", ""]
    for n in names.notes:
        out.insert(2, f"// Note: {n}")
    return "\n".join(out)


def chip_core_template_sv(layout, source="", core_module="chip_core", macros=()):
    """Port list of the core as instantiated by chip_top.sv, as a starting point."""
    pdk = _require_pdk(layout)
    names = PadNames(layout)
    sig = _signals(layout, names, pdk)
    ports = [f"    inout wire {r}" for r in layout.supply_nets(("vdd", "vss"))]
    body = []  # (port, comment)
    for base, s in sig.items():
        for r in s["roles"]:
            kind = "wire" if r == "analog" else "logic"
            note = _no_pad_note(CORE_PORT_DIR[r], _missing(s, r))
            body.append((f"    {CORE_PORT_DIR[r]} {kind} {_range(s['indices'])}{base}{CORE_PORT_SUFFIX[r]}", note))
    out = _header("//", layout, pdk, source)
    out += ["// Template of the core ports expected by chip_top.sv. Copy it into your core and",
            "// fill in the logic; it is not overwritten by later exports of chip_top.sv.", "",
            "`default_nettype none", "", f"module {core_module} ("]
    out.append("`ifdef USE_POWER_PINS")
    out += [p + "," for p in ports[:-1]] + [ports[-1] + ("," if body else "")]
    out.append("`endif")
    out += [b + ("," if i < len(body) - 1 else "") + (f"  // {note}" if note else "") for i, (b, note) in enumerate(body)]
    out += [");", "", "    // core logic", ""]
    placed = [m for m in macros if not m.placeholder]
    if placed:
        out += ["    // Macros (place with these instance names, see macros.yaml):"]
        out += [f"    //   {m.macro} {CORE_INSTANCE}.{m.name}" for m in placed] + [""]
    out += ["endmodule", "", "`default_nettype wire", ""]
    return "\n".join(out)


# ---------------------------------------------------------------- macro placement

CORE_INSTANCE = "i_chip_core"  # instance name of the core in chip_top.sv
ORIENTATION = {0: "N", 90: "E", 180: "S", 270: "W"}  # clockwise rotation in the planner
# Views of a LibreLane run directory. Lint takes the first of vh, pnl and nl that a macro has.
VERILOG_VIEWS = (("vh", ("{}.vh", "{}.v")), ("nl", ("{}.nl.v",)), ("pnl", ("{}.pnl.v",)))  # .v: hand-made macros
# view, key, file. LibreLane names a view's folder key.strip("_*"), so the key "nom_*" lives in spef/nom.
CORNER_VIEWS = (("lib", "{corner}", "{name}__{corner}.lib"), ("spef", "{corner}_*", "{name}.{corner}.spef"))


def _macro_views(name, final, path_value):
    """``MACROS`` lines of the views found below ``final``, ``path_value`` writing a file's path."""
    out = []
    for view, files in VERILOG_VIEWS:
        found = [final / view / f.format(name) for f in files if (final / view / f.format(name)).is_file()]
        if found:
            out.append(f"    {view}: [{path_value(found[0])}]")
    if not out:
        out.append("    # no vh, pnl or nl in LibreLane's layout below final/, so lint stops with MODMISSING")
    for view, key, file in CORNER_VIEWS:
        corners = sorted(c.name for c in (final / view).glob("*")
                         if (c / file.format(name=name, corner=c.name)).is_file())
        if corners:
            out.append(f"    {view}:")
            out += [f"      {key.format(corner=c)}: [{path_value(final / view / c / file.format(name=name, corner=c))}]"
                    for c in corners]
    if (final / "lib" / f"{name}.lib").is_file():
        out.append(f'    # final/lib/{name}.lib not exported, it names no corner. If it holds for all of them: lib: {{"*": [...]}}')
    return out


def _num(v):
    """µm with up to three decimals (``:g`` would cut 1790.565 to 1790.56)."""
    t = f"{round(v, 3):.3f}".rstrip("0").rstrip(".")
    return "0" if t in ("-0", "") else t


def macros_yaml(project, layout, out_dir=None, source=""):
    """``MACROS`` part of the LibreLane config: LEF, GDS and the views found per macro, and the placed instances.

    Locations are the lower-left corners of the placed macros in die coordinates (origin
    lower-left); paths are relative to ``out_dir`` (the directory of the config) when given
    and on the same drive, else absolute.
    """
    from ..model.floorplan import core_area, find_lef, macros_by_directory
    pdk = _require_pdk(layout)
    x0, y0, _, _ = core_area(layout)

    def path_value(path):
        # Quoted, since a directory name may hold [ , or #. dir:: would prefix an absolute path.
        if out_dir is not None:
            try:
                return json.dumps("dir::" + Path(os.path.relpath(path, Path(out_dir).resolve())).as_posix(), ensure_ascii=False)
            except ValueError:  # other drive
                pass
        return json.dumps(Path(path).as_posix(), ensure_ascii=False)

    out = _header("#", layout, pdk, source)
    out += ["# Macro placement for the LibreLane config.yaml (flow: Chip). The macros are",
            f"# instantiated inside the core ({CORE_INSTANCE} in chip_top.sv).", "", "MACROS:"]
    skipped = []
    for name, dirs in macros_by_directory(project.floorplan.macros).items():
        ms, *others = dirs.values()
        skipped += [f"# {m.name} not exported: macro {name} already comes from another directory" for g in others for m in g]
        final = Path(ms[0].path).resolve() / "final"
        lef = final / "lef" / f"{name}.lef"
        if not lef.is_file() and find_lef(ms[0].path):  # the file the planner read may be named otherwise
            lef = final / "lef" / find_lef(ms[0].path).name
        out += [f"  {name}:", f"    gds: [{path_value(final / 'gds' / f'{name}.gds')}]", f"    lef: [{path_value(lef)}]"]
        out += _macro_views(name, final, path_value)
        out.append("    instances:")
        for m in ms:
            w, h = m.size()
            out += [f"      {CORE_INSTANCE}.{m.name}:",
                    f"        location: [{_num(x0 + m.x)}, {_num(layout.die_height - (y0 + m.y + h))}]",
                    f"        orientation: {ORIENTATION[m.rot % 360]}"]
    for m in project.floorplan.macros:
        if m.placeholder:
            out.append(f"# placeholder {m.name} (no LEF) not exported")
    out += skipped
    out.append("")
    return "\n".join(out)


# ---------------------------------------------------------------- bondplan PINOUT

def bondplan_yaml(layout, source=""):
    """PACKAGE_NAME and PINOUT for the packaging/bondplan config.yaml."""
    pdk = _require_pdk(layout)
    pkg = get_package(layout.package)
    if pkg is None:
        raise ValueError("select a package first")
    names = PadNames(layout)
    by_pin = {p.package_pin: p for p in layout.pins if p.package_pin and p.no in names.label}
    leads = pkg.leads()
    side_of = {n: s for s, ns in leads.items() for n in ns}
    out = _header("#", layout, pdk, source)
    out += [f"# Bonding for package {pkg.name} ({pkg.pins} pins, pin 1 at the {pkg.pin1},",
            "# counter-clockwise). Copy into the bondplan config.yaml.", "",
            f"PACKAGE_NAME: {pkg.name}", "", "PINOUT:"]
    last = None
    for n in range(1, pkg.pins + 1):
        side = side_of.get(n)
        if side != last:
            out.append(f"  # {SIDE_NAMES[side]} side")
            last = side
        p = by_pin.get(n)
        key = f"{n}:"
        if p:
            item = f'"{names.label[p.no]}"'
            corner = f", {SIDE_NAMES[p.side].lower()} side of the die" if p.side != side else ""
            out.append(f"  {key:<4} {item:<24}  # die pin {p.no} {p.name}{corner}")
        else:
            out.append(f"  {key:<4} {'~':<24}  # not bonded")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- files

def librelane_files(project, source="", out_dir=None):
    """All generated files as ``{filename: text}``; the bondplan only with a package."""
    layout = project.layout()
    files = {
        "padring_config.yaml": config_yaml(layout, source, macros=project.floorplan.macros),
        "pad_cfg.tcl": pad_cfg_tcl(layout, source),
        "chip_top.sv": chip_top_sv(layout, source),
        "chip_core_template.sv": chip_core_template_sv(layout, source, macros=project.floorplan.macros),
    }
    if any(not m.placeholder for m in project.floorplan.macros):
        files["macros.yaml"] = macros_yaml(project, layout, out_dir, source)
    if layout.package:
        files["bondplan_pinout.yaml"] = bondplan_yaml(layout, source)
    return files


def export_librelane(project, directory, source=""):
    """Write the generated files into ``directory``, all or none; returns the written paths."""
    d = Path(directory)
    texts = librelane_files(project, source, out_dir=d)  # raises before any file without a PDK
    return write_all({d / name: text_bytes(text) for name, text in texts.items()}, make_dirs=[d])
