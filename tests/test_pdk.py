# SPDX-FileCopyrightText: 2026 Maximilian Golser and Simon Dorrer
# SPDX-License-Identifier: Apache-2.0
import dataclasses
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import ROOT  # noqa: F401  (sets the import path)

import prep_ic as prep
from prep_ic.model import pdk as pdk_model
from prep_ic.formats.librelane import (bondplan_yaml, chip_core_template_sv, chip_top_sv, config_yaml, librelane_files,
                                               pad_cfg_tcl)
from prep_ic.model.parse import format_entry, infer_function, parse_line


def with_cell(function, **fields):
    """While active, ``ihp-sg13g2`` reads with these fields added to one of its IO cells."""
    base = pdk_model.get_pdk("ihp-sg13g2")
    cells = {**base.cells, function: {**base.cells[function], **fields}}
    return mock.patch.object(pdk_model, "_pdks", lambda: {"ihp-sg13g2": dataclasses.replace(base, cells=cells)})


def with_profile(**fields):
    """While active, ``ihp-sg13g2`` reads with these profile fields changed."""
    base = pdk_model.get_pdk("ihp-sg13g2")
    return mock.patch.object(pdk_model, "_pdks", lambda: {"ihp-sg13g2": dataclasses.replace(base, **fields)})


def compac_like(split=False, package=""):
    """8 pads per side on a 1600 µm IHP die, as in a real tapeout (checked with LibreLane)."""
    p = prep.Project()
    st = p.settings
    st.pdk, st.package = "ihp-sg13g2", package
    st.fixed_die, st.die_width, st.die_height, st.std.pitch = True, 1600, 1600, 115
    p.sides["L"] = ["clk [in]", "rst_n [in]", "enable", "IOVDD", "IOVSS", "VDD", "VSS", "out[8] [out]"]
    p.sides["B"] = [f"out[{i}] [out]" for i in range(8)]
    p.sides["R"] = ["ain[0] [analog]", "", "ain[1] [analog]", "IOVDD", "IOVSS", "VDD", "VSS"]
    if split:
        p.sides["R"] = ["=== ANA", "ain[0] [analog]", "ain[1] [analog]", "AVDD [vdd]", "AVSS [vss]",
                        "AIOVDD [iovdd]", "AIOVSS [iovss]", "=== MAIN"]
    p.sides["T"] = [f"bidir[{i}] [io] [4mA]" for i in range(4)]
    return p


class Syntax(unittest.TestCase):
    def test_function_drive_split(self):
        e = parse_line("DOUT[3] [out] [16mA] @120")
        self.assertEqual((e["name"], e["function"], e["drive"], e["pitch"]), ("DOUT[3]", "out", 16, 120.0))
        self.assertEqual(parse_line("=== ANA"), {"split": True, "domain": "ANA", "cuts": None, "names": {}, "width": None})
        self.assertEqual(parse_line("---")["name"], "---")  # old NC notation still a pad

    def test_split_tags(self):
        self.assertEqual(parse_line("=== ANA [vdd]")["cuts"], ("vdd",))
        self.assertEqual(parse_line("=== ANA [IOVDD] [vdd]")["cuts"], ("vdd", "iovdd"))  # in the order of the rails
        self.assertEqual((parse_line("=== [iovdd]")["domain"], parse_line("=== [iovdd]")["cuts"]), ("", ("iovdd",)))
        e = parse_line("=== ANA [vdd] [vdd]")  # a second tag of one kind stays in the name, a finding
        self.assertEqual((e["domain"], e["cuts"]), ("ANA [vdd]", ("vdd",)))
        self.assertEqual((parse_line("=== ANA [in]")["domain"], parse_line("=== ANA [in]")["cuts"]), ("ANA [in]", None))
        for line in ("=== ANA", "=== ANA [vdd]", "=== ANA [vdd] [iovdd]", "=== [iovdd]", "===", "=== ANA [vdd=VDDA] @5",
                     "=== ANA [vdd=VDDA] [iovdd=IOVDDA]", "=== @20"):
            self.assertEqual(format_entry(parse_line(line)), line)

    def test_split_net_names_and_width(self):
        e = parse_line("=== ANA @5 [VDD=VDDA]")
        self.assertEqual((e["domain"], e["cuts"], e["names"], e["width"]), ("ANA", ("vdd",), {"vdd": "VDDA"}, 5.0))
        self.assertEqual(parse_line("=== ANA [vdd=1V]")["domain"], "ANA [vdd=1V]")  # no identifier, stays in the name
        self.assertEqual(parse_line("=== ANA @0")["domain"], "ANA @0")

    def test_variant_tags(self):
        self.assertEqual(parse_line("CK [in] [schmitt]")["variant"], "schmitt")
        self.assertEqual(parse_line("RF [analog] [noesd]")["variant"], "noesd")
        self.assertIsNone(parse_line("A")["variant"])
        self.assertEqual(format_entry(parse_line("CK [in] [schmitt]")), "CK [in] [schmitt]")

    def test_format_round_trip(self):
        for line in ("DOUT [out] [16mA]", "RF [gsg] [analog] {60x60} @110", "X [d] [io]", "=== ANA"):
            self.assertEqual(format_entry(parse_line(line)), line)

    def test_infer_function(self):
        cases = {("VDDIO", "pwr"): "iovdd", ("VSSD", "gnd"): "vss", ("CLK_IN", "clk"): "in",
                 ("SDO", "dig"): "out", ("RST_N", "dig"): "in", ("GPIO3", "dig"): "inout",
                 ("VREF", "ana"): "analog", ("NC", "nc"): "none"}
        for (name, typ), fn in cases.items():
            self.assertEqual(infer_function(name, typ), fn, name)

    def test_function_sets_type(self):
        lay = prep.Project(sides={"L": ["AVDD [vdd]", "VDD_SENSE [analog]", "X [none]"],
                                 "T": [], "R": [], "B": []}).layout()
        self.assertEqual([p.type for p in lay.pins], ["pwr", "ana", "nc"])


class PdkGeometry(unittest.TestCase):
    def test_ring_and_cells(self):
        lay = compac_like().layout()
        self.assertEqual((lay.die_width, lay.ring_depth, lay.warnings), (1600, 320, []))
        out0 = next(p for p in lay.pins if p.name == "out[0]")
        self.assertEqual((out0.x - 40, out0.y), (357, 105))  # IO cell edge and bondpad centre
        self.assertEqual(out0.cell, "sg13g2_IOPadOut30mA")
        bidir = next(p for p in lay.pins if p.name == "bidir[0]")
        self.assertEqual(bidir.cell, "sg13g2_IOPadInOut4mA")
        for p in lay.pins:
            self.assertEqual((p.x - 40) % 1 if p.side in "TB" else (p.y - 40) % 1, 0, p.name)

    def test_pitch_too_small(self):
        p = compac_like()
        p.settings.std.pitch = 70
        self.assertTrue(any(w.startswith("Pitch smaller than the IO cell") for w in p.layout().warnings))

    def test_cell_width_per_function(self):
        with with_cell("vdd", width=75.0):
            lay = compac_like().layout()
            vdd = next(q for q in lay.pins if q.name == "VDD" and q.side == "L")
            low = vdd.y - 37.5
            self.assertEqual(low % 1, 0)  # the narrower cell stays on the site grid
            self.assertIn(f"{{IO_WEST pad_VDD_0 {low:g}}}", pad_cfg_tcl(lay))

    def test_pitch_warning_uses_the_width_of_each_cell(self):
        with with_cell("vdd", width=75.0), with_cell("vss", width=75.0):
            p = compac_like()
            p.settings.std.pitch = 78
            warnings = [w for w in p.layout().warnings if w.startswith("Pitch smaller")]
            self.assertEqual(len(warnings), 1)
            self.assertIn("(80 µm)", warnings[0])
            supply = [str(q.no) for q in p.layout().pins if q.function in ("vdd", "vss")]
            self.assertFalse(set(supply) & set(warnings[0].split(" at pin ")[1].split(", ")))

    def test_bondpad_inside_the_cell(self):
        with with_profile(bondpad_inset=2.0, bondpad_w=60.0, bondpad_h=60.0):
            lay = compac_like().layout()
            out0 = next(p for p in lay.pins if p.name == "out[0]")  # bottom side, 140 um seal ring spacing
            self.assertEqual((out0.w, out0.h, out0.y), (60.0, 60.0, 140 + 2 + 30))
            self.assertEqual(lay.warnings, [])
            self.assertNotIn("place_bondpad", pad_cfg_tcl(lay))

    def test_bondpad_of_one_cell(self):
        with with_profile(bondpad_inset=2.0, bondpad_w=60.0, bondpad_h=60.0):
            with with_cell("vdd", bondpad={"w": 54.0, "h": 67.0, "inset": 31.0}):
                lay = compac_like().layout()
                vdd = next(p for p in lay.pins if p.name == "VDD" and p.side == "L")
                self.assertEqual((vdd.w, vdd.h, vdd.x), (54.0, 67.0, 140 + 31 + 33.5))
                out = next(p for p in lay.pins if p.name == "out[8]")
                self.assertEqual((out.w, out.h), (60.0, 60.0))

    def test_bondpad_off_centre_along_the_cell(self):
        def centres(cell_fields):
            with with_profile(bondpad_inset=2.0, bondpad_w=60.0, bondpad_h=60.0), with_cell("out", **cell_fields):
                return {q.name: (q.x, q.y) for q in compac_like().layout().pins}
        plain, shifted = centres({}), centres({"bondpad": {"shift": -2.5}})
        for name, side_axis in (("out[0]", 0), ("out[8]", 1)):  # bottom side along x, left side along y
            self.assertEqual(shifted[name][side_axis], plain[name][side_axis] - 2.5, name)
            self.assertEqual(shifted[name][1 - side_axis], plain[name][1 - side_axis], name)

    def test_cell_position_ignores_the_bondpad_shift(self):
        def tcl(cell_fields):
            with with_profile(bondpad_inset=2.0, bondpad_w=60.0, bondpad_h=60.0), with_cell("out", **cell_fields):
                return pad_cfg_tcl(compac_like().layout())
        self.assertEqual(tcl({"bondpad": {"shift": -2.5}}), tcl({}))

    def test_separate_bondpad_stays_between_seal_ring_and_cell(self):
        lay = compac_like().layout()
        self.assertEqual(next(p for p in lay.pins if p.name == "out[0]").y, 105)
        self.assertIn("place_bondpad", pad_cfg_tcl(lay))

    def test_cell_variant_selects_the_master(self):
        with with_cell("in", variants={"schmitt": {"master": "my_schmitt"}}):
            p = compac_like()
            p.sides["L"][0] = "clk [in] [schmitt]"
            lay = p.layout()
            self.assertEqual(lay.pins[0].cell, "my_schmitt")
            self.assertEqual(lay.warnings, [])
            self.assertIn("my_schmitt pad_clk", chip_top_sv(lay))

    def test_cell_variant_brings_its_own_pins_supplies_ties_and_width(self):
        # a variant lays its fields over those of the cell, the rest stays the cell's
        own = {"master": "my_rf", "pins": {"pad": "pad", "analog": "padbare"}, "width": 90.0, "ties": {"TEST": "1'b0"},
               "power_pins": {"vdd": "vdd", "vss": "vss", "iovdd": "iovdd", "iovss": "iovss"}}
        with with_cell("analog", variants={"noesd": own}):
            p = compac_like()
            p.sides["R"][0] = "ain[0] [analog] [noesd]"
            lay = p.layout()
            sv = chip_top_sv(lay)
            pdk = pdk_model.get_pdk("ihp-sg13g2")
            self.assertEqual(lay.warnings, [])
            self.assertEqual((pdk.width_of("analog", "noesd"), pdk.width_of("analog")), (90.0, 80.0))
            rf = re.search(r"my_rf pad_ain_0 \((.*?)\);", sv, re.S).group(1)
            self.assertEqual(set(re.findall(r"\.(\w+)\(", rf)), {"pad", "padbare", "TEST", "vdd", "vss", "iovdd", "iovss"})
            plain = re.search(r"sg13g2_IOPadAnalog pad_ain_1 \((.*?)\);", sv, re.S).group(1)
            self.assertEqual(set(re.findall(r"\.(\w+)\(", plain)), {"pad", "padres", "vdd", "vss", "iovdd", "iovss"})
            self.assertIn(".padbare(ain_padres[0])", rf)  # the core net of the role, whichever pin carries it

    OWN_BONDPAD = {"master": "my_rf", "own_bondpad": True, "pins": {"pad": "pad", "analog": "padbare"},
                   "power_pins": {"vdd": "vdd", "vss": "vss", "iovdd": "iovdd", "iovss": "iovss"}}

    def own_bondpad_layout(self):
        p = compac_like()
        p.sides["R"][0] = "ain[0] [analog] [noesd]"
        return p.layout()

    def test_cell_with_its_own_bond_pad_reaches_out_to_where_the_bondpads_go(self):
        with with_cell("analog", variants={"noesd": self.OWN_BONDPAD}):
            lay = self.own_bondpad_layout()
            pdk = pdk_model.get_pdk("ihp-sg13g2")
            self.assertEqual((pdk.outward_of("analog", "noesd"), pdk.outward_of("analog")), (70.0, 0.0))
        own, plain = (next(q for q in lay.pins if q.name == n) for n in ("ain[0]", "ain[1]"))
        self.assertEqual(own.x, plain.x)  # the bond pad stays where the separate bondpad would be
        cells = [pr for pr in lay.prims if pr["k"] == "rect" and pr.get("style") == "iocell"]
        own_cell = next(pr for pr in cells if pr.get("tag") == f"R:{own.line}")
        plain_cell = next(pr for pr in cells if pr.get("tag") == f"R:{plain.line}")
        self.assertEqual((own_cell["w"], plain_cell["w"]), (250.0, 180.0))  # right side: the depth runs along x
        self.assertEqual(own_cell["x"] + own_cell["w"], lay.die_width - 70.0)

    def test_pad_cfg_moves_it_out_checks_its_supplies_and_places_its_terminal(self):
        with with_cell("analog", variants={"noesd": self.OWN_BONDPAD}):
            tcl = pad_cfg_tcl(self.own_bondpad_layout())
        self.assertIn("{IO_EAST pad_ain_0 pad {iovdd iovss vdd vss}}", tcl)
        self.assertIn("$inst setLocation", tcl)
        abut = tcl.index("\nconnect_by_abutment\n")
        self.assertLess(tcl.index("setLocation"), abut)  # abutment sees the final place
        self.assertLess(abut, tcl.index("is on no net"))
        self.assertIn("lsearch -exact -index 1 $prp_own_bondpad $inst_name", tcl)  # no bondpad cell for it
        self.assertIn("place_io_terminals $inst_name/$pin", tcl)
        self.assertNotIn("prp_own_bondpad", pad_cfg_tcl(compac_like().layout()))  # other rings stay as they were

    def test_own_bond_pad_means_nothing_where_every_cell_has_one(self):
        lay = Sky130A().project().layout()
        pdk = pdk_model.get_pdk("sky130A")
        self.assertEqual(pdk.outward_of("analog"), 0.0)
        self.assertNotIn("prp_own_bondpad", pad_cfg_tcl(lay))

    def test_variant_the_pdk_does_not_have_is_a_warning(self):
        p = compac_like()
        p.sides["L"][0] = "clk [in] [schmitt]"
        lay = p.layout()
        self.assertEqual(lay.pins[0].cell, "sg13g2_IOPadIn")
        self.assertIn("Variant schmitt ignored for pin 1 clk (in)", lay.warnings)

    def test_missing_supply(self):
        p = compac_like()
        p.sides["R"] = ["ain[0] [analog]"]
        p.sides["L"] = ["clk [in]", "VDD", "VSS"]
        self.assertIn("The IO ring has no IOVDD/IOVSS pad", p.layout().warnings)


