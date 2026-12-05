import os
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "source-region.sh"


class RegionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tools = Path(temp.name)
        curl = self.tools / "curl"
        curl.write_text(
            '#!/bin/bash\n'
            'echo call >> "$PROBE_LOG"\n'
            'case "${!#}" in\n'
            '    */country) echo "$COUNTRY_REPLY" ;;\n'
            '    *) echo "$LOCATION_REPLY" ;;\n'
            'esac\n'
        )
        curl.chmod(0o755)
        self.probes = self.tools / "probes"

    def detect(self, mode="auto", location="", country=""):
        env = {**os.environ, "PATH": str(self.tools) + os.pathsep + os.environ["PATH"],
               "PROBE_LOG": str(self.probes), "LOCATION_REPLY": location, "COUNTRY_REPLY": country}
        return subprocess.run(["bash", str(SCRIPT), mode], env=env, text=True, capture_output=True)

    def test_egress_location(self):
        for area, region in [("中国 广东 广州", "cn"), ("中国 香港", "global"), ("中国 澳门", "global"),
                             ("中国 台湾 台北", "global"), ("美国 亚利桑那", "global")]:
            with self.subTest(area=area):
                result = self.detect(location="当前 IP：192.0.2.1  来自于： " + area)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), region)

    def test_second_probe_and_unavailable_location(self):
        for country, region in [("CN", "cn"), ("HK", "global"), ("US", "global")]:
            with self.subTest(country=country):
                result = self.detect(location="<html>error</html>", country=country)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), region)
        for unknown in ("", "XX", "<html>error</html>"):
            result = self.detect(country=unknown)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("ASA_REGION=cn", result.stderr)

    def test_explicit_regions_and_typos_do_not_probe(self):
        for region in ("cn", "global"):
            result = self.detect(region)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), region)
        self.assertNotEqual(self.detect("typo").returncode, 0)
        self.assertFalse(self.probes.exists())
