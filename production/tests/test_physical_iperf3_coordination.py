from __future__ import annotations
import ast
from pathlib import Path
import unittest
ROOT=Path(__file__).resolve().parents[1]
AGENT=ROOT/"experiment-tools"/"windows-controller"/"windows_agent.py"
MAIN=ROOT/"app"/"main.py"
PARTICIPANT=ROOT/"participant_agent"/"participant_network_agent.ps1"
class PhysicalIperfCoordinationPatchTests(unittest.TestCase):
 @classmethod
 def setUpClass(cls):
  cls.agent=AGENT.read_text(encoding="utf-8-sig")
  cls.main=MAIN.read_text(encoding="utf-8-sig")
  cls.participant=PARTICIPANT.read_text(encoding="utf-8-sig")
  cls.tree=ast.parse(cls.agent)
 def function(self,name):
  return next(n for n in self.tree.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef)) and n.name==name)
 def test_udp_offer_is_fixed_025_mbps(self):
  fn=self.function("udp_target_for_profile")
  returns=[n for n in ast.walk(fn) if isinstance(n,ast.Return)]
  self.assertEqual(ast.literal_eval(returns[0].value),0.25)
 def test_tcp_and_udp_durations_are_explicit(self):
  source=ast.get_source_segment(self.agent,self.function("run_iperf3_batch"))
  self.assertIn('("tcp_upload", [], 3)',source)
  self.assertIn('("tcp_download", ["-R"], 3)',source)
  self.assertIn('["-u", "-b", f"{udp_target_mbps:g}M"], 10',source)
 def test_baseline_measurements_are_synchronous_and_repeated(self):
  source=ast.get_source_segment(self.agent,self.function("start_experiment_session"))
  self.assertIn("for repeat_index in range(1, 3)",source)
  self.assertIn('run_iperf3_batch("session_start", repeat_context)',source)
 def test_profile_measurements_are_synchronous_and_repeated(self):
  source=ast.get_source_segment(self.agent,self.function("apply"))
  self.assertIn("for repeat_index in range(1, 3)",source)
  self.assertIn('run_iperf3_batch("profile_applied", repeat_context)',source)
  self.assertIn('"synchronous_stable_profile_window"',source)
  self.assertNotIn('threading.Thread(target=run_iperf3_batch, args=("profile_applied"',source)
 def test_control_timeouts_allow_repeated_batches(self):
  self.assertIn("async with httpx.AsyncClient(\n        timeout=75,",self.main)
  self.assertIn("-Body $ControllerStartBody -TimeoutSec 75",self.participant)
if __name__=="__main__": unittest.main(verbosity=2)
