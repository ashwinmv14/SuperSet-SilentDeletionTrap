"""Neo4j connection for the lineage graph."""
from neo4j import GraphDatabase

from residue import config

_driver = None


def driver():
    global _driver
    if _driver is None:
        _driver = GraphDatabase.driver(config.NEO4J_URI, auth=(config.NEO4J_USER, config.NEO4J_PASSWORD))
    return _driver


def ping() -> bool:
    driver().verify_connectivity()
    with driver().session() as s:
        return s.run("RETURN 1 AS ok").single()["ok"] == 1


if __name__ == "__main__":
    print("neo4j ok:", ping())
