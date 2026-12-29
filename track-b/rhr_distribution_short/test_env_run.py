"""Wave 14's feature ladder on the short windows (synthetic inputs): the families it needs exist and A0 is the deployed set."""
from __future__ import annotations

import unittest

from rhr_common import panels
from rhr_common.synthetic import cached_inputs
from rhr_distribution import export
from rhr_distribution_env import design as env_design
from rhr_distribution_env import study as wave14

from rhr_distribution_short import env_run, panel


class Ladder(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.settings = env_run.env_settings()
        cls.loaded = panel.loaded_from_inputs(cached_inputs(), cls.settings, panels.SPLITS)

    def test_every_family_of_the_ladder_exists_and_the_oracle_stays_in_a5(self):
        wave14.check_families(self.loaded.fams)

    def test_the_base_set_is_the_deployed_sg_v1_and_the_environment_adds_to_it(self):
        base = wave14.columns_of(self.loaded.fams, env_design.BASE)
        self.assertEqual(sorted(base), sorted(export.FEATURES))
        real = wave14.columns_of(self.loaded.fams, env_design.REAL)
        self.assertTrue(set(base) < set(real))

    def test_the_settings_are_wave_14s_seed_on_the_short_windows(self):
        self.assertEqual(self.settings.seed, env_design.SEED)
        self.assertEqual({key: getattr(self.settings, key) for key in panel.SHORT_WINDOWS}, panel.SHORT_WINDOWS)


if __name__ == "__main__":
    unittest.main()
