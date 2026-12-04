#!/usr/bin/env bash
# Start the Residue demo UI on its own world copy: data/ui_world + a separate Neo4j on bolt://localhost:7688.
# The benchmark's world (data/ + bolt://localhost:7687) is never touched; benchmark.py refuses to run while this is up.
set -euo pipefail
cd "$(dirname "$0")"
if ! docker ps --format '{{.Names}}' | grep -qx residue-ui; then
  docker run -d --rm --name residue-ui -p 7688:7687 -p 7475:7474 -e NEO4J_AUTH=neo4j/hackathon123 neo4j:5 >/dev/null
fi
for i in $(seq 1 60); do
  docker exec residue-ui cypher-shell -u neo4j -p hackathon123 "RETURN 1" >/dev/null 2>&1 && break
  sleep 2
done
mkdir -p data/ui_world
export RESIDUE_WORLD_DIR="$PWD/data/ui_world" NEO4J_URI="bolt://localhost:7688"
echo $$ > data/ui.lock
trap 'rm -f data/ui.lock' EXIT
.venv/bin/streamlit run app.py --server.address localhost --server.port 8501 --server.headless true --browser.gatherUsageStats false
