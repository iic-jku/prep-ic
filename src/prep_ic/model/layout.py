# SPDX-FileCopyrightText: 2026 Maximilian Golser and Simon Dorrer
# SPDX-License-Identifier: Apache-2.0
"""Layout computation: pin numbering, die size, geometry and drawing primitives.

All geometry is in µm, y points down, origin at the top-left of the die.
Pin list coordinates (:attr:`Pin.x`, :attr:`Pin.y`) are the bond pad centre with the
origin at the lower-left of the die.

Without a PDK the ring is an abstract IO ring of ``cell_height``. With a PDK profile the
geometry follows the LibreLane pad ring: seal ring spacing, IO cells, corner cells and
bondpads between seal ring and IO cells; pads snap to the placement grid.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .constants import (CORE_PORT_SUFFIX, ORDER, POWER_FUNCTIONS, RAILS, REV, SIDE_NAMES, SIDES, SPLIT_PREFIX,
                        TYPES)
from .parse import BUS_RE, expand, parse_line, verilog_ident
from .pdk import CCW_ORDER, get_package, get_pdk

SPLIT_GAP = 10.0  # µm, gap of a power split without PDK
SPLIT_CUTS = ("vdd", "iovdd")  # without PDK: what a split line without a tag cuts, and what a split can cut
# Names the LibreLane export gives the signal ports, core-side wires and instances of chip_top.sv
EXPORT_NAME_RE = re.compile(r"(_PAD|_p2c|_c2p|_c2p_en|_padres)$|^(pad|powercut)_|^i_chip_core$")
VERILOG_KEYWORDS = frozenset("""
    accept_on alias always always_comb always_ff always_latch and assert assign assume automatic before begin bind bins
    binsof bit break buf bufif0 bufif1 byte case casex casez cell chandle checker class clocking cmos config const
    constraint context continue cover covergroup coverpoint cross deassign default defparam design disable dist do edge
    else end endcase endchecker endclass endclocking endconfig endfunction endgenerate endgroup endinterface endmodule
    endpackage endprimitive endprogram endproperty endsequence endspecify endtable endtask enum event eventually expect
    export extends extern final first_match for force foreach forever fork forkjoin function generate genvar global
    highz0 highz1 if iff ifnone ignore_bins illegal_bins implements implies import incdir include initial inout input
    inside instance int integer interconnect interface intersect join join_any join_none large let liblist library
    local localparam logic longint macromodule matches medium modport module nand negedge nettype new nexttime nmos nor
    noshowcancelled not notif0 notif1 null or output package packed parameter pmos posedge primitive priority program
    property protected pull0 pull1 pulldown pullup pulsestyle_ondetect pulsestyle_onevent pure rand randc randcase
    randsequence rcmos real realtime ref reg reject_on release repeat restrict return rnmos rpmos rtran rtranif0
    rtranif1 s_always s_eventually s_nexttime s_until s_until_with scalared sequence shortint shortreal showcancelled
    signed small soft solve specify specparam static string strong strong0 strong1 struct super supply0 supply1
    sync_accept_on sync_reject_on table tagged task this throughout time timeprecision timeunit tran tranif0 tranif1
    tri tri0 tri1 triand trior trireg type typedef union unique unique0 unsigned until until_with untyped use uwire var
    vectored virtual void wait wait_order wand weak weak0 weak1 while wildcard wire with within wor xnor xor""".split())


@dataclass
class Pin:
    no: int
    name: str
    type: str
    side: str
    line: int          # line index in the side's entry list
    w: float           # bond pad width along the edge
    h: float           # bond pad depth
    pitch: float
    grouped: bool      # part of an RF group
    a: float           # slot start along the side
    b: float           # slot end along the side
    cx: float          # bond pad centre, top-left origin
    cy: float
    x: float           # bond pad centre, lower-left origin (pin list)
    y: float
    function: str = "none"   # IO function, see constants.FUNCTIONS
    drive: Optional[int] = None
    variant: Optional[str] = None
    cell: str = ""           # IO cell master (with a PDK)
    domain: str = ""         # power domain ("" = single domain)
    package_pin: Optional[int] = None
    nets: Dict[str, str] = field(default_factory=dict)  # supply function → net of the IO ring at this pad

    @property
    def tag(self):
        """Identifies the editor line: ``"<side>:<line>"``."""
        return f"{self.side}:{self.line}"


@dataclass
class RingCell:
    """A cell of the IO ring that is no pad, as the sky130 connect slices."""
    side: str
    a: float           # along the side
    b: float
    master: str
    name: str
    nets: Dict[str, str] = field(default_factory=dict)  # supply function → net of the IO ring here


@dataclass
class Split:
    side: str
    line: int
    domain: str        # domain that starts after the split (in numbering order)
    a: float           # gap along the side
    b: float
    cuts: Optional[tuple] = SPLIT_CUTS  # supply functions the split cuts, None until build_layout resolves a line
    master: str = ""   # power cut cell (with a PDK)
    nets: Dict[str, str] = field(default_factory=dict)  # supply function → net of the IO ring that runs through
    names: Dict[str, str] = field(default_factory=dict)  # supply function → net of the segment it starts, from a tag


@dataclass
class Layout:
    pins: List[Pin]
    die_width: float
    die_height: float
    core_width: float
    core_height: float
    side_length: Dict[str, float]      # occupied length per side
    pins_per_side: Dict[str, int]
    counts: Dict[str, int]             # pins per type
    warnings: List[str]
    gutter: Dict[str, List[str]]       # pin number label per editor line
    margin: float                      # room for the pin names around the die
    prims: List[dict]                  # drawing primitives, see build_layout
    fixed_die: bool = False            # die size given by the settings, not by the pads
    core_limited: bool = False         # fixed core size mode: the core size is the minimum
    core_margin: float = 0.0           # IO ring to core area (core power ring), from the PDK
    side_space: Optional[Dict[str, float]] = None  # length available for pads per side
    ring_depth: float = 0.0            # die edge to the inner edge of the IO ring
    row_start: Dict[str, float] = field(default_factory=dict)  # die edge to the first IO cell slot per side
    pdk: str = ""
    package: str = ""
    domains: List[str] = field(default_factory=list)   # power domains in numbering order
    splits: List[Split] = field(default_factory=list)
    unbonded_leads: List[int] = field(default_factory=list)
    ring_cells: List[RingCell] = field(default_factory=list)
    rails: Dict[str, str] = field(default_factory=lambda: dict(RAILS))  # net name per supply function
    domain_nets: Dict[str, Dict[str, str]] = field(default_factory=dict)  # power domain → supply function → net

    @property
    def area_mm2(self):
        return self.die_width * self.die_height / 1e6

    def start(self, side):
        """Die edge to where position 0 along ``side`` lies (``a`` and ``b`` of pins count from here)."""
        return self.row_start.get(side, self.ring_depth)

    def pins_on(self, side):
        return [p for p in self.pins if p.side == side]

    def rail(self, function, domain):
        """Net name of a power rail (``vdd``…) in a domain, for a domain no split starts as if a split cut it."""
        nets = self.domain_nets.get(domain)
        return nets[function] if nets else self.rails[function] + (f"_{domain}" if domain else "")

    def nets_of_domain(self, domain):
        """Supply function → net at every split that starts ``domain``, more than one where two splits start it."""
        if not self.splits:
            return [{f: self.rails[f] for f in POWER_FUNCTIONS}] if not domain else []
        return [sp.nets for sp in self.splits if sp.domain == domain]

    def supply_nets(self, functions=POWER_FUNCTIONS):
        """Every net of these supply functions in the IO ring, by domain, then function.

        Each segment of a supply starts at a split, so the splits name all of them, also where two splits start
        one domain.
        """
        return list(dict.fromkeys(nets[f] for d in self.domains for nets in self.nets_of_domain(d) for f in functions))


def _add_ring_cells(sides, mode, ring_cells):
    """Puts the ring cells a PDK needs in front of the first IO supply pad in numbering order."""
    for s in ORDER[mode]:
        for i, e in enumerate(sides[s]):
            if any(p["function"] == "iovdd" for p in e["pads"]):
                sides[s][i:i] = [{"line": e["line"], "blank": True, "ring": c, "pads": [], "width": c["width"], "group": None}
                                 for c in ring_cells]
                return


def _cut_cell(pdk, requested):
    """``(cuts, master)`` for the supplies a split line asks to cut: the cell that cuts exactly these, else the one
    that cuts most of them and nothing else, else the first cell. Without a PDK any part of SPLIT_CUTS, no master."""
    cells = ([(tuple(f for f in POWER_FUNCTIONS if f in c["cuts"]), c["master"]) for c in pdk.split_cells] if pdk
             else [(SPLIT_CUTS, ""), (("vdd",), ""), (("iovdd",), "")])
    fits = [c for c in cells if requested and set(c[0]) <= set(requested)]
    return max(fits, key=lambda c: len(c[0])) if fits else cells[0]


def _snap(v, grid):
    return math.floor(v / grid + 1e-9) * grid


def _same_size(a, b):
    return all(math.isclose(x, y, abs_tol=1e-9) for x, y in zip(a, b))


def build_layout(project, selected=None):
    """Compute pins, geometry and drawing primitives for a :class:`Project`.

    ``selected`` is a pin tag (``"L:3"``) to highlight. Primitives are dicts with
    ``k`` in rect/line/circle/text; renderers map their ``style`` via
    :func:`prep_ic.style.shape_style`.
    """
    cfg = project.settings.sanitized()
    mode, align, square = cfg.mode, cfg.align, cfg.square
    warnings = []
    pdk = get_pdk(cfg.pdk)
    if cfg.pdk and pdk is None:
        warnings.append(f"Unknown PDK '{cfg.pdk}', planning without IO cells")
    if pdk:
        # the IO ring geometry comes from the PDK; pitches snap to the placement grid
        cfg.cell_height = pdk.ring_depth
        for pads in (cfg.std, cfg.rf):
            pads.w, pads.h = pdk.bondpad_w, pdk.bondpad_h
            pads.pitch = max(pdk.site, round(pads.pitch / pdk.site) * pdk.site)
    P, H = cfg.std.pitch, cfg.cell_height
    d0 = pdk.edge_spacing if pdk else 0.0       # outer edge of the IO cells
    Ctb, Clr = (pdk.row_start("T"), pdk.row_start("L")) if pdk else (H, H)  # where the rows start, past the corners
    split_gap = pdk.split_gap if pdk else SPLIT_GAP

    sides = {}
    sized, refused = [], []
    for s in SIDES:
        entries = []
        for i, line in enumerate(project.sides.get(s, [])):
            e = parse_line(line)
            if e is None:
                entries.append({"line": i, "blank": True, "pads": [], "width": P, "group": None})
                continue
            if e["split"] and split_gap is None:  # keeps its line, so the editor's pin numbers stay aligned
                refused.append(e["domain"])
                entries.append({"line": i, "blank": True, "refused": True, "pads": [], "width": 0.0, "group": None})
                continue
            if e["split"]:
                width = e["width"] or split_gap
                if pdk and width not in pdk.split_widths and width != split_gap:
                    warnings.append(f"Power split {e['domain'] or SPLIT_PREFIX}: {pdk.label} has no {width:g} µm "
                                    f"power cut, it is {split_gap:g} µm wide")
                    width = split_gap
                entries.append({"line": i, "blank": True, "split": e["domain"], "cuts": e["cuts"], "names": e["names"],
                                "pads": [], "width": width, "group": None})
                continue
            if pdk and e["size"]:
                sized.append(e["name"])
                e["size"] = None
            if pdk and e["pitch"]:
                e["pitch"] = max(pdk.site, round(e["pitch"] / pdk.site) * pdk.site)
            pads = expand(e, cfg)
            for p in pads:
                p.update(side=s, line=i, grouped=bool(e["group"]))
            entries.append({"line": i, "blank": False, "pads": pads, "group": e["group"],
                            "width": sum(p["pitch"] for p in pads)})
        sides[s] = entries
    if refused:
        names = ", ".join(d.strip() or "===" for d in refused)
        warnings.append(f"Power split {names} ignored: {pdk.label} has no split mechanism in its profile")
    if sized:
        warnings.append("Custom pad size ignored with a PDK (bondpad of the PDK used) for " + ", ".join(sized))

    if pdk and pdk.ring_cells:
        _add_ring_cells(sides, mode, pdk.ring_cells)
    S = {s: sum(e["width"] for e in sides[s]) for s in SIDES}
    if cfg.fixed_die:
        dw, dh = cfg.die_width, cfg.die_height
        if pdk:
            dw, dh = _snap(dw, pdk.site), _snap(dh, pdk.site)
        # fixed die incl. IO ring; keep room for at least one pitch between the corners
        e_tb = max(P, dw - 2 * Ctb)
        e_lr = max(P, dh - 2 * Clr)
        used = (e_tb + 2 * Ctb, e_lr + 2 * Clr)
        if not _same_size(used, (cfg.die_width, cfg.die_height)):
            warnings.append(f"Fixed die size too small for the IO ring, using {used[0]:g} × {used[1]:g} µm"
                            if not _same_size(used, (dw, dh)) else
                            f"Fixed die size snapped to the {pdk.site:g} µm grid: {dw:g} × {dh:g} µm")
    else:
        e_tb = max(P, S["T"], S["B"])
        e_lr = max(P, S["L"], S["R"])
        if cfg.fixed_core:
            # the core (incl. the core margin of the PDK) is the minimum, the pads may need more
            m = H + (pdk.core_margin if pdk else 0.0)
            min_w, min_h = cfg.core_width + 2 * m, cfg.core_height + 2 * m
            if pdk:
                min_w, min_h = (math.ceil(v / pdk.site - 1e-9) * pdk.site for v in (min_w, min_h))
            e_tb, e_lr = max(e_tb, min_w - 2 * Ctb), max(e_lr, min_h - 2 * Clr)
        if square:
            side = max(e_tb + 2 * Ctb, e_lr + 2 * Clr)
            e_tb, e_lr = side - 2 * Ctb, side - 2 * Clr
    W, Hh = e_tb + 2 * Ctb, e_lr + 2 * Clr
    space = {s: e_tb if s in "TB" else e_lr for s in SIDES}

    # Numbering and positions along the sides; ring_seq walks the ring in numbering order
    pins, no, ring_seq, splits, ring_cells = [], 0, [], [], []
    for s in ORDER[mode]:
        E = e_tb if s in "TB" else e_lr
        cur = (E - S[s]) / 2 if align == "center" else 0.0
        if pdk:
            cur = _snap(cur, pdk.site)
        for e in sides[s]:
            for p in e["pads"]:
                a, b = cur, cur + p["pitch"]
                if REV[mode][s]:
                    a, b = E - b, E - a
                p["a"], p["b"] = a, b
                if pdk:  # IO cell on the grid, as centred in the slot as the grid allows
                    cw = pdk.width_of(p["function"], p["variant"])
                    p["c"] = a + _snap((b - a - cw) / 2, pdk.site) + cw / 2
                else:
                    p["c"] = (a + b) / 2
                cur += p["pitch"]
                no += 1
                p["no"] = no
                pins.append(p)
                ring_seq.append(p)
            if e["blank"]:
                if "split" in e:
                    a, b = cur, cur + e["width"]
                    if REV[mode][s]:
                        a, b = E - b, E - a
                    sp = Split(s, e["line"], e["split"], a, b, e["cuts"], names=e["names"])  # resolved below
                    splits.append(sp)
                    ring_seq.append(sp)
                if "ring" in e:
                    a, b = cur, cur + e["width"]
                    if REV[mode][s]:
                        a, b = E - b, E - a
                    rc = RingCell(s, a, b, e["ring"]["master"], e["ring"]["name"])
                    ring_cells.append(rc)
                    ring_seq.append(rc)
                cur += e["width"]

    # Power domains: a split starts the domain named in its line; the ring is closed, so the
    # pads before the first split belong to the domain of the last split.
    domains = []
    if splits:
        for k, sp in enumerate(splits):
            if not sp.domain:
                sp.domain = f"D{k + 1}"
            if sp.domain not in domains:
                domains.append(sp.domain)
        current = splits[-1].domain
        for item in ring_seq:
            if isinstance(item, Split):
                current = item.domain
            elif isinstance(item, dict):
                item["domain"] = current
    else:
        domains = [""]
        for p in pins:
            p["domain"] = ""

    # The power cut cell of each split: a split line without a tag takes the profile's first cell
    rails = dict(pdk.rails) if pdk else dict(RAILS)
    for sp in splits:
        requested = sp.cuts
        sp.cuts, master = _cut_cell(pdk, requested)
        sp.master = pdk.split_master(master, round(sp.b - sp.a, 6)) if master else ""
        sp.names = {f: n for f, n in sp.names.items() if f in sp.cuts}
        if requested and sp.cuts != requested:
            warnings.append(f"Power split {sp.domain} cannot cut {'/'.join(rails[f] for f in requested)}"
                            + (f" on {pdk.label}" if pdk else " without a PDK") + f", it cuts "
                            + "/".join(rails[f] for f in sp.cuts) + (f" with {sp.master}" if sp.master else ""))

    # Nets of the IO ring: a supply cut at two or more splits has one net per segment, named after the domain
    # the segment starts with. A supply cut once or not at all stays one net around the ring. A tag [vdd=NET]
    # names the segment its split starts.
    cut_at = {f: [sp for sp in splits if f in sp.cuts] for f in POWER_FUNCTIONS}

    def started(sp, f):
        """Net and owning domain ("" for the whole ring) of the segment of supply ``f`` that split ``sp`` starts."""
        whole = len(cut_at[f]) < 2
        return sp.names.get(f) or (rails[f] if whole else f"{rails[f]}_{sp.domain}"), "" if whole else sp.domain

    seg = {f: started(cut_at[f][-1], f) if cut_at[f] else (rails[f], "") for f in POWER_FUNCTIONS}  # the ring is closed
    start = {f: cut_at[f][-1] if cut_at[f] else None for f in POWER_FUNCTIONS}
    segments = {}  # net → (domain that starts it or "" for the whole ring, supply function)
    parts = {}  # net → the segments it names, as (supply function, id of the split that starts it)

    def ring_nets():
        nets = {f: seg[f][0] for f in POWER_FUNCTIONS}
        for f in POWER_FUNCTIONS:
            segments.setdefault(nets[f], (seg[f][1], f))
            parts.setdefault(nets[f], set()).add((f, id(start[f])))
        return nets

    domain_nets = {"": ring_nets()} if not splits else {}  # the first split of each domain
    for item in ring_seq:
        if isinstance(item, Split):
            for f in item.cuts:
                seg[f], start[f] = started(item, f), item
            item.nets = ring_nets()
            domain_nets.setdefault(item.domain, item.nets)
        elif isinstance(item, RingCell):
            item.nets = ring_nets()
        else:
            item["nets"] = ring_nets()

    # IO cells
    for p in pins:
        p["cell"] = ""
        if pdk:
            c = pdk.cell(p["function"], p["drive"], p["variant"])
            if c:
                p["cell"] = c[0]
                p["w"], p["h"] = pdk.bondpad_of(p["function"], p["variant"])[:2]
                if p["variant"] and p["variant"] not in pdk.cells[p["function"]].get("variants", {}):
                    warnings.append(f"Variant {p['variant']} ignored for pin {p['no']} {p['name']} ({p['function']})")
                if p["drive"] and not pdk.drives(p["function"]):
                    warnings.append(f"Drive strength ignored for pin {p['no']} {p['name']} ({p['function']})")
                elif p["drive"] and p["drive"] not in pdk.drives(p["function"]):
                    warnings.append(f"No {p['drive']} mA cell for pin {p['no']} {p['name']}, using {c[0]}")

    def cell_rect(s, a, b, depth0=0.0):
        if s == "T":
            return Ctb + a, depth0, b - a, H - depth0
        if s == "B":
            return Ctb + a, Hh - H, b - a, H - depth0
        if s == "L":
            return depth0, Clr + a, H - depth0, b - a
        return W - H, Clr + a, H - depth0, b - a

    def inset(p):
        """Die edge to the outer edge of the bond pad."""
        if not pdk:
            return H * 0.05
        own = pdk.bondpad_of(p["function"], p["variant"])[2]
        return pdk.edge_spacing - p["h"] if own is None else pdk.edge_spacing + own

    def pad_rect(p):
        w, h, s, ins = p["w"], p["h"], p["side"], inset(p)
        shift = pdk.bondpad_shift(p["function"], p["variant"]) if pdk else 0.0
        c = p["c"] + (shift if s in "TB" else -shift)  # the left and right sides run with y downward here
        if s == "T":
            return Ctb + c - w / 2, ins, w, h
        if s == "B":
            return Ctb + c - w / 2, Hh - ins - h, w, h
        if s == "L":
            return ins, Clr + c - w / 2, h, w
        return W - ins - h, Clr + c - w / 2, h, w

    fs = min(P * 0.5, H * 0.36)
    max_len = max([len(p["name"]) for p in pins] + [4])
    margin = max_len * fs * 0.62 + fs * 1.4
    gap = fs * 0.45

    prims = []
    add = prims.append
    add(dict(k="rect", x=0, y=0, w=W, h=Hh, style="die"))
    add(dict(k="rect", x=H, y=H, w=W - 2 * H, h=Hh - 2 * H, style="core"))
    for x, y in ((0, 0), (W - Ctb, 0), (0, Hh - Clr), (W - Ctb, Hh - Clr)):
        if pdk:  # corner cell inside the seal ring spacing
            x, y = (x + d0 if x == 0 else x), (y + d0 if y == 0 else y)
            add(dict(k="rect", x=x, y=y, w=Ctb - d0, h=Clr - d0, style="corner"))
            add(dict(k="line", x1=x, y1=y, x2=x + Ctb - d0, y2=y + Clr - d0, style="cornerline"))
        else:
            add(dict(k="rect", x=x, y=y, w=H, h=H, style="corner"))
            add(dict(k="line", x1=x, y1=y, x2=x + H, y2=y + H, style="cornerline"))
    add(dict(k="circle", cx=d0 + (H - d0) * 0.32, cy=d0 + (H - d0) * 0.32, r=(H - d0) * 0.1, style="pin1"))

    core_w, core_h = W - 2 * H, Hh - 2 * H
    cfs = max(fs, min(core_w, core_h) / 9)
    add(dict(k="text", x=W / 2, y=Hh / 2 - cfs * 0.25, text="Core", size=cfs, angle=0,
             anchor="center", color="muted", bold=True))
    add(dict(k="text", x=W / 2, y=Hh / 2 + cfs * 0.75, text=f"{core_w:g} × {core_h:g} µm",
             size=cfs * 0.5, angle=0, anchor="center", color="muted", bold=False))

    # IO cells (slots) and free sections (fillers)
    for s in SIDES:
        E = e_tb if s in "TB" else e_lr
        occ = sorted((p["a"], p["b"]) for e in sides[s] for p in e["pads"])
        for a, b in occ:
            add(dict(k="rect", **dict(zip("xywh", cell_rect(s, a, b, d0))), style="cell"))
        free, pos = [], 0.0
        for a, b in occ:
            if a - pos > 0.5:
                free.append((pos, a))
            pos = max(pos, b)
        if E - pos > 0.5:
            free.append((pos, E))
        fi = min(P, H - d0) * 0.08
        for a, b in free:
            x, y, w, h = cell_rect(s, a, b, d0)
            if w > 2 * fi and h > 2 * fi:
                add(dict(k="rect", x=x + fi, y=y + fi, w=w - 2 * fi, h=h - 2 * fi, style="free"))
    if pdk:  # the IO cells themselves inside their slots
        for p in pins:
            if p["cell"]:
                c = p["c"]
                cw = pdk.width_of(p["function"], p["variant"])
                x, y, w, h = cell_rect(p["side"], c - cw / 2, c + cw / 2, d0 - pdk.outward_of(p["function"], p["variant"]))
                add(dict(k="rect", x=x, y=y, w=w, h=h, style="iocell", tag=f"{p['side']}:{p['line']}"))

    for rc in ring_cells:
        x, y, w, h = cell_rect(rc.side, rc.a, rc.b, d0)
        add(dict(k="rect", x=x, y=y, w=w, h=h, style="iocell", tag=""))
        across, along = (w, h) if rc.side in "TB" else (h, w)  # the name runs along the depth of the narrow cell
        size = min(across * 0.7, along * 0.9 / (0.62 * max(1, len(rc.name))))
        add(dict(k="text", x=x + w / 2, y=y + h / 2, text=rc.name, size=size, angle=90 if rc.side in "TB" else 0,
                 anchor="center", color="muted", bold=False, tag=""))

    # Power splits: the cut in the IO ring and the name of the domain that follows
    for sp in splits:
        x, y, w, h = cell_rect(sp.side, sp.a, sp.b, d0)
        add(dict(k="rect", x=x, y=y, w=w, h=h, style="split", tag=f"{sp.side}:{sp.line}"))

    # Frame RF groups
    for s in SIDES:
        for e in sides[s]:
            if e["group"] and e["pads"]:
                a = min(p["a"] for p in e["pads"])
                b = max(p["b"] for p in e["pads"])
                x, y, w, h = cell_rect(s, a, b, d0)
                gi = H * 0.02
                add(dict(k="rect", x=x + gi, y=y + gi, w=w - 2 * gi, h=h - 2 * gi, style="group",
                         tag=f"{s}:{e['line']}"))

    # Bond pads, numbers, names
    for p in pins:
        s = p["side"]
        tag = f"{s}:{p['line']}"
        sel = selected == tag
        x, y, w, h = pad_rect(p)
        p["cx"], p["cy"] = x + w / 2, y + h / 2
        add(dict(k="rect", x=x, y=y, w=w, h=h, style="pad", type=p["type"], sel=sel, tag=tag))
        digits = len(str(p["no"]))
        nsize = min(fs * 0.72, w / (0.62 * digits + 0.3), h * 0.6)
        add(dict(k="text", x=p["cx"], y=p["cy"], text=str(p["no"]), size=nsize, angle=0,
                 anchor="center", color="muted", bold=False, tag=tag))
        if pdk:
            a, b = p["c"] - 0.5, p["c"] + 0.5
        else:
            a, b = p["a"], p["b"]
        x0, y0, w0, h0 = cell_rect(s, a, b)
        if s == "T":
            lx, ly, ang, anc = x0 + w0 / 2, -gap, 90, "w"
        elif s == "B":
            lx, ly, ang, anc = x0 + w0 / 2, Hh + gap, 90, "e"
        elif s == "L":
            lx, ly, ang, anc = -gap, y0 + h0 / 2, 0, "e"
        else:
            lx, ly, ang, anc = W + gap, y0 + h0 / 2, 0, "w"
        color = "accent" if sel else ("muted" if p["type"] == "nc" else "fg")
        add(dict(k="text", x=lx, y=ly, text=p["name"], size=fs, angle=ang, anchor=anc,
                 color=color, bold=True, tag=tag))

    # Domain names next to the splits, inside the core edge
    for sp in splits:
        x, y, w, h = cell_rect(sp.side, sp.a, sp.b)
        cx, cy = x + w / 2, y + h / 2
        off = H + fs * 0.6
        if sp.side == "T":
            cy, anc, ang = off, "w", 90
        elif sp.side == "B":
            cy, anc, ang = Hh - off, "e", 90
        elif sp.side == "L":
            cx, anc, ang = off, "w", 0
        else:
            cx, anc, ang = W - off, "e", 0
        add(dict(k="text", x=cx, y=cy, text=f"[{sp.domain}]", size=fs * 0.8, angle=ang, anchor=anc,
                 color="warn", bold=True, tag=f"{sp.side}:{sp.line}"))

    # Checks
    counts = {t: 0 for t in TYPES}
    for p in pins:
        counts[p["type"]] += 1
    for s in SIDES:
        if S[s] > space[s] + 1e-9:
            warnings.append(f"Pads do not fit on the {SIDE_NAMES[s].lower()} side: "
                            f"{S[s]:g} µm needed, {space[s]:g} µm available")
    seen, dup = set(), []
    for p in pins:
        if p["type"] in ("pwr", "gnd", "nc"):
            continue
        k = p["name"].upper()
        if k in seen and p["name"] not in dup:
            dup.append(p["name"])
        seen.add(k)
    if dup:
        warnings.append("Signal assigned more than once: " + ", ".join(dup))
    shapes = {}  # name → kinds of signal, one port cannot be single and a bus
    for p in pins:
        if p["type"] not in ("pwr", "gnd", "nc"):
            m = BUS_RE.match(p["name"])
            shapes.setdefault(verilog_ident(m.group(1) if m else p["name"]), set()).add(bool(m))
    both = [name for name, kinds in shapes.items() if len(kinds) == 2]
    if both:
        warnings.append("Signal name used alone and as a bus: " + ", ".join(both))
    wide = [str(p["no"]) for p in pins if p["w"] > p["pitch"] + 1e-9]
    if wide:
        warnings.append("Pad wider than pitch (overlaps) at pin " + ", ".join(wide))
    deep = [str(p["no"]) for p in pins if p["h"] + inset(p) > H + 1e-9]
    if deep:
        warnings.append("Pad deeper than IO cell at pin " + ", ".join(deep))
    if pdk:
        narrow = {}
        for p in pins:
            cw = pdk.width_of(p["function"], p["variant"])
            if p["cell"] and p["pitch"] < cw - 1e-9:
                narrow.setdefault(cw, []).append(str(p["no"]))
        for width, nos in narrow.items():
            warnings.append(f"Pitch smaller than the IO cell ({width:g} µm) at pin " + ", ".join(nos))
        # every net of the ring needs a pad, by net: two supply kinds may share one, as on gf180mcuD
        have = {p["nets"][p["function"]] for p in pins if p["function"] in POWER_FUNCTIONS}
        order = {d: i for i, d in enumerate(domains)}  # the nets of the whole ring ("") last
        missing = {}  # domain that starts the net ("" the whole ring) → rail names without a pad
        for net, (dom, f) in sorted(segments.items(), key=lambda s: order.get(s[1][0], len(order))):
            if net not in have and rails[f] not in missing.get(dom, []):
                missing.setdefault(dom, []).append(rails[f])
        for dom, names in missing.items():
            warnings.append(f"{'Power domain ' + dom if dom else 'The IO ring'} has no {'/'.join(names)} pad")
    if len(splits) == 1:
        warnings.append("Only one power split: the IO ring is cut once and stays one domain")
    else:
        for name in dict.fromkeys(rails[f] for f in POWER_FUNCTIONS if len(cut_at[f]) == 1):
            warnings.append(f"Only one power split cuts {name}: it stays one net around the IO ring")
    if len(set(sp.domain for sp in splits)) < len(splits):
        warnings.append("Several power splits start the same domain: the ring segments are separate "
                        "but share net names")
    named = {n for sp in splits for n in sp.names.values()}
    for net in sorted(n for n in named if len(parts.get(n, ())) > 1):
        warnings.append(f"Supply net {net} names {len(parts[net])} separate parts of the IO ring")
    for net in sorted(named):
        if net in VERILOG_KEYWORDS:
            warnings.append(f"Supply net {net} is a SystemVerilog keyword")
        elif EXPORT_NAME_RE.search(net):
            warnings.append(f"Supply net {net} has the form of a port, wire or instance name of chip_top.sv")
    if pdk:  # chip_core would get two ports of that name
        ports = set()
        for p in pins:
            if p["cell"] and p["function"] not in POWER_FUNCTIONS:
                m = BUS_RE.match(p["name"])
                base = verilog_ident(m.group(1) if m else p["name"])
                roles = pdk.cell(p["function"], p["drive"], p["variant"])[1]
                ports.update(base + CORE_PORT_SUFFIX[r] for r in roles if r in CORE_PORT_SUFFIX)
        for net in sorted(n for n in segments if n in ports):
            warnings.append(f"Supply net {net} has the name of a core port of a signal pad")

    # Package bonding: pads (with a bondpad) to leads in counter-clockwise order, centred on the leads of their side.
    # Pads beyond the last lead of a side take the free leads at the start of the next side, as a bondplan bonds
    # across a corner, and the pads of that side move up. Pad order and lead order stay the same, so no wires cross.
    unbonded = []
    pkg = get_package(cfg.package)
    if cfg.package and pkg is None:
        warnings.append(f"Unknown package '{cfg.package}'")
    if pkg:
        leads = pkg.leads()
        key = {"L": lambda p: p["cy"], "B": lambda p: p["cx"], "R": lambda p: -p["cy"], "T": lambda p: -p["cx"]}
        pads = {s: sorted((p for p in pins if p["side"] == s and p["function"] != "none"), key=key[s]) for s in CCW_ORDER}
        nxt = dict(zip(CCW_ORDER, CCW_ORDER[1:] + CCW_ORDER[:1]))
        prv = {b: a for a, b in nxt.items()}
        free = {s: max(0, len(leads[s]) - len(pads[s])) for s in CCW_ORDER}
        for s in CCW_ORDER:
            ls, own, extra = leads[s], pads[s][:len(leads[s])], pads[s][len(leads[s]):]
            if len(extra) > free[nxt[s]]:
                warnings.append(f"{len(pads[s])} pads on the {SIDE_NAMES[s].lower()} side, but {pkg.name} has {len(ls)} leads there"
                                + (f" and {free[nxt[s]]} free on the {SIDE_NAMES[nxt[s]].lower()} side" if free[nxt[s]] else ""))
            moved = pads[prv[s]][len(leads[prv[s]]):][:free[s]]
            off = len(moved) + (len(ls) - len(moved) - len(own)) // 2
            for p, n in zip(moved + own, ls[:len(moved)] + ls[off:]):
                p["package_pin"] = n
        used = {p["package_pin"] for p in pins if p.get("package_pin")}
        unbonded = sorted(n for s in CCW_ORDER for n in leads[s] if n not in used)

    gutter = {}
    for s in SIDES:
        lab = []
        for e in sides[s]:
            if "ring" in e:  # no line of the editor
                continue
            if e["blank"] or not e["pads"]:
                lab.append("===" if "split" in e or "refused" in e else "")
            elif len(e["pads"]) == 1:
                lab.append(str(e["pads"][0]["no"]))
            else:
                nos = [p["no"] for p in e["pads"]]
                lab.append(f"{min(nos)}–{max(nos)}")
        gutter[s] = lab

    pin_objs = [Pin(no=p["no"], name=p["name"], type=p["type"], side=p["side"], line=p["line"],
                    w=p["w"], h=p["h"], pitch=p["pitch"], grouped=p["grouped"], a=p["a"], b=p["b"],
                    cx=p["cx"], cy=p["cy"], x=p["cx"], y=Hh - p["cy"], function=p["function"],
                    drive=p["drive"], variant=p["variant"], cell=p["cell"], domain=p["domain"],
                    package_pin=p.get("package_pin"), nets=p["nets"]) for p in pins]
    per_side = {s: sum(len(e["pads"]) for e in sides[s]) for s in SIDES}
    return Layout(pins=pin_objs, die_width=W, die_height=Hh, core_width=core_w, core_height=core_h,
                  side_length=S, pins_per_side=per_side, counts=counts, warnings=warnings,
                  gutter=gutter, margin=margin, prims=prims, fixed_die=cfg.fixed_die, side_space=space,
                  core_limited=cfg.fixed_core and not cfg.fixed_die,
                  core_margin=pdk.core_margin if pdk else 0.0,
                  ring_depth=H, row_start={"T": Ctb, "B": Ctb, "L": Clr, "R": Clr}, pdk=pdk.name if pdk else "", package=pkg.name if pkg else "",
                  domains=domains, splits=splits, unbonded_leads=unbonded, ring_cells=ring_cells,
                  rails=rails, domain_nets=domain_nets)
