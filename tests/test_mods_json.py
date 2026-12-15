import json
from pathlib import Path

import pytest

from mod_polling import poller


def dict_raise_on_duplicates(ordered_pairs):
    """Reject duplicate keys."""
    d = {}
    for k, v in ordered_pairs:
        if k in d:
            raise ValueError(f"duplicate key: {k!r}")
        d[k] = v
    return d


REPO_ROOT = Path(__file__).parent.parent
MODS_JSON = REPO_ROOT / "mod_polling" / "mods.json"

LEGACY_CURSE_FILENAMES = (
    ("AdventOfAscension", "AoA-Tslat-1.1.3.jar", "Tslat-1.1.3"),
    ("AdventOfAscension", "AoA3-3.3.6.jar", "3.3.6"),
    ("AI-Improvements", "AIImprovements-1.7.10-0.0.1b8.jar", "0.0.1b8"),
    ("AI-Improvements", "AIImprovements-1.12-0.0.1b3.jar", "0.0.1b3"),
    ("AppleSkin", "AppleSkin-mc1.12-1.0.14.jar", "1.0.14"),
    ("Chisels&Bits", "chiselsandbits-14.33.jar", "14.33"),
    ("CoFHCore", "CoFHCore-[1.7.10]3.1.4-329.jar", "3.1.4-329"),
    ("CookingForBlockheads", "cookingbook-mc1.7.10-1.0.140.jar", "1.0.140"),
    ("CookingForBlockheads", "CookingForBlockheads_1.12.2-6.5.0.jar", "6.5.0"),
    ("DeathCounter", "DeathCounter-4.0.0.jar", "4.0.0"),
    ("DeathCounter", "DeathCounter-1.12.2-1.1.0.jar", "1.1.0"),
    ("Decocraft", "Decocraft-3.0.0-beta_1.16.5.jar", "3.0.0"),
    ("Decocraft", "decocraft-3.0.0-1.20.1-forge.jar", "3.0.0"),
    ("Ding", "Ding-1.12.2-1.0.2.jar", "1.0.2"),
    ("ForgeMultipart", "ForgeMultipart-1.12.2-2.6.2.83-universal.jar", "2.6.2.83"),
    ("HardcoreQuestingMode", "HQM-The Journey-4.4.4.jar", "4.4.4"),
    ("IronChests", "ironchest-1.7.10-6.0.62.742-universal.jar", "6.0.62.742"),
    ("LimitedLives", "LimitedLives-4.0.0.jar", "4.0.0"),
    ("LimitedLives", "LimitedLives-1.12.1-1.0.1.jar", "1.0.1"),
    ("McJtyLib", "mcjtylib-1.8.1.jar", "1.8.1"),
    ("OpenModularTurrets", "OpenModularTurrets-1.7.10-2.3.7.jar", "2.3.7"),
    ("OpenModularTurrets", "OpenModularTurrets-2.3.6.jar", "2.3.6"),
    ("OpenModularTurrets", "openmodularturrets-1.12.2-3.1.14-382.jar", "3.1.14-382"),
    ("OpenModularTurrets", "openmodularturrets-1.12.2-4.0.0-alpha.2.jar", "4.0.0-alpha.2"),
    ("OpenModularTurrets", "openmodularturrets-4.0.0-beta.1-1.12.2-forge.jar", "4.0.0-beta.1"),
    ("OpenModularTurrets", "openmodularturrets-4.0.0-beta.7+1.21.1-neoforge.jar", "4.0.0-beta.7"),
    ("OpenModularTurrets", "openmodularturrets-4.0.0-alpha.4+1.20.1.jar", "4.0.0-alpha.4"),
    ("Ping", "Ping-1.7.X-1.0.3.B7-universal.jar", "1.0.3.B7"),
    ("RebornCore", "RebornCore-1.1.0.15-universal.jar", "1.1.0.15"),
    ("RebornCore", "RebornCore-1.12.2-3.19.5-universal.jar", "3.19.5"),
    ("RedstoneArsenal", "RedstoneArsenal-[1.7.10]1.1.2-92.jar", "1.1.2-92"),
    ("ThermalDynamics", "ThermalDynamics-[1.7.10]1.2.1-172.jar", "1.2.1-172"),
    ("ThermalExpansion", "ThermalExpansion-[1.7.10]4.1.5-248.jar", "4.1.5-248"),
    ("ThermalFoundation", "ThermalFoundation-[1.7.10]1.2.6-118.jar", "1.2.6-118"),
    ("iChunUtil", "iChunUtil-4.2.3.jar", "4.2.3"),
    ("iChunUtil", "iChunUtil-1.12.2-7.2.2.jar", "7.2.2"),
)

