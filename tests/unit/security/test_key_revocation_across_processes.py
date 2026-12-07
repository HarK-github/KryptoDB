from kryptodb.core.identity.authentication import Authenticator


def test_key_changes_in_one_process_apply_in_another(tmp_path):
    daemon, mcp = Authenticator(tmp_path / "keys.db"), Authenticator(tmp_path / "keys.db")
    daemon.register_agent_key(api_key="kdb-shared", agent_id="a1", scopes=["default"], key_id="key_shared")
    assert mcp.verify_token("kdb-shared")["agent_id"] == "a1"
    daemon.revoke_key("key_shared")
    assert mcp.verify_token("kdb-shared") is None
