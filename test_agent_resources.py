from pathlib import Path
import unittest
from unittest.mock import patch

import agent_resources
import resource_sampler


class AgentResourcesTests(unittest.TestCase):
    def test_compact_polling_sample_keeps_worker_units(self):
        wire = {"c": 7.5, "m": 24, "u": 9, "s": 63, "v": 35, "t": 621355968000000000}
        result = agent_resources.normalize(agent_resources.polling_sample(wire))
        self.assertEqual(result, {"cpuusage": 7.5, "memorytotal": 24, "memoryused": 9,
                                  "storagetotal": 63, "storageused": 35})

    def test_history_is_bounded_and_expires_for_each_agent(self):
        folder = Path("/sample-fixture")
        other = Path("/other-fixture")
        self.addCleanup(agent_resources.clear, folder)
        self.addCleanup(agent_resources.clear, other)
        with patch.object(agent_resources, "monotonic", return_value=10) as clock:
            for index in range(52):
                agent_resources.record(folder, "worker", {"cpuusage": index})
            agent_resources.record(other, "worker", {"cpuusage": 20})
            clock.return_value = 50
            agent_resources.record(folder, "alternate", {"memoryused": 4, "memorytotal": 8})
            rows = agent_resources.snapshot(folder, ("worker", "alternate"))
            self.assertEqual([row["cpuusage"] for row in rows["worker"]], list(range(2, 52)))
            self.assertIsNone(rows["alternate"][0]["cpuusage"])
            self.assertEqual(agent_resources.snapshot(other, ("worker",))["worker"][0]["cpuusage"], 20)
            clock.return_value = 70
            self.assertEqual(agent_resources.snapshot(folder, ("worker",))["worker"], [])
            self.assertEqual(agent_resources.snapshot(folder, ("alternate",))["alternate"][0]["memoryused"], 4)

    def test_cpu_is_measured_between_readings(self):
        sampler = resource_sampler.Sampler(Path.cwd())
        first = ((100, 10, 0, 100, 0), (3, 4), 8, 16)
        second = ((120, 10, 0, 180, 0), (3, 4), 12, 16)
        with (patch.object(resource_sampler.sys, "platform", "linux"),
              patch.object(resource_sampler, "linux", side_effect=[first, second])):
            self.assertIsNone(sampler.sample()["cpuusage"])
            reading = sampler.sample()
        self.assertEqual((reading["cpuusage"], reading["memoryused"], reading["memorytotal"]), (20, 12, 16))
