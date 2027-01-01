from pathlib import Path
import ast
import unittest

ROOT = Path(__file__).resolve().parents[1]
AGENT = ROOT / "experiment-tools" / "windows-controller" / "windows_agent.py"
MAIN = ROOT / "app" / "main.py"
MODELS = ROOT / "app" / "models.py"
EXPORT = ROOT / "app" / "research_export.py"
ADMIN = ROOT / "app" / "admin_extensions.py"
PARTICIPANT = ROOT / "participant_agent" / "participant_network_agent.ps1"
MIGRATION = ROOT / "migrations" / "versions" / "20270101090000_participant_sample_idempotency.py"

class ResearchReadinessRegressionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.agent = AGENT.read_text(encoding="utf-8-sig")
        cls.main = MAIN.read_text(encoding="utf-8-sig")
        cls.models = MODELS.read_text(encoding="utf-8-sig")
        cls.export = EXPORT.read_text(encoding="utf-8-sig")
        cls.admin = ADMIN.read_text(encoding="utf-8-sig")
        cls.participant = PARTICIPANT.read_text(encoding="utf-8-sig")
        cls.migration = MIGRATION.read_text(encoding="utf-8-sig")
        cls.tree = ast.parse(cls.agent)

    def function(self, name):
        return next(node for node in self.tree.body
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name == name)

    def test_udp_offer_is_fixed_and_below_lowest_cap(self):
        returns = [node for node in ast.walk(self.function("udp_target_for_profile"))
                   if isinstance(node, ast.Return)]
        self.assertEqual(ast.literal_eval(returns[0].value), 0.25)

    def test_tcp_and_udp_test_durations_are_explicit(self):
        source = ast.get_source_segment(self.agent, self.function("run_iperf3_batch"))
        self.assertIn('("tcp_upload", [], 3)', source)
        self.assertIn('("tcp_download", ["-R"], 3)', source)
        self.assertIn('["-u", "-b", f"{udp_target_mbps:g}M", "-l", "256"], 10', source)

    def test_baseline_measurements_are_repeated_synchronously(self):
        source = ast.get_source_segment(self.agent, self.function("start_experiment_session"))
        self.assertIn("for repeat_index in range(1, 3)", source)
        self.assertIn('run_iperf3_batch("session_start", repeat_context)', source)

    def test_profile_measurements_are_repeated_synchronously(self):
        source = ast.get_source_segment(self.agent, self.function("apply"))
        self.assertIn("for repeat_index in range(1, 3)", source)
        self.assertIn('run_iperf3_batch("profile_applied", repeat_context)', source)
        self.assertIn('"synchronous_stable_profile_window"', source)
        self.assertNotIn('threading.Thread(target=run_iperf3_batch, args=("profile_applied"', source)

    def test_final_batches_share_profile_transition_lock(self):
        self.assertIn("def run_iperf3_batch_with_profile_lock(phase):", self.agent)
        self.assertIn('target=run_iperf3_batch_with_profile_lock, args=("early_completion"', self.agent)
        self.assertIn('target=run_iperf3_batch_with_profile_lock, args=("near_deadline"', self.agent)

    def test_sample_upload_is_idempotent_in_database(self):
        self.assertIn('agent_sample_id: Mapped[str | None]', self.models)
        self.assertIn('UniqueConstraint("session_id", "agent_sample_id"', self.models)
        self.assertIn('on_conflict_do_nothing(index_elements=["session_id", "agent_sample_id"])', self.main)
        self.assertIn('"agent_sample_id": agent_sample_id', self.main)
        self.assertIn("'agent_sample_id'", self.export)
        self.assertIn('"agent_sample_id"', self.admin)

    def test_relay_socket_timeouts_allow_fragmented_http_delivery(self):
        self.assertIn("urlopen(req, timeout=25)", self.agent)
        self.assertIn("$stream.ReadTimeout = 15000", self.participant)
        self.assertIn("$stream.WriteTimeout = 15000", self.participant)

    def test_asus_sample_spool_retries_and_acknowledges(self):
        self.assertIn("participant-samples-pending.jsonl", self.participant)
        self.assertIn("participant-samples-acknowledged.jsonl", self.participant)
        self.assertIn("after three attempts", self.participant)
        self.assertIn("Write-LanSampleAcknowledgement", self.participant)
        self.assertIn("pending: $($LanSampleQueue.Count)", self.participant)

    def test_active_sessions_are_labeled_in_workbook_and_csv(self):
        self.assertIn('create_sheet("Participant Sessions")', self.main)
        self.assertIn("INCOMPLETE_ACTIVE_SESSION_REVIEW_REQUIRED", self.main)
        self.assertIn("'participant_session_status'", self.export)
        self.assertIn("'participant_session_finalized'", self.export)
        self.assertIn('"participant_session_status": session_status_by_id', self.admin)

    def test_sample_idempotency_migration_is_chained_after_physical_batch_migration(self):
        self.assertIn('revision = "20270101_sample_idempotency"', self.migration)
        self.assertIn('down_revision = "20261230_phys_iperf3"', self.migration)
        ast.parse(self.migration)

if __name__ == "__main__":
    unittest.main(verbosity=2)
