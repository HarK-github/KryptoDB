from unittest.mock import MagicMock

from kryptodb.infrastructure.neo4j.client import Neo4jClient


def test_neo4j_connection_health():
    client = Neo4jClient()
    client.driver = MagicMock()

    # Healthy
    assert client.check_health() is True

    # Unhealthy
    client.driver.verify_connectivity.side_effect = Exception("Down")
    assert client.check_health() is False