class PowerDomains(unittest.TestCase):
    def test_domains_wrap_around(self):
        lay = compac_like(split=True).layout()
        self.assertEqual(lay.domains, ["ANA", "MAIN"])
        dom = {p.name: p.domain for p in lay.pins}
        self.assertEqual((dom["ain[0]"], dom["AVDD"], dom["clk"], dom["out[0]"], dom["bidir[3]"]),
                         ("ANA", "ANA", "MAIN", "MAIN", "MAIN"))
        self.assertEqual(lay.warnings, [])

    def test_domain_without_supply(self):
        p = compac_like(split=True)
        p.sides["R"] = ["=== ANA", "ain[0] [analog]", "=== MAIN"]
        self.assertIn("Power domain ANA has no VDD/IOVDD pad", p.layout().warnings)  # the grounds come from MAIN
        p.sides["L"] = [line for line in p.sides["L"] if line not in ("IOVSS", "VSS")]
        w = p.layout().warnings
        self.assertLess(w.index("Power domain ANA has no VDD/IOVDD pad"), w.index("The IO ring has no VSS/IOVSS pad"))

    def test_splits_cut_vdd_and_iovdd(self):
        lay = compac_like(split=True).layout()
        self.assertEqual([(sp.cuts, sp.master) for sp in lay.splits], [(("vdd", "iovdd"), "sg13g2_Powercut2000")] * 2)
        nets = {p.name: p.nets[p.function] for p in lay.pins if p.function in ("vdd", "vss", "iovdd", "iovss")}
        self.assertEqual(nets, {"IOVDD": "IOVDD_MAIN", "IOVSS": "IOVSS", "VDD": "VDD_MAIN", "VSS": "VSS",
                                "AVDD": "VDD_ANA", "AVSS": "VSS", "AIOVDD": "IOVDD_ANA", "AIOVSS": "IOVSS"})
        self.assertEqual(lay.rail("iovdd", "ANA"), "IOVDD_ANA")
        self.assertEqual(lay.rail("vss", "ANA"), "VSS")

    def test_a_split_cuts_what_its_tags_name(self):
        p = compac_like(split=True)
        p.sides["R"][0], p.sides["R"][-1] = "=== ANA [vdd]", "=== MAIN [vdd]"
        lay = p.layout()
        self.assertEqual([sp.master for sp in lay.splits], ["sg13g2_PowercutVdd2000"] * 2)
        self.assertEqual({p.nets["iovdd"] for p in lay.pins}, {"IOVDD"})
        self.assertEqual({p.nets["vdd"] for p in lay.pins}, {"VDD_ANA", "VDD_MAIN"})
        self.assertEqual(lay.warnings, [])
        p.sides["R"][0] = "=== ANA [iovdd]"  # VDD cut once and IOVDD cut once: each stays one net
        lay = p.layout()
        self.assertEqual([sp.master for sp in lay.splits], ["sg13g2_PowercutIOVdd2000", "sg13g2_PowercutVdd2000"])
        self.assertEqual({(p.nets["vdd"], p.nets["iovdd"]) for p in lay.pins}, {("VDD", "IOVDD")})
        self.assertIn("Only one power split cuts VDD: it stays one net around the IO ring", lay.warnings)
        self.assertIn("Only one power split cuts IOVDD: it stays one net around the IO ring", lay.warnings)

    def test_a_cut_the_pdk_has_no_cell_for(self):
        p = compac_like(split=True)
        p.sides["R"][0] = "=== ANA [vss]"
        lay = p.layout()
        self.assertIn("Power split ANA cannot cut VSS on IHP SG13G2, it cuts VDD/IOVDD with sg13g2_Powercut2000",
                      lay.warnings)
        self.assertEqual(lay.splits[0].cuts, ("vdd", "iovdd"))
        self.assertEqual({p.nets["vss"] for p in lay.pins}, {"VSS"})
        p.sides["R"][0] = "=== ANA [vdd] [vss]"  # the cell that cuts most of it and nothing else
        lay = p.layout()
        self.assertIn("Power split ANA cannot cut VDD/VSS on IHP SG13G2, it cuts VDD with sg13g2_PowercutVdd2000",
                      lay.warnings)
        self.assertEqual(lay.splits[0].master, "sg13g2_PowercutVdd2000")

    def test_splits_without_a_pdk(self):
        p = compac_like(split=True)
        p.settings.pdk = ""
        p.sides["R"][0] = "=== ANA [vss]"  # the grounds run through without a PDK too
        lay = p.layout()
        self.assertIn("Power split ANA cannot cut VSS without a PDK, it cuts VDD/IOVDD", lay.warnings)
        self.assertEqual([(sp.cuts, sp.master) for sp in lay.splits], [(("vdd", "iovdd"), "")] * 2)
        self.assertEqual(lay.rail("vss", "ANA"), "VSS")
        p.sides["R"][0] = "=== ANA [vdd]"
        self.assertEqual([sp.cuts for sp in p.layout().splits], [("vdd",), ("vdd", "iovdd")])

    def template(self, east=("=== ANA [vdd=VDDA] @5", "ain[0] [analog]", "VDDA [vdd]", "=== MAIN [vdd=VDD] @5")):
        """The split of the template's tutorial: VDDA on part of the east side, VDD on the rest of the ring."""
        p = prep.Project(sides={"L": ["clk [in]", "VDD", "VSS", "IOVDD", "IOVSS"], "B": ["o[0] [out]", "o[1] [out]"],
                                "R": list(east), "T": ["o[2] [out]"]})
        p.settings.pdk = "ihp-sg13g2"
        return p

    def test_named_nets_of_the_template_split(self):
        lay = self.template().layout()
        self.assertEqual(lay.warnings, [])
        self.assertEqual([(sp.master, sp.b - sp.a) for sp in lay.splits], [("sg13g2_PowercutVdd1000", 5.0)] * 2)
        nets = {q.name: q.nets["vdd"] for q in lay.pins}
        self.assertEqual((nets["ain[0]"], nets["VDDA"], nets["clk"], nets["o[2]"]), ("VDDA", "VDDA", "VDD", "VDD"))
        self.assertEqual(lay.supply_nets(), ["VDDA", "VSS", "IOVDD", "IOVSS", "VDD"])
        sv = chip_top_sv(lay)
        self.assertIn("sg13g2_PowercutVdd1000 powercut_ANA (", sv)
        self.assertNotIn("VDD_", sv)
        cfg = config_yaml(lay)
        self.assertIn("# VDD_NETS: [VDD, VDDA]\n# GND_NETS: [VSS, VSS]\n", cfg)  # the pair of the most pads first

    def test_a_named_net_with_a_supply_pad_missing(self):
        p = self.template(east=("=== ANA [vdd=VDDA]", "ain[0] [analog]", "=== MAIN [vdd=VDD]"))
        self.assertIn("Power domain ANA has no VDD pad", p.layout().warnings)

    def test_a_split_width_the_pdk_has_no_cell_for(self):
        p = self.template(east=("=== ANA [vdd=VDDA] @7", "ain[0] [analog]", "VDDA [vdd]", "=== MAIN [vdd=VDD]"))
        lay = p.layout()
        self.assertIn("Power split ANA: IHP SG13G2 has no 7 µm power cut, it is 10 µm wide", lay.warnings)
        self.assertEqual([sp.master for sp in lay.splits], ["sg13g2_PowercutVdd2000"] * 2)
        p.settings.pdk = ""
        self.assertEqual([sp.b - sp.a for sp in p.layout().splits], [7.0, 10.0])  # any width without a PDK

    def test_a_net_name_on_two_parts_of_the_ring(self):
        p = self.template(east=("=== ANA [vdd=VDDA]", "VDDA [vdd]", "=== MAIN [vdd=VDD]", "=== B [vdd=VDDA]", "X"))
        self.assertIn("Supply net VDDA names 2 separate parts of the IO ring", p.layout().warnings)
        p = self.template(east=("=== ANA [iovdd=VDD]", "VDDA [vdd]", "=== MAIN [iovdd]"))  # VDD runs uncut as well
        self.assertIn("Supply net VDD names 2 separate parts of the IO ring", p.layout().warnings)

    def test_a_net_name_the_export_or_verilog_uses(self):
        form = "has the form of a port, wire or instance name of chip_top.sv"
        for name, finding in [(n, form) for n in ("clk_PAD", "clk_p2c", "d_c2p", "d_c2p_en", "ain_padres", "pad_x",
                                                  "powercut_x", "i_chip_core")] + \
                             [("module", "is a SystemVerilog keyword"), ("ref", "is a SystemVerilog keyword")]:
            p = self.template(east=(f"=== ANA [vdd={name}]", "VDDA [vdd]", "=== MAIN [vdd=VDD]"))
            self.assertIn(f"Supply net {name} {finding}", p.layout().warnings)
        self.assertEqual(self.template().layout().warnings, [])

    def test_a_net_name_of_a_core_port(self):
        port = "has the name of a core port of a signal pad"
        for name, pad in (("AVDD", "AVDD [analog]"), ("d_oe", "d[0] [io]"), ("sel_i", "sel [in]")):
            p = self.template(east=(f"=== ANA [vdd={name}]", pad, "VDDA [vdd]", "=== MAIN [vdd=VDD]"))
            self.assertIn(f"Supply net {name} {port}", p.layout().warnings)
            self.assertEqual(len(re.findall(rf"\b{name}\b", chip_core_template_sv(p.layout()))), 2)  # the collision
        p = self.template(east=("=== ANA [vdd=ain_oe]", "ain [analog]", "VDDA [vdd]", "=== MAIN [vdd=VDD]"))
        self.assertEqual(p.layout().warnings, [])  # an analog pad has no _oe port
        p = self.template(east=("=== ANA [vdd=VDDA]", "VSS [analog]", "VDDA [vdd]", "=== MAIN [vdd=VDD]"))
        self.assertIn(f"Supply net VSS {port}", p.layout().warnings)  # a net no tag names as well

    def test_a_name_on_a_supply_cut_once(self):
        p = self.template(east=("=== ANA [vdd=VDDA]", "ain[0] [analog]", "=== MAIN [iovdd]"))
        lay = p.layout()
        self.assertEqual({q.nets["vdd"] for q in lay.pins}, {"VDDA"})  # one net around the ring, by its name
        self.assertIn("Only one power split cuts VDD: it stays one net around the IO ring", lay.warnings)

    def test_two_splits_start_one_domain_with_other_cuts(self):
        p = prep.Project(sides={"L": ["=== A [vdd]"], "B": ["=== B [vdd]"], "R": ["=== A [iovdd]"], "T": ["=== C [iovdd]"]})
        for s in "LBRT":
            p.sides[s] += ["VDD", "VSS", "IOVDD", "IOVSS"]
        p.settings.pdk = "ihp-sg13g2"
        lay = p.layout()
        used = {n for q in lay.pins for n in q.nets.values()}
        self.assertIn("IOVDD_A", used)  # the segment that the second A starts
        self.assertEqual(used, set(lay.supply_nets()))
        sv = chip_top_sv(lay)
        for net in used:
            self.assertIn(f"inout wire {net}", sv)
        p.sides["R"] = ["=== A [iovdd]", "VDD", "VSS", "IOVSS"]
        self.assertIn("Power domain A has no IOVDD pad", p.layout().warnings)

    def test_core_supplies_of_a_domain_two_splits_start(self):
        p = prep.Project(sides={"L": ["=== A [iovdd]"], "B": ["=== B [iovdd]"], "R": ["=== A [vdd]"], "T": ["=== C [vdd]"]})
        for s in "LBRT":
            p.sides[s] += ["VDD", "VSS", "IOVDD", "IOVSS"]
        p.settings.pdk = "ihp-sg13g2"
        lay = p.layout()
        self.assertEqual(lay.supply_nets(("vdd", "vss")), ["VDD_C", "VSS", "VDD_A"])  # A starts at L on VDD_C
        cfg = config_yaml(lay)
        self.assertNotIn("\nVDD_NETS:", cfg)  # two core supplies to choose from, not the first split's alone
        self.assertIn("# VDD_NETS: [VDD_C, VDD_A]\n# GND_NETS: [VSS, VSS]\n", cfg)

    def test_single_split_warns(self):
        p = compac_like()
        p.sides["R"].append("=== X")
        lay = p.layout()
        self.assertIn("Only one power split: the IO ring is cut once and stays one domain", lay.warnings)
        self.assertEqual({p.nets["vdd"] for p in lay.pins}, {"VDD"})  # one net, the ring is cut once