CURRENT_CURSE_FILENAMES = (
    ("AdventOfAscension", "AoA3-1.21.1-3.7.16.1.jar", "3.7.16.1"),
    ("AI-Improvements", "AI-Improvements-26.1.1-0.5.4.jar", "0.5.4"),
    ("AppleSkin", "appleskin-neoforge-mc26.2-3.0.10.jar", "3.0.10"),
    ("Chisels&Bits", "chisels-and-bits-neoforge-26.1.2.33.jar", "26.1.2.33"),
    ("CoFHCore", "cofh_core-1.20.1-11.0.2.56.jar", "11.0.2.56"),
    ("CookingForBlockheads", "1.20.6-cookingforblockheads-fabric-1.20.6-19.0.2.jar", "19.0.2"),
    ("DeathCounter", "DeathCounter-1.21.5-NeoForge-1.4.0.jar", "1.4.0"),
    ("Decocraft", "decocraft-megapack-1.0.1-fabric-neoforge.jar", "1.0.1"),
    ("Decocraft", "decocraft-4.0.3-26.1-26.1.2-fabric.jar", "4.0.3"),
    ("Ding", "Ding-1.21.5-NeoForge-1.5.0.jar", "1.5.0"),
    ("ForgeMultipart", "CBMultipart-1.20.1-3.3.0.159-universal.jar", "3.3.0.159"),
    ("HardcoreQuestingMode", "HQM-1.20.6-5.19.0-fabric.jar", "5.19.0"),
    ("IronChests", "ironchest-1.21.11-neoforge-16.7.3.jar", "16.7.3"),
    ("LimitedLives", "LimitedLives-1.21.5-NeoForge-1.4.1.jar", "1.4.1"),
    ("McJtyLib", "mcjtylib-1.21-9.0.21.jar", "9.0.21"),
    ("McJtyLib", "mcjtylib-fabric-26.1.2-10.0.1-fabric.jar", "10.0.1"),
    ("McJtyLib", "mcjtylib-26.3-11.0.1.jar", "11.0.1"),
    ("OpenModularTurrets", "openmodularturrets-4.0.0-beta.2-mc1.12.2-forge.jar", "4.0.0-beta.2"),
    ("OpenModularTurrets", "openmodularturrets-4.0.0-beta.8-mc1.20.1-forge.jar", "4.0.0-beta.8"),
    ("OpenModularTurrets", "openmodularturrets-4.0.0-beta.9-mc1.21.1-fabric.jar", "4.0.0-beta.9"),
    ("Ping", "Ping-fabric-26.1.1-1.15.1.jar", "1.15.1"),
    ("RebornCore", "RebornCore-6.1.0.jar", "6.1.0"),
    ("RedstoneArsenal", "redstone_arsenal-1.20.1-8.0.1.24.jar", "8.0.1.24"),
    ("ThermalDynamics", "thermal_dynamics-1.20.1-11.0.1.23.jar", "11.0.1.23"),
    ("ThermalExpansion", "thermal_expansion-1.20.1-11.0.1.29.jar", "11.0.1.29"),
    ("ThermalFoundation", "thermal_foundation-1.20.1-11.0.6.70.jar", "11.0.6.70"),
    ("iChunUtil", "iChunUtil-1.21.5-Fabric-1.0.7.jar", "1.0.7"),
    ("XNet", "xnet-fabric-26.2-9.0.0-fabric.jar", "9.0.0"),
    ("XNet", "xnet-1.21-7.0.7.jar", "7.0.7"),
)

# Filenames whose mod version is inseparable from the Minecraft version. A regex that matches these
# yields a version containing "mc", which version_blocklist.yml rejects, aborting the whole mod's poll.
UNPARSEABLE_CURSE_FILENAMES = (
    ("Ding", "Ding-MC1.7.10v2.jar"),
    ("Ding", "Ding-MC1.9.0v2.jar"),
)


class TestModsJson:
    def setup_method(self):
        self.poller_cls = poller.ModPoller

        with open(MODS_JSON) as f:
            self.mods = json.load(f, object_pairs_hook=dict_raise_on_duplicates)

    def test_parsers_exist(self):
        for mod, mod_info in self.mods.items():
            parser = mod_info["parser"]
            assert hasattr(self.poller_cls, "check_" + parser), f"Parser {parser!r} for mod {mod!r} doesn't exist"

    def test_curse_parser(self):
        for mod, mod_info in self.mods.items():
            if mod_info["parser"] != "cfwidget":
                continue

            msg = f"Mod {mod!r} has missing Curse parser information"

            assert "curse" in mod_info, msg
            assert "id" in mod_info["curse"], msg
            assert "regex" in mod_info["curse"], msg
            assert "name" not in mod_info["curse"]
            assert "base_path" not in mod_info["curse"]

    def test_forgejson_parser(self):
        for mod, mod_info in self.mods.items():
            if mod_info["parser"] != "forge_json":
                continue

            msg = f"Mod {mod!r} has missing ForgeJson parser information"

            assert "forgejson" in mod_info, msg
            assert "url" in mod_info["forgejson"], msg

    def test_neoforge_parser(self):
        for mod, mod_info in self.mods.items():
            if mod_info["parser"] != "neoforge":
                continue

            msg = f"Mod {mod!r} has missing NeoForge parser information"

            assert "neoforge" in mod_info, msg
            assert "url" in mod_info["neoforge"], msg
            assert "fallback_url" in mod_info["neoforge"], msg

    @pytest.mark.parametrize(
        ("mod", "filename", "expected_version"),
        LEGACY_CURSE_FILENAMES + CURRENT_CURSE_FILENAMES,
    )
    def test_curse_filename_regressions(self, mod_poller, monkeypatch, mod, filename, expected_version):
        # Match through the poller's own compile/search path so flag or matching changes fail here too.
        mod_poller.mods[mod] = self.mods[mod]
        mod_poller.compile_regex(mod)

        # Load the real blocklist so a regex cannot capture a version the poller would reject.
        monkeypatch.chdir(REPO_ROOT)
        mod_poller.load_version_blocklist()

        match = mod_poller.match_mod_regex(mod, filename)

        assert match, f"{mod} regex did not match {filename!r}"

        version = match.group("version")

        assert version == expected_version
        assert mod_poller.is_version_valid(version), f"{mod} version {version!r} is rejected by version_blocklist.yml"

    @pytest.mark.parametrize(("mod", "filename"), UNPARSEABLE_CURSE_FILENAMES)
    def test_curse_filenames_without_usable_version_are_not_matched(self, mod_poller, mod, filename):
        mod_poller.mods[mod] = self.mods[mod]
        mod_poller.compile_regex(mod)

        assert mod_poller.match_mod_regex(mod, filename) is None
