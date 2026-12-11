"""
Chat intent hosts_by_environment (app/services/chat_intents.py): CMDB environment
counts for the hosts on ORBITS arrays, and the keyword rule that routes host
questions naming an environment to it (and keeps others away). No database and
no LLM: the host query and the CMDB lookup are stubbed.

    cd backend && python tests/test_chat_env_intent.py
"""

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import run_tests

import app.db.session as session
from app.services import chat_intents as ci, cmdb

HOSTS = [{"host_name": "app01_x"}, {"host_name": "app01.corp"},   # same server, two entries
         {"host_name": "tst01"}, {"host_name": "esx-11"}, {"host_name": "mystery9"}]
PROFILES = {
    "APP01": {"cmdb_name": "APP01", "environment": "PRODUCTION", "apps": [], "os": "Linux"},
    "TST01": {"cmdb_name": "TST01", "environment": "TEST", "apps": [], "os": "Windows"},
    "ESX-11": {"cmdb_name": "ESX-11", "environment": "PRODUCTION", "apps": [], "os": "VMware ESXi"},
}


def _answer(question, postgres=True, hosts=HOSTS):
    saved = (ci._rows, cmdb.profiles, session.is_postgres)
    calls = []
    ci._rows = lambda sql, params=(): calls.append((sql, params)) or list(hosts)
    cmdb.profiles = lambda keys: {k: v for k, v in PROFILES.items() if k in keys}
    session.is_postgres = lambda: postgres
    ci._env_counts_cache.clear()
    try:
        return ci._hosts_by_environment(ci.extract_params(question, names=["2bja", "09rw"])), calls
    finally:
        ci._rows, cmdb.profiles, session.is_postgres = saved


def test_counts_each_server_once_and_reports_unmatched():
    r, _ = _answer("how many hosts by environment")
    assert "The 3 CMDB servers with storage in the fleet" in r.answer
    assert "Production 2 (1 of them ESX / VMware hypervisors)" in r.answer and "Test 1" in r.answer
    assert "Another 1 of the 5 host entries have no CMDB match" in r.answer
    assert r.rows == 2


def test_named_environments_lead_in_question_order():
    r, _ = _answer('how many "test" hosts are there vs how many "production"?')
    assert r.answer.splitlines()[0] == "Test: 1 vs Production: 2 servers, by CMDB environment."
    r, _ = _answer("how many development hosts are there")
    assert r.answer.splitlines()[0] == "Development: 0 servers, by CMDB environment."


def test_array_and_vendor_filter_the_host_query():
    _, calls = _answer("hosts by environment on 2bja")
    assert "array_name = ?" in calls[0][0] and calls[0][1] == ("2bja",)
    _, calls = _answer("how many netapp hosts are production")
    assert "vendor = ?" in calls[0][0] and calls[0][1] == ("netapp",)


def test_no_cmdb_match_and_off_postgres():
    r, _ = _answer("hosts by environment", hosts=[{"host_name": "mystery9"}])
    assert r.answer.startswith("None of the 1 host entries in the fleet match a CMDB server")
    r, calls = _answer("hosts by environment", postgres=False)
    assert "can't read" in r.answer and calls == []


def _routed(question, intent, candidates=()):
    return ci._apply_env_rule(question, ci.Route(intent, "embedding", 0.8, list(candidates))).intent


def test_env_rule_moves_environment_host_questions_off_hosts_on_array():
    assert _routed("how many development hosts are on 2bja", "hosts_on_array") == "hosts_by_environment"
    assert _routed("how many hosts does 09rw have", "hosts_on_array") == "hosts_on_array"


def test_env_rule_keeps_other_questions_away():
    assert _routed("which hosts have no volumes mapped", "hosts_by_environment") == "other"
    assert _routed("which production servers are not backed up", "hosts_by_environment") == "other"
    assert _routed("show me the WWN for host dbprod01", "hosts_by_environment") == "other"
    assert _routed("what's the weather in Denver", "hosts_by_environment") == "other"
    assert _routed("how many prod servers are there", "hosts_by_environment") == "hosts_by_environment"


def test_env_rule_rescues_a_fall_through_only_for_count_questions():
    cands = ["hosts_by_environment", "hosts_on_array"]
    assert _routed("number of non-prod servers on our arrays", "other", cands) == "hosts_by_environment"
    assert _routed("who owns the test servers", "other", cands) == "other"
    assert _routed("list the test servers", "other", cands) == "other"
    assert _routed("how many test servers", "other", ["fleet_capacity"]) == "other"


if __name__ == "__main__":
    run_tests(dict(globals()), "chat env intent")