class SplitPerPdk(unittest.TestCase):
    def test_a_pdk_without_a_split_mechanism_refuses_splits(self):
        with with_profile(split_gap=None, split_cells=()):
            lay = compac_like(split=True).layout()
            self.assertEqual((lay.splits, lay.domains), ([], [""]))
            self.assertIn("Power split ANA, MAIN ignored: IHP SG13G2 has no split mechanism in its profile", lay.warnings)
            tcl = pad_cfg_tcl(lay)
            self.assertNotIn("powercut", tcl)
            self.assertNotIn("None", tcl)
            self.assertIn("connect_by_abutment", tcl)

    def test_refused_split_keeps_the_editor_gutter_aligned(self):
        with with_profile(split_gap=None, split_cells=()):
            lay = compac_like(split=True).layout()
        self.assertEqual(len(lay.gutter["R"]), 8)
        split_lines = [i for i, line in enumerate(compac_like(split=True).physical_lines("R")) if line.startswith("===")]
        self.assertTrue(split_lines)
        for i in split_lines:  # the editor still shows the line as a split, not as a spacer
            self.assertEqual(lay.gutter["R"][i], "===")

    def test_refused_split_without_a_name_reads_as_a_split(self):
        p = prep.Project(sides={"L": ["===", "A", "=== "], "T": [], "R": [], "B": []})
        p.settings.pdk = "gf180mcuD"
        self.assertIn("Power split ===, === ignored: GlobalFoundries gf180mcuD has no split mechanism in its profile",
                      p.layout().warnings)

    def test_the_ihp_profiles_place_power_cuts(self):
        for name in ("ihp-sg13g2", "ihp-sg13cmos5l"):
            pdk = pdk_model.get_pdk(name)
            lib = name[4:]
            self.assertEqual(pdk.split_gap, 10.0)
            self.assertEqual([(c["cuts"], pdk.split_master(c["master"], pdk.split_gap)) for c in pdk.split_cells],
                             [(["vdd", "iovdd"], f"{lib}_Powercut2000"), (["vdd"], f"{lib}_PowercutVdd2000"),
                              (["iovdd"], f"{lib}_PowercutIOVdd2000")])  # the first for a line without a tag
            self.assertEqual({w: pdk.split_master("x{w}", w) for w in pdk.split_widths},
                             {5.0: "x1000", 10.0: "x2000", 20.0: "x4000", 50.0: "x10000"})
        tcl = pad_cfg_tcl(compac_like(split=True).layout())
        self.assertNotIn("PRP_SPLIT_GAP", tcl)  # no gap that leaves the grounds of two domains apart
        self.assertIn("{IO_EAST powercut_ANA 445}", tcl)  # where 0.2.2 left its gaps
        self.assertIn("{IO_EAST powercut_MAIN 1145}", tcl)


class Gf180mcuD(unittest.TestCase):
    def project(self):
        p = prep.Project(sides={"L": ["clk [in]", "out0 [out]", "bi [io]", "ain [analog]"], "T": [], "R": [],
                                "B": ["VDD", "VSS", "DVDD [iovdd]", "DVSS [iovss]"]})
        p.settings.pdk, p.settings.std.pitch = "gf180mcuD", 100
        return p

    def test_geometry_from_the_lef(self):
        pdk = pdk_model.get_pdk("gf180mcuD")
        self.assertEqual((pdk.io_library, pdk.site, pdk.cell_width, pdk.corner, pdk.edge_spacing), ("gf180mcu_fd_io", 0.1, 75.0, (355.0, 355.0), 26.0))
        self.assertEqual((pdk.bondpad_w, pdk.bondpad_h), (60.0, 60.0))

    def test_cells_and_rails(self):
        lay = self.project().layout()
        cells = {q.name: q.cell for q in lay.pins}
        self.assertEqual(cells["clk"], "gf180mcu_fd_io__in_c")
        self.assertEqual({cells["out0"], cells["bi"]}, {"gf180mcu_fd_io__bi_24t"})
        self.assertEqual({cells["VDD"], cells["DVDD"]}, {"gf180mcu_fd_io__dvdd"})
        self.assertEqual({cells["VSS"], cells["DVSS"]}, {"gf180mcu_fd_io__dvss"})
        self.assertEqual((lay.rail("iovdd", ""), lay.rail("iovss", "")), ("VDD", "VSS"))  # the supply pads short the two rings
        self.assertEqual(lay.warnings, [])

    def test_one_pad_per_net_is_a_complete_ring(self):
        # [vdd] and [iovdd] are one cell on one net, so either pair supplies both rails
        for pair in (["VDD", "VSS"], ["DVDD [iovdd]", "DVSS [iovss]"], ["VDD", "DVSS [iovss]"]):
            p = self.project()
            p.sides["B"] = pair
            self.assertEqual(p.layout().warnings, [], pair)
        p.sides["B"] = ["VDD", "DVDD [iovdd]"]
        self.assertEqual(p.layout().warnings, ["The IO ring has no VSS pad"])

    def test_chip_top(self):
        sv = chip_top_sv(self.project().layout())
        for conn in (".PU(1'b0)", ".CS(1'b0)", ".OE(1'b1)", ".IE(1'b0)", ".Y()", ".OE(bi_c2p_en)", ".A(out0_c2p)",
                     ".ASIG5V(ain_PAD)", ".DVDD(VDD)", ".DVSS(VSS)", ".VDD(VDD)"):
            self.assertIn(conn, sv)
        self.assertEqual(sv.count("inout wire VDD"), 1)  # one port although two rail kinds share the net

    def test_config_names_the_cells_for_the_disconnected_pin_check(self):
        # output pads leave Y open, so LibreLane's check has to skip bi_24t, as in the template; a comment, since a key
        # here would replace the user's own list
        cfg = config_yaml(self.project().layout())
        self.assertIn("# - gf180mcu_fd_io__bi_24t", cfg)
        self.assertNotRegex(cfg, r"(?m)^IGNORE_DISCONNECTED_MODULES")
        p = self.project()
        p.sides["L"], p.sides["B"] = ["clk [in]"], ["VDD", "VSS"]
        self.assertNotIn("IGNORE_DISCONNECTED_MODULES", config_yaml(p.layout()))  # no bi_24t in this ring

    def test_supply_cells_connect_only_their_own_pins(self):
        # the LEF and Verilog of dvdd have DVDD, DVSS and VSS, those of dvss DVDD, DVSS and VDD
        sv = chip_top_sv(self.project().layout())
        for inst, pins in (("pad_VDD", {"DVDD", "DVSS", "VSS"}), ("pad_VSS", {"DVDD", "DVSS", "VDD"}),
                           ("pad_DVDD", {"DVDD", "DVSS", "VSS"}), ("pad_DVSS", {"DVDD", "DVSS", "VDD"})):
            block = re.search(rf"\b{inst} \((.*?)\);", sv, re.S).group(1)
            self.assertEqual(set(re.findall(r"\.(\w+)\(", block)), pins, inst)

    def test_schmitt_input(self):
        p = self.project()
        p.sides["L"][0] = "clk [in] [schmitt]"
        self.assertEqual(p.layout().pins[0].cell, "gf180mcu_fd_io__in_s")

    def test_splits_are_refused(self):
        p = self.project()
        p.sides["B"] = ["=== ANA"] + p.sides["B"]
        self.assertEqual(p.layout().splits, [])
        self.assertTrue(any("no split mechanism" in w for w in p.layout().warnings))

    def test_drive_the_cell_cannot_honor_is_a_warning(self):
        p = self.project()
        p.sides["L"][1] = "out0 [out] [4mA]"
        self.assertIn("No 4 mA cell for pin 2 out0, using gf180mcu_fd_io__bi_24t", p.layout().warnings)
        p.sides["L"][1] = "out0 [out] [24mA]"
        self.assertFalse(any("mA" in w for w in p.layout().warnings))


