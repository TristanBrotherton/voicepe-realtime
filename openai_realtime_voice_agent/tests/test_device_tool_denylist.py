"""devices[].tool_denylist: a device may be barred from running some tools.

A test device whose trial phrases get misheard must never reach a real
household script, whatever the model or the router decides. The tool wrapper
refuses a denied tool before anything runs, and the device is not offered it.
"""
import json
import unittest
from types import SimpleNamespace

from app.device_config import DeviceDirectory, tool_denied
from app.main import Application, SafeRealtimeLLMService
from app.phase_emitter import TurnLiveness
from app.turn_timeline import TurnTimeline
from tests.test_action_gate import Params


def directory():
    return DeviceDirectory.from_json(json.dumps([
        {"name": "bench", "tool_denylist": "script__garden_*, intent_script__GateOpen"},
        {"name": "hallway"},
    ]))


class TestPatterns(unittest.TestCase):
    def test_exact_names_and_wildcards(self):
        bench = directory().get("bench")
        self.assertTrue(bench.denies_tool("script__garden_water_on"))
        self.assertTrue(bench.denies_tool("intent_script__GateOpen"))
        self.assertTrue(bench.denies_tool("INTENT_SCRIPT__gateopen"), "case-insensitive")
        self.assertFalse(bench.denies_tool("script__hall_lights"))
        self.assertFalse(bench.denies_tool("intent__HassTurnOn"))

    def test_other_devices_are_unaffected(self):
        hallway = directory().get("hallway")
        self.assertEqual(hallway.denied_tool_patterns, [])
        self.assertFalse(hallway.denies_tool("script__garden_water_on"))

    def test_a_pattern_without_the_server_prefix_matches_the_short_name(self):
        self.assertTrue(tool_denied(["HassTurnOn"], "intent__HassTurnOn"))
        self.assertFalse(tool_denied([], "intent__HassTurnOn"))
        self.assertFalse(tool_denied(["script__x"], ""))


class TestOfferedTools(unittest.TestCase):
    def test_denied_tools_are_not_offered_to_that_device(self):
        app = object.__new__(Application)
        app.device_directory = directory()
        tools = [{"name": "script__garden_water_on"}, {"name": "intent_script__GateOpen"},
                 {"name": "script__hall_lights"}]
        bench = SimpleNamespace(device_id="bench", profile=app.device_directory.get("bench"))
        hallway = SimpleNamespace(device_id="hallway", profile=app.device_directory.get("hallway"))
        self.assertEqual([t["name"] for t in app._tools_for_device(tools, bench)],
                         ["script__hall_lights"])
        self.assertEqual(app._tools_for_device(tools, hallway), tools)


class TestWrapperRefuses(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.registered = {}
        import pipecat.services.openai.realtime.llm as llm_mod
        base = llm_mod.OpenAIRealtimeLLMService
        self._orig = base.register_function

        def fake_register(_self, name, handler, start_callback=None, cancel_on_interruption=True):
            self.registered[(id(_self), name)] = handler

        base.register_function = fake_register
        self.executed = []

    async def asyncTearDown(self):
        import pipecat.services.openai.realtime.llm as llm_mod
        llm_mod.OpenAIRealtimeLLMService.register_function = self._orig

    def service_for(self, device_id, patterns):
        service = object.__new__(SafeRealtimeLLMService)
        service.male_only_tools = set()
        service.speaker_probe = None
        service.turn_liveness = TurnLiveness()
        service.turn_timeline = TurnTimeline(device_id)
        service.turn_timeline.begin("w1")
        service.action_gate = None
        service.spoken_prompts = None
        service.device_id = device_id
        service.denied_tool_patterns = patterns

        async def handler(params):
            self.executed.append((device_id, params.function_name))
            await params.result_callback({"status": "done"})

        for name in ("script__garden_water_on", "script__hall_lights"):
            service.register_function(name, handler)
        return service

    async def call(self, service, name):
        results = []

        async def cb(result):
            results.append(result)

        await self.registered[(id(service), name)](Params(name, "call_1", {}, result_callback=cb))
        return results[-1]

    async def test_denied_tool_is_refused_and_never_runs(self):
        bench = self.service_for("bench", directory().get("bench").denied_tool_patterns)
        result = await self.call(bench, "script__garden_water_on")
        self.assertIn("isn't available on this device", result["error"])
        self.assertEqual(self.executed, [])
        self.assertEqual(await self.call(bench, "script__hall_lights"), {"status": "done"})

    async def test_another_device_runs_the_same_tool(self):
        hallway = self.service_for("hallway", directory().get("hallway").denied_tool_patterns)
        self.assertEqual(await self.call(hallway, "script__garden_water_on"), {"status": "done"})
        self.assertEqual(self.executed, [("hallway", "script__garden_water_on")])


if __name__ == "__main__":
    unittest.main()
