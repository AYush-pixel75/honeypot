import json
import os
import sys
import unittest

# Ensure honey-core modules are importable regardless of cwd
CORE_DIR = os.path.dirname(os.path.abspath(__file__))
if CORE_DIR not in sys.path:
    sys.path.insert(0, CORE_DIR)

from attack_analyzer import classify, threat_score as calc_threat_score
from command_router import route_command
from service_manager import ServiceManager
from session_manager import MultiSessionManager, SessionManager


class TestSessionManager(unittest.TestCase):
    def setUp(self):
        self.created_session_ids = []

    def tearDown(self):
        log_dir = os.path.join(CORE_DIR, "logs")
        for sid in self.created_session_ids:
            for prefix in ("active_session_", "session_"):
                path = os.path.join(log_dir, f"{prefix}{sid}.json")
                if os.path.exists(path):
                    try:
                        os.remove(path)
                    except OSError:
                        pass

    def _track(self, sm):
        self.created_session_ids.append(sm.session_id)
        return sm

    def test_create_new_session_and_properties(self):
        sm = self._track(SessionManager("192.168.1.45"))

        self.assertTrue(sm.session_id)
        self.assertEqual(sm.attacker_ip, "192.168.1.45")
        self.assertTrue(sm.is_active)
        self.assertIsNone(sm.end_time)
        self.assertEqual(sm.get_cwd(), "/home/ubuntu")
        self.assertEqual(sm.username, "ubuntu")
        self.assertEqual(sm.hostname, "node-45")
        self.assertEqual(sm.home_dir, "/home/ubuntu")
        self.assertEqual(sm.command_history, [])
        self.assertEqual(sm.attack_types, [])
        self.assertEqual(sm.threat_score, 0)

        self.assertIsInstance(sm.services, ServiceManager)
        self.assertIs(sm.service_manager, sm.services)
        self.assertIs(sm.get_services(), sm.services)

        self.assertEqual(sm.backend_cache["metadata"]["session_id"], sm.session_id)
        self.assertEqual(sm.backend_cache["metadata"]["attacker_ip"], "192.168.1.45")
        self.assertEqual(sm.backend_cache["metadata"]["cwd"], "/home/ubuntu")

        session = sm.get_session()
        self.assertEqual(session["session_id"], sm.session_id)
        self.assertIs(session["service_manager"], sm.services)
        self.assertIs(session["filesystem"], sm.filesystem)

    def test_two_sessions_different_ips_isolated(self):
        msm = MultiSessionManager()
        s1 = self._track(msm.create_session("10.0.0.11"))
        s2 = self._track(msm.create_session("10.0.0.22"))

        self.assertNotEqual(s1.session_id, s2.session_id)
        self.assertEqual(s1.hostname, "node-11")
        self.assertEqual(s2.hostname, "node-22")
        self.assertIsNot(s1.filesystem, s2.filesystem)
        self.assertIsNot(s1.services, s2.services)
        self.assertEqual(msm.get_active_count(), 2)

        # Mutate s1 filesystem & services; s2 must remain unaffected
        s1.filesystem.touch(s1.get_cwd(), "only_in_s1.txt")
        s1.services.stop("nginx")
        self.assertFalse(s2.filesystem.exists("/home/ubuntu/only_in_s1.txt"))
        self.assertTrue(s2.services.is_running("nginx"))

        # Same IP returns existing session
        self.assertIs(msm.create_session("10.0.0.11"), s1)

    def test_simulated_commands_whoami_pwd_ls_ps(self):
        sm = self._track(SessionManager("192.168.10.50"))

        for cmd in ("whoami", "pwd", "ls", "ps"):
            sm.add_command(cmd)
            atk = classify(cmd)
            sm.add_attack_type(atk)
            out = route_command(cmd, sm, atk)
            self.assertIsInstance(out, str)
            self.assertTrue(len(out) > 0, f"Empty output for {cmd}")

        self.assertEqual(
            route_command("whoami", sm, classify("whoami")).strip(),
            "ubuntu",
        )
        self.assertEqual(
            route_command("pwd", sm, classify("pwd")).strip(),
            "/home/ubuntu",
        )
        ls_out = route_command("ls", sm, classify("ls"))
        self.assertNotEqual(ls_out.strip(), "")
        ps_out = route_command("ps", sm, classify("ps"))
        self.assertIn("PID", ps_out)

    def test_threat_score_updates(self):
        sm = self._track(SessionManager("172.16.0.8"))
        score1 = calc_threat_score("Reconnaissance")
        sm.update_threat_score(score1)
        sm.update_threat_score(15)

        expected = score1 + 15
        self.assertEqual(sm.threat_score, expected)
        self.assertEqual(sm.get_session()["threat_score"], expected)
        self.assertEqual(sm.summary()["threat_score"], expected)

    def test_close_and_export_session(self):
        msm = MultiSessionManager()
        sm = self._track(msm.create_session("203.0.113.9"))
        sm.add_command("whoami")
        sm.add_attack_type("Reconnaissance")
        sm.update_threat_score(10)

        log_dir = os.path.join(CORE_DIR, "logs")
        active_path = os.path.join(log_dir, f"active_session_{sm.session_id}.json")
        export_path = os.path.join(log_dir, f"session_{sm.session_id}.json")

        self.assertTrue(os.path.exists(active_path))

        sm.close_session()
        msm.remove_session("203.0.113.9")

        self.assertFalse(sm.is_active)
        self.assertFalse(sm.get_session()["is_active"])
        self.assertIsNotNone(sm.end_time)
        self.assertFalse(os.path.exists(active_path))
        self.assertTrue(os.path.exists(export_path))

        # Calling close_session() again must be a no-op
        first_end = sm.end_time
        sm.close_session()
        self.assertEqual(sm.end_time, first_end)

        with open(export_path, "r", encoding="utf-8") as f:
            exported = json.load(f)

        self.assertEqual(exported["session_id"], sm.session_id)
        self.assertEqual(exported["ip"], "203.0.113.9")
        self.assertEqual(exported["threat_score"], 10)
        self.assertEqual(exported["hostname"], "node-9")
        self.assertEqual(exported["username"], "ubuntu")
        self.assertEqual(len(exported["commands"]), 1)

    def test_session_and_filesystem_consistency(self):
        sm = self._track(SessionManager("198.51.100.77"))

        cons = sm.verify_consistency()
        self.assertTrue(cons["consistent"], cons["issues"])

        ident = sm.verify_identity_sync()
        self.assertTrue(ident["synchronized"], ident["issues"])

        sm.change_directory("/var/log")
        cons_after_cd = sm.verify_consistency()
        self.assertTrue(cons_after_cd["consistent"], cons_after_cd["issues"])
        self.assertEqual(sm.get_prompt(), "ubuntu@node-77:/var/log$ ")

        sm.set_identity(username="admin", hostname="app-prod-02", personality="Curious Insider")
        ident_after = sm.verify_identity_sync()
        self.assertTrue(ident_after["synchronized"], ident_after["issues"])
        cons_after_id = sm.verify_consistency()
        self.assertTrue(cons_after_id["consistent"], cons_after_id["issues"])
        self.assertEqual(sm.get_prompt(), "admin@app-prod-02:/var/log$ ")

    def test_filesystem_write_file_and_directory_handling(self):
        sm = self._track(SessionManager("192.0.2.15"))

        # Writing to a new file creates and populates it
        sm._write_file("/home/ubuntu/notes.txt", "hello honey\n")
        self.assertEqual(sm.filesystem.cat("/", "/home/ubuntu/notes.txt"), "hello honey\n")

        # Overwriting an existing file updates its content
        sm._write_file("/home/ubuntu/notes.txt", "updated content\n")
        self.assertEqual(sm.filesystem.cat("/", "/home/ubuntu/notes.txt"), "updated content\n")

        # Calling _write_file on an existing directory is a safe no-op
        sm.filesystem.mkdir("/home/ubuntu", "mydir")
        sm._write_file("/home/ubuntu/mydir", "ignored")
        node = sm.filesystem.get_node("/home/ubuntu/mydir")
        self.assertTrue(node.is_directory())

        # Router-level touch + cache invalidation keeps filesystem consistent
        route_command("touch /home/ubuntu/touched.txt", sm, "Execution")
        self.assertTrue(sm.filesystem.exists("/home/ubuntu/touched.txt"))
        self.assertTrue(sm.verify_consistency()["consistent"])

    def test_export_session_handles_none_end_time_and_duration(self):
        sm = self._track(SessionManager("192.0.2.99"))
        self.assertIsNone(sm.end_time)

        # Calling export_session() before close_session() must not fail on end_time=None
        sm.export_session()
        log_dir = os.path.join(CORE_DIR, "logs")
        export_path = os.path.join(log_dir, f"session_{sm.session_id}.json")
        self.assertTrue(os.path.exists(export_path))

        with open(export_path, "r", encoding="utf-8") as f:
            exported = json.load(f)
        self.assertIsNotNone(exported["end_time"])
        self.assertIn(":", exported["session_duration"])

        # Closing afterwards still sets end_time and marks session inactive
        sm.close_session()
        self.assertFalse(sm.is_active)
        self.assertIsNotNone(sm.end_time)


if __name__ == "__main__":
    unittest.main(verbosity=2)