RING_CELLS = ({"name": "conn_a", "master": "slice_a", "width": 20.0, "power_pins": {"vdd": ["VCCHIB", "VCCD"], "iovdd": "VDDIO"}},
              {"name": "conn_b", "master": "slice_b", "width": 20.0, "power_pins": {"iovss": ["VSSA", "VSSIO"]}})


class RingCells(unittest.TestCase):
    def test_placed_before_the_first_io_supply_pad(self):
        with with_profile(ring_cells=RING_CELLS):
            lay = compac_like().layout()
        self.assertEqual([(r.name, r.side) for r in lay.ring_cells], [("conn_a", "L"), ("conn_b", "L")])
        iovdd = next(q for q in lay.pins if q.name == "IOVDD" and q.side == "L")
        a, b = lay.ring_cells
        self.assertEqual((a.b - a.a, a.b, b.b), (20.0, b.a, iovdd.a))  # adjacent, right before the pad
        self.assertEqual(lay.warnings, [])

    def test_the_side_grows_by_their_width(self):
        def side(**fields):
            with with_profile(**fields):
                p = compac_like()
                p.settings.fixed_die = False
                return p.layout().side_length["L"]
        self.assertEqual(side(ring_cells=RING_CELLS) - side(ring_cells=()), 40.0)

    def test_editor_and_pin_numbers_do_not_change(self):
        before = compac_like().layout()
        with with_profile(ring_cells=RING_CELLS):
            p = compac_like()
            lay = p.layout()
        self.assertEqual(lay.gutter, before.gutter)
        self.assertEqual([q.no for q in lay.pins], [q.no for q in before.pins])
        self.assertEqual(p.sides, compac_like().sides)  # nothing is written into the project

    def test_exports(self):
        with with_profile(ring_cells=RING_CELLS):
            lay = compac_like().layout()
            west = config_yaml(lay).split("PAD_WEST: [")[1].split("\n]")[0]
            tcl, sv = pad_cfg_tcl(lay), chip_top_sv(lay)
        self.assertLess(west.index('"pad_IOVDD'), west.index('"conn_b"'))  # the list runs bottom to top, the numbering down
        a = lay.ring_cells[0]
        self.assertIn(f"{{IO_WEST conn_a {lay.die_height - (lay.ring_depth + a.b):g}}}", tcl)
        self.assertIn("slice_a conn_a (", sv)
        for conn in (".VCCHIB(VDD)", ".VCCD(VDD)", ".VDDIO(IOVDD)", ".VSSA(IOVSS)"):
            self.assertIn(conn, sv)

    def test_no_io_supply_pad_no_ring_cells(self):
        with with_profile(ring_cells=RING_CELLS):
            p = compac_like()
            for side in "TRBL":
                p.sides[side] = [line for line in p.sides[side] if "IOVDD" not in line]
            self.assertEqual(p.layout().ring_cells, [])

    def test_no_ring_cells_for_a_profile_without_them(self):
        self.assertEqual(compac_like().layout().ring_cells, [])


class IhpPadbare(unittest.TestCase):
    """``IOPadAnalog`` with the core on ``padbare``, the pad metal without the series resistor of ``padres``."""

    def project(self, pdk="ihp-sg13g2"):
        p = prep.Project(sides={"L": ["ain[0] [analog] [padbare]", "ain[1] [analog]", "RF [gsg] [padbare]", "VDD", "VSS",
                                      "IOVDD", "IOVSS"], "T": [], "R": [], "B": []})
        p.settings.pdk = pdk
        return p

    def test_tag(self):
        self.assertEqual(parse_line("OUT [analog] [padbare]")["variant"], "padbare")
        self.assertEqual(format_entry(parse_line("OUT [analog] [padbare]")), "OUT [analog] [padbare]")

    def test_export(self):
        for pdk, lib in (("ihp-sg13g2", "sg13g2"), ("ihp-sg13cmos5l", "sg13cmos5l")):
            lay = self.project(pdk).layout()
            self.assertEqual(lay.warnings, [], pdk)
            self.assertEqual({q.cell for q in lay.pins if q.function == "analog"}, {f"{lib}_IOPadAnalog"})
            sv = chip_top_sv(lay)
            pads = {m.group(1): m.group(2) for m in re.finditer(rf"{lib}_IOPadAnalog (\w+) \((.*?)\);", sv, re.S)}
            self.assertIn(".padbare(ain_padres[0]),\n        .padres()", pads["pad_ain_0"])  # the other pin left open
            self.assertIn(".padres(ain_padres[1])", pads["pad_ain_1"])
            self.assertNotIn("padbare", pads["pad_ain_1"])
            self.assertIn(".padbare(RF_padres)", pads["pad_RF"])  # the signal pad of a group
        plain = self.project()
        plain.sides["L"] = [line.replace(" [padbare]", "") for line in plain.sides["L"]]
        self.assertEqual(chip_core_template_sv(self.project().layout()), chip_core_template_sv(plain.layout()))

    def test_only_ihp_has_it(self):
        p = self.project("sky130A")
        self.assertIn("Variant padbare ignored for pin 1 ain[0] (analog)", p.layout().warnings)


class IhpRfPad(unittest.TestCase):
    """The RF pad of the IHP chip templates: one cell with its own bond pad and no series resistor."""

    def project(self, pdk="ihp-sg13g2"):
        p = prep.Project(sides={"L": ["RF [gsg] [rfpad]", "ain [analog]", "VDD", "VSS"], "T": ["LO [analog] [rfpad]"], "R": [],
                                "B": ["IOVDD", "IOVSS"]})
        p.settings.pdk, p.settings.std.pitch = pdk, 100
        return p

    def test_cells(self):
        for pdk, lib in (("ihp-sg13g2", "sg13g2"), ("ihp-sg13cmos5l", "sg13cmos5l")):
            lay = self.project(pdk).layout()
            cells = {q.name: q.cell for q in lay.pins}
            self.assertEqual((cells["RF"], cells["LO"]), (f"{lib}_ip__rfpad_70x70",) * 2, pdk)
            self.assertEqual((cells["GND"], cells["ain"]), (f"{lib}_IOPadVss", f"{lib}_IOPadAnalog"), pdk)
            self.assertEqual(lay.warnings, [], pdk)

    def test_bond_pad_stays_where_the_bondpad_goes(self):
        lay = self.project().layout()
        rf, ain = (next(q for q in lay.pins if q.name == n) for n in ("RF", "ain"))
        self.assertEqual((rf.x, ain.x), (105.0, 105.0))  # left side: 140 um seal ring spacing less half the 70 um pad

    def test_export(self):
        lay = self.project().layout()
        sv, tcl, cfg = chip_top_sv(lay), pad_cfg_tcl(lay), config_yaml(lay)
        lo = re.search(r"sg13g2_ip__rfpad_70x70 pad_LO \((.*?)\);", sv, re.S).group(1)
        self.assertEqual(set(re.findall(r"\.(\w+)\(", lo)), {"pad", "padbare", "vdd", "vss", "iovdd", "iovss"})
        self.assertIn(".pad(LO_PAD)", lo)
        self.assertIn("{IO_NORTH pad_LO pad {iovdd iovss vdd vss}}", tcl)
        for entry in ("PAD_LEFS", "PAD_VERILOG_MODELS", "EXTRA_GDS", "LIB"):
            self.assertRegex(cfg, rf"(?m)^# - {entry}: ip/sg13g2_ip__rfpad_70x70/final/")
        self.assertIn("https://github.com/iic-jku/ihp-sg13g2-ams-chip-template", cfg)
        self.assertNotRegex(cfg, r"(?m)^(PAD_LEFS|PAD_VERILOG_MODELS|EXTRA_GDS|LIB):")  # comments, the user's lists stay
        plain = prep.Project(sides={"L": ["ain [analog]", "VDD", "VSS", "IOVDD", "IOVSS"], "T": [], "R": [], "B": []})
        plain.settings.pdk = "ihp-sg13g2"
        self.assertNotIn("rfpad", config_yaml(plain.layout()))

    def test_only_ihp_has_it(self):
        p = self.project()
        p.settings.pdk = "sky130A"
        self.assertIn("Variant rfpad ignored for pin 2 RF (analog)", p.layout().warnings)
        p = self.project()
        p.sides["T"] = ["clk [in] [rfpad]"]
        self.assertTrue(any(w.startswith("Variant rfpad ignored") and "clk (in)" in w for w in p.layout().warnings))

    def test_tag_round_trip(self):
        e = parse_line("LO [analog] [rfpad]")
        self.assertEqual((e["name"], e["variant"]), ("LO", "rfpad"))
        self.assertEqual(format_entry(e), "LO [analog] [rfpad]")


class Sky130A(unittest.TestCase):
    def project(self):
        p = prep.Project(sides={"L": ["clk [in]", "o [out]", "t [tri]", "bi [io]"], "T": ["ain [analog]", "bare [analog] [noesd]"], "R": [],
                                "B": ["VDD", "VSS", "IOVDD", "IOVSS"]})
        p.settings.pdk, p.settings.std.pitch = "sky130A", 100
        return p

    def test_geometry_from_the_lef(self):
        pdk = pdk_model.get_pdk("sky130A")
        self.assertEqual((pdk.io_library, pdk.site, pdk.cell_width, pdk.cell_depth), ("sky130_ef_io", 1.0, 80.0, 200.0))
        self.assertEqual((pdk.width_of("inout"), pdk.width_of("vdd"), pdk.width_of("analog")), (80.0, 75.0, 75.0))

    def test_left_and_right_rows_start_after_the_taller_corner(self):
        # the corner cell is 200 x 204 um, so OpenROAD starts the bottom and top rows at x 200
        # and the left and right rows at y 204
        self.assertEqual(pdk_model.get_pdk("sky130A").corner, (200.0, 204.0))
        p = prep.Project(sides={"L": ["a [in] @80", "b [in] @80"], "B": ["c [in] @80", "d [in] @80"], "R": [], "T": []})
        p.settings.pdk, p.settings.align = "sky130A", "start"
        lay = p.layout()
        pins = {q.name: q for q in lay.pins}
        self.assertEqual(pins["a"].y + 2.5 + 40, lay.die_height - 204)  # top of the left row, bond pad 2.5 um below the cell centre
        self.assertEqual(pins["c"].x + 2.5 - 40, 200)                    # start of the bottom row
        tcl = pad_cfg_tcl(lay)
        self.assertIn(f"{{IO_WEST pad_a {lay.die_height - 204 - 80:g}}}", tcl)
        self.assertIn("{IO_SOUTH pad_c 200}", tcl)

    def test_fixed_die_left_and_right_sides_have_8_um_less_room(self):
        p = self.project()
        p.settings.fixed_die, p.settings.die_width, p.settings.die_height = True, 1240, 1240
        lay = p.layout()
        self.assertEqual(lay.side_space, {"T": 840.0, "B": 840.0, "L": 832.0, "R": 832.0})
        self.assertEqual((lay.die_width, lay.die_height), (1240.0, 1240.0))

    def test_square_die_stays_square(self):
        lay = self.project().layout()
        self.assertEqual(lay.die_width, lay.die_height)
        self.assertEqual(lay.side_space["T"] - lay.side_space["L"], 8.0)

    def test_cells(self):
        lay = self.project().layout()
        cells = {q.name: q.cell for q in lay.pins}
        self.assertEqual({cells["clk"], cells["o"], cells["t"], cells["bi"]}, {"sky130_ef_io__gpiov2_pad"})
        self.assertEqual(cells["ain"], "sky130_ef_io__analog_esd_pad")
        self.assertEqual(cells["bare"], "sky130_ef_io__analog_noesd_pad")
        self.assertEqual(cells["VDD"], "sky130_ef_io__vccd_lvc_clamped_pad")
        self.assertEqual(lay.warnings, [])

    def test_gpio_bond_pad_is_off_centre_in_its_cell(self):
        lay = self.project().layout()
        pdk = pdk_model.get_pdk("sky130A")
        self.assertEqual((pdk.bondpad_shift("out"), pdk.bondpad_shift("vdd")), (-2.5, 0.03))
        clk = lay.pins[0]  # left side, the row runs along y
        self.assertEqual((clk.y + 2.5 - 40) % 1, 0)  # the cell stays on the 1 um site grid

    def test_the_connect_slices_are_added(self):
        lay = self.project().layout()
        self.assertEqual(len(lay.ring_cells), 2)
        self.assertEqual({r.b - r.a for r in lay.ring_cells}, {20.0})

    def test_the_connect_slices_carry_their_name_in_the_chip_view(self):
        lay = self.project().layout()
        texts = {pr["text"]: pr for pr in lay.prims if pr["k"] == "text"}
        for rc in lay.ring_cells:
            label = texts[rc.name]
            cell = next(pr for pr in lay.prims if pr["k"] == "rect" and pr.get("style") == "iocell" and not pr.get("tag")
                        and abs(pr["x"] + pr["w"] / 2 - label["x"]) < 1e-6 and abs(pr["y"] + pr["h"] / 2 - label["y"]) < 1e-6)
            across, along = (cell["w"], cell["h"]) if rc.side in "TB" else (cell["h"], cell["w"])
            self.assertEqual((label["angle"], label["anchor"]), (90 if rc.side in "TB" else 0, "center"))  # along the depth
            self.assertLessEqual(label["size"], across)                       # fits the 20 um cell
            self.assertLessEqual(label["size"] * 0.62 * len(rc.name), along)  # and its depth
        self.assertFalse(any(pr["k"] == "text" and pr["text"].startswith("connect") for pr in compac_like().layout().prims))

    def test_chip_top(self):
        sv = chip_top_sv(self.project().layout())
        for conn in (".OE_N(~bi_c2p_en)", ".OE_N(~t_c2p_en)", ".DM(3'b001)", ".DM(3'b110)", ".HLD_H_N(pad_clk_TIE_HI_ESD)",
                     ".ENABLE_INP_H(pad_clk_TIE_LO_ESD)", ".VCCHIB(VDD)", ".VSWITCH(IOVDD)", ".VCCD_PAD(VDD)", ".P_CORE(ain_padres)"):
            self.assertIn(conn, sv)
        self.assertIn("wire pad_clk_TIE_HI_ESD;", sv)
        self.assertIn("sky130_ef_io__connect_vdda_vddio_and_vssa_vssio_slice_20um", sv)

    def test_config_names_the_cells_for_the_disconnected_pin_check(self):
        cfg = config_yaml(self.project().layout())
        hint = cfg[cfg.index("IGNORE_DISCONNECTED_MODULES"):]
        self.assertEqual(re.findall(r"(?m)^# - (\S+)$", hint),
                         ["sky130_ef_io__analog_esd_pad", "sky130_ef_io__analog_noesd_pad",
                          "sky130_ef_io__connect_vcchib_vccd_and_vswitch_vddio_slice_20um",
                          "sky130_ef_io__connect_vdda_vddio_and_vssa_vssio_slice_20um"])
        ihp = prep.Project(sides={"L": ["a [analog]", "o [out]", "VDD", "VSS", "IOVDD", "IOVSS"], "T": [], "R": [], "B": []})
        ihp.settings.pdk = "ihp-sg13g2"
        self.assertNotIn("IGNORE_DISCONNECTED_MODULES", config_yaml(ihp.layout()))

    def test_no_drive_variants(self):
        p = self.project()
        p.sides["L"][1] = "o [out] [4mA]"
        self.assertIn("Drive strength ignored for pin 2 o (out)", p.layout().warnings)

    def test_group_options_belong_to_the_signal_pad(self):
        # the GND shields of an RF group take no variant and no drive, so neither warns for them
        for pdk, line, signal, cell in (("sky130A", "RF [gsg] [noesd]", "RF", "sky130_ef_io__analog_noesd_pad"),
                                        ("ihp-sg13g2", "DOUT [gsg] [d] [16mA]", "DOUT", "sg13g2_IOPadOut16mA")):
            p = prep.Project(sides={"L": [line, "VDD", "VSS", "IOVDD", "IOVSS"], "T": [], "R": [], "B": []})
            p.settings.pdk = pdk
            lay = p.layout()
            self.assertEqual(lay.warnings, [], pdk)
            self.assertEqual({q.name: q.cell for q in lay.pins if q.name == signal}, {signal: cell})
            self.assertEqual([(q.drive, q.variant) for q in lay.pins if q.name == "GND"], [(None, None)] * 2)

    def test_splits_are_refused(self):
        p = self.project()
        p.sides["B"] = ["=== ANA"] + p.sides["B"]
        self.assertEqual(p.layout().splits, [])


class WaferSpaceSlots(unittest.TestCase):
    SLOTS = {"0p5x0p5": (1936, 2531, 56), "0p5x1": (1936, 5122, 72), "1x0p5": (3932, 2531, 72), "1x1": (3932, 5122, 74)}

    def test_pads_spread_as_the_template_ring_spreads_them(self):
        # LibreLane's ring leaves equal gaps between the 75 um cells, floored to 1 um, and splits the rest between both ends
        for slot in self.SLOTS:
            lay = prep.load(ROOT / "examples" / f"wafer_space_slot_{slot}.json").layout()
            for s in "TRBL":
                with self.subTest(slot=slot, side=s):
                    lows = sorted(round((q.x if s in "TB" else q.y) - 37.5, 3) for q in lay.pins if q.side == s)
                    n, space = len(lows), lay.side_space[s]
                    g = (space - 75 * n) // (n + 1)
                    first = 381 + g + (space - 75 * n - (n + 1) * g) / 2
                    self.assertEqual(lows, [round(first + i * (g + 75), 3) for i in range(n)])

    def test_findings_are_those_of_the_template_pad_order(self):
        # three slots put an analog pad next to a digital one, which check reports as a planning hint
        expected = {"0p5x0p5": ["Sensitive pad next to noisy pad: analog[0] – bidir[26]"], "0p5x1": [],
                    "1x0p5": ["Sensitive pad next to noisy pad: analog[3] – input[0]"],
                    "1x1": ["Sensitive pad next to noisy pad: analog[0] – bidir[39]"]}
        for slot, found in expected.items():
            self.assertEqual(prep.findings(prep.load(ROOT / "examples" / f"wafer_space_slot_{slot}.json")), found, slot)

    def test_every_slot(self):
        for slot, (w, h, pads) in self.SLOTS.items():
            with self.subTest(slot):
                p = prep.load(ROOT / "examples" / f"wafer_space_slot_{slot}.json")
                lay = p.layout()
                self.assertEqual((lay.die_width, lay.die_height, len(lay.pins), lay.fixed_die), (w, h, pads, True))
                self.assertEqual((p.settings.pdk, lay.warnings, p.load_warnings), ("gf180mcuD", [], []))

    def test_supply_pads_are_locked_and_signals_are_not(self):
        p = prep.load(ROOT / "examples" / "wafer_space_slot_1x1.json")
        lines = [line for side in "TRBL" for line in p.sides[side]]
        supply = [line for line in lines if "vdd]" in line or "vss]" in line]
        self.assertTrue(supply and all("[lock]" in line for line in supply))
        self.assertFalse(any("[lock]" in line for line in lines if line not in supply))


class Packaging(unittest.TestCase):
    def test_qfn_one_to_one(self):
        p = compac_like(package="OP_QFN32_A4_FIT")
        p.sides["R"] = ["IOVDD", "IOVSS", "VDD", "VSS", "a", "b", "c", "d"]
        p.sides["T"] += ["e", "f", "g", "h"]
        lay = p.layout()
        self.assertEqual([x.package_pin for x in lay.pins], [x.no for x in lay.pins])
        self.assertEqual(lay.unbonded_leads, [])

    def test_fewer_pads_are_centred(self):
        lay = compac_like(package="OP_QFN32_A4_FIT").layout()
        top = sorted(lay.pins_on("T"), key=lambda x: -x.x)  # counter-clockwise: right to left
        self.assertEqual([x.package_pin for x in top], [27, 28, 29, 30])
        self.assertIn(25, lay.unbonded_leads)

    def test_bonds_across_a_corner(self):
        # 17 pads on each long side of the slot, 14 leads per QFN56 side: the three last pads of a long side take
        # the first leads of the next side, as the bondplan of the gf180mcuD template does
        p = prep.load(ROOT / "examples" / "wafer_space_slot_0p5x0p5.json")
        p.settings.package = "OP_QFN56_A4_FIT"
        lay = p.layout()
        self.assertEqual((lay.warnings, lay.unbonded_leads), ([], []))
        self.assertEqual([x.package_pin for x in lay.pins], [x.no for x in lay.pins])
        west = sorted(lay.pins_on("L"), key=lambda x: x.y)  # south to north
        self.assertEqual([x.package_pin for x in west[:4]], [17, 16, 15, 14])  # 15 to 17 are bottom leads
        text = bondplan_yaml(lay)
        self.assertRegex(text, r'\n  15:\s+"bidir_PAD\[35\]"\s+# die pin 15 bidir\[35\], left side of the die\n')
        self.assertRegex(text, r'\n  14:\s+"bidir_PAD\[34\]"\s+# die pin 14 bidir\[34\]\n')

    def test_pads_without_a_free_lead(self):
        p = compac_like(package="OP_QFN16_A4_FIT")
        p.sides = {"L": [f"a{i}" for i in range(6)], "B": ["b0", "b1", "b2"], "R": [], "T": []}
        lay = p.layout()
        pin = {x.name: x.package_pin for x in lay.pins}
        self.assertEqual([pin[n] for n in ("a3", "a4", "a5", "b0", "b1", "b2")], [4, 5, None, 6, 7, 8])  # leads 5 to 8 are bottom
        self.assertIn("6 pads on the left side, but OP_QFN16_A4_FIT has 4 leads there and 1 free on the bottom side", lay.warnings)
        p.sides["B"] += ["b3"]  # the bottom side is full: nothing moves
        self.assertIn("6 pads on the left side, but OP_QFN16_A4_FIT has 4 leads there", p.layout().warnings)

    def test_lcc_pin1_top_centre(self):
        leads = prep.get_package("JLCC44_A4").leads()
        self.assertEqual(leads["T"], [40, 41, 42, 43, 44, 1, 2, 3, 4, 5, 6])
        self.assertEqual(leads["L"][0], 7)


class LibreLaneOutput(unittest.TestCase):
    def test_needs_pdk(self):
        with self.assertRaises(ValueError):
            librelane_files(prep.Project.example())

    def test_names_match_between_files(self):
        lay = compac_like(split=True).layout()
        cfg, sv, tcl = config_yaml(lay), chip_top_sv(lay), pad_cfg_tcl(lay)
        listed = re.findall(r'"((?:pad|powercut)_\w+)"', cfg)
        self.assertEqual(len(listed), sum(1 for p in lay.pins if p.cell) + 2)
        instances = re.findall(r"^\s+sg13g2_\w+ ((?:pad|powercut)_\w+) \($", sv, re.M)
        self.assertEqual(sorted(listed), sorted(instances))
        placed = re.findall(r"\{IO_\w+ ((?:pad|powercut)_\w+) [\d.]+\}", tcl)
        self.assertEqual(sorted(placed), sorted(listed))
        self.assertIn("powercut_ANA", listed)

    def test_config_values(self):
        cfg = config_yaml(compac_like().layout())
        self.assertIn("DIE_AREA: [0, 0, 1600, 1600]", cfg)
        self.assertIn("CORE_AREA: [365, 365, 1235, 1235]", cfg)
        self.assertIn("PAD_CFG: dir::pad_cfg.tcl", cfg)
        west = cfg.split("PAD_WEST: [")[1].split("\n]")[0]
        self.assertLess(west.index("pad_out_8"), west.index("pad_clk"))  # bottom to top

    def test_several_supply_pins_per_rail(self):
        pins = {"iovdd": ["VDDIO", "VSWITCH"], "iovss": "VSSIO", "vdd": ["VCCD", "VCCHIB"], "vss": ["VSSD"]}
        with with_profile(power_pins=pins):
            sv = chip_top_sv(compac_like().layout())
        for conn in (".VDDIO(IOVDD)", ".VSWITCH(IOVDD)", ".VSSIO(IOVSS)", ".VCCD(VDD)", ".VCCHIB(VDD)", ".VSSD(VSS)"):
            self.assertIn(conn, sv)
        self.assertNotIn(".iovdd(", sv)

    def test_supply_pins_of_one_cell(self):
        with with_cell("iovdd", power_pins={"iovdd": ["DVDD"], "iovss": ["DVSS"], "vss": ["VSS"]}):
            sv = chip_top_sv(compac_like().layout())
        block = sv[sv.index("sg13g2_IOPadIOVdd"):].split(");")[0]
        self.assertIn(".DVDD(IOVDD)", block)
        self.assertNotIn(".vdd(", block)  # this cell has no pin for the core supply
        self.assertIn(".vdd(VDD)", sv)  # the others keep the PDK-wide map

    def test_tied_control_pins(self):
        ties = {"DM": "3'b110", "IN_H": None, "HLD_H_N": "@TIE_HI_ESD", "TIE_HI_ESD": "@TIE_HI_ESD"}
        with with_cell("inout", ties=ties):
            sv = chip_top_sv(compac_like().layout())
        block = sv[sv.index("sg13g2_IOPadInOut4mA pad_bidir_0 "):].split(");")[0]
        for conn in (".DM(3'b110)", ".IN_H()", ".HLD_H_N(pad_bidir_0_TIE_HI_ESD)", ".TIE_HI_ESD(pad_bidir_0_TIE_HI_ESD)",
                     ".c2p_en(bidir_c2p_en[0])"):
            self.assertIn(conn, block)
        self.assertEqual(sv.count("wire pad_bidir_0_TIE_HI_ESD;"), 1)

    def test_core_ports_do_not_change_with_ties(self):
        base = chip_core_template_sv(compac_like().layout())
        with with_cell("inout", ties={"CS": "1'b0"}):
            self.assertEqual(chip_core_template_sv(compac_like().layout()), base)

    def test_active_low_output_enable(self):
        pins = {"pad": "PAD", "in": "IN", "out": "OUT", "oe": "OE_N"}
        with with_cell("inout", pins=pins, active_low=["oe"]):
            lay = compac_like().layout()
            sv = chip_top_sv(lay)
            core = chip_core_template_sv(lay)
        self.assertIn(".OE_N(~bidir_c2p_en[0])", sv)
        self.assertIn("output logic [3:0] bidir_oe", core)  # the core port stays active high

    def test_rail_names_per_pdk(self):
        rails = {"vdd": "VDD", "vss": "VSS", "iovdd": "DVDD", "iovss": "DVSS"}
        with with_profile(rails=rails):
            lay = compac_like(package="OP_QFN32_A4_FIT").layout()
            sv = chip_top_sv(lay)
            self.assertIn("inout wire DVDD", sv)
            self.assertIn(".iovdd(DVDD)", sv)
            self.assertNotIn(".iovdd(IOVDD)", sv)
            self.assertRegex(bondplan_yaml(lay), r'\n  4:\s+"DVDD"')
            p = compac_like()
            p.sides["R"] = ["ain[0] [analog]"]
            p.sides["L"] = ["clk [in]", "VDD", "VSS"]
            self.assertIn("The IO ring has no DVDD/DVSS pad", p.layout().warnings)

    def test_two_functions_on_one_master(self):
        with with_cell("vdd", master="sg13g2_IOPadIOVdd"):
            lay = compac_like().layout()
        self.assertEqual({q.cell for q in lay.pins if q.function in ("vdd", "iovdd")}, {"sg13g2_IOPadIOVdd"})
        self.assertEqual(lay.warnings, [])

    def test_core_net_on_the_pad_pin(self):
        with with_cell("analog", pins={"pad": "ASIG5V", "analog": "ASIG5V"}):
            lay = compac_like().layout()
            sv = chip_top_sv(lay)
        self.assertEqual(sv.count(".ASIG5V(ain_PAD[0])"), 1)  # one connection, not one per role
        self.assertNotIn("ain_padres", sv)
        self.assertIn(".ain(ain_PAD)", sv)

    def test_a_bus_that_mixes_functions(self):
        """Every core port spans the whole bus, whichever pad comes first, so old cores keep their ports."""
        io, out = [f"x[{i}] [io]" for i in (7, 6, 5, 4)], [f"x[{i}] [out]" for i in (3, 2, 1, 0)]
        for order in (io + out, out[::-1] + io[::-1]):
            p = compac_like()
            p.sides["T"] = order
            lay = p.layout()
            self.assertEqual(re.findall(r"^\s+((?:input|output) logic \S+ x_\w+.*)$", chip_core_template_sv(lay), re.M),
                             ["input logic [7:0] x_i,  // no pad drives bits 3:0, tied to 0",
                              "output logic [7:0] x_o,", "output logic [7:0] x_oe  // no pad reads bits 3:0"])
            sv = chip_top_sv(lay)
            self.assertEqual(re.findall(r"assign (x_p2c\[\d+\]) = 1'b0;", sv), [f"x_p2c[{k}]" for k in (3, 2, 1, 0)])

    def test_every_connected_bit_is_declared_and_every_core_input_bit_driven(self):
        buses = {"io then out": ["x[3] [io]", "x[2] [io]", "x[1] [out]", "x[0] [out]"],
                 "out then io": ["x[0] [out]", "x[1] [io]"], "in and out": ["x[1] [in]", "x[0] [out]"],
                 "tri then out": ["x[1] [tri]", "x[0] [out]"], "out then tri": ["x[0] [out]", "x[1] [tri]"],
                 "interleaved": ["x[3] [io]", "x[2] [out]", "x[1] [io]", "x[0] [out]"],
                 "gap": ["x[2] [in]", "x[0] [in]"]}
        for pdk in ("ihp-sg13g2", "ihp-sg13cmos5l", "sky130A", "gf180mcuD"):
            for bus, pads in buses.items():
                with self.subTest(pdk=pdk, bus=bus):
                    p = prep.Project()
                    p.settings.pdk = pdk
                    p.sides["L"], p.sides["T"] = ["IOVDD", "IOVSS", "VDD", "VSS"], pads
                    sv = chip_top_sv(p.layout())
                    bits = {n: set(range(int(lo), int(hi) + 1)) for hi, lo, n in re.findall(r"wire \[(\d+):(\d+)\] (\w+)", sv)}
                    used = {(n, int(k)) for n, k in re.findall(r"\.\w+\(~?(\w+)\[(\d+)\]\)", sv)}
                    for n, k in used:
                        self.assertIn(k, bits.get(n, ()), f"{n}[{k}] is not declared")
                    for n in (n for n in bits if n.startswith("x_")):
                        self.assertEqual(bits[n], bits["x_PAD"], f"{n} does not span the bus")
                    driven = used | {(n, int(k)) for n, k in re.findall(r"assign (\w+)\[(\d+)\] = ", sv)}
                    if "x_p2c" in bits:
                        self.assertEqual({k for n, k in driven if n == "x_p2c"}, bits["x_p2c"])

    def test_core_net_on_the_pad_pin_of_a_mixed_bus(self):
        p = prep.Project()
        p.settings.pdk = "gf180mcuD"
        p.sides["L"], p.sides["T"] = ["IOVDD", "IOVSS", "VDD", "VSS"], ["a[3] [analog]", "a[2] [analog]", "a[1] [in]", "a[0] [analog]"]
        lay = p.layout()
        sv = chip_top_sv(lay)
        self.assertIn(".a({a_PAD[3:2], a_padres[1], a_PAD[0]})", sv)  # not a_PAD[1], the pad of the input cell
        self.assertIn("wire [1:1] a_padres;", sv)
        self.assertIn("inout wire [3:0] a  // no pad connects bit 1", chip_core_template_sv(lay))

    def test_a_signal_name_used_alone_and_as_a_bus(self):
        p = compac_like()
        p.sides["T"] = ["s [in]", "s[1] [out]"]
        lay = p.layout()
        sv = chip_top_sv(lay)
        self.assertIn("Signal name used alone and as a bus: s", lay.warnings)
        self.assertEqual(re.findall(r"\.pad\((s\w*)\)", sv) + re.findall(r"\.pad\((s\w*)\[1\]\)", sv), ["s_PAD", "s_2_PAD"])
        self.assertIn("// Note: pin 24 s[1]: s is also a single signal, port renamed to s_2_PAD", sv)

    def test_chip_top_ports(self):
        sv = chip_top_sv(compac_like(split=True).layout())
        for decl in ("inout wire [8:0] out_PAD", "inout wire [1:0] ain_PAD", "inout wire VDD_ANA",
                     ".bidir_oe(bidir_c2p_en)", ".padres(ain_padres[1])"):
            self.assertIn(decl, sv)

    def test_power_cut_instances(self):
        p = compac_like(split=True)
        sv = chip_top_sv(p.layout())
        block = sv[sv.index("sg13g2_Powercut2000 powercut_ANA ("):].split(");")[0]
        self.assertEqual(re.findall(r"\.\w+\(\w+\)", block), [".iovss(IOVSS)", ".vss(VSS)"])  # no pin for what it cuts
        self.assertIn("// power split ANA: cuts vdd and iovdd, not a pad", sv)
        for decl in ("inout wire VDD_ANA", "inout wire IOVDD_MAIN", "inout wire VSS,", ".vss(VSS)"):
            self.assertIn(decl, sv)
        self.assertNotIn("VSS_ANA", sv)
        p.sides["R"][-1] = "=== MAIN [vdd]"  # IOVDD cut once stays one net through both cuts
        sv = chip_top_sv(p.layout())
        block = sv[sv.index("sg13g2_PowercutVdd2000 powercut_MAIN ("):].split(");")[0]
        self.assertEqual(re.findall(r"\.\w+\(\w+\)", block), [".iovdd(IOVDD)", ".iovss(IOVSS)", ".vss(VSS)"])

    def test_power_cut_passes_the_net_of_its_segment(self):
        p = prep.Project(sides={"L": ["=== A"], "B": ["=== B"], "R": ["=== C [vdd]"], "T": []})
        for s in "LBRT":
            p.sides[s] += ["VDD", "VSS", "IOVDD", "IOVSS"]
        p.settings.pdk = "ihp-sg13g2"
        sv = chip_top_sv(p.layout())
        block = sv[sv.index("sg13g2_PowercutVdd2000 powercut_C ("):].split(");")[0]
        self.assertEqual(re.findall(r"\.\w+\(\w+\)", block), [".iovdd(IOVDD_B)", ".iovss(IOVSS)", ".vss(VSS)"])

    def test_power_cut_on_the_disconnected_pin_list(self):
        with with_profile(ignore_disconnected=("sg13g2_Powercut2000",)):
            self.assertIn("# - sg13g2_Powercut2000", config_yaml(compac_like(split=True).layout()))
            self.assertNotIn("Powercut", config_yaml(compac_like().layout()))

    def test_pdn_hints_for_a_macro_on_another_pair(self):
        from prep_ic.model.floorplan import Macro, MacroDef, MacroPin
        p = PowerDomains().template()
        pins = [MacroPin("VPWR", "INOUT", "POWER", 0, 0), MacroPin("VGND", "INOUT", "GROUND", 0, 0),
                MacroPin("AGND", "INOUT", "GROUND", 0, 0)]
        two = [MacroPin("VPWR", "INOUT", "POWER", 0, 0), MacroPin("VPWR2", "INOUT", "POWER", 0, 0),
               MacroPin("VGND", "INOUT", "GROUND", 0, 0)]
        p.floorplan.macros = [Macro("inverter2", cache=MacroDef("inverter_top", 100.0, 100.0, pins), path="x"),
                              Macro("dig", cache=MacroDef("dig", 100.0, 100.0), path="y"),
                              Macro("box", cache=MacroDef("box", 100.0, 100.0)),  # a placeholder, no instance
                              Macro("old", cache=MacroDef("old", 100.0, 100.0), path="z"),
                              Macro("two", cache=MacroDef("two", 100.0, 100.0, two), path="w"),
                              Macro("bare", cache=MacroDef("bare", 100.0, 100.0), path="v")]  # no supply pins in LEF
        for m, domain in zip(p.floorplan.macros, ("ANA", "MAIN", "ANA", "GONE", "ANA", "ANA")):
            m.domain = domain
        cfg = librelane_files(p)["padring_config.yaml"]
        self.assertIn('# PDN_MACRO_CONNECTIONS:\n# - "i_chip_core.inverter2 VDDA VSS VPWR VGND"\n'
                      '# - "i_chip_core.inverter2 VDDA VSS VPWR AGND"\n'
                      '# - "i_chip_core.two VDDA VSS VPWR VGND"\n# - "i_chip_core.two VDDA VSS VPWR2 VGND"\n'
                      '# - "i_chip_core.bare VDDA VSS VDD VSS"\n#', cfg)
        for m in ("dig", "box", "old"):  # on the first pair, no LEF, a domain no split starts
            self.assertNotIn(f"i_chip_core.{m} ", cfg)
        self.assertIn("# 45 µm core margin, or keep a domain off the rings with straps in pdn_cfg.tcl.", cfg)
        self.assertNotIn("PDN_MACRO", config_yaml(compac_like().layout()))

    def test_power_cut_in_the_row_list(self):
        east = config_yaml(compac_like(split=True).layout()).split("PAD_EAST: [")[1].split("\n]")[0]
        self.assertIn('"powercut_ANA",', east)
        self.assertIn("# sg13g2_Powercut2000, power split ANA, cuts vdd and iovdd", east)
        self.assertLess(east.index("powercut_ANA"), east.index("pad_ain_0"))  # bottom to top

    def test_core_supplies_of_the_domains(self):
        p = compac_like(split=True)
        cfg = config_yaml(p.layout())
        self.assertIn("# VDD_NETS: [VDD_MAIN, VDD_ANA]\n# GND_NETS: [VSS, VSS]\n", cfg)  # by index, most pads first
        self.assertIn("#   IOVDD_ANA, IOVDD_MAIN, IOVSS, VDD_ANA, VDD_MAIN, VSS\n", cfg)
        core = chip_core_template_sv(p.layout())
        self.assertEqual(re.findall(r"inout wire (\w+)", core), ["VDD_ANA", "VSS", "VDD_MAIN"])
        sv = chip_top_sv(p.layout())
        self.assertEqual(sv.count(".VSS(VSS)"), 1)
        p.sides["R"][0], p.sides["R"][-1] = "=== ANA [iovdd]", "=== MAIN [iovdd]"  # one core supply for both domains
        cfg = config_yaml(p.layout())
        self.assertIn("\nVDD_NETS: [VDD]\nGND_NETS: [VSS]\n", cfg)

    def test_two_splits_start_one_domain(self):
        p = compac_like(split=True)
        p.sides["R"][-1] = "=== ANA"
        lay = p.layout()
        sv, tcl = chip_top_sv(lay), pad_cfg_tcl(lay)
        for inst in ("powercut_ANA_0", "powercut_ANA_1"):
            self.assertIn(f" {inst} (", sv)
            self.assertIn(f" {inst} ", tcl)

    def test_bondplan_labels_follow_the_nets(self):
        text = bondplan_yaml(compac_like(split=True, package="OP_QFN32_A4_FIT").layout())
        self.assertIn('"VDD_ANA"', text)
        self.assertIn('"VSS"', text)
        self.assertNotIn("VSS_", text)

    def test_bondplan(self):
        text = bondplan_yaml(compac_like(package="OP_QFN32_A4_FIT").layout())
        self.assertIn("PACKAGE_NAME: OP_QFN32_A4_FIT", text)
        self.assertRegex(text, r'\n  1:\s+"clk_PAD"')
        self.assertRegex(text, r'\n  4:\s+"IOVDD"')
        self.assertRegex(text, r'\n  25:\s+~\s+# not bonded')
        self.assertNotIn('"~"', text)  # the string "~" would be taken for a pad name

    # OpenDB objects as Tcl commands that answer each method from a dict
    TCL_MOCK = r"""
proc puts {args} {}
namespace eval odb {}
set log {}
proc new {name args} { interp alias {} $name {} obj $args }
proc obj {fields method args} {
    set value [dict get $fields $method]
    if { [llength $args] } { return [dict get $value [lindex $args 0]] }
    return $value
}
proc place_io_terminals {term} { lappend ::log [list terminal $term] }
proc odb::dbBPin_create {bterm} { lappend ::log [list bpin $bterm]; return bpin }
proc odb::dbBox_create {bpin layer args} { lappend ::log [list box $layer {*}$args] }
proc bpin {method args} { lappend ::log [list $method {*}$args] }
set block [new block findInst {pad_io io pad_vdd vdd}]
new io getMaster gpio getName pad_io
new gpio getName sky130_ef_io__gpiov2_pad
new vdd getMaster vccd getName pad_vdd getOrigin {1000 2000} getOrient R90 findITerm {VCCD bus}
new vccd getName sky130_ef_io__vccd_lvc_clamped_pad
new bus getNet net getMTerm mterm
new net get1stBTerm bterm getName VDD
new bterm getName VDD
new mterm getMPins mpin
new mpin getGeometry box
new box getTechLayer met3 xMin 10 yMin 20 xMax 30 yMax 60
set prp_pads {{IO_WEST pad_io 100} {IO_SOUTH pad_vdd 300}}
set ::env(PAD_PLACE_IO_TERMINALS) "sky130_ef_io__gpiov2_pad/PAD sky130_ef_io__vccd_lvc_clamped_pad/VCCD_PAD sky130_ef_io__vccd_lvc_clamped_pad/VCCD"
"""

    def test_pad_cfg_places_a_terminal_on_every_listed_pin(self):
        try:
            import tkinter
            tcl = tkinter.Tcl()
        except Exception as e:  # noqa: BLE001  (no Tcl in this Python)
            self.skipTest(f"no Tcl: {e}")
        script = pad_cfg_tcl(Sky130A().project().layout())
        procs = re.findall(r"^proc prp_.*?^\}$", script, re.M | re.S)
        block = "\n".join(procs + [script[script.index("if { [info exists ::env(PAD_PLACE_IO_TERMINALS)] }"):script.index("\nremove_io_rows")]])
        try:
            tcl.eval(self.TCL_MOCK)
            tcl.eval(block)
            log = [list(tcl.splitlist(e)) for e in tcl.splitlist(tcl.eval("set log"))]
        finally:
            tcl.eval("unset -nocomplain ::env(PAD_PLACE_IO_TERMINALS)")  # Tcl's env is the process environment
        # the first listed pin as in LibreLane, the second as all its shapes, turned by R90 and moved to the origin
        self.assertEqual(log, [["terminal", "pad_io/PAD"], ["terminal", "pad_vdd/VCCD_PAD"], ["bpin", "bterm"],
                               ["box", "met3", "940", "2010", "980", "2030"], ["setPlacementStatus", "FIRM"]])


class MacroExport(unittest.TestCase):
    def project(self):
        import os
        from prep_ic.formats.lef import read_lef
        from prep_ic.model.floorplan import Macro, MacroDef
        d = ROOT / "tests" / "data" / "macros" / "adc_sar"
        (m,) = read_lef(d / "final" / "lef" / "adc_sar_top.lef")
        p = compac_like()
        p.floorplan.macros = [Macro("adc0", m.name, str(d), 40.0, 20.0, 90, [], m),
                              Macro("dig", cache=MacroDef("dig", 100.0, 100.0))]
        return p

    def test_macros_yaml(self):
        from prep_ic.formats.librelane import macros_yaml
        from prep_ic.model.floorplan import core_area
        p = self.project()
        lay = p.layout()
        x0, y0, _, _ = core_area(lay)
        text = macros_yaml(p, lay, out_dir=ROOT / "flow")
        self.assertIn("MACROS:\n  adc_sar_top:\n", text)
        self.assertIn('    gds: ["dir::../tests/data/macros/adc_sar/final/gds/adc_sar_top.gds"]\n', text)
        self.assertIn('    lef: ["dir::../tests/data/macros/adc_sar/final/lef/adc_sar_top.lef"]\n', text)
        self.assertIn(f"      i_chip_core.adc0:\n        location: [{x0 + 40:g}, {lay.die_height - (y0 + 20 + 420):g}]\n"
                      "        orientation: E\n", text)
        self.assertIn("# placeholder dig (no LEF) not exported", text)
        for view in ("vh:", "nl:", "pnl:", "lib:", "spef:"):  # the fixture holds a LEF only
            self.assertNotIn(f"    {view}", text)
        self.assertIn("    # no vh, pnl or nl in LibreLane's layout below final/, so lint stops with MODMISSING\n", text)

    def test_macros_yaml_paths_without_out_dir_are_absolute(self):
        from prep_ic.formats.librelane import macros_yaml
        p = self.project()
        d = (ROOT / "tests" / "data" / "macros" / "adc_sar").resolve().as_posix()
        for text in (macros_yaml(p, p.layout()), librelane_files(p)["macros.yaml"]):  # the GUI's preview
            self.assertIn(f'    gds: ["{d}/final/gds/adc_sar_top.gds"]\n', text)
            self.assertNotIn("dir::", text)
        p.floorplan.macros[0].path = "some/relative/dir"  # as a script can set it
        self.assertIn(f'    gds: ["{Path.cwd().resolve().as_posix()}/some/relative/dir/final/gds/adc_sar_top.gds"]\n',
                      macros_yaml(p, p.layout()))

    def test_macros_yaml_paths_on_another_drive_are_absolute(self):
        from unittest import mock
        from prep_ic.formats.librelane import macros_yaml
        p = self.project()
        with mock.patch("prep_ic.formats.librelane.os.path.relpath", side_effect=ValueError("other drive")):
            text = macros_yaml(p, p.layout(), out_dir=ROOT / "flow")
        self.assertIn("/tests/data/macros/adc_sar/final/gds/adc_sar_top.gds", text)
        self.assertNotIn("dir::", text)

    def run_dir_yaml(self, views, directory="m", instances=("m0",)):
        """macros.yaml of a macro ``m`` in a run directory that holds these files below ``final/``, or folders for ``x/``."""
        from prep_ic.formats.librelane import macros_yaml
        from prep_ic.model.floorplan import Macro, MacroDef
        with tempfile.TemporaryDirectory() as d:
            for view in views:
                path = Path(d, directory, "final", view)
                if view.endswith("/"):
                    path.mkdir(parents=True)
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.touch()
            p = compac_like()
            p.floorplan.macros = [Macro(i, "m", str(Path(d, directory)), 40.0, 20.0, 0, [], MacroDef("m", 100.0, 100.0))
                                  for i in instances]
            return macros_yaml(p, p.layout(), out_dir=d)

    def test_macros_yaml_quotes_paths(self):
        for directory in ("br[ack]et", "cu{r}ly", "com,ma", "ha #sh", "smile😀"):  # none survive a plain YAML scalar
            text = self.run_dir_yaml(["vh/m.vh", "lib/nom/m__nom.lib"], directory)
            self.assertIn(f'    gds: ["dir::{directory}/final/gds/m.gds"]\n', text)
            self.assertIn(f'    vh: ["dir::{directory}/final/vh/m.vh"]\n', text)
            self.assertIn(f'      nom: ["dir::{directory}/final/lib/nom/m__nom.lib"]\n', text)

    def test_macros_yaml_lists_all_instances_of_a_macro_once(self):
        text = self.run_dir_yaml(["vh/m.vh"], instances=("m0", "m1"))
        self.assertEqual(text.count("  m:\n"), 1)
        self.assertIn("      i_chip_core.m0:\n", text)
        self.assertIn("      i_chip_core.m1:\n", text)

    def test_macros_yaml_exports_the_views_of_a_run_directory(self):
        text = self.run_dir_yaml(["vh/m.vh", "nl/m.nl.v", "pnl/m.pnl.v", "lib/nom_slow/m__nom_slow.lib",
                                  "lib/nom_fast/m__nom_fast.lib", "spef/nom/m.nom.spef", "spef/max/m.max.spef"])
        self.assertIn('    lef: ["dir::m/final/lef/m.lef"]\n'
                      '    vh: ["dir::m/final/vh/m.vh"]\n'
                      '    nl: ["dir::m/final/nl/m.nl.v"]\n'
                      '    pnl: ["dir::m/final/pnl/m.pnl.v"]\n'
                      "    lib:\n"
                      '      nom_fast: ["dir::m/final/lib/nom_fast/m__nom_fast.lib"]\n'
                      '      nom_slow: ["dir::m/final/lib/nom_slow/m__nom_slow.lib"]\n'
                      "    spef:\n"
                      '      max_*: ["dir::m/final/spef/max/m.max.spef"]\n'
                      '      nom_*: ["dir::m/final/spef/nom/m.nom.spef"]\n'
                      "    instances:\n", text)
        self.assertNotIn("MODMISSING", text)

    def test_macros_yaml_lists_only_views_that_exist(self):
        text = self.run_dir_yaml(["pnl/m.pnl.v", "vh/m.vh/", "nl/m.nl.v/", "lib/nom_fast/other.lib",
                                  "lib/nom_x/m__nom_x.lib/", "spef/nom/other.spef"])
        self.assertIn('    pnl: ["dir::m/final/pnl/m.pnl.v"]\n', text)
        for view in ("vh:", "nl:", "lib:", "spef:"):
            self.assertNotIn(f"    {view}", text)
        self.assertNotIn("MODMISSING", text)  # lint takes the pnl

    def test_macros_yaml_names_the_lef_that_was_read(self):
        self.assertIn('    lef: ["dir::m/final/lef/renamed.lef"]\n', self.run_dir_yaml(["lef/renamed.lef"]))
        self.assertIn('    lef: ["dir::m/final/lef/m_top.lef"]\n', self.run_dir_yaml(["lef/m_top.lef", "lef/other.lef"]))
        self.assertIn('    lef: ["dir::m/final/lef/m.lef"]\n', self.run_dir_yaml(["lef/m.lef", "lef/other.lef"]))
        self.assertIn('    lef: ["dir::m/final/lef/m.lef"]\n', self.run_dir_yaml([]))  # none there, the path LibreLane expects

    def test_macros_yaml_hand_made_verilog_view(self):
        self.assertIn('    vh: ["dir::m/final/vh/m.v"]\n', self.run_dir_yaml(["vh/m.v"]))
        self.assertNotIn("MODMISSING", self.run_dir_yaml(["vh/m.v"]))
        text = self.run_dir_yaml(["vh/m.v", "vh/m.vh"])  # LibreLane's own name wins
        self.assertIn('    vh: ["dir::m/final/vh/m.vh"]\n', text)
        self.assertNotIn("m/final/vh/m.v\"", text)

    def test_macros_yaml_names_a_flat_lib_without_exporting_it(self):
        text = self.run_dir_yaml(["vh/m.vh", "lib/m.lib"])
        self.assertIn('    # final/lib/m.lib not exported, it names no corner. If it holds for all of them: lib: {"*": [...]}\n', text)
        self.assertNotIn("    lib:", text)
        self.assertNotIn("not exported, it names", self.run_dir_yaml(["vh/m.vh"]))

    def two_paths(self, first, second):
        from prep_ic.model.floorplan import Macro, MacroDef
        p = compac_like()
        p.floorplan.macros = [Macro(n, "m", path, 40.0, y, 0, [], MacroDef("m", 100.0, 100.0))
                              for n, path, y in (("c0", first, 20.0), ("c1", second, 200.0))]
        return p

    def test_macros_yaml_one_directory_spelled_two_ways(self):
        from prep_ic.formats.librelane import macros_yaml
        with tempfile.TemporaryDirectory() as d:
            p = self.two_paths(str(Path(d, "m")), f"{d}/x/../m/")
            text = macros_yaml(p, p.layout(), out_dir=d)
        self.assertEqual(text.count("  m:\n"), 1)
        self.assertIn("      i_chip_core.c0:\n", text)
        self.assertIn("      i_chip_core.c1:\n", text)
        self.assertFalse(any("directories" in w for w in prep.findings(p)))

    def test_macros_yaml_one_macro_name_from_two_directories(self):
        from prep_ic.formats.librelane import macros_yaml
        with tempfile.TemporaryDirectory() as d:
            p = self.two_paths(str(Path(d, "v1", "m")), str(Path(d, "v2", "m")))
            text = macros_yaml(p, p.layout(), out_dir=d)
        self.assertEqual(text.count("  m:\n"), 1)  # a second key would stop LibreLane's loader
        self.assertIn('dir::v1/m/final/gds/m.gds', text)
        self.assertNotIn("v2/m", text)
        self.assertNotIn("i_chip_core.c1:", text)
        self.assertIn("# c1 not exported: macro m already comes from another directory", text)
        self.assertIn("Macro m comes from 2 directories, not exported: c1", prep.findings(p))

    def test_macros_yaml_keeps_three_decimals(self):
        from prep_ic.formats.librelane import _num
        self.assertEqual((_num(1790.565), _num(160.0), _num(0.1 + 0.2)), ("1790.565", "160", "0.3"))

    def test_macros_yaml_only_with_macros(self):
        self.assertNotIn("macros.yaml", librelane_files(compac_like()))
        files = librelane_files(self.project())
        self.assertIn("macros.yaml", files)
        self.assertIn("//   adc_sar_top i_chip_core.adc0", files["chip_core_template.sv"])
        self.assertNotIn("Macros", librelane_files(compac_like())["chip_core_template.sv"])


if __name__ == "__main__":
    unittest.main()
